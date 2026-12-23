from datetime import timedelta
from functools import wraps
from itertools import chain, zip_longest
from urllib.parse import urlencode

from django.conf import settings
from django.contrib.auth.password_validation import (
    CommonPasswordValidator,
    MinimumLengthValidator,
    NumericPasswordValidator,
    UserAttributeSimilarityValidator,
    get_default_password_validators,
)
from django.http import Http404, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.timesince import timesince
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext

from litigant_portal.app.features import features
from litigant_portal.app.models.chat_engine import USER_CHAT_THREAD_TYPE
from litigant_portal.app.permissions import Tier
from litigant_portal.app.selectors.chat_engine import chat_thread_list
from litigant_portal.app.selectors.topic_flow import (
    topic_flow_url_kwargs,
    variable_answer_groups,
)
from litigant_portal.app.selectors.user import user_assignable_roles
from litigant_portal.app.session import terms_agreed
from litigant_portal.state.selectors import (
    FlowStateType,
    flow_state,
    topic_flow_find,
    topic_flow_list,
    topic_flow_started_ids,
    topic_list,
)

# The court switcher's value for "every court" (#886); the service takes it
# as ``court=None``.
ALL_COURTS = "all"
# The court branding files the switcher's list can show, by CourtSchema
# branding field.
BRANDING_FIELDS = ("logo", "name_image")


def has_identity(request) -> bool:
    """Whether this visitor already has an identity worth reading.

    ``request.identity`` resolves lazily by minting a session and a
    ``UserIdentity`` row, so an unguarded read banks one per anonymous hit,
    crawlers included. Every read-only surface checks this first.
    """
    return bool(request.user.is_authenticated or request.session.session_key)


def topic_flow_row_get(court, topic, role, *, graph=True):
    """The enabled ``TopicFlow`` row behind a ``/t/<court>/<topic>/<role>/``
    URL; ``graph`` is passed to ``topic_flow_find``. The row's topic must
    carry the URL's court, which must also be the instance's court when
    ``CORPUS_COURT`` is set. Raises ``Http404`` on any miss."""
    if settings.CORPUS_COURT is not None and court != settings.CORPUS_COURT:
        raise Http404(f"No Topic Flow for {court}/{topic}/{role}")
    flow = topic_flow_find(
        topic_slug=topic, flow_slug=role, court=court, graph=graph
    )
    if flow is None:
        raise Http404(f"No Topic Flow for {court}/{topic}/{role}")
    return flow


def topic_flow_cards(identity=None) -> list[dict]:
    """``{title, description, topic, icon, url, started}`` per enabled flow
    with a guided page: the home page's guide cards (#1068).

    One card per flow, however many a topic has, so merging a topic's flows
    (#930) or splitting one changes the cards with no code change. A topic
    with no court has no page yet, so its flows get no card. ``started`` is
    False without an identity.
    """
    started = topic_flow_started_ids(identity=identity) if identity else set()
    cards = []
    for flow in topic_flow_list():
        page = topic_flow_url_kwargs(flow)
        if page is not None:
            cards.append(
                {
                    "title": flow.name,
                    "description": flow.topic.description,
                    "topic": flow.topic.title,
                    "icon": flow.topic.icon,
                    "url": reverse("pages:topic_flow", kwargs=page),
                    "started": flow.id in started,
                }
            )
    return cards


def topic_prompts(limit: int = 2) -> list[str]:
    """Up to ``limit`` corpus prompts to suggest: the first prompt of each
    topic in display order, then the second ones, and so on."""
    rounds = zip_longest(*(topic.prompts for topic in topic_list()))
    return [p for p in chain.from_iterable(rounds) if p][:limit]


def new_home_shown() -> bool:
    """The new home page shows with its switch on, unless topics from
    several courts are loaded: QA's all-courts mode keeps today's home."""
    courts = {topic.court for topic in topic_list() if topic.court}
    return features().new_home_and_terms and len(courts) < 2


# A script's POST carries this field. It only picks the form of a refusal.
VIA_FETCH_FIELD = "_via_fetch"


