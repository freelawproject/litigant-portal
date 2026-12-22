import base64
import logging
import smtplib
from datetime import UTC, datetime
from urllib.parse import urlsplit

from allauth.account.adapter import DefaultAccountAdapter
from allauth.core import context
from allauth.mfa.adapter import DefaultMFAAdapter
from allauth.mfa.totp.internal.auth import generate_totp_secret
from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.conf import settings
from django.contrib import messages
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.crypto import salted_hmac
from django.utils.http import urlencode
from django.utils.translation import gettext as _

from litigant_portal.app.client_ip import get_client_ip
from litigant_portal.app.features import features
from litigant_portal.app.selectors.site import site_get
from litigant_portal.app.selectors.user import user_terms_agreed
from litigant_portal.app.services.user import (
    user_identity_anonymous_settle,
    user_identity_merge_anonymous,
    user_terms_accept,
)
from litigant_portal.app.session import (
    ANONYMOUS_SESSION_KEY,
    FIRST_SIGN_IN_KEY,
    TERMS_AGREED_AT_KEY,
    TERMS_AGREED_KEY,
)
from litigant_portal.app.terms import TERMS_VERSION
from litigant_portal.app.views.utils import new_home_shown

logger = logging.getLogger(__name__)


def _court_name() -> str:
    site = site_get()
    return site.branding_name or site.court_name or "Litigant Portal"


# allauth's notices that the new home's first sign-in box replaces.
SIGN_IN_NOTICES = (
    "account/messages/email_confirmed.txt",
    "account/messages/logged_in.txt",
)
SIGN_IN_NOTICE_TAG = "sign-in-notice"


def _greeted_on_home(request, target: str) -> bool:
    """Whether the first sign-in goes straight to the new home page."""
    return (
        bool(request.session.get(FIRST_SIGN_IN_KEY))
        and new_home_shown()
        and urlsplit(target).path == reverse("pages:home")
    )


def _sign_in_notices_drop(request) -> None:
    kept = [
        message
        for message in messages.get_messages(request)
        if SIGN_IN_NOTICE_TAG not in message.extra_tags.split()
    ]
    for message in kept:
        messages.add_message(
            request, message.level, message.message, message.extra_tags
        )


