import uuid

from django.core.files.storage import storages
from django.core.validators import MinValueValidator
from django.db import models

from litigant_portal.agents.bedrock import model_choices

from .base import BaseModel
from .choices import ContactKind, JurisdictionLevel, State

SITE_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")


def _public_storage():
    """Court art is shown to every visitor, so it lives in public storage.
    A callable, so the storage choice stays out of migrations."""
    return storages["public"]


class Site(BaseModel):
    """Site-wide settings. Constrained to a single row."""

    id = models.UUIDField(primary_key=True, default=SITE_ID, editable=False)
    court_name = models.CharField(max_length=255, blank=True)
    jurisdiction_level = models.CharField(
        max_length=16, blank=True, choices=JurisdictionLevel.choices
    )
    state = models.CharField(max_length=2, blank=True, choices=State.choices)
    official_url = models.URLField(blank=True)
    official_resources_url = models.URLField(blank=True)
    # Written by sync_corpus from the court's branding block (#979).
    # branding_name, when set, replaces court_name in the header.
    branding_name = models.CharField(max_length=255, blank=True)
    logo = models.FileField(
        upload_to="branding/", storage=_public_storage, blank=True
    )
    name_image = models.FileField(
        upload_to="branding/", storage=_public_storage, blank=True
    )
    # Written by sync_corpus; shown at the end of the Terms of Use page.
    terms_addendum = models.TextField(blank=True)
    fast_model = models.CharField(
        max_length=128,
        blank=True,
        null=True,
        choices=model_choices,
    )
    assistant_model = models.CharField(
        max_length=128,
        blank=True,
        null=True,
        choices=model_choices,
    )
    judge_model = models.CharField(
        max_length=128,
        blank=True,
        null=True,
        choices=model_choices,
    )
    chat_projection_limit = models.PositiveIntegerField(
        default=1, validators=[MinValueValidator(1)]
    )
    guided_projection_limit = models.PositiveIntegerField(
        default=1, validators=[MinValueValidator(1)]
    )

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(id=SITE_ID), name="single_site_row"
            ),
            models.CheckConstraint(
                condition=models.Q(chat_projection_limit__gte=1),
                name="site_chat_projection_limit_positive",
            ),
            models.CheckConstraint(
                condition=models.Q(guided_projection_limit__gte=1),
                name="site_guided_projection_limit_positive",
            ),
        ]
        permissions = [
            ("manage_site", "Can manage the site"),
            ("manage_app_users", "Can manage the app users' accounts"),
        ]


class Contact(BaseModel):
    """A court or legal-help contact."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    key = models.SlugField(max_length=64, blank=True, default="")
    court = models.SlugField(max_length=64, blank=True, default="")
    name = models.CharField(max_length=255, unique=True)
    phone = models.CharField(max_length=32, blank=True)
    email = models.EmailField(blank=True)
    url = models.URLField(max_length=500, blank=True)
    address = models.CharField(max_length=255, blank=True)
    hours = models.CharField(max_length=255, blank=True)
    note = models.TextField(blank=True)
    # Blank for a contact the help page doesn't list (a bailiff's office,
    # a community group).
    kind = models.CharField(
        max_length=16, blank=True, choices=ContactKind.choices
    )
    order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["order", "created_at"]

    @property
    def ref(self) -> str:
        """The authored key, or the row id for a row that has none."""
        return self.key or str(self.pk)


class Resource(BaseModel):
    """An external resource link."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    key = models.SlugField(max_length=64, blank=True, default="")
    court = models.SlugField(max_length=64, blank=True, default="")
    label = models.CharField(max_length=255, unique=True)
    url = models.URLField(max_length=500)
    note = models.TextField(blank=True)
    order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["order", "created_at"]

    @property
    def ref(self) -> str:
        """The authored key, or the row id for a row that has none."""
        return self.key or str(self.pk)