def _terms_refusal() -> JsonResponse:
    return JsonResponse(
        {
            "error": _("Agree to the Terms of Use to continue."),
            "code": "terms_required",
        },
        status=403,
    )


def terms_step_url(next_url: str) -> str:
    """The "Before you start" step, returning to ``next_url``."""
    step = reverse("pages:before_you_start")
    return f"{step}?{urlencode({'next': next_url})}"


def terms_step_required(view=None, *, next_view=""):
    """Send a visitor who has not agreed to the terms to the "Before you
    start" step, where ``features().new_home_and_terms`` is on.

    The step returns to the URL asked for. A view that takes no GET names
    a ``next_view`` to return to instead, reversed with its own kwargs.

    A POST that a script sent (``VIA_FETCH_FIELD``) gets the JSON 403 of
    ``terms_agreed_required`` in place of the redirect, so no page is
    rendered for a script that cannot show it.
    """

    def decorator(view):
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if not features().new_home_and_terms or terms_agreed(request):
                return view(request, *args, **kwargs)
            if request.method == "POST" and VIA_FETCH_FIELD in request.POST:
                return _terms_refusal()
            if next_view:
                next_url = reverse(next_view, kwargs=kwargs)
            else:
                next_url = request.get_full_path()
            return redirect(terms_step_url(next_url))

        return wrapped

    return decorator if view is None else decorator(view)


def terms_agreed_required(view):
    """JSON guard: the same check as ``terms_step_required``, for
    endpoints. Answers 403 with ``code: terms_required``."""

    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if features().new_home_and_terms and not terms_agreed(request):
            return _terms_refusal()
        return view(request, *args, **kwargs)

    return wrapped


def briefcase_answers(
    request, *, flow=None, current: FlowStateType | None = None
) -> list[dict]:
    """The visitor's stored facts, grouped for the briefcase panel.

    Empty for an anonymous visitor, so the key is always in the context
    and the panel renders its sign-in state.
    """
    if not request.user.is_authenticated:
        return []
    if flow is not None:
        if current is None:
            current = flow_state(identity=request.identity, flow=flow)
        return variable_answer_groups(
            identity=request.identity,
            flow=flow,
            answers=current.applicable_answers,
        )
    return variable_answer_groups(identity=request.identity)


def activity_threads(request) -> list[dict]:
    """The visitor's chats, serialized for a static Activity list.

    Mirrors the assistant thread-list API's shape so the home page's
    server-rendered region shows the same rows the chat page's live
    sidebar does. Empty for a visitor with no identity yet.
    """
    if not has_identity(request):
        return []
    threads = []
    for thread in chat_thread_list(
        identity=request.identity, thread_type=USER_CHAT_THREAD_TYPE
    ):
        last_at = thread.last_message_at or thread.updated_at
        threads.append(
            {
                "id": str(thread.id),
                "description": thread.description,
                "snippet": (thread.snippet or "")[:500],
                "last_at": last_at,
                "when": _activity_when(last_at),
            }
        )
    return threads


def _activity_when(last_at) -> str:
    """A thread's age as the chat sidebar's timeSince() words it, so the two
    lists agree — timesince alone says "0 minutes" under a minute."""
    if timezone.now() - last_at < timedelta(minutes=1):
        return _("just now")
    return _("%(when)s ago") % {"when": timesince(last_at)}


def _perm_required(codename: str):
    """Build a JSON guard requiring ``codename``."""

    def decorator(view):
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if not request.user.has_perm(codename):
                return JsonResponse({"error": _("Forbidden")}, status=403)
            return view(request, *args, **kwargs)

        return wrapped

    return decorator


def ratelimited(request, exception):
    """RATELIMIT_VIEW: every ``@ratelimit`` view here answers JSON, so a
    limit is a JSON 429 rather than Django's HTML 403."""
    return JsonResponse(
        {"error": _("Too many requests. Wait a minute and try again.")},
        status=429,
    )


manage_site_required = _perm_required("app.manage_site")
"""JSON guard: requires ``app.manage_site`` (held by FLP Staff and,
implicitly, superusers)."""