class AccountAdapter(DefaultAccountAdapter):
    def get_client_ip(self, request):
        # allauth's rate limits count by this address.
        return get_client_ip(request)

    def send_mail(self, template_prefix, email, context):
        # Mail renders without context processors.
        if "email_confirmation" in template_prefix:
            link_days = settings.ACCOUNT_EMAIL_CONFIRMATION_EXPIRE_DAYS
        else:
            link_days = settings.PASSWORD_RESET_TIMEOUT // (24 * 60 * 60)
        context = {
            "court_name": _court_name(),
            "link_days": link_days,
            **context,
        }
        super().send_mail(template_prefix, email, context)

    def send_password_reset_mail(self, user, email, context):
        # An account an admin added has no password until the tester sets
        # one, so its reset link is the invite.
        if not user.has_usable_password():
            return self.send_mail("account/email/invite", email, context)
        return super().send_password_reset_mail(user, email, context)

    def send_confirmation_mail(self, request, emailconfirmation, signup):
        try:
            super().send_confirmation_mail(request, emailconfirmation, signup)
        except (smtplib.SMTPException, OSError):
            logger.exception("Could not send a confirmation email")
            context.request.confirmation_send_failed = True

    def send_account_already_exists_mail(self, email):
        try:
            super().send_account_already_exists_mail(email)
        except (smtplib.SMTPException, OSError):
            logger.exception("Could not send an account exists email")
            context.request.confirmation_send_failed = True

    def respond_email_verification_sent(self, request, user):
        if not getattr(request, "confirmation_send_failed", False):
            return super().respond_email_verification_sent(request, user)
        # Drop allauth's "email sent" notice. The answer is the same for
        # a new address and a taken one.
        list(messages.get_messages(request))
        messages.error(
            request,
            _(
                "We could not send the email. Wait a few minutes, then "
                "sign in and we will send a new link."
            ),
        )
        return redirect("account_login")

    def login(self, request, user):
        """Mark a first sign-in, and keep an agreement to the current terms
        made on the step before signing in."""
        first_sign_in = user.last_login is None
        agreed = request.session.get(TERMS_AGREED_KEY) == TERMS_VERSION
        agreed_at = request.session.get(TERMS_AGREED_AT_KEY)
        super().login(request, user)
        if first_sign_in:
            request.session[FIRST_SIGN_IN_KEY] = True
        if (
            agreed
            and features().new_home_and_terms
            and not user_terms_agreed(user=user)
        ):
            user_terms_accept(
                user=user,
                version=TERMS_VERSION,
                accepted_at=(
                    datetime.fromtimestamp(agreed_at, tz=UTC)
                    if agreed_at
                    else None
                ),
            )

    def post_login(self, request, user, **kwargs):
        """Send a login or signup that has anonymous work waiting to the
        answers page first, with where it was going as ``next``. Runs
        after ``next`` is resolved, which allauth's redirect hooks are
        not."""
        response = super().post_login(request, user, **kwargs)
        session_key = request.session.get(ANONYMOUS_SESSION_KEY)
        if session_key:
            counts = user_identity_anonymous_settle(
                user=user, session_key=session_key
            )
            if any(counts.values()):
                query = urlencode({"next": response["Location"]})
                response = redirect(
                    f"{reverse('pages:anonymous_answers')}?{query}"
                )
            else:
                del request.session[ANONYMOUS_SESSION_KEY]
        if _greeted_on_home(request, response["Location"]):
            _sign_in_notices_drop(request)
        elif new_home_shown():
            # Going elsewhere: the toast there is the greeting.
            request.session.pop(FIRST_SIGN_IN_KEY, None)
        return response

    def add_message(
        self,
        request,
        level,
        message_template=None,
        message_context=None,
        extra_tags="",
        message=None,
    ):
        if message_template in SIGN_IN_NOTICES:
            extra_tags = f"{extra_tags} {SIGN_IN_NOTICE_TAG}".strip()
        super().add_message(
            request,
            level,
            message_template,
            message_context,
            extra_tags,
            message,
        )

    def logout(self, request):
        # Unchosen work is kept, as on the page: the flush would leave it
        # to whoever uses this browser next.
        session_key = request.session.get(ANONYMOUS_SESSION_KEY)
        if session_key:
            user_identity_merge_anonymous(
                user=request.user, session_key=session_key
            )
        super().logout(request)


def _two_factor_cipher() -> MultiFernet:
    """Encrypt with TWO_FACTOR_KEY, decrypt with it or an old key."""
    return MultiFernet(
        [
            Fernet(
                base64.urlsafe_b64encode(
                    salted_hmac(
                        "two-factor", "", secret=key, algorithm="sha256"
                    ).digest()
                )
            )
            for key in [
                settings.TWO_FACTOR_KEY,
                *settings.TWO_FACTOR_KEY_FALLBACKS,
            ]
        ]
    )


class MFAAdapter(DefaultMFAAdapter):
    def get_totp_issuer(self):
        # The name the authenticator app shows for the account.
        return _court_name()

    def encrypt(self, text):
        return _two_factor_cipher().encrypt(text.encode()).decode()

    def decrypt(self, encrypted_text):
        try:
            return (
                _two_factor_cipher().decrypt(encrypted_text.encode()).decode()
            )
        except InvalidToken:
            logger.error("Could not decrypt a two-factor secret")
            # StaffTwoFactorMiddleware keeps the recovery code pages from
            # showing codes made from the stand-in below.
            if context.request is not None:
                context.request.two_factor_unreadable = True
            # A new random secret matches no code.
            return generate_totp_secret()
