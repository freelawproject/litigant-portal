"""Tests for the Site singleton and its cache.

Three invariants: the row always exists, a second row is impossible, and
the cached copy never outlives a committed write. The last one is the
subtle case — invalidation is deferred to commit, so the cache stays warm
inside an open transaction and is dropped only once it lands.
"""

import re
import uuid
from importlib import import_module
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.test import SimpleTestCase, TestCase

from litigant_portal.agents.bedrock import (
    BedrockCatalog,
    BedrockPolicy,
    ResolvedBedrockModel,
    model_choices,
    model_tiers,
)
from litigant_portal.app.cache import (
    SITE_CACHE_KEY,
    TOPIC_FLOW_LIST_CACHE_KEY,
    TOPIC_LIST_CACHE_KEY,
)
from litigant_portal.app.models import (
    Contact,
    Resource,
    Site,
    Topic,
    TopicFlow,
)
from litigant_portal.app.models.site import SITE_ID
from litigant_portal.app.selectors.site import (
    contact_list,
    resource_list,
    site_get,
    site_get_model_target,
)
from litigant_portal.app.services.site import site_update
from litigant_portal.state.selectors import topic_flow_list, topic_list
from litigant_portal.state.services import topic_create, topic_delete

MODEL_CHOICES = model_choices()


@pytest.fixture
def available_models(monkeypatch):
    for module in ("pages", "admin"):
        monkeypatch.setattr(
            f"litigant_portal.app.views.{module}.bedrock_catalog_get",
            lambda: BedrockCatalog((), (), ()),
        )
        monkeypatch.setattr(
            f"litigant_portal.app.views.{module}.bedrock_model_choices",
            lambda **kwargs: model_choices(),
        )
    monkeypatch.setattr(
        "litigant_portal.app.selectors.site.bedrock_model_list",
        lambda **kwargs: {
            model: ResolvedBedrockModel(model, "us-east-1")
            for model, _ in model_choices()
        },
    )