def can_manage_app_users(user) -> bool:
    """Whether ``user`` reaches app user management on this deployment.

    Off where the ``user_admin`` feature is off (plain prod), so the Court
    Admins group grants nothing there (#1043).
    """
    return features().user_admin and user.has_perm("app.manage_app_users")


ADMIN_TABS = ["settings", "users", "knowledge", "simulate"]


def admin_tabs(user) -> list[str]:
    """The admin dashboard tabs ``user`` may open; empty means no dashboard.

    A Court Admin gets the Users tab alone: the Site and Topics rows are
    FLP's, and ``sync_corpus`` overwrites them on every deploy anyway.
    """
    if user.has_perm("app.manage_site"):
        return ADMIN_TABS
    if can_manage_app_users(user):
        return ["users"]
    return []


def needs_two_factor(user) -> bool:
    """Whether the account is staff: a superuser, Django admin staff, or
    anyone who may manage the site or its users."""
    return user.is_authenticated and (
        user.is_superuser
        or user.is_staff
        or user.has_perm("app.manage_site")
        or user.has_perm("app.manage_app_users")
    )


def app_user_admin_required(view):
    """JSON guard for the app user account actions: not found where the
    feature is off, forbidden without ``app.manage_app_users``."""

    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not features().user_admin:
            return JsonResponse({"error": _("Not found")}, status=404)
        if not request.user.has_perm("app.manage_app_users"):
            return JsonResponse({"error": _("Forbidden")}, status=403)
        return view(request, *args, **kwargs)

    return wrapped


ROLE_LABELS = {
    Tier.SUPERUSER: gettext_lazy("Superuser"),
    Tier.FLP_STAFF: gettext_lazy("FLP Staff"),
    Tier.COURT_ADMIN: gettext_lazy("Court Admin"),
    Tier.APP_USER: gettext_lazy("App user"),
}


def role_value(tier: Tier) -> str:
    """How a role travels in forms and JSON: ``court_admin``."""
    return tier.name.lower()


def role_parse(value: str) -> Tier | None:
    """The assignable role a form value names, or None. Superuser is never
    one."""
    for tier in Tier:
        if tier < Tier.SUPERUSER and role_value(tier) == value:
            return tier
    return None


def role_choices(user) -> list[tuple[str, str]]:
    """``(value, label)`` for every role ``user`` may give an account."""
    return [
        (role_value(t), ROLE_LABELS[t])
        for t in user_assignable_roles(viewer=user)
    ]


# What each validator rules out, as "Can't be ___", in the order said.
_PASSWORD_EXCLUSIONS = [
    (NumericPasswordValidator, gettext_lazy("all numbers")),
    (CommonPasswordValidator, gettext_lazy("a common password")),
    (UserAttributeSimilarityValidator, gettext_lazy("similar to email")),
]


def _or_list(items: list[str]) -> str:
    """``a``, ``a or b``, ``a, b, or c``."""
    if len(items) < 3:
        return _(" or ").join(items)
    return _("%(items)s, or %(last)s") % {
        "items": ", ".join(items[:-1]),
        "last": items[-1],
    }


def password_rule() -> str:
    """The password rules every new-password field states up front, built
    from the configured validators so they match what ``validate_password``
    enforces on submit: the length, then what the password can't be. A
    validator we haven't phrased adds Django's own help text, so no rule
    goes unsaid."""
    validators = get_default_password_validators()
    sentences = [
        ngettext(
            "At least %(count)d character.",
            "At least %(count)d characters.",
            v.min_length,
        )
        % {"count": v.min_length}
        for v in validators
        if isinstance(v, MinimumLengthValidator)
    ]
    exclusions = [
        str(phrase)
        for kind, phrase in _PASSWORD_EXCLUSIONS
        if any(isinstance(v, kind) for v in validators)
    ]
    if exclusions:
        sentences.append(
            _("Can't be %(exclusions)s.")
            % {"exclusions": _or_list(exclusions)}
        )
    known = (
        MinimumLengthValidator,
        *(kind for kind, _phrase in _PASSWORD_EXCLUSIONS),
    )
    sentences += [
        v.get_help_text() for v in validators if not isinstance(v, known)
    ]
    return " ".join(sentences)
