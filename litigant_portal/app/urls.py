import re

from django.conf import settings
from django.conf.urls.i18n import i18n_patterns
from django.contrib import admin
from django.urls import include, path, re_path
from django.views.i18n import JavaScriptCatalog
from django.views.static import serve

from litigant_portal.app.views import (
    admin as admin_views,
)
from litigant_portal.app.views import (
    assistant,
    csp,
    design_system,
    django_admin,
    errors,
    health,
    pages,
    session,
)
from litigant_portal.app.views import (
    logging as logging_views,
)
from litigant_portal.app.views import (
    topic_flow as topic_flow_views,
)

app_patterns = [
    path("", pages.home, name="home"),
    path("chat/", pages.chat_view, name="chat"),
    path("chat/briefcase/", assistant.briefcase, name="briefcase"),
    path(
        "t/<slug:court>/<slug:topic>/<slug:role>/",
        topic_flow_views.topic_flow,
        name="topic_flow",
    ),
    path(
        "t/<slug:court>/<slug:topic>/<slug:role>/download/<slug:output_id>/",
        topic_flow_views.topic_flow_download,
        name="topic_flow_download",
    ),
    path(
        "t/<slug:court>/<slug:topic>/<slug:role>/interview/",
        topic_flow_views.topic_flow_interview,
        name="topic_flow_interview",
    ),
    path(
        "facts/confirm/",
        topic_flow_views.topic_flow_confirm,
        name="topic_flow_confirm",
    ),
    path("admin/", pages.admin, name="admin_dashboard"),
    path("profile/", pages.ProfileDetailView.as_view(), name="profile"),
    path(
        "profile/edit/", pages.ProfileEditView.as_view(), name="profile_edit"
    ),
    path("about/", pages.about, name="about"),
    path(
        "accounts/answers/",
        pages.anonymous_answers,
        name="anonymous_answers",
    ),
    path("start-over/", pages.start_over, name="start_over"),
    path("court-switch/", pages.court_switch, name="court_switch"),
    path(
        "court-switch/<slug:court>/<slug:field>/",
        pages.court_branding,
        name="court_branding",
    ),
    path("privacy/", pages.privacy, name="privacy"),
    path("terms/", pages.terms, name="terms"),
    path(
        "before-you-start/",
        pages.before_you_start,
        name="before_you_start",
    ),
    path("help/", pages.get_help, name="help"),
    path("accessibility/", pages.accessibility, name="accessibility"),
    path("style-guide/", design_system.style_guide, name="style_guide"),
    path(
        "style-guide/atomic-design/",
        design_system.atomic_design,
        name="atomic_design",
    ),
    path(
        "style-guide/accessibility/",
        design_system.a11y_guide,
        name="a11y_guide",
    ),
    path(
        "style-guide/errors/404/",
        design_system.error_404_preview,
        name="error_404_preview",
    ),
    path(
        "style-guide/errors/500/",
        design_system.error_500_preview,
        name="error_500_preview",
    ),
    path(
        "style-guide/atomic-design/<slug:stage>/",
        design_system.atomic_design_stage,
        name="atomic_design_stage",
    ),
]

assistant_patterns = [
    path("turns/", assistant.turn_submit, name="turn_submit"),
    path("turns/<uuid:turn_id>/", assistant.turn_status, name="turn_status"),
    path("turns/<uuid:turn_id>/stop/", assistant.turn_stop, name="turn_stop"),
    path("threads/", assistant.thread_list, name="thread_list"),
    path(
        "threads/<uuid:thread_id>/",
        assistant.message_list,
        name="message_list",
    ),
    path(
        "threads/<uuid:thread_id>/usage/",
        assistant.thread_usage,
        name="thread_usage",
    ),
    path(
        "threads/<uuid:thread_id>/delete/",
        assistant.thread_delete,
        name="thread_delete",
    ),
    path("uploads/", assistant.upload_list, name="upload_list"),
    path("uploads/create/", assistant.upload_create, name="upload_create"),
    path(
        "uploads/<uuid:upload_id>/delete/",
        assistant.upload_delete,
        name="upload_delete",
    ),
]

admin_api_patterns = [
    path("site/", admin_views.site_view, name="site"),
    path(
        "site/update/",
        admin_views.site_update_view,
        name="site_update",
    ),
    path("topics/", admin_views.topic_list_view, name="topic_list"),
    path(
        "topics/create/",
        admin_views.topic_create_view,
        name="topic_create",
    ),
    path(
        "topics/<uuid:topic_id>/update/",
        admin_views.topic_update_view,
        name="topic_update",
    ),
    path(
        "topics/<uuid:topic_id>/delete/",
        admin_views.topic_delete_view,
        name="topic_delete",
    ),
    path("users/", admin_views.user_list_view, name="user_list"),
    path(
        "users/create/",
        admin_views.user_create_view,
        name="user_create",
    ),
    path(
        "users/<int:user_id>/password/",
        admin_views.user_password_view,
        name="user_password",
    ),
    path(
        "users/<int:user_id>/password-link/",
        admin_views.user_password_link_view,
        name="user_password_link",
    ),
    path(
        "users/<int:user_id>/disable/",
        admin_views.user_disable_view,
        name="user_disable",
    ),
    path(
        "users/<int:user_id>/enable/",
        admin_views.user_enable_view,
        name="user_enable",
    ),
    path(
        "users/<int:user_id>/delete/",
        admin_views.user_delete_view,
        name="user_delete",
    ),
    path(
        "users/<int:user_id>/role/",
        admin_views.user_role_view,
        name="user_role",
    ),
    path(
        "users/<int:user_id>/two-factor/reset/",
        admin_views.user_two_factor_reset_view,
        name="user_two_factor_reset",
    ),
]

urlpatterns = [
    path("api/logs/", logging_views.browser_log, name="browser_log"),
    path("api/csp-report/", csp.csp_report, name="csp_report"),
    path("api/session/", session.session_status, name="session_status"),
    path("api/sentry-fail/", errors.sentry_fail, name="sentry_fail"),
    # App Routes
    *i18n_patterns(
        path(
            "",
            include((app_patterns, "litigant_portal.app"), namespace="pages"),
        ),
        prefix_default_language=False,
    ),
    # Assistant API Endpoints
    path(
        "api/agents/assistant/",
        include(
            (assistant_patterns, "litigant_portal.app"),
            namespace="assistant",
        ),
    ),
    # Admin API Endpoints
    path(
        "api/admin/",
        include(
            (admin_api_patterns, "litigant_portal.app"),
            namespace="admin_api",
        ),
    ),
    # Health check
    path("api/health/", health.health, name="health"),
    # Allauth Routes
    path("accounts/", include("allauth.urls")),
    # Django Admin
    path("django-admin/login/", django_admin.login),
    path("django-admin/", admin.site.urls),
    # i18n Routes
    path("i18n/", include("django.conf.urls.i18n")),
    path("jsi18n/", JavaScriptCatalog.as_view(), name="javascript-catalog"),
]

handler500 = errors.server_error

# Serve uploaded media when USE_S3 is false.
if not settings.USE_S3:
    urlpatterns += [
        re_path(
            rf"^{re.escape(settings.MEDIA_URL.lstrip('/'))}(?P<path>.*)$",
            serve,
            {"document_root": settings.MEDIA_ROOT},
        ),
    ]
