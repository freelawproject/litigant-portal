"""Tests for corpus_sync: idempotency, strict deletion, court scoping,
and the trust boundary (user answers survive a re-sync).

The corpus is built programmatically and patched over ``corpus_load``, so
these tests exercise the sync logic without reading the real 1.5 MB court
PDFs; the fake FORMS_DIR holds stand-in bytes for the file writes.
"""

import tempfile
from pathlib import Path
from unittest import mock

import pytest
from django.core.cache import cache
from django.test import TestCase, override_settings

from litigant_portal.app.cache import (
    CONTACT_LIST_CACHE_KEY,
    COURT_SWITCHER_CHOICES_CACHE_KEY,
    RESOURCE_LIST_CACHE_KEY,
    TOPIC_FLOW_LIST_CACHE_KEY,
)
from litigant_portal.app.models import (
    Contact,
    Form,
    FormField,
    Resource,
    Site,
    Topic,
    TopicFlow,
    UserIdentity,
    Variable,
    VariableAnswer,
)
from litigant_portal.app.selectors.corpus import CorpusSchema, VariableSchema
from litigant_portal.app.selectors.site import contact_list, resource_list
from litigant_portal.app.services import corpus as services
from litigant_portal.app.services.corpus import (
    corpus_court_switch,
    corpus_sync,
)
from litigant_portal.state.selectors import topic_flow_list

START_SECTION = {"id": "start", "heading": "Start", "content": "Read."}


def _make_corpus(
    *,
    include_beta=True,
    include_vestigial=True,
    alpha_sections=None,
    alpha_layout=None,
    alpha_handoff=None,
    alpha_contacts=None,
    alpha_chosen=None,
    alpha_branding=None,
    alpha_terms_addendum=None,
):
    """A small valid corpus: two courts, two forms, one gated variable."""
    variables = {
        "full_name": {
            "name": "full_name",
            "label": "Full name",
            "help_text": "As it appears on your ID.",
            "required": True,
        },
        "pet_kind": {
            "name": "pet_kind",
            "label": "Kind of pet",
            "data_type": "choice",
            "choices": [
                {"value": "dog", "label": "Dog"},
                {"value": "cat", "label": "Cat"},
            ],
        },
        "licensed": {
            "name": "licensed",
            "label": "Already licensed",
            "data_type": "boolean",
        },
        "vaccinated": {
            "name": "vaccinated",
            "label": "Vaccinated",
            "data_type": "boolean",
            "asked_when": {"variable": "licensed", "value": True},
        },
    }
    if include_vestigial:
        variables["vestigial"] = {"name": "vestigial", "label": "Unused"}
    forms = {
        "license": {
            "name": "Pet license",
            "url": "https://a.test/license.pdf",
            "fields": [
                {"pdf_field": "Name", "template": "{full_name}"},
                {
                    "pdf_field": "Check Box1",
                    "checked_when": {"variable": "pet_kind", "value": "dog"},
                },
                {"pdf_field": "Check Box2", "checked": True},
            ],
        }
    }
    acro = {
        "license": {
            "Name": "/Tx",
            "Check Box1": "/Btn",
            "Check Box2": "/Btn",
        }
    }
    courts = {
        "alpha": {
            "name": "Alpha",
            "court_name": "Alpha District Court",
            "contacts": alpha_contacts
            or [{"id": "alpha_help", "name": "Alpha Help"}],
            "resources": [
                {
                    "id": "alpha_guide",
                    "label": "Alpha Guide",
                    "url": "https://a.test",
                }
            ],
        }
    }
    if alpha_branding is not None:
        courts["alpha"]["branding"] = alpha_branding
    if alpha_terms_addendum is not None:
        courts["alpha"]["terms_addendum"] = alpha_terms_addendum
    topics = {("alpha", "pets"): {"title": "Pets"}}
    flows = {
        ("alpha", "pets", "standard"): {
            "name": "Standard",
            "sections": alpha_sections or [START_SECTION],
            "layout": alpha_layout or [],
            "handoff": alpha_handoff,
            "interview": [
                {
                    "id": "interview-1",
                    "title": "About your pet",
                    "variables": ["full_name", "pet_kind", "licensed"],
                }
            ],
            "packet": [{"form": "license"}],
            **(alpha_chosen or {}),
        }
    }
    if include_beta:
        forms["addendum"] = {
            "name": "Addendum",
            "fields": [{"pdf_field": "Name", "template": "{full_name}"}],
        }
        acro["addendum"] = {"Name": "/Tx"}
        courts["beta"] = {
            "name": "Beta",
            "court_name": "Beta Municipal Court",
            "contacts": [{"id": "beta_help", "name": "Beta Help"}],
            "resources": [
                {
                    "id": "beta_guide",
                    "label": "Beta Guide",
                    "url": "https://b.test",
                }
            ],
        }
        topics[("beta", "eviction")] = {"title": "Eviction"}
        flows[("beta", "eviction", "tenant")] = {
            "name": "Tenant",
            "sections": [START_SECTION],
            "interview": [
                {
                    "id": "interview-1",
                    "title": "About you",
                    "variables": ["full_name"],
                }
            ],
            "packet": [{"form": "addendum"}],
        }
    return CorpusSchema.model_validate(
        {
            "variables": variables,
            "forms": forms,
            "form_acro_fields": acro,
            "courts": courts,
            "topics": topics,
            "flows": flows,
        }
    )