@pytest.mark.postgres
class SingletonRowTests(TestCase):
    def test_the_row_exists_and_is_pinned(self):
        # Created by the post_migrate receiver, not by any test fixture.
        self.assertEqual(Site.objects.count(), 1)
        self.assertEqual(Site.objects.get().id, SITE_ID)

    def test_a_second_row_is_rejected_by_the_database(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            Site.objects.create(id=uuid.uuid4())

    def test_a_second_row_is_rejected_even_at_the_pinned_id(self):
        # The primary key blocks this one rather than the check constraint,
        # but the outcome callers depend on is the same.
        with self.assertRaises(IntegrityError), transaction.atomic():
            Site.objects.create(id=SITE_ID)

    def test_site_get_needs_no_arguments(self):
        self.assertEqual(site_get().id, SITE_ID)

    def test_projection_limits_cannot_be_zero_in_the_database(self):
        for name in ("chat_projection_limit", "guided_projection_limit"):
            with (
                self.subTest(field=name),
                self.assertRaises(IntegrityError),
                transaction.atomic(),
            ):
                Site.objects.update(**{name: 0})


@pytest.mark.postgres
class SiteCacheTests(TestCase):
    # No setUp clearing the key: the autouse test_cache fixture calls
    # cache.clear() before each test, and pytest sets fixtures up before
    # unittest's setUp runs.

    def test_site_get_populates_the_cache(self):
        self.assertIsNone(cache.get(SITE_CACHE_KEY))
        site_get()
        self.assertIsNotNone(cache.get(SITE_CACHE_KEY))

    def test_a_committed_write_drops_the_cached_copy(self):
        site_get()
        # captureOnCommitCallbacks is required: TestCase wraps each test in a
        # transaction that never commits, so on_commit hooks would otherwise
        # never run and this would pass for the wrong reason.
        with self.captureOnCommitCallbacks(execute=True):
            site_update(court_name="Cass County")
        self.assertIsNone(cache.get(SITE_CACHE_KEY))
        self.assertEqual(site_get().court_name, "Cass County")

    def test_invalidation_is_deferred_until_commit(self):
        site_get()
        with self.captureOnCommitCallbacks() as callbacks:
            site_update(court_name="Pending")
            # Queued, not run. Deleting here instead would let a reader on
            # another connection refill the key with the pre-commit row, and
            # nothing would bust it again — the keys have no timeout, so that
            # stale copy would be permanent.
            self.assertIsNotNone(cache.get(SITE_CACHE_KEY))
        self.assertEqual(len(callbacks), 1)

    def test_contact_and_resource_lists_are_served_from_cache(self):
        Contact.objects.create(key="clerk", name="Clerk of Court")
        Resource.objects.create(
            key="fees", label="Fee table", url="https://example.test/fees"
        )
        contact_list()
        resource_list()
        with self.assertNumQueries(0):
            self.assertEqual([c.key for c in contact_list()], ["clerk"])
            self.assertEqual([r.key for r in resource_list()], ["fees"])


@pytest.mark.usefixtures("available_models")
class SiteModelSelectionTests(SimpleTestCase):
    def test_defaults_use_the_first_model_in_the_preferred_tier(self):
        tiers = model_tiers()
        for role, tier in (("assistant", "balanced"), ("fast", "economy")):
            with self.subTest(role=role):
                expected = next(
                    model for model, level in tiers.items() if level == tier
                )
                self.assertEqual(
                    site_get_model_target(role=role).model, expected
                )

    def test_site_model_resolution_preserves_an_explicit_selection(self):
        # Not the default model, so the assertion below can't pass on a
        # broken fallback.
        model = "explicit-model"
        cache.set(SITE_CACHE_KEY, Site(assistant_model=model))
        with patch(
            "litigant_portal.app.selectors.site.bedrock_model_target"
        ) as resolve:
            self.assertIs(
                site_get_model_target(role="assistant"), resolve.return_value
            )
        resolve.assert_called_once_with(
            model=model, required=frozenset({"text"})
        )


@pytest.mark.postgres
@pytest.mark.usefixtures("available_models")
class SiteAdminSettingsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_superuser(
            username="model-admin"
        )

    def setUp(self):
        self.client.force_login(self.user)

    def test_projection_fields_keep_constraints_and_alpine_bindings(self):
        html = self.client.get("/admin/").content.decode()
        for kind in ("chat", "guided"):
            field_id = f"site-{kind}-projection-limit"
            binding = f"site{kind.title()}ProjectionLimit"
            control = re.search(rf'<input\b[^>]*id="{field_id}"[^>]*>', html)
            self.assertIsNotNone(control)
            for attribute in (
                'type="number"',
                'min="1"',
                'max="2147483647"',
                'step="1"',
                "required",
                f'data-field="{binding}"',
                f'x-bind:value="{binding}"',
                'x-on:input="updateSiteField"',
                f'aria-describedby="{field_id}-help"',
            ):
                self.assertIn(attribute, control[0])
            self.assertIn(f'<label for="{field_id}"', html)
            self.assertIn(f'id="{field_id}-help"', html)

    def test_projection_limits_round_trip_independently(self):
        initial = self.client.get("/api/admin/site/").json()
        self.assertEqual(initial["chat_projection_limit"], 1)
        self.assertEqual(initial["guided_projection_limit"], 1)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                "/api/admin/site/update/",
                {"chat_projection_limit": "3", "guided_projection_limit": "2"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(site_get().chat_projection_limit, 3)
        self.assertEqual(site_get().guided_projection_limit, 2)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                "/api/admin/site/update/", {"chat_projection_limit": "5"}
            )
        self.assertEqual(response.status_code, 200)
        cache.delete(SITE_CACHE_KEY)
        saved = self.client.get("/api/admin/site/").json()
        self.assertEqual(saved["chat_projection_limit"], 5)
        self.assertEqual(saved["guided_projection_limit"], 2)

    def test_invalid_projection_limits_do_not_save_other_settings(self):
        for name in ("chat_projection_limit", "guided_projection_limit"):
            for invalid in ("", "0", "-1", "1.5", "abc", "2147483648"):
                with self.subTest(field=name, value=invalid):
                    response = self.client.post(
                        "/api/admin/site/update/",
                        {
                            "court_name": "Must not save",
                            "chat_projection_limit": "3",
                            "guided_projection_limit": "2",
                            name: invalid,
                        },
                    )
                    self.assertEqual(response.status_code, 400)
                    self.assertTrue(response.json()["error"])
                    for site in (Site.objects.get(), site_get()):
                        self.assertEqual(site.court_name, "")
                        self.assertEqual(site.chat_projection_limit, 1)
                        self.assertEqual(site.guided_projection_limit, 1)

    def test_service_validates_limits_before_mutating_the_site(self):
        for invalid in (0, -1, 1.5, True, "3", 2147483648):
            with self.subTest(value=invalid):
                with self.assertRaises(ValidationError):
                    site_update(
                        court_name="Must not save",
                        chat_projection_limit=3,
                        guided_projection_limit=invalid,
                    )
                self.assertEqual(Site.objects.get().chat_projection_limit, 1)
                self.assertEqual(site_get().court_name, "")

    def test_projection_settings_require_site_management_permission(self):
        user = get_user_model().objects.create_user(username="regular-user")
        self.client.force_login(user)
        self.assertEqual(self.client.get("/api/admin/site/").status_code, 403)
        response = self.client.post(
            "/api/admin/site/update/", {"chat_projection_limit": "3"}
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(Site.objects.get().chat_projection_limit, 1)

    def test_judge_setting_round_trip_and_validation(self):
        self.assertIsNone(site_get().judge_model)
        for model in ("auto/openai.sol", ""):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    "/api/admin/site/update/", {"judge_model": model}
                )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["judge_model"], model)
            self.assertEqual(site_get().judge_model, model or None)
            self.assertEqual(
                self.client.get("/api/admin/site/").json()["judge_model"],
                model,
            )
        response = self.client.post(
            "/api/admin/site/update/", {"judge_model": "not-a-model"}
        )
        self.assertEqual(response.status_code, 400)
        self.assertIsNone(Site.objects.get().judge_model)

    def test_settings_keep_an_unavailable_saved_model(self):
        saved_model = MODEL_CHOICES[-1][0]
        with self.captureOnCommitCallbacks(execute=True):
            site_update(fast_model=saved_model)
        available_choices = tuple(
            choice for choice in MODEL_CHOICES if choice[0] != saved_model
        )
        with patch(
            "litigant_portal.app.views.pages.bedrock_model_choices",
            return_value=available_choices,
        ):
            response = self.client.get("/admin/")
        enabled = {model for model, _ in available_choices}
        for options in response.context["model_choices"].values():
            self.assertEqual({model for model, _ in options}, enabled)
        self.assertEqual(
            response.context["unavailable_model_choices"],
            {"fast_model": saved_model},
        )
        response = self.client.post(
            "/api/admin/site/update/", {"court_name": "Changed"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["fast_model"], saved_model)

    def test_settings_reject_new_unavailable_or_invalid_models(self):
        with patch(
            "litigant_portal.app.views.admin.bedrock_model_choices",
            return_value=(),
        ):
            for model in (
                "auto/openai.luna",
                "bedrock_mantle/openai.gpt-5.6-luna",
            ):
                with self.subTest(model=model):
                    response = self.client.post(
                        "/api/admin/site/update/", {"assistant_model": model}
                    )
                    self.assertEqual(response.status_code, 400)
        self.assertIsNone(Site.objects.get().assistant_model)

    def test_discovery_failure_keeps_settings_and_saved_models_accessible(
        self,
    ):
        from litigant_portal.agents.bedrock import BedrockModelUnavailable

        with self.captureOnCommitCallbacks(execute=True):
            site_update(assistant_model="auto/openai.sol")
        with patch(
            "litigant_portal.app.views.pages.bedrock_model_choices",
            side_effect=BedrockModelUnavailable("Discovery failed."),
        ):
            response = self.client.get("/admin/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Discovery failed.")
        self.assertNotContains(response, "The saved model is unavailable.")
        self.assertEqual(response.context["unavailable_model_choices"], {})
        self.assertEqual(
            response.context["retained_model_choices"],
            {"assistant_model": "auto/openai.sol"},
        )
        self.assertContains(response, "Saved selection (auto/openai.sol)")
        self.assertEqual(
            response.context["model_choices"],
            dict.fromkeys(("fast", "assistant", "judge"), ()),
        )
        response = self.client.post(
            "/api/admin/site/update/", {"court_name": "Changed"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["assistant_model"], "auto/openai.sol")

    def test_saved_availability_requires_complete_discovery(self):
        with self.captureOnCommitCallbacks(execute=True):
            site_update(assistant_model="auto/openai.sol")
        partial_choices = tuple(
            option
            for option in MODEL_CHOICES
            if option[0] != "auto/openai.sol"
        )
        for complete, options, unavailable in (
            (False, partial_choices, {}),
            (True, (), {"assistant_model": "auto/openai.sol"}),
        ):
            with (
                self.subTest(complete=complete),
                patch(
                    "litigant_portal.app.views.pages.bedrock_catalog_get",
                    return_value=BedrockCatalog((), (), (), complete=complete),
                ),
                patch(
                    "litigant_portal.app.views.pages.bedrock_model_choices",
                    return_value=options,
                ),
            ):
                response = self.client.get("/admin/")
                self.assertEqual(
                    response.context["unavailable_model_choices"], unavailable
                )
                self.assertEqual(
                    response.context["retained_model_choices"],
                    {"assistant_model": "auto/openai.sol"},
                )
                self.assertEqual(
                    response.context["model_choices"]["fast"], options
                )
                self.assertContains(
                    response, "Saved selection (auto/openai.sol)"
                )


@pytest.mark.postgres
class SiteModelMigrationTests(TestCase):
    def test_model_curation_changes_need_no_migration_or_aws(self):
        from litigant_portal.agents.bedrock import (
            MODEL_CHOICES,
            MODEL_MAPPING,
        )

        with (
            patch.dict(
                MODEL_MAPPING, {"auto/anthropic.sonnet": "Claude Sonnet"}
            ),
            patch.dict(MODEL_CHOICES, {"best": ["Claude Sonnet", "GPT Sol"]}),
            patch("litigant_portal.agents.bedrock._bedrock_client") as client,
        ):
            call_command(
                "makemigrations", check=True, dry_run=True, stdout=StringIO()
            )
        client.assert_not_called()

    def test_model_migration_preserves_classes_and_disabled_judging(self):
        migration = import_module(
            "litigant_portal.app.migrations.0036_bedrock_model_choices"
        )
        schema_editor = SimpleNamespace(connection=connection)
        for old, new in migration.MODEL_MAPPING.items():
            Site.objects.update(**dict.fromkeys(migration.MODEL_FIELDS, old))
            migration.migrate_preferences(apps, schema_editor)
            self.assertEqual(
                Site.objects.values_list(*migration.MODEL_FIELDS).get(),
                (new, new, new),
            )
            self.assertEqual(
                BedrockPolicy("us-east-1").preference(new)[0],
                new.removeprefix("auto/"),
            )
            migration.restore_preferences(apps, schema_editor)
            self.assertEqual(
                Site.objects.values_list(*migration.MODEL_FIELDS).get(),
                (old, old, old),
            )
        Site.objects.update(
            assistant_model="unknown", fast_model="", judge_model=None
        )
        with self.assertWarnsRegex(
            UserWarning, "Unrecognized assistant_model"
        ):
            migration.migrate_preferences(apps, schema_editor)
        migration.restore_preferences(apps, schema_editor)
        site = Site.objects.get()
        self.assertEqual(
            (site.assistant_model, site.fast_model, site.judge_model),
            ("unknown", "", None),
        )


@pytest.mark.postgres
class TopicScopingTests(TestCase):
    """Topics are no longer scoped to a site."""

    def test_topic_needs_no_site(self):
        topic = topic_create(title="Evictions")
        self.assertEqual(topic.slug, "evictions")

    def test_slug_is_globally_unique(self):
        topic_create(title="Evictions")
        second = topic_create(title="Evictions")
        self.assertEqual(second.slug, "evictions-2")

    def test_duplicate_slug_is_rejected_by_the_database(self):
        topic_create(title="Evictions")
        with self.assertRaises(IntegrityError), transaction.atomic():
            Topic.objects.create(slug="evictions", title="Clash")

    def test_topic_list_is_cached_and_busted_by_writes(self):
        topic_list()
        self.assertIsNotNone(cache.get(TOPIC_LIST_CACHE_KEY))

        with self.captureOnCommitCallbacks(execute=True):
            topic_create(title="Small Claims")
        self.assertIsNone(cache.get(TOPIC_LIST_CACHE_KEY))
        self.assertEqual(len(topic_list()), 1)

    def test_topic_flow_list_is_cached_and_busted_by_topic_writes(self):
        topic = topic_create(title="Evictions")
        TopicFlow.objects.create(topic=topic, slug="tenant", enabled=True)
        self.assertEqual([f.slug for f in topic_flow_list()], ["tenant"])
        with self.assertNumQueries(0):
            self.assertEqual([f.slug for f in topic_flow_list()], ["tenant"])

        # Deleting the topic takes its flows with it.
        with self.captureOnCommitCallbacks(execute=True):
            topic_delete(topic=topic)
        self.assertIsNone(cache.get(TOPIC_FLOW_LIST_CACHE_KEY))
        self.assertEqual(topic_flow_list(), [])
