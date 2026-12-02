from django.core.exceptions import ValidationError
from django.utils.translation import gettext as _

from litigant_portal.app.cache import SITE_CACHE_KEY
from litigant_portal.app.models import Site
from litigant_portal.app.selectors.site import site_get

from .utils import busts_cache


@busts_cache(SITE_CACHE_KEY)
def site_update(
    *,
    court_name: str = "",
    jurisdiction_level: str = "",
    state: str = "",
    official_url: str = "",
    official_resources_url: str = "",
    fast_model: str = "",
    assistant_model: str = "",
    judge_model: str = "",
    chat_projection_limit: int | None = None,
    guided_projection_limit: int | None = None,
) -> Site:
    """
    Update editable fields, preserving projection limits when omitted.
    """
    projection_limits = {
        name: value
        for name, value in (
            ("chat_projection_limit", chat_projection_limit),
            ("guided_projection_limit", guided_projection_limit),
        )
        if value is not None
    }
    for name, value in projection_limits.items():
        if type(value) is not int:
            raise ValidationError(_("Enter a whole number."))
        Site._meta.get_field(name).run_validators(value)
    site = site_get()
    site.court_name = court_name
    site.jurisdiction_level = jurisdiction_level
    site.state = state
    site.official_url = official_url
    site.official_resources_url = official_resources_url
    site.fast_model = fast_model
    site.assistant_model = assistant_model
    site.judge_model = judge_model or None
    for name, value in projection_limits.items():
        setattr(site, name, value)
    site.save(
        update_fields=[
            "court_name",
            "jurisdiction_level",
            "state",
            "official_url",
            "official_resources_url",
            "fast_model",
            "assistant_model",
            "judge_model",
            *projection_limits,
            "updated_at",
        ]
    )
    return site
