import logging

from django.contrib import messages
from django.http import (
    Http404,
    HttpResponse,
    HttpResponseBadRequest,
    JsonResponse,
)
from django.shortcuts import redirect, render
from django.urls import Resolver404, resolve, reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext as _
from django.views.csrf import csrf_failure as _django_csrf_failure
from django.views.decorators.http import require_http_methods, require_POST

from litigant_portal.app.selectors.site import contact_list, resource_list
from litigant_portal.app.selectors.topic_flow import topic_flow_url_kwargs
from litigant_portal.app.topic_flow import rows
from litigant_portal.app.topic_flow.contacts import contact_dicts
from litigant_portal.app.topic_flow.downloads import ics_artifact, vcf_artifact
from litigant_portal.app.views.utils import (
    briefcase_answers,
    has_identity,
    topic_flow_row_get,
)
from litigant_portal.state.docassemble import (
    DocassembleError,
    docassemble_session_create,
    flow_interview_target,
    interview_launch_url,
    prefill_variables,
)
from litigant_portal.state.selectors import (
    flow_pages,
    flow_state,
    variable_answer_unreviewed_names,
)
from litigant_portal.state.services import (
    topic_flow_section_viewed,
    variable_answer_confirm,
    variable_answer_set_many,
)

logger = logging.getLogger(__name__)


@require_http_methods(["GET", "POST"])
def topic_flow(request, court, topic, role):
    """
    Show projected guidance and accept human saves or Continue actions.
    """
    flow = topic_flow_row_get(court, topic, role)
    contacts = contact_list(court=court)
    resources = resource_list(court=court)
    identity = (
        request.identity
        if request.method == "POST" or has_identity(request)
        else None
    )
    as_of = timezone.now()
    current = flow_state(
        identity=identity, flow=flow, contacts=contacts, resources=resources
    )
    selected = (
        request.POST.get("component", "")
        if request.method == "POST"
        else request.GET.get("component", "")
    )
    component = next(
        (c for c in current.projection.components if c.id == selected), None
    )
    if selected and component is None:
        raise Http404("This section is not currently applicable.")
    if (
        request.method == "GET"
        and not selected
        and current.projection.candidates
    ):
        return _section_redirect(
            flow, current.projection.candidates[0].component_id
        )
    errors = {}
    if request.method == "POST":
        action = request.POST.get("action")
        if component is None or action not in {"save", "continue"}:
            return HttpResponseBadRequest(_("Choose a section action."))
        if request.POST.get("signature") != component.signature:
            messages.info(
                request,
                _(
                    "This section has changed. Please review it before continuing."
                ),
            )
            return _section_redirect(flow, component.id)
        if action == "continue":
            if not component.can_continue:
                messages.info(
                    request,
                    _(
                        "Answer and confirm the required questions before continuing."
                    ),
                )
                return _section_redirect(flow, component.id)
        else:
            if not component.variables:
                return HttpResponseBadRequest(
                    _("This section has no questions.")
                )
            variables = {n: current.variables[n] for n in component.variables}
            answers = {
                n: current.state.facts[n].value
                for n in current.projection.answered
            }
            private = {n for n, v in variables.items() if v.is_private}
            keep = private & answers.keys()
            submitted, errors, valid = _accepted_answers(
                request.POST, variables, keep, private
            )
            valid = rows.restore_unchanged(
                variables, submitted, answers, valid
            )
            if valid:
                asked_before = set(current.projection.applicable_variables)
                variable_answer_set_many(
                    identity=request.identity, values=valid, reviewed=True
                )
                current = flow_state(
                    identity=identity,
                    flow=flow,
                    contacts=contacts,
                    resources=resources,
                )
                errors = {
                    n: found
                    for n, found in errors.items()
                    if n in current.projection.applicable_variables
                }
                revealed = (
                    set(current.projection.applicable_variables) - asked_before
                )
                _flash_saved(request, valid, private, revealed)
        if not errors:
            # Keep the signature of what the human saw. A save can reveal
            # new questions, whose different signature still needs a view.
            topic_flow_section_viewed(
                identity=request.identity,
                flow=flow,
                component_id=component.id,
                signature=component.signature,
            )
            current = flow_state(
                identity=request.identity,
                flow=flow,
                contacts=contacts,
                resources=resources,
            )
            return _section_redirect(flow, _next_section(current, selected))
    return _projected_page(
        request, flow, current, contacts, resources, selected, errors, as_of
    )