@override_settings(CORPUS_COURT=None)
class CorpusSyncTests(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.forms_dir = Path(tmp.name)
        for slug in ("license", "addendum"):
            (self.forms_dir / f"{slug}.pdf").write_bytes(b"%PDF-stand-in")
        courts = tempfile.TemporaryDirectory()
        self.addCleanup(courts.cleanup)
        self.courts_dir = Path(courts.name)
        branding = self.courts_dir / "alpha" / "branding"
        branding.mkdir(parents=True)
        (branding / "logo.svg").write_bytes(b"<svg>logo</svg>")
        (branding / "name.png").write_bytes(b"png-name")

    def _sync(self, corpus, **kwargs):
        with (
            mock.patch.object(services, "corpus_load", return_value=corpus),
            mock.patch.object(services, "FORMS_DIR", self.forms_dir),
            mock.patch.object(services, "COURTS_DIR", self.courts_dir),
        ):
            return corpus_sync(**kwargs)


@pytest.mark.postgres
class VariableFieldSyncTests(CorpusSyncTests):
    def test_help_text_and_required_reach_the_row(self):
        self._sync(_make_corpus(), court=None)
        full_name = Variable.objects.get(name="full_name")
        self.assertEqual(full_name.help_text, "As it appears on your ID.")
        self.assertTrue(full_name.required)
        pet_kind = Variable.objects.get(name="pet_kind")
        self.assertEqual(pet_kind.help_text, "")
        self.assertFalse(pet_kind.required)


@pytest.mark.postgres
class IdempotencyTests(CorpusSyncTests):
    def _snapshot(self):
        return {
            model: set(model.objects.values_list("pk", flat=True))
            for model in (
                Variable,
                Form,
                Topic,
                TopicFlow,
                Contact,
                Resource,
            )
        }

    def test_second_sync_changes_nothing(self):
        corpus = _make_corpus()
        first = self._sync(corpus, court=None, strict=True)
        before = self._snapshot()
        field_count = FormField.objects.count()
        second = self._sync(corpus, court=None, strict=True)
        self.assertEqual(self._snapshot(), before)
        self.assertEqual(FormField.objects.count(), field_count)
        self.assertEqual(first, second)
        self.assertEqual(second["deleted"], 0)

    def test_stored_file_names_stay_deterministic(self):
        corpus = _make_corpus()
        self._sync(corpus, court=None)
        self._sync(corpus, court=None)
        for form in Form.objects.all():
            self.assertEqual(form.file.name, f"forms/{form.slug}.pdf")

    def test_form_url_is_stored_and_blank_when_absent(self):
        self._sync(_make_corpus(), court=None)
        urls = dict(Form.objects.values_list("slug", "url"))
        self.assertEqual(urls["license"], "https://a.test/license.pdf")
        self.assertEqual(urls["addendum"], "")

    def test_gate_wiring(self):
        corpus = _make_corpus()
        condition = {
            "not": {
                "variable": "licensed",
                "value": False,
                "operator": "equals",
            }
        }
        corpus.variables["vaccinated"] = VariableSchema.model_validate(
            {
                **corpus.variables["vaccinated"].model_dump(by_alias=True),
                "asked_when": condition,
            }
        )
        self._sync(corpus, court=None)
        vaccinated = Variable.objects.get(name="vaccinated")
        self.assertEqual(vaccinated.asked_when, condition)
        self.assertFalse(vaccinated.is_asked({}))
        self.assertTrue(vaccinated.is_asked({"licensed": True}))

    def test_checkbox_wiring(self):
        self._sync(_make_corpus(), court=None)
        # Both fixture forms map a "Name" field, so scope to one form.
        fields = {
            row.pdf_field: row
            for row in FormField.objects.filter(form__slug="license")
        }
        conditional = fields["Check Box1"]
        self.assertEqual(
            conditional.checked_when,
            {"variable": "pet_kind", "value": "dog", "operator": "equals"},
        )
        self.assertIs(fields["Check Box2"].checked, True)
        self.assertIsNone(fields["Name"].checked)
        self.assertIsNone(fields["Name"].checked_when)


@pytest.mark.postgres
class StrictDeletionTests(CorpusSyncTests):
    def test_strict_deletes_stale_rows_but_only_flags_variables(self):
        self._sync(_make_corpus(), court=None, strict=True)
        result = self._sync(
            _make_corpus(include_beta=False, include_vestigial=False),
            court=None,
            strict=True,
        )
        self.assertFalse(Topic.objects.filter(slug="eviction").exists())
        self.assertFalse(TopicFlow.objects.filter(slug="tenant").exists())
        self.assertFalse(Form.objects.filter(slug="addendum").exists())
        self.assertFalse(Contact.objects.filter(name="Beta Help").exists())
        self.assertFalse(Resource.objects.filter(label="Beta Guide").exists())
        vestigial = Variable.objects.get(name="vestigial")
        self.assertFalse(vestigial.in_schema)
        self.assertEqual(result["orphaned"], 1)

    def test_without_strict_stale_rows_survive(self):
        self._sync(_make_corpus(), court=None, strict=True)
        self._sync(_make_corpus(include_beta=False), court=None)
        self.assertTrue(Topic.objects.filter(slug="eviction").exists())
        self.assertTrue(Form.objects.filter(slug="addendum").exists())


@pytest.mark.postgres
class CourtScopingTests(CorpusSyncTests):
    def test_sync_preserves_projection_settings(self):
        Site.objects.update(chat_projection_limit=3, guided_projection_limit=2)
        for court in ("alpha", "beta", None):
            with self.subTest(court=court):
                self._sync(_make_corpus(), court=court, strict=True)
                site = Site.objects.get()
                self.assertEqual(site.chat_projection_limit, 3)
                self.assertEqual(site.guided_projection_limit, 2)

    def test_court_set_scopes_the_import_and_writes_the_site(self):
        self._sync(_make_corpus(), court="alpha")
        self.assertEqual(
            set(Topic.objects.values_list("slug", flat=True)), {"pets"}
        )
        self.assertEqual(Site.objects.get().court_name, "Alpha District Court")

    def test_court_terms_addendum_is_stored_on_the_site(self):
        self._sync(
            _make_corpus(alpha_terms_addendum="Alpha local rules apply."),
            court="alpha",
        )
        self.assertEqual(
            Site.objects.get().terms_addendum, "Alpha local rules apply."
        )

    def test_dropping_the_terms_addendum_from_the_court_clears_it(self):
        self._sync(
            _make_corpus(alpha_terms_addendum="Alpha local rules apply."),
            court="alpha",
        )
        self._sync(_make_corpus(), court="alpha")
        self.assertEqual(Site.objects.get().terms_addendum, "")

    def test_court_unset_imports_everything_but_the_site(self):
        court_name = Site.objects.get().court_name
        self._sync(_make_corpus(), court=None)
        self.assertEqual(
            set(Topic.objects.values_list("slug", flat=True)),
            {"pets", "eviction"},
        )
        self.assertEqual(Site.objects.get().court_name, court_name)
        # Both courts' rows land, each stamped with its court so the
        # guided page can pick its own.
        self.assertEqual(
            set(Topic.objects.values_list("court", "slug")),
            {("alpha", "pets"), ("beta", "eviction")},
        )
        self.assertEqual(
            set(Contact.objects.values_list("court", "name")),
            {("alpha", "Alpha Help"), ("beta", "Beta Help")},
        )
        self.assertEqual(
            set(Resource.objects.values_list("court", "label")),
            {("alpha", "Alpha Guide"), ("beta", "Beta Guide")},
        )

    def test_unknown_court_is_rejected(self):
        with self.assertRaises(ValueError):
            self._sync(_make_corpus(), court="gamma")

    @override_settings(CORPUS_COURT="alpha")
    def test_court_unset_means_every_court_whatever_the_setting(self):
        # The CORPUS_COURT fallback belongs to the sync_corpus command, so
        # the court switcher's "all courts" can't be overridden by it.
        self._sync(_make_corpus(), court=None)
        self.assertEqual(
            set(Topic.objects.values_list("slug", flat=True)),
            {"pets", "eviction"},
        )


BRANDING = {
    "name": "Alpha State Courts",
    "logo": "branding/logo.svg",
    "name_image": "branding/name.png",
}


@pytest.mark.postgres
class BrandingSyncTests(CorpusSyncTests):
    def test_explicit_root_supplies_forms_and_branding(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            assets = {
                "forms/license.pdf": b"frozen PDF",
                "courts/alpha/branding/logo.svg": b"frozen logo",
                "courts/alpha/branding/name.png": b"frozen name",
            }
            for name, content in assets.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
            self._sync(
                _make_corpus(include_beta=False, alpha_branding=BRANDING),
                court="alpha",
                root=root,
            )
            site = Site.objects.get()
            self.assertEqual(
                Form.objects.get(slug="license").file.read(), b"frozen PDF"
            )
            self.assertEqual(site.logo.read(), b"frozen logo")
            self.assertEqual(site.name_image.read(), b"frozen name")

    def test_court_branding_is_stored_on_the_site(self):
        self._sync(_make_corpus(alpha_branding=BRANDING), court="alpha")
        site = Site.objects.get()
        self.assertEqual(site.branding_name, "Alpha State Courts")
        self.assertEqual(site.logo.read(), b"<svg>logo</svg>")
        self.assertEqual(site.name_image.read(), b"png-name")

    def test_a_resync_replaces_the_file_under_the_same_name(self):
        self._sync(_make_corpus(alpha_branding=BRANDING), court="alpha")
        first = Site.objects.get().logo.name
        self._sync(_make_corpus(alpha_branding=BRANDING), court="alpha")
        self.assertEqual(Site.objects.get().logo.name, first)

    def test_dropping_branding_from_the_court_clears_it(self):
        self._sync(_make_corpus(alpha_branding=BRANDING), court="alpha")
        self._sync(_make_corpus(), court="alpha")
        site = Site.objects.get()
        self.assertEqual(site.branding_name, "")
        self.assertFalse(site.logo)
        self.assertFalse(site.name_image)

    def test_a_multi_court_sync_leaves_the_site_branding_alone(self):
        self._sync(_make_corpus(alpha_branding=BRANDING), court="alpha")
        self._sync(_make_corpus(), court=None)
        self.assertTrue(Site.objects.get().logo)


@pytest.mark.postgres
class ContactKindSyncTests(CorpusSyncTests):
    def test_a_contacts_kind_is_stored(self):
        self._sync(
            _make_corpus(
                alpha_contacts=[
                    {"id": "alpha_help", "name": "Alpha Help", "kind": "clerk"}
                ]
            ),
            court="alpha",
        )
        self.assertEqual(Contact.objects.get(key="alpha_help").kind, "clerk")

    def test_a_contacts_address_and_hours_are_stored(self):
        self._sync(
            _make_corpus(
                alpha_contacts=[
                    {
                        "id": "alpha_help",
                        "name": "Alpha Help",
                        "address": "100 Main St",
                        "hours": "Mon-Fri 8am-4pm",
                    }
                ]
            ),
            court="alpha",
        )
        row = Contact.objects.get(key="alpha_help")
        self.assertEqual(row.address, "100 Main St")
        self.assertEqual(row.hours, "Mon-Fri 8am-4pm")


@pytest.mark.postgres
class LayoutSyncTests(CorpusSyncTests):
    def _alpha_layout(self):
        return TopicFlow.objects.get(
            topic__slug="pets", slug="standard"
        ).layout

    DEFAULT_LAYOUT = [
        "start",
        "interview",
        "packet",
        "calendar",
        "contacts",
        "resources",
    ]

    def test_an_absent_layout_stores_the_default_order(self):
        self._sync(_make_corpus(), court=None)
        self.assertEqual(self._alpha_layout(), self.DEFAULT_LAYOUT)

    def test_an_authored_layout_is_stored_as_written(self):
        layout = ["packet", "start", "interview"]
        self._sync(_make_corpus(alpha_layout=layout), court=None)
        self.assertEqual(self._alpha_layout(), layout)

    def test_dropping_the_layout_restores_the_default_order(self):
        self._sync(
            _make_corpus(
                alpha_layout=["packet", "start", "interview"],
            ),
            court=None,
        )
        self._sync(_make_corpus(), court=None)
        self.assertEqual(self._alpha_layout(), self.DEFAULT_LAYOUT)


@pytest.mark.postgres
class ChosenEntriesSyncTests(CorpusSyncTests):
    """The contacts and resources a flow chooses to show (#1233)."""

    def _alpha_chosen(self):
        flow = TopicFlow.objects.get(topic__slug="pets", slug="standard")
        return flow.contacts, flow.resources

    def test_chosen_entries_are_stored_and_dropping_them_clears_them(self):
        self._sync(
            _make_corpus(
                alpha_chosen={
                    "contacts": ["alpha_help"],
                    "resources": ["alpha_guide"],
                }
            ),
            court=None,
        )
        self.assertEqual(
            self._alpha_chosen(), (["alpha_help"], ["alpha_guide"])
        )
        self._sync(_make_corpus(), court=None)
        self.assertEqual(self._alpha_chosen(), ([], []))


@pytest.mark.postgres
class HandoffSyncTests(CorpusSyncTests):
    HANDOFF = {
        "interview_reference": "docassemble.pets:data/questions/license.yml",
        "interview_prefill": {"full_name": "owner_name"},
    }

    def _alpha(self):
        return TopicFlow.objects.get(topic__slug="pets", slug="standard")

    def test_a_handoff_is_stored(self):
        self._sync(_make_corpus(alpha_handoff=self.HANDOFF), court=None)
        flow = self._alpha()
        self.assertEqual(
            flow.interview_reference, self.HANDOFF["interview_reference"]
        )
        self.assertEqual(flow.interview_prefill, {"full_name": "owner_name"})

    def test_an_absent_handoff_is_blank(self):
        self._sync(_make_corpus(), court=None)
        flow = self._alpha()
        self.assertEqual(flow.interview_reference, "")
        self.assertEqual(flow.interview_prefill, {})

    def test_dropping_the_handoff_clears_it(self):
        self._sync(_make_corpus(alpha_handoff=self.HANDOFF), court=None)
        self._sync(_make_corpus(), court=None)
        flow = self._alpha()
        self.assertEqual(flow.interview_reference, "")
        self.assertEqual(flow.interview_prefill, {})


@pytest.mark.postgres
class SourceKeyTests(CorpusSyncTests):
    """The authored id lands on the row as ``key`` and survives edits
    around it; a removed id is reported, since threads may cite it."""

    def _alpha_sections(self):
        flow = TopicFlow.objects.get(topic__slug="pets", slug="standard")
        return list(flow.sections.values_list("key", "order"))

    def test_sync_stores_each_sections_authored_id_in_order(self):
        self._sync(
            _make_corpus(
                alpha_sections=[
                    START_SECTION,
                    {"id": "fees", "heading": "Fees", "content": "Pay."},
                ]
            ),
            court=None,
        )
        self.assertEqual(self._alpha_sections(), [("start", 0), ("fees", 1)])

    def test_sync_stores_contact_and_resource_ids(self):
        self._sync(_make_corpus(), court=None)
        self.assertEqual(
            Contact.objects.get(name="Alpha Help").key, "alpha_help"
        )
        self.assertEqual(
            Resource.objects.get(label="Alpha Guide").key, "alpha_guide"
        )

    def test_inserting_a_section_before_an_old_one_keeps_the_old_key(self):
        self._sync(_make_corpus(), court=None)
        self._sync(
            _make_corpus(
                alpha_sections=[
                    {"id": "intro", "heading": "Intro", "content": "Hi."},
                    START_SECTION,
                ]
            ),
            court=None,
        )
        self.assertEqual(self._alpha_sections(), [("intro", 0), ("start", 1)])

    def test_renaming_a_section_key_logs_the_old_key_and_the_flow(self):
        self._sync(_make_corpus(), court=None)
        with self.assertLogs(services.logger, level="WARNING") as logs:
            self._sync(
                _make_corpus(
                    alpha_sections=[{**START_SECTION, "id": "begin"}]
                ),
                court=None,
            )
        (line,) = logs.output
        self.assertIn("pets/standard", line)
        self.assertIn("'start'", line)
        self.assertNotIn("begin", line)

    def test_removing_a_contact_logs_its_key_with_or_without_strict(self):
        for strict in (True, False):
            with self.subTest(strict=strict):
                self._sync(_make_corpus(), court=None, strict=True)
                with self.assertLogs(services.logger, level="WARNING") as logs:
                    self._sync(
                        _make_corpus(include_beta=False),
                        court=None,
                        strict=strict,
                    )
                self.assertTrue(
                    any("'beta_help'" in line for line in logs.output)
                )
                self.assertTrue(
                    any("'beta_guide'" in line for line in logs.output)
                )

    def test_a_renamed_contact_keeps_its_row_by_key(self):
        self._sync(_make_corpus(), court=None)
        row_id = Contact.objects.get(key="alpha_help").id
        self._sync(
            _make_corpus(
                alpha_contacts=[{"id": "alpha_help", "name": "Alpha Desk"}]
            ),
            court=None,
        )
        self.assertEqual(Contact.objects.get(id=row_id).name, "Alpha Desk")
        self.assertFalse(Contact.objects.filter(name="Alpha Help").exists())

    def test_a_contact_with_a_changed_id_keeps_its_row_by_name(self):
        self._sync(_make_corpus(), court=None)
        row_id = Contact.objects.get(key="alpha_help").id
        self._sync(
            _make_corpus(
                alpha_contacts=[{"id": "alpha_desk", "name": "Alpha Help"}]
            ),
            court=None,
        )
        self.assertEqual(Contact.objects.get(id=row_id).key, "alpha_desk")
        self.assertEqual(Contact.objects.filter(name="Alpha Help").count(), 1)

    def test_a_keyless_row_is_adopted_by_name(self):
        row = Contact.objects.create(name="Alpha Help")
        self._sync(_make_corpus(), court=None)
        row.refresh_from_db()
        self.assertEqual(row.key, "alpha_help")
        self.assertEqual(Contact.objects.filter(name="Alpha Help").count(), 1)

    def test_two_courts_in_one_sync_sharing_a_contact_name_are_rejected(self):
        corpus = _make_corpus(
            alpha_contacts=[{"id": "alpha_help", "name": "Beta Help"}]
        )
        with self.assertRaisesRegex(ValueError, r"\['Beta Help'\]"):
            self._sync(corpus, court=None)
        self.assertFalse(Contact.objects.exists())
        # Scoped to one court the name is unique, so the same corpus syncs.
        self._sync(corpus, court="alpha")
        self.assertEqual(
            Contact.objects.get(key="alpha_help").name, "Beta Help"
        )

    def test_sync_drops_the_cached_contact_resource_and_flow_lists(self):
        self._sync(_make_corpus(), court=None)
        self.assertEqual(
            [c.key for c in contact_list()], ["alpha_help", "beta_help"]
        )
        self.assertEqual(
            [r.key for r in resource_list()], ["alpha_guide", "beta_guide"]
        )
        # The test corpus enables no flow, so the warmed list is empty.
        topic_flow_list()
        self.assertIsNotNone(cache.get(TOPIC_FLOW_LIST_CACHE_KEY))
        # A sync can change which court the site is on (#886).
        cache.set(COURT_SWITCHER_CHOICES_CACHE_KEY, ["stale"], None)
        with self.captureOnCommitCallbacks(execute=True):
            self._sync(_make_corpus(include_beta=False), court=None)
        for key in (
            CONTACT_LIST_CACHE_KEY,
            COURT_SWITCHER_CHOICES_CACHE_KEY,
            RESOURCE_LIST_CACHE_KEY,
            TOPIC_FLOW_LIST_CACHE_KEY,
        ):
            self.assertIsNone(cache.get(key), key)


@pytest.mark.postgres
class TrustBoundaryTests(CorpusSyncTests):
    def test_variable_answers_survive_a_resync(self):
        self._sync(_make_corpus(), court=None, strict=True)
        identity = UserIdentity.objects.create()
        variable = Variable.objects.get(name="full_name")
        answer = VariableAnswer.objects.create(
            identity=identity,
            variable=variable,
            value="Jane Doe",
            reviewed=True,
        )
        self._sync(_make_corpus(), court=None, strict=True)
        answer.refresh_from_db()
        self.assertEqual(answer.value, "Jane Doe")
        self.assertTrue(answer.reviewed)
        self.assertEqual(answer.variable_id, variable.id)


@pytest.mark.postgres
class CourtSwitchTests(CorpusSyncTests):
    """corpus_court_switch, the QA court switcher's service (#886)."""

    def _switch(self, corpus, **kwargs):
        with (
            mock.patch.object(services, "corpus_load", return_value=corpus),
            mock.patch.object(services, "FORMS_DIR", self.forms_dir),
            mock.patch.object(services, "COURTS_DIR", self.courts_dir),
        ):
            return corpus_court_switch(**kwargs)

    def test_switching_to_one_court_drops_the_other_courts_rows(self):
        corpus = _make_corpus(alpha_branding=BRANDING)
        self._switch(corpus, court=None)
        self._switch(corpus, court="alpha")
        self.assertEqual(
            set(Topic.objects.values_list("slug", flat=True)), {"pets"}
        )
        self.assertEqual(
            set(Contact.objects.values_list("court", flat=True)), {"alpha"}
        )
        site = Site.objects.get()
        self.assertEqual(site.court_name, "Alpha District Court")
        self.assertEqual(site.branding_name, "Alpha State Courts")

    def test_switching_to_all_courts_clears_the_sites_court(self):
        corpus = _make_corpus(alpha_branding=BRANDING)
        self._switch(corpus, court="alpha")
        Site.objects.update(
            jurisdiction_level="municipal",
            state="AZ",
            official_url="https://alpha.test",
            official_resources_url="https://alpha.test/help",
            terms_addendum="Alpha local rules apply.",
        )
        self._switch(corpus, court=None)
        site = Site.objects.get()
        self.assertEqual(
            set(Topic.objects.values_list("slug", flat=True)),
            {"pets", "eviction"},
        )
        for field in (
            "court_name",
            "jurisdiction_level",
            "state",
            "official_url",
            "official_resources_url",
            "branding_name",
            "terms_addendum",
        ):
            self.assertEqual(getattr(site, field), "", field)
        self.assertFalse(site.logo)
        self.assertFalse(site.name_image)

    def test_switching_to_all_courts_deletes_the_stored_branding(self):
        self._switch(_make_corpus(alpha_branding=BRANDING), court="alpha")
        logo = Site.objects.get().logo
        storage, name = logo.storage, logo.name
        self._switch(_make_corpus(alpha_branding=BRANDING), court=None)
        self.assertFalse(storage.exists(name))

    def test_switching_to_all_courts_keeps_the_model_choices(self):
        self._switch(_make_corpus(), court="alpha")
        Site.objects.update(assistant_model="balanced", fast_model="economy")
        self._switch(_make_corpus(), court=None)
        site = Site.objects.get()
        self.assertEqual(site.assistant_model, "balanced")
        self.assertEqual(site.fast_model, "economy")

    def test_answers_survive_a_switch_and_back(self):
        corpus = _make_corpus()
        self._switch(corpus, court="alpha")
        answer = VariableAnswer.objects.create(
            identity=UserIdentity.objects.create(),
            variable=Variable.objects.get(name="full_name"),
            value="Jane Doe",
        )
        self._switch(corpus, court="beta")
        self._switch(corpus, court="alpha")
        answer.refresh_from_db()
        self.assertEqual(answer.value, "Jane Doe")

    def test_unknown_court_is_rejected_and_changes_nothing(self):
        self._switch(_make_corpus(), court="alpha")
        with self.assertRaises(ValueError):
            self._switch(_make_corpus(), court="gamma")
        self.assertEqual(Site.objects.get().court_name, "Alpha District Court")
