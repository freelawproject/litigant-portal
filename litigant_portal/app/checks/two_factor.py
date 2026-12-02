"""Django system check for the two-factor secrets.

W002 warns when the secrets are encrypted with SECRET_KEY, so changing
it would lock out all staff.
"""

from django.conf import settings
from django.core.checks import Tags, Warning, register


@register(Tags.security)
def check_two_factor_key(app_configs, **kwargs):
    if settings.DEBUG or settings.TWO_FACTOR_KEY != settings.SECRET_KEY:
        return []
    return [
        Warning(
            "TWO_FACTOR_KEY is not set, so two-factor secrets are encrypted "
            "with SECRET_KEY. Changing SECRET_KEY then breaks every staff "
            "sign-in code.",
            hint="Set TWO_FACTOR_KEY to a new key and put the current "
            "SECRET_KEY in TWO_FACTOR_KEY_FALLBACKS.",
            id="two_factor.W002",
        )
    ]
