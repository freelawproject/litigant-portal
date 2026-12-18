import json
import logging
import smtplib

from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.core.validators import URLValidator, validate_email
from django.http import HttpRequest, JsonResponse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_POST
from django_ratelimit.decorators import ratelimit

from litigant_portal.agents.bedrock import (
    BedrockModelUnavailable,
    model_choices,
)
from litigant_portal.app.models import Site, Topic
from litigant_portal.app.models.choices import (
    JurisdictionLevel,
    State,
)
from litigant_portal.app.permissions import Tier
from litigant_portal.app.selectors.bedrock import (
    bedrock_catalog_get,
    bedrock_model_choices,
)
from litigant_portal.app.selectors.site import site_get
from litigant_portal.app.selectors.user import (
    user_assignable_roles,
    user_email_taken,
    user_get,
    user_is_manageable,
    user_list,
    user_tier,
)
from litigant_portal.app.services.site import site_update
from litigant_portal.app.services.user import (
    user_active_set,
    user_create,
    user_delete,
    user_password_link_send,
    user_password_set,
    user_role_set,
    user_two_factor_reset,
)
from litigant_portal.app.views.utils import (
    ROLE_LABELS,
    app_user_admin_required,
    can_manage_app_users,
    manage_site_required,
    role_parse,
    role_value,
)
from litigant_portal.lp_logger import EVENTS, lp_logger
from litigant_portal.state.selectors import topic_get, topic_list
from litigant_portal.state.services import (
    topic_create,
    topic_delete,
    topic_update,
)

logger = logging.getLogger(__name__)

USERS_PER_PAGE = 20


def _site_payload(site: Site) -> dict:
    return {
        "court_name": site.court_name,
        "jurisdiction_level": site.jurisdiction_level,
        "state": site.state,
        "official_url": site.official_url,
        "official_resources_url": site.official_resources_url,
        "fast_model": site.fast_model or "",
        "assistant_model": site.assistant_model or "",
        "judge_model": site.judge_model or "",
        "chat_projection_limit": site.chat_projection_limit,
        "guided_projection_limit": site.guided_projection_limit,
    }


@require_GET
@ratelimit(key="ip", rate="60/m", method="GET", block=True)
@manage_site_required
def site_view(request: HttpRequest) -> JsonResponse:
    """The site's settings for the admin settings tab."""
    return JsonResponse(_site_payload(site_get()))


@require_POST
@ratelimit(key="ip", rate="30/m", method="POST", block=True)
@manage_site_required
def site_update_view(request: HttpRequest) -> JsonResponse:
    """Update the site's editable fields."""
    court_name = (request.POST.get("court_name") or "").strip()
    jurisdiction_level = (request.POST.get("jurisdiction_level") or "").strip()
    if jurisdiction_level and jurisdiction_level not in (
        JurisdictionLevel.values
    ):
        return JsonResponse(
            {"error": _("Invalid jurisdiction level")}, status=400
        )
    state = (request.POST.get("state") or "").strip().upper()
    if state and state not in State.values:
        return JsonResponse(
            {"error": _("State must be a valid two-letter code")}, status=400
        )
    urls = {}
    validate_url = URLValidator(schemes=["http", "https"])
    for field in ("official_url", "official_resources_url"):
        url = (request.POST.get(field) or "").strip()
        if url:
            try:
                validate_url(url)
            except ValidationError:
                return JsonResponse({"error": _("Invalid URL")}, status=400)
        urls[field] = url
    ai_models = {}
    projection_limits = {}
    for field in ("chat_projection_limit", "guided_projection_limit"):
        if field in request.POST:
            try:
                projection_limits[field] = int(request.POST[field])
            except ValueError:
                return JsonResponse(
                    {"error": _("Projection limits must be whole numbers.")},
                    status=400,
                )
    site = site_get()
    for field in ("fast_model", "assistant_model", "judge_model"):
        ai_models[field] = (
            request.POST.get(field, getattr(site, field)) or ""
        ).strip()
    changed_models = {
        field: model
        for field, model in ai_models.items()
        if model and model != getattr(site, field)
    }
    if changed_models:
        if not set(changed_models.values()) <= dict(model_choices()).keys():
            return JsonResponse({"error": _("Invalid model")}, status=400)
        try:
            catalog = bedrock_catalog_get()
            unavailable = any(
                model
                not in dict(
                    bedrock_model_choices(
                        role=field.removesuffix("_model"), catalog=catalog
                    )
                )
                for field, model in changed_models.items()
            )
        except BedrockModelUnavailable:
            return JsonResponse(
                {"error": _("Model availability could not be checked.")},
                status=503,
            )
        if unavailable:
            return JsonResponse(
                {"error": _("Selected model is unavailable")}, status=400
            )
    try:
        site = site_update(
            court_name=court_name,
            jurisdiction_level=jurisdiction_level,
            state=state,
            **urls,
            **ai_models,
            **projection_limits,
        )
    except ValidationError as error:
        return JsonResponse({"error": " ".join(error.messages)}, status=400)
    return JsonResponse(_site_payload(site))