def _next_section(current, selected):
    order = [component.id for component in current.rules.components]
    start = order.index(selected)
    unfinished = {
        component.id
        for component in current.projection.components
        if not component.complete
    }
    return next(
        (name for name in order[start:] + order[:start] if name in unfinished),
        None,
    )


def _section_redirect(flow, component=None):
    return redirect(
        reverse(
            "pages:topic_flow",
            kwargs=topic_flow_url_kwargs(flow),
            query={"component": component} if component else None,
            fragment=component,
        )
    )


def _projected_page(
    request, flow, current, contacts, resources, selected, errors, as_of
):
    projection = current.projection
    rendered = rows.render_flow(
        flow,
        list(flow.sections.all()),
        flow_pages(flow),
        {
            name: current.state.facts[name].value
            for name in projection.answered
        },
        errors,
        {
            name
            for name, fact in current.state.facts.items()
            if fact.value is None
        },
        projection=projection,
        form_conditions=list(flow.form_conditions.all()),
        deadlines=list(flow.deadlines.all()),
        contacts=contacts,
        resources=resources,
        court=flow.topic.court,
        topic=flow.topic.slug,
        role=flow.slug,
    )
    components = {c.id: c for c in projection.components}
    visible = (
        [selected]
        if selected in components
        else [c.component_id for c in projection.candidates]
    )
    by_id = {section.anchor_id: section for section in rendered}
    for section in rendered:
        component = components[section.anchor_id]
        section.context.update(
            signature=component.signature,
            can_continue=component.can_continue,
            as_of=as_of.isoformat(),
            court=flow.topic.court,
            topic=flow.topic.slug,
            role=flow.slug,
        )
    return _render_flow_page(
        request,
        flow.name,
        [by_id[name] for name in visible],
        section_links=[
            {
                "anchor": s.anchor_id,
                "heading": s.heading,
                "complete": components[s.anchor_id].complete,
            }
            for s in rendered
        ],
        flow_complete=not projection.candidates,
        briefcase_groups=briefcase_answers(
            request, flow=flow, current=current
        ),
    )


def _accepted_answers(post, variables, keep, protected):
    """
    Parse submitted fields, preserving blank private answers until cleared.
    """
    submitted = {name: post[name] for name in variables if name in post}
    parsed, errors = rows.parse_answers(variables.values(), submitted, keep)
    valid = {
        name: value
        for name, value in parsed.items()
        if value is not None
        or name not in protected
        or f"{name}__clear" in post
    }
    return submitted, errors, valid


def _flash_saved(request, valid, protected, revealed=()):
    """The header's save status, or a toast when there is more to read. A
    ``protected`` field re-renders blank even after a successful save, so
    without the longer message the save looks like it failed (#803).
    ``revealed`` names the questions the save uncovered, so a screen reader
    hears that the page is not done (WCAG 4.1.3); a gate can reveal a
    question on an earlier page, so the toast does not say where."""
    private = any(valid.get(name) for name in protected)
    if revealed and private:
        text = _(
            "Saved. More questions are available in this guide. For your privacy, "
            "your answers are not shown here."
        )
    elif revealed:
        text = _("Saved. More questions are available in this guide.")
    elif private:
        text = _(
            "Saved. For your privacy, your answers are not shown on this page."
        )
    else:
        messages.success(request, _("Saved"), extra_tags="status")
        return
    messages.success(request, text)


