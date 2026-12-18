import logging
import smtplib

from allauth.account.forms import ResetPasswordForm
from allauth.account.forms import SignupForm as AllauthSignupForm
from django import forms
from django.utils.translation import gettext_lazy as _

from .features import features
from .models import UserProfile
from .services.user import user_terms_accept
from .terms import TERMS_VERSION

logger = logging.getLogger(__name__)


class SignupForm(AllauthSignupForm):
    """The signup form. Where the new home and terms switch is on, it
    requires the Terms of Use checkbox and stores the acceptance."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        if features().new_home_and_terms:
            self.fields["terms"] = forms.BooleanField(
                error_messages={
                    "required": _(
                        "To create an account, agree to the Terms of Use "
                        "and Privacy Policy."
                    )
                }
            )

    def custom_signup(self, request, user) -> None:
        super().custom_signup(request, user)
        if "terms" in self.fields:
            user_terms_accept(user=user, version=TERMS_VERSION)


class PublicResetPasswordForm(ResetPasswordForm):
    """The "Forgot your password?" form. A failed send answers like a
    sent one, so the page never tells which addresses have an account."""

    def save(self, request, **kwargs) -> str:
        try:
            return super().save(request, **kwargs)
        except (smtplib.SMTPException, OSError):
            logger.exception("Could not send a password reset email")
            return self.cleaned_data["email"]


class UserProfileForm(forms.ModelForm):
    """Form for creating/updating user profiles."""

    class Meta:
        model = UserProfile
        fields = [
            "name",
            "phone",
            "address_line1",
            "address_line2",
            "city",
            "state",
            "zip_code",
            "county",
        ]
        widgets = {
            "name": forms.TextInput(
                attrs={
                    "placeholder": _("Your full legal name"),
                    "autocomplete": "name",
                }
            ),
            "phone": forms.TextInput(
                attrs={
                    "placeholder": _("(555) 123-4567"),
                    "autocomplete": "tel",
                    "type": "tel",
                }
            ),
            "address_line1": forms.TextInput(
                attrs={
                    "placeholder": _("123 Main Street"),
                    "autocomplete": "address-line1",
                }
            ),
            "address_line2": forms.TextInput(
                attrs={
                    "placeholder": _("Apartment, suite, unit, etc."),
                    "autocomplete": "address-line2",
                }
            ),
            "city": forms.TextInput(
                attrs={
                    "placeholder": _("City"),
                    "autocomplete": "address-level2",
                }
            ),
            "state": forms.Select(
                attrs={
                    "autocomplete": "address-level1",
                }
            ),
            "zip_code": forms.TextInput(
                attrs={
                    "placeholder": _("12345"),
                    "autocomplete": "postal-code",
                }
            ),
            "county": forms.TextInput(
                attrs={
                    "placeholder": _("e.g., Los Angeles County"),
                }
            ),
        }