def _topic_payload(topic: Topic) -> dict:
    return {
        "id": str(topic.id),
        "slug": topic.slug,
        "title": topic.title,
        "subtitle": topic.subtitle,
        "description": topic.description,
        "icon": topic.icon,
        "meta_description": topic.meta_description,
        "prompts": topic.prompts,
        "order": topic.order,
    }


def _topic_fields(request: HttpRequest) -> tuple[dict | None, str | None]:
    """Parse and validate the JSON body of a topic create/update.
    Returns ``(fields, None)`` or ``(None, error_message)``."""
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        data = None
    if not isinstance(data, dict):
        return None, _("Invalid JSON body")
    title = str(data.get("title") or "").strip()
    if not title:
        return None, _("Title is required")
    prompts = data.get("prompts") or []
    if not isinstance(prompts, list) or not all(
        isinstance(p, str) for p in prompts
    ):
        return None, _("Prompts must be a list of strings")
    return {
        "title": title,
        "subtitle": str(data.get("subtitle") or "").strip(),
        "description": str(data.get("description") or "").strip(),
        "icon": str(data.get("icon") or "").strip(),
        "meta_description": str(data.get("meta_description") or "").strip(),
        "prompts": [p.strip() for p in prompts if p.strip()],
    }, None


@require_GET
@ratelimit(key="ip", rate="120/m", method="GET", block=True)
@manage_site_required
def topic_list_view(request: HttpRequest) -> JsonResponse:
    """Topics for the knowledge base tab."""
    return JsonResponse({"topics": [_topic_payload(t) for t in topic_list()]})


@require_POST
@ratelimit(key="ip", rate="30/m", method="POST", block=True)
@manage_site_required
def topic_create_view(request: HttpRequest) -> JsonResponse:
    """Create a topic."""
    fields, error = _topic_fields(request)
    if error:
        return JsonResponse({"error": error}, status=400)
    return JsonResponse(_topic_payload(topic_create(**fields)))


@require_POST
@ratelimit(key="ip", rate="30/m", method="POST", block=True)
@manage_site_required
def topic_update_view(request: HttpRequest, topic_id) -> JsonResponse:
    """Update a topic's editable fields."""
    fields, error = _topic_fields(request)
    if error:
        return JsonResponse({"error": error}, status=400)
    try:
        topic = topic_get(topic_id=topic_id)
    except Topic.DoesNotExist:
        return JsonResponse({"error": _("Topic not found")}, status=404)
    return JsonResponse(_topic_payload(topic_update(topic=topic, **fields)))


@require_POST
@ratelimit(key="ip", rate="30/m", method="POST", block=True)
@manage_site_required
def topic_delete_view(request: HttpRequest, topic_id) -> JsonResponse:
    """Delete a topic."""
    try:
        topic = topic_get(topic_id=topic_id)
    except Topic.DoesNotExist:
        return JsonResponse({"error": _("Topic not found")}, status=404)
    topic_delete(topic=topic)
    return JsonResponse({"deleted": True, "id": str(topic_id)})


def _user_payload(user: User, *, viewer: User, viewer_tier: Tier) -> dict:
    tier = user_tier(user=user)
    can_manage = can_manage_app_users(viewer) and viewer_tier > tier
    # A choice only when there's more than one role below the viewer, and
    # not behind the user_admin feature: user_role_view isn't either.
    can_set_role = viewer_tier > Tier.COURT_ADMIN and viewer_tier > tier
    can_reset_two_factor = (
        user.has_two_factor
        and viewer_tier > tier
        and viewer.has_perm("app.manage_site")
    )
    return {
        "id": user.id,
        "email": user.email,
        "name": user.get_full_name(),
        "joined": user.date_joined.strftime("%Y-%m-%d"),
        "is_active": user.is_active,
        "invited": not user.has_usable_password(),
        "role": role_value(tier),
        "role_label": str(ROLE_LABELS[tier]),
        "can_manage": can_manage,
        "can_set_role": can_set_role,
        "two_factor": user.has_two_factor,
        "can_reset_two_factor": can_reset_two_factor,
    }


