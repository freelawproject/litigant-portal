import logging

from django.contrib import messages
from django.http import (
    Http404,
    HttpResponse,
    HttpResponseBadRequest,
    JsonResponse,
)
from django.middleware.csrf import REASON_NO_CSRF_COOKIE
from django.shortcuts import redirect, render
from django.urls import Resolver404, resolve, reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext as _
from django.views.csrf import csrf_failure as _django_csrf_failure
from django.views.decorators.http import require_http_methods, require_POST

from litigant_portal.app.features import features
from litigant_portal.app.selectors.site import contact_list, site_get
from litigant_portal.app.selectors.topic_flow import topic_flow_url_kwargs
from litigant_portal.app.session import terms_agreed
from litigant_portal.app.topic_flow import rows
from litigant_portal.app.topic_flow.contacts import contact_dicts
from litigant_portal.app.topic_flow.downloads import ics_artifact, vcf_artifact
from litigant_portal.app.views.pages import before_you_start_cookies_blocked
from litigant_portal.app.views.utils import (
    briefcase_answers,
    has_identity,
    terms_agreed_required,
    terms_step_required,
    terms_step_url,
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
    flow_next_component,
    flow_state,
    interview_anchor,
    variable_answer_unreviewed_names,
)
from litigant_portal.state.services import (
    topic_flow_submit,
    variable_answer_confirm,
)

logger = logging.getLogger(__name__)