def _render_flow_page(request, page_title, rendered_sections, **extra):
    """Render ``pages/topic_flow.html`` from an ordered ``RenderedSection``
    list."""
    briefcase_groups = extra.pop("briefcase_groups", None)
    if briefcase_groups is None:
        briefcase_groups = briefcase_answers(request)
    unreviewed = {
        answer.variable.name: answer
        for group in briefcase_groups
        for answer in group["answers"]
        if not answer.reviewed
    }
    for section in rendered_sections:
        for question in section.context.get("questions", ()):
            answer = unreviewed.get(question["id"])
            if answer is None:
                continue
            if answer.variable.is_private:
                question["confirm_answer"] = answer
                continue
            evidence = answer.evidence
            if evidence and evidence.get("quote"):
                prefix = (
                    _("From your document:")
                    if evidence.get("upload_id")
                    else _("Because you said:")
                )
                question["help_text"] = (
                    f"{question['help_text']} {prefix} {evidence['quote']}"
                ).strip()
    section_links = [
        {"anchor": section.anchor_id, "heading": section.heading}
        for section in rendered_sections
        if section.heading
    ]
    return render(
        request,
        "pages/topic_flow.html",
        {
            "page_title": page_title,
            "rendered_sections": rendered_sections,
            "section_links": section_links,
            "frame_left_label": _("Sections"),
            "frame_left_icon": "list-bullet",
            "briefcase_groups": briefcase_groups,
            **extra,
        },
    )


def topic_flow_download(request, court, topic, role, output_id):
    """Download a Topic Flow output block as a file (e.g. an ``.ics``).

    The endpoint counterpart to the ``topic_flow`` render above: the output
    ids are the layout block names, and the file is built from the same rows
    and stored answers the page renders, so the download matches what's on
    screen (#1017). An unknown id or flow is 404.
    """
    artifact = _row_download(request, court, topic, role, output_id)
    response = HttpResponse(artifact.body, content_type=artifact.content_type)
    response["Content-Disposition"] = (
        f'attachment; filename="{artifact.filename}"'
    )
    return response


def _row_download(request, court, topic, role, output_id):
    """The ``calendar`` block as a ``.ics`` from the flow's deadline rows and
    the visitor's stored answers, or the ``contacts`` block as a ``.vcf``
    from the URL's court's Contact rows. Any other id is 404. The UID
    segment is the block name."""
    flow = topic_flow_row_get(court, topic, role)
    uid_prefix = f"{court}-{topic}-{role}-{output_id}"
    if output_id == "calendar":
        current = flow_state(
            identity=request.identity if has_identity(request) else None,
            flow=flow,
            contacts=[],
            resources=[],
        )
        if not any(c.id == "calendar" for c in current.projection.components):
            raise Http404("This calendar is not currently applicable.")
        return ics_artifact(
            rows.projected_deadlines(flow.deadlines.all(), current.projection),
            uid_prefix=uid_prefix,
            filename="calendar.ics",
        )
    if output_id == "contacts":
        return vcf_artifact(
            contact_dicts(contact_list(court=court), id_attr="ref"),
            uid_prefix=uid_prefix,
            filename="contacts.vcf",
        )
    raise Http404(f"No downloadable output {output_id!r}")


@require_POST
def topic_flow_interview(request, court, topic, role):
    """Start a prefilled docassemble session and send the litigant to it.

    POST because creating the session is a side effect. Only reviewed answers
    are sent: a prefilled variable skips its interview question, so docassemble
    never asks the litigant to confirm it.

    Any failure redirects to the plain interview link instead. Unprefilled is a
    worse handoff than prefilled, but a dead button is worse than both.
    """
    flow = topic_flow_row_get(court, topic, role)
    target = flow_interview_target(flow)
    if target is None:
        raise Http404(f"No interview handoff for {court}/{topic}/{role}")
    return _interview_redirect(request, court, topic, role, target, flow)


def _interview_target(court, topic, role):
    """``(interview, mapping)`` from the TopicFlow row at this URL, or None
    without a handoff. 404 for a flow that does not exist."""
    return flow_interview_target(
        topic_flow_row_get(court, topic, role, graph=False)
    )


def _interview_redirect(request, court, topic, role, target, flow):
    interview, mapping = target
    launch_url = interview_launch_url(interview)
    if launch_url is None:
        # No docassemble configured in this environment; the packet section
        # hides the button, so only a stale or hand-built POST lands here.
        raise Http404(f"No docassemble configured for {court}/{topic}/{role}")

    answers = {}
    if has_identity(request):
        current = flow_state(
            identity=request.identity, flow=flow, contacts=[], resources=[]
        )
        answers = {
            name: current.state.facts[name].value
            for name in current.projection.answered
            if current.state.facts[name].reviewed
        }
    variables = prefill_variables(mapping=mapping, answers=answers)
    if not variables:
        # Nothing to prefill: a session would cost three API calls and an
        # unencrypted multi_user session holding nothing, for the same
        # experience the plain link gives.
        return redirect(launch_url)
    try:
        resume_url = docassemble_session_create(
            interview=interview, variables=variables
        )
    except DocassembleError:
        logger.warning(
            "docassemble prefill unavailable for %s/%s/%s; "
            "falling back to the plain interview link",
            court,
            topic,
            role,
            exc_info=True,
        )
        return redirect(launch_url)
    return redirect(resume_url)