@require_GET
@ratelimit(key="ip", rate="120/m", method="GET", block=True)
def user_list_view(request: HttpRequest) -> JsonResponse:
    """Paginated users for the admin users tab; ``q`` filters by email.

    Each viewer sees their own tier and below (#1135).
    """
    if not request.user.has_perm("app.manage_site") and not (
        can_manage_app_users(request.user)
    ):
        return JsonResponse({"error": _("Forbidden")}, status=403)
    viewer_tier = user_tier(user=request.user)
    search = (request.GET.get("q") or "").strip()
    paginator = Paginator(
        user_list(search=search, max_tier=viewer_tier), USERS_PER_PAGE
    )
    page = paginator.get_page(request.GET.get("page"))
    return JsonResponse(
        {
            "users": [
                _user_payload(u, viewer=request.user, viewer_tier=viewer_tier)
                for u in page
            ],
            "page": page.number,
            "num_pages": paginator.num_pages,
            "total": paginator.count,
        }
    )


def _new_password(
    request: HttpRequest, *, user: User
) -> tuple[str | None, str | None]:
    """The confirmed new password from a create or reset, checked against
    the site's password rules. Returns ``(password, None)`` or
    ``(None, error_message)``."""
    password = request.POST.get("password") or ""
    if password != (request.POST.get("password_confirm") or ""):
        return None, _("The passwords don't match")
    try:
        validate_password(password, user=user)
    except ValidationError as e:
        return None, e.messages[0]
    return password, None


def _assignable_role(
    request: HttpRequest, *, default: str = ""
) -> tuple[Tier | None, JsonResponse | None]:
    """The role a create or role change asks for, or the error response
    when it isn't one or isn't below the viewer's tier."""
    role = role_parse(request.POST.get("role") or default)
    if role is None:
        return None, JsonResponse({"error": _("Choose a role")}, status=400)
    if role not in user_assignable_roles(viewer=request.user):
        return None, JsonResponse(
            {"error": _("You can't give an account that role")}, status=403
        )
    return role, None


def _managed_user(
    request: HttpRequest, user_id: int
) -> tuple[User | None, JsonResponse | None]:
    """The account an app user action targets, or the error response when
    it doesn't exist or is outside what the viewer may manage."""
    try:
        target = user_get(user_id=user_id)
    except User.DoesNotExist:
        return None, JsonResponse({"error": _("User not found")}, status=404)
    if not user_is_manageable(viewer=request.user, target=target):
        return None, JsonResponse(
            {"error": _("You can't manage this account")}, status=403
        )
    return target, None


def _managed_user_payload(user: User, *, viewer: User) -> dict:
    """A single row, annotated the way the users list annotates them."""
    return _user_payload(
        user_list().get(pk=user.pk),
        viewer=viewer,
        viewer_tier=user_tier(user=viewer),
    )


@require_POST
@ratelimit(key="ip", rate="30/m", method="POST", block=True)
@app_user_admin_required
def user_create_view(request: HttpRequest) -> JsonResponse:
    """Add an account in a role below the viewer's (an app user when none
    is given). With email on, the account gets an invite to set its own
    password; without, the admin sets it."""
    # Lowercased the way allauth stores signup addresses.
    email = (request.POST.get("email") or "").strip().lower()
    try:
        validate_email(email)
    except ValidationError:
        return JsonResponse(
            {"error": _("Enter a valid email address")}, status=400
        )
    # The email is also the username, which is shorter than an email can be.
    if len(email) > User._meta.get_field("username").max_length:
        return JsonResponse({"error": _("That email is too long")}, status=400)
    if user_email_taken(email=email):
        return JsonResponse(
            {"error": _("Another account already uses that email")},
            status=400,
        )
    role, error_response = _assignable_role(
        request, default=role_value(Tier.APP_USER)
    )
    if error_response:
        return error_response
    if settings.EMAIL_ENABLED:
        user = user_create(email=email, role=role)
        payload = _managed_user_payload(user, viewer=request.user)
        try:
            user_password_link_send(user=user, request=request)
        except (smtplib.SMTPException, OSError):
            logger.exception("Could not send the invite to user %s", user.pk)
            payload["invite_error"] = _(
                "Account added, but the invite was not sent. "
                "Use Send password link."
            )
        return JsonResponse(payload)
    password, error = _new_password(request, user=User(email=email))
    if error:
        return JsonResponse({"error": error}, status=400)
    user = user_create(email=email, password=password, role=role)
    return JsonResponse(_managed_user_payload(user, viewer=request.user))