@require_http_methods(["GET", "POST"])
@terms_step_required
def topic_flow(request, court, topic, role):
    """
    Show projected guidance and accept human saves or Continue actions.
    """
    flow = topic_flow_row_get(court, topic, role)
    identity = (
        request.identity
        if request.method == "POST" or has_identity(request)
        else None
    )
    as_of = timezone.now()
    current = flow_state(
        identity=identity, flow=flow, limit=site_get().guided_projection_limit
    )
    selected = (
        request.POST.get("component", "")
        if request.method == "POST"
        else request.GET.get("component", "")
    )
    if request.method == "GET" and selected:
        for number, page in enumerate(flow.interview_pages.all(), 1):
            if page.legacy_anchor == selected:
                return _section_redirect(flow, interview_anchor(page, number))
    view_mode = "section" if selected else "flow"
    if request.method == "POST":
        view_mode = request.POST.get("view_mode", "section")
    if view_mode not in {"flow", "section"}:
        return HttpResponseBadRequest(_("Choose a guide view."))
    component = next(
        (c for c in current.projection.components if c.id == selected), None
    )
    if request.method == "GET" and selected and component is None:
        if not any(c.id == selected for c in current.rules.components):
            raise Http404("Unknown section.")
        messages.info(
            request, _("This section no longer applies to your answers.")
        )
        return _section_redirect(flow, flow_next_component(current))
    errors = {}
    drafts = {}
    retained = []
    confirmed_field = ""
    revealed_fields = set()
    if request.method == "POST":
        field_name = request.POST.get("confirm_field", "")
        action = (
            "confirm_field" if field_name else request.POST.get("action", "")
        )
        if action == "confirm_field":
            retained = request.POST.getlist("visible_components")
        valid = {}
        submitted = {}
        private = set()
        shown_at = None
        field_as_of = {}
        variables = (
            {
                name: current.variables[name]
                for name in component.variables
                if not field_name or name == field_name
            }
            if component is not None
            else {}
        )
        if action in {"save", "confirm_field"}:
            timestamps = {"": request.POST.get("as_of", "")}
            timestamps.update(
                {
                    name: request.POST[f"as_of__{name}"]
                    for name in variables
                    if f"as_of__{name}" in request.POST
                }
            )
            for name, raw in timestamps.items():
                try:
                    stamp = parse_datetime(raw)
                except ValueError:
                    stamp = None
                if (
                    stamp is None
                    or timezone.is_naive(stamp)
                    or stamp > timezone.now()
                ):
                    return HttpResponseBadRequest(
                        _(
                            "This form is out of date. Reload the section before saving."
                        )
                    )
                if name:
                    field_as_of[name] = stamp
                else:
                    shown_at = stamp
            answers = current.values
            private = {n for n, v in variables.items() if v.is_private}
            submitted, errors, valid = _accepted_answers(
                request.POST, variables, private & answers.keys()
            )
            valid = rows.restore_unchanged(
                variables, submitted, answers, valid
            )
        result = topic_flow_submit(
            identity=request.identity,
            flow=flow,
            component_id=selected,
            signature=request.POST.get("signature", ""),
            action=action,
            as_of=shown_at,
            values=valid,
            invalid_names=errors.keys(),
            limit=current.projection_limit,
            field_name=field_name,
            field_as_of=field_as_of,
        )
        current = result.current
        as_of = result.as_of
        if result.status == "unavailable":
            if not any(c.id == selected for c in current.rules.components):
                raise Http404("Unknown section.")
            messages.info(
                request,
                _(
                    "This section no longer applies to your answers. "
                    "Nothing was saved."
                ),
            )
            return _section_redirect(
                flow,
                flow_next_component(current)
                if view_mode == "section"
                else None,
            )
        if result.status == "invalid":
            return HttpResponseBadRequest(_("Choose a section action."))
        if result.status == "blocked":
            messages.info(
                request,
                _(
                    "Answer and confirm the required questions before continuing."
                ),
            )
        if result.status == "stale":
            messages.info(
                request,
                _(
                    "This section has changed. Nothing was saved. Review the current "
                    "questions and your entries before saving again. Questions that "
                    "no longer apply are not shown."
                )
                if action != "continue"
                else _(
                    "This section has changed. Please review it before continuing."
                ),
            )
        if result.conflicted_names:
            if action == "confirm_field":
                revealed_fields = result.conflicted_names
            labels = [
                current.variables[name].label or name
                for name in sorted(result.conflicted_names)
            ]
            messages.info(
                request,
                _(
                    "Kept newer saved answers for: %(fields)s. Please review them "
                    "before continuing."
                )
                % {"fields": ", ".join(labels)},
            )
        if result.saved_names and action != "confirm_field":
            _flash_saved(
                request,
                {name: valid[name] for name in result.saved_names},
                private,
                result.revealed_names,
            )
        if result.status == "accepted" and action == "confirm_field":
            confirmed_field = field_name
            messages.success(request, _("Saved"), extra_tags="status")
        elif result.status == "accepted":
            return _section_redirect(
                flow,
                result.next_component_id if view_mode == "section" else None,
            )
        errors = {name: errors[name] for name in result.invalid_names}
        drafts = {
            name: value
            for name, value in submitted.items()
            if name not in result.saved_names | result.conflicted_names
        }
    return _render_flow_page(
        request,
        flow,
        current,
        selected,
        errors,
        as_of,
        drafts,
        view_mode,
        retained,
        confirmed_field,
        revealed_fields,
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


def _accepted_answers(post, variables, keep):
    """
    Parse submitted fields; an emptied saved answer is an explicit clear.
    """
    submitted = {name: post[name] for name in variables if name in post}
    parsed, errors = rows.parse_answers(variables.values(), submitted, keep)
    return submitted, errors, parsed


def _flash_saved(request, valid, protected, revealed=()):
    """
    Show the save status and explain how to review a masked saved answer.

    ``revealed`` names the questions the save uncovered, so a screen reader
    hears that the page is not done (WCAG 4.1.3); a gate can reveal a
    question on an earlier page, so the toast does not say where.
    """
    private = any(valid.get(name) for name in protected)
    if revealed and private:
        text = _(
            "Saved. More questions are available in this guide. "
            "Use Show to review or change a saved answer."
        )
    elif revealed:
        text = _("Saved. More questions are available in this guide.")
    elif private:
        text = _("Saved. Use Show to review or change a saved answer.")
    else:
        messages.success(request, _("Saved"), extra_tags="status")
        return
    messages.success(request, text)


def _render_flow_page(
    request,
    flow,
    current,
    selected,
    errors,
    as_of,
    drafts,
    view_mode,
    retained,
    confirmed_field,
    revealed_fields,
):
    """
    Render the selected section, or the next unfinished group, with navigation
    to every applicable section.
    """
    projection = current.projection
    rendered = rows.render_flow(flow, current, errors)
    components = {c.id: c for c in projection.components}
    for section in rendered:
        component = components[section.anchor_id]
        section.context.update(
            signature=component.signature,
            can_continue=component.can_continue,
            as_of=as_of.isoformat(),
            view_mode=view_mode,
        )
    visible = [c.component_id for c in projection.candidates]
    if retained and view_mode == "flow":
        visible = list(
            dict.fromkeys(
                name for name in [*retained, *visible] if name in components
            )
        )
    if selected in components:
        visible = (
            [selected]
            if view_mode == "section"
            else [selected, *(name for name in visible if name != selected)][
                : current.projection_limit
            ]
        )
    shown = [section for section in rendered if section.anchor_id in visible]
    briefcase_groups = briefcase_answers(request, flow=flow, current=current)
    unreviewed = {
        answer.variable.name: answer
        for answer in current.applicable_answers
        if not answer.reviewed
    }
    for section in shown:
        section.context["visible_components"] = [s.anchor_id for s in shown]
        for question in section.context.get("questions", ()):
            name = question["id"]
            question["revealed"] = name in revealed_fields
            if section.anchor_id == selected and name in drafts:
                question["revealed"] |= (
                    not question["saved"] or drafts[name] != question["value"]
                )
                question["value"] = drafts[name]
            if (
                question["type"] in {"choice", "boolean"}
                and question["value"]
                and not any(
                    c["value"] == question["value"]
                    for c in question["choices"]
                )
            ):
                question["unavailable_choice"] = question["value"]
            answer = unreviewed.get(question["id"])
            if answer is None or answer.variable.is_private:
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
        section.context["draft_names"] = " ".join(
            q["id"]
            for q in section.context.get("questions", ())
            if section.anchor_id == selected
            and q["id"] in drafts
            and q["revealed"]
        )
    current_anchor = (
        selected
        if selected in components
        else (shown[0].anchor_id if shown else "")
    )
    return render(
        request,
        "pages/topic_flow.html",
        {
            "page_title": flow.name,
            "rendered_sections": shown,
            "view_mode": view_mode,
            "confirmed_field": confirmed_field,
            "flow_components": " ".join(
                [c.id for c in current.rules.components]
                + [
                    page.legacy_anchor
                    for page in flow.interview_pages.all()
                    if page.legacy_anchor
                ]
            ),
            "section_links": [
                {
                    "anchor": section.anchor_id,
                    "heading": section.heading,
                    "complete": components[section.anchor_id].complete,
                    "current": section.anchor_id == current_anchor,
                    "variables": " ".join(
                        components[section.anchor_id].variables
                    ),
                }
                for section in rendered
            ],
            "frame_left_label": _("Sections"),
            "frame_left_icon": "list-bullet",
            "briefcase_groups": briefcase_groups,
            "flow_complete": not projection.candidates,
        },
    )


@terms_step_required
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
@terms_step_required(next_view="pages:topic_flow")
def topic_flow_interview(request, court, topic, role):
    """Start a prefilled docassemble session and send the litigant to it.

    POST because creating the session is a side effect. Only reviewed answers
    are sent: a prefilled variable skips its interview question, so docassemble
    never asks the litigant to confirm it.

    Prefill is for signed-in users. An anonymous visitor goes to the plain
    interview link.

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
    if not request.user.is_authenticated:
        return redirect(launch_url)

    answers = {}
    if has_identity(request):
        current = flow_state(identity=request.identity, flow=flow)
        answers = {
            answer.variable.name: answer.value
            for answer in current.applicable_answers
            if answer.reviewed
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
@terms_agreed_required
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
    view_mode = request.POST.get("view_mode", "section")
    if view_mode not in {"flow", "section"}:
        return JsonResponse({"error": _("Choose a guide view.")}, status=400)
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
        if view_mode == "flow":
            return _section_redirect(flow)
        current = flow_state(identity=request.identity, flow=flow)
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
    Django's default CSRF failure page. A visitor who has not agreed to the
    terms goes to the "Before you start" step first, as in the view.

    The "Before you start" step itself, posted with no CSRF cookie, shows
    again with a message that cookies are blocked.

    Wired app-wide via ``CSRF_FAILURE_VIEW`` since Django only supports one
    such hook, but it only special-cases these two routes.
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
            if features().new_home_and_terms and not terms_agreed(request):
                guide = reverse("pages:topic_flow", kwargs=match.kwargs)
                return redirect(terms_step_url(guide))
            return redirect(launch_url)
    if (
        match
        and match.url_name == "before_you_start"
        and reason == REASON_NO_CSRF_COOKIE
        and features().new_home_and_terms
    ):
        return before_you_start_cookies_blocked(request)
    return _django_csrf_failure(request, reason=reason)