@require_POST
def topic_flow_confirm(request):
    """
    Mark the visitor's stored answers as reviewed by the visitor.

    Deliberately NOT an agent tool and not under ``/api/agents/``: only a
    human action may set ``reviewed=True``, because reviewed answers
    prefill the docassemble interview and skip their questions there. This
    stays a session-authenticated, CSRF-protected page endpoint the model
    cannot reach.

    Form-encoded only, with a repeated ``names`` field, an aware ISO
    ``as_of`` (when the card read the answers it shows), the card's
    ``court``/``topic``/``role``, and the token in
    the body: the ``X-CSRFToken`` header does not survive the QA proxy
    (#940). Responds ``{"confirmed": n, "pending": [names]}``: ``pending``
    lists the named answers still unconfirmed afterwards, so the card can
    tell a value that changed since it was shown from one already confirmed
    on an earlier card (both leave ``n`` short).
    """
    if not has_identity(request):
        return JsonResponse({"error": _("Forbidden")}, status=403)
    names = [name for name in request.POST.getlist("names") if name]
    if not names:
        return JsonResponse(
            {"error": _("Send a list of fact names.")}, status=400
        )
    try:
        as_of = parse_datetime(request.POST.get("as_of", ""))
    except ValueError:
        as_of = None
    if as_of is None or timezone.is_naive(as_of) or as_of > timezone.now():
        return JsonResponse(
            {"error": _("Send when the answers were shown, as_of.")},
            status=400,
        )
    court = request.POST.get("court", "")
    topic = request.POST.get("topic", "")
    role = request.POST.get("role", "")
    flow = None
    if court and topic and role:
        try:
            flow = topic_flow_row_get(court, topic, role)
        except Http404:
            pass
    if flow is None:
        return JsonResponse(
            {
                "error": _(
                    "This review is out of date. Ask to review your answers again."
                )
            },
            status=409,
        )
    confirmed = variable_answer_confirm(
        identity=request.identity, flow=flow, names=names, as_of=as_of
    )
    pending = variable_answer_unreviewed_names(
        identity=request.identity, names=names
    )
    if component := request.POST.get("component"):
        message = (
            _(
                "This answer changed. Review the current value before confirming."
            )
            if pending
            else _("Answer confirmed.")
        )
        messages.info(request, message)
        current = flow_state(
            identity=request.identity, flow=flow, contacts=[], resources=[]
        )
        available = {section.id for section in current.projection.components}
        return _section_redirect(
            flow, component if component in available else None
        )
    return JsonResponse({"confirmed": confirmed, "pending": pending})


def csrf_failure(request, reason=""):
    """CSRF failures on the interview handoff fall back to the plain link.

    A litigant browsing with all cookies blocked never receives the CSRF
    cookie ``topic_flow_interview``'s form depends on, so the POST 403s in
    CsrfViewMiddleware before the view's own DocassembleError fallback ever
    runs — leaving no path to the interview at all. That failure mode hits
    privacy-hardened phones and locked-down shared/library machines hardest,
    which is the audience the handoff (#804) is for. Reroute those hits to
    the plain launch URL the view would have used; anything else keeps
    Django's default CSRF failure page.

    Wired app-wide via ``CSRF_FAILURE_VIEW`` since Django only supports one
    such hook, but it only special-cases this one route.
    """
    try:
        match = resolve(request.path)
    except Resolver404:
        match = None
    if match and match.url_name == "topic_flow_interview":
        try:
            target = _interview_target(**match.kwargs)
        except Http404:
            target = None
        launch_url = interview_launch_url(target[0]) if target else None
        if launch_url is not None:
            return redirect(launch_url)
    return _django_csrf_failure(request, reason=reason)