@require_POST
@ratelimit(key="ip", rate="30/m", method="POST", block=True)
@app_user_admin_required
def user_password_view(request: HttpRequest, user_id: int) -> JsonResponse:
    """Set a new password for an account. Open with email on too, for when
    the email doesn't arrive."""
    target, error_response = _managed_user(request, user_id)
    if error_response:
        return error_response
    password, error = _new_password(request, user=target)
    if error:
        return JsonResponse({"error": error}, status=400)
    user_password_set(user=target, password=password)
    lp_logger(
        type=EVENTS.info,
        msg="Password set by an admin",
        context={"actor_id": request.user.pk, "target_id": target.pk},
        sanitize=False,
    )
    return JsonResponse(
        {
            **_managed_user_payload(target, viewer=request.user),
            "notice": _("Password set for %(email)s")
            % {"email": target.email},
        }
    )


@require_POST
@ratelimit(key="ip", rate="30/m", method="POST", block=True)
@app_user_admin_required
def user_password_link_view(
    request: HttpRequest, user_id: int
) -> JsonResponse:
    """Email an account a link to set its password: the invite again, or
    a reset once it has one."""
    if not settings.EMAIL_ENABLED:
        return JsonResponse({"error": _("Not found")}, status=404)
    target, error_response = _managed_user(request, user_id)
    if error_response:
        return error_response
    if not target.is_active:
        return JsonResponse(
            {"error": _("Enable the account before sending it a link")},
            status=400,
        )
    try:
        user_password_link_send(user=target, request=request)
    except ValidationError:
        return JsonResponse(
            {"error": _("This account has no email address we can send to")},
            status=400,
        )
    except (smtplib.SMTPException, OSError):
        logger.exception(
            "Could not send a password link to user %s", target.pk
        )
        return JsonResponse(
            {"error": _("The email was not sent. Try again later.")},
            status=502,
        )
    return JsonResponse(
        {
            "id": target.id,
            "notice": _("Password link sent to %(email)s")
            % {"email": target.email},
        }
    )


def _active_set_view(request: HttpRequest, user_id: int, *, active: bool):
    target, error_response = _managed_user(request, user_id)
    if error_response:
        return error_response
    user_active_set(user=target, active=active)
    return JsonResponse(_managed_user_payload(target, viewer=request.user))


@require_POST
@ratelimit(key="ip", rate="30/m", method="POST", block=True)
@app_user_admin_required
def user_disable_view(request: HttpRequest, user_id: int) -> JsonResponse:
    """Disable an account: it can't log in, and everything it owns stays."""
    return _active_set_view(request, user_id, active=False)


@require_POST
@ratelimit(key="ip", rate="30/m", method="POST", block=True)
@app_user_admin_required
def user_enable_view(request: HttpRequest, user_id: int) -> JsonResponse:
    """Re-enable a disabled account."""
    return _active_set_view(request, user_id, active=True)


@require_POST
@ratelimit(key="ip", rate="30/m", method="POST", block=True)
@app_user_admin_required
def user_delete_view(request: HttpRequest, user_id: int) -> JsonResponse:
    """Delete an account and everything it owns. Permanent."""
    target, error_response = _managed_user(request, user_id)
    if error_response:
        return error_response
    user_delete(user=target)
    return JsonResponse({"id": user_id, "deleted": True})


@require_POST
@ratelimit(key="ip", rate="30/m", method="POST", block=True)
@manage_site_required
def user_role_view(request: HttpRequest, user_id: int) -> JsonResponse:
    """Give an account a role below the viewer's (#1135): FLP Staff make
    Court Admins, and only a superuser makes FLP Staff.

    Open on every deploy, unlike the account actions: plain prod still
    needs its FLP Staff, and a Court Admin has no role below theirs to give.
    """
    target, error_response = _managed_user(request, user_id)
    if error_response:
        return error_response
    role, error_response = _assignable_role(request)
    if error_response:
        return error_response
    user_role_set(user=target, role=role)
    return JsonResponse(_managed_user_payload(target, viewer=request.user))


@require_POST
@ratelimit(key="ip", rate="30/m", method="POST", block=True)
@manage_site_required
def user_two_factor_reset_view(
    request: HttpRequest, user_id: int
) -> JsonResponse:
    """Remove an account's two-factor, for staff who lost their phone.
    Open on every deploy, like the role change."""
    target, error_response = _managed_user(request, user_id)
    if error_response:
        return error_response
    user_two_factor_reset(user=target)
    lp_logger(
        type=EVENTS.info,
        msg="Two-factor reset",
        context={"actor_id": request.user.pk, "target_id": target.pk},
        sanitize=False,
    )
    return JsonResponse(
        {
            **_managed_user_payload(target, viewer=request.user),
            "notice": _("Two-factor reset for %(email)s")
            % {"email": target.email},
        }
    )
