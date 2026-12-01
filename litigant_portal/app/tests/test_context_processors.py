from unittest import mock

import pytest
from django.conf import settings
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.templatetags.static import static
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.urls import reverse

from litigant_portal.app.cache import SITE_CACHE_KEY
from litigant_portal.app.context_processors import app_meta, court_branding
from litigant_portal.app.models import Site, Topic, TopicFlow
from litigant_portal.app.selectors import corpus
from litigant_portal.app.selectors.corpus import corpus_load_courts
from litigant_portal.app.services.topic_flow import topic_create


class AppMetaTests(SimpleTestCase):
    """Tests for app_meta context processor."""

    def setUp(self):
        self.factory = RequestFactory()

    def test_exposes_build_provenance(self):
        result = app_meta(self.factory.get("/"))

        self.assertEqual(result["app_build_time"], settings.APP_BUILD_TIME)
        self.assertEqual(result["app_git_sha"], settings.GIT_SHA)
        self.assertEqual(result["app_git_branch"], settings.GIT_BRANCH)

    def test_branch_and_build_time_are_blank_without_a_baked_build(self):
        """They are build args, so a bind-mounted working tree has none.

        The header renders "local working tree" on a blank branch rather
        than a commit that the uncommitted source may not match.
        """
        with self.settings(GIT_BRANCH="", APP_BUILD_TIME=""):
            result = app_meta(self.factory.get("/"))

        self.assertEqual(result["app_git_branch"], "")
        self.assertEqual(result["app_build_time"], "")

    def test_reports_the_baked_build_when_one_is_present(self):
        with self.settings(
            GIT_BRANCH="936-version-section",
            GIT_SHA="abc1234",
            APP_BUILD_TIME="2026/09/23 09:14",
        ):
            result = app_meta(self.factory.get("/"))

        self.assertEqual(result["app_git_branch"], "936-version-section")
        self.assertEqual(result["app_git_sha"], "abc1234")
        self.assertEqual(result["app_build_time"], "2026/09/23 09:14")

    def test_production_gets_no_tester_tools_or_flow_links(self):
        with self.settings(DEPLOYMENT_ENV="prod", PILOT=False):
            result = app_meta(self.factory.get("/"))

        self.assertFalse(result["features"].start_over)
        self.assertEqual(result["tester_flow_links"], [])


@pytest.mark.postgres
class TesterFlowLinkTests(TestCase):
    """The tester menu's flow links come from the enabled flow rows. Each
    topic here has one flow, so it links by its short address (#1283)."""

    def setUp(self):
        self.request = RequestFactory().get("/")
        for court, topic, flow, name in (
            ("arizona", "civil-traffic", "options", "Know my options"),
            ("north-dakota", "adult-name-change", "standard", "Standard"),
        ):
            TopicFlow.objects.create(
                topic=Topic.objects.create(slug=topic, court=court),
                slug=flow,
                name=name,
                enabled=True,
            )

    def _urls(self, **overrides):
        with self.settings(DEPLOYMENT_ENV="dev", **overrides):
            links = app_meta(self.request)["tester_flow_links"]
        return [link["url"] for link in links]

    def test_links_cover_every_court_when_no_court_is_set(self):
        self.assertEqual(
            self._urls(CORPUS_COURT=None),
            [
                "/t/arizona/civil-traffic/",
                "/t/north-dakota/adult-name-change/",
            ],
        )

    def test_links_cover_only_the_instances_court(self):
        self.assertEqual(
            self._urls(CORPUS_COURT="arizona"),
            ["/t/arizona/civil-traffic/"],
        )

    def test_a_link_is_titled_by_its_flow_name(self):
        with self.settings(DEPLOYMENT_ENV="dev", CORPUS_COURT="arizona"):
            (link,) = app_meta(self.request)["tester_flow_links"]
        self.assertEqual(link["title"], "Know my options")

    def test_a_disabled_flow_gets_no_link(self):
        TopicFlow.objects.filter(slug="options").update(enabled=False)
        self.assertEqual(
            self._urls(CORPUS_COURT=None),
            ["/t/north-dakota/adult-name-change/"],
        )

    def test_a_topic_without_a_court_gets_no_link(self):
        """A topic that predates its first sync has no page URL yet."""
        Topic.objects.filter(slug="adult-name-change").update(court="")
        self.assertEqual(
            self._urls(CORPUS_COURT=None),
            ["/t/arizona/civil-traffic/"],
        )


@pytest.mark.postgres
class TesterCourtChoiceTests(TestCase):
    """The court switcher's choices (#886): every corpus court plus all
    courts, with the court the site is on now selected."""

    def setUp(self):
        self.request = RequestFactory().get("/")
        # Only a viewer who can manage the site may switch it.
        self.request.user = mock.Mock(
            has_perm=lambda perm: perm == "app.manage_site"
        )

    def _choices(self, env="dev"):
        with self.settings(DEPLOYMENT_ENV=env, PILOT=env == "prod"):
            return app_meta(self.request)["tester_court_choices"]

    def _selected(self):
        return [c["value"] for c in self._choices() if c["selected"]]

    def test_no_choices_where_the_switcher_is_off(self):
        self.assertEqual(self._choices(env="prod"), [])

    def test_no_choices_for_a_viewer_who_cannot_switch(self):
        self.request.user = mock.Mock(has_perm=mock.Mock(return_value=False))
        self.assertEqual(self._choices(), [])

    def test_no_choices_for_a_request_without_a_user(self):
        del self.request.user
        self.assertEqual(self._choices(), [])

    def test_choices_are_built_once_not_on_every_page(self):
        with mock.patch.object(
            corpus, "corpus_load_topics", wraps=corpus.corpus_load_topics
        ) as load_topics:
            first = self._choices()
            second = self._choices()
        self.assertEqual(first, second)
        load_topics.assert_called_once()

    def test_a_topic_write_refreshes_the_selected_court(self):
        self.assertEqual(self._selected(), ["all"])
        with self.captureOnCommitCallbacks(execute=True):
            topic_create(title="Adult name change", court="north-dakota")
        self.assertEqual(self._selected(), ["north-dakota"])

    def test_choices_are_all_courts_then_every_court_with_topics(self):
        values = [c["value"] for c in self._choices()]
        self.assertEqual(values[0], "all")
        self.assertEqual(
            set(values[1:]), set(corpus_load_courts(with_topics=True))
        )

    def test_a_court_with_no_topics_is_not_offered(self):
        topics = {("north-dakota", "adult-name-change"): object()}
        with mock.patch.object(
            corpus, "corpus_load_topics", return_value=topics
        ):
            values = [c["value"] for c in self._choices()]
        self.assertEqual(values, ["all", "north-dakota"])

    def test_a_court_choice_carries_its_branding(self):
        choices = {c["value"]: c for c in self._choices()}
        north_dakota = choices["north-dakota"]
        self.assertEqual(north_dakota["label"], "State of North Dakota Courts")
        self.assertEqual(
            north_dakota["logo_url"],
            reverse(
                "pages:court_branding",
                kwargs={"court": "north-dakota", "field": "logo"},
            ),
        )
        self.assertEqual(
            north_dakota["name_image_url"],
            reverse(
                "pages:court_branding",
                kwargs={"court": "north-dakota", "field": "name_image"},
            ),
        )
        # Arizona brands under its AOC's name and has no name image.
        self.assertEqual(choices["arizona"]["label"], "Arizona Supreme Court")
        self.assertEqual(choices["arizona"]["name_image_url"], "")
        # All courts is Omni Court, with the FLP logo as its seal.
        self.assertEqual(choices["all"]["label"], "Omni Court")
        self.assertEqual(choices["all"]["logo_url"], static("images/logo.svg"))

    def test_a_site_on_one_court_selects_that_court(self):
        Topic.objects.create(slug="adult-name-change", court="north-dakota")
        self.assertEqual(self._selected(), ["north-dakota"])

    def test_a_site_on_several_courts_selects_all_courts(self):
        Topic.objects.create(slug="adult-name-change", court="north-dakota")
        Topic.objects.create(slug="civil-traffic", court="arizona")
        self.assertEqual(self._selected(), ["all"])


@pytest.mark.postgres
class CourtBrandingTests(TestCase):
    """The header's court name and art come from the Site row (#979)."""

    def setUp(self):
        self.request = RequestFactory().get("/")

    def test_exposes_the_sites_court_and_its_art(self):
        site = Site.objects.get()
        site.court_name = "Alpha Court"
        site.logo.save("alpha-logo.svg", ContentFile(b"<svg/>"), save=False)
        site.save()
        cache.delete(SITE_CACHE_KEY)

        result = court_branding(self.request)

        self.assertEqual(result["court_name"], "Alpha Court")
        self.assertEqual(result["court_logo"], site.logo.url)
        self.assertEqual(result["court_name_image"], "")

    def test_a_branding_name_replaces_the_court_name(self):
        site = Site.objects.get()
        site.court_name = "Alpha City Court"
        site.branding_name = "Alpha State Courts"
        site.save()
        cache.delete(SITE_CACHE_KEY)

        result = court_branding(self.request)

        self.assertEqual(result["court_name"], "Alpha State Courts")

    def test_a_site_with_no_court_leaves_the_header_to_free_law_project(self):
        with self.settings(DEPLOYMENT_ENV="prod", PILOT=True):
            result = court_branding(self.request)

        self.assertEqual(
            result,
            {"court_name": "", "court_logo": "", "court_name_image": ""},
        )

    def test_with_the_court_switcher_no_court_reads_as_omni_court(self):
        """On dev and QA, all-courts mode is branded as a court of its own
        (#886): the FLP logo as its seal, named Omni Court."""
        with self.settings(DEPLOYMENT_ENV="qa"):
            result = court_branding(self.request)

        self.assertEqual(
            result,
            {
                "court_name": "Omni Court",
                "court_logo": static("images/logo.svg"),
                "court_name_image": "",
            },
        )
