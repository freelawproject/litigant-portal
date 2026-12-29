"""Regression tests for c-atoms.checkbox and c-atoms.link (#990).

Cotton tags compile through django_cotton's loader. render_component exercises
each atom in isolation the same way test_header.py covers molecules.logo —
no Postgres required.
"""

import re

from django.test import RequestFactory, SimpleTestCase
from django_cotton.utils import render_component


def _render(component, **props):
    return render_component(RequestFactory().get("/"), component, props)


def _attr_count(html, name, value=None):
    """Count attribute occurrences on the opening tag of interest."""
    if value is None:
        pattern = rf'\b{re.escape(name)}(?:="[^"]*")?'
    else:
        pattern = rf'\b{re.escape(name)}="{re.escape(value)}"'
    return len(re.findall(pattern, html))


class CheckboxAtomTests(SimpleTestCase):
    def test_default_renders_unchecked(self):
        html = _render("atoms.checkbox", name="remember", id="id_remember")

        self.assertIn("<input", html)
        self.assertNotRegex(html, r"<input[^>]*\bchecked\b")
        open_tag = re.search(r"<input\b[^>]*>", html).group(0)
        self.assertEqual(_attr_count(open_tag, "name", "remember"), 1)
        self.assertEqual(_attr_count(open_tag, "id", "id_remember"), 1)

    def test_explicit_checked_renders_checked(self):
        html = _render(
            "atoms.checkbox",
            name="remember",
            id="id_remember",
            checked=True,
        )

        self.assertRegex(html, r"<input[^>]*\bchecked\b")

    def test_explicit_false_renders_unchecked(self):
        html = _render(
            "atoms.checkbox",
            name="remember",
            id="id_remember",
            checked=False,
        )

        self.assertNotRegex(html, r"<input[^>]*\bchecked\b")


class LinkAtomTests(SimpleTestCase):
    def test_href_class_and_target_appear_exactly_once(self):
        # render_component is self-closing; body text is not required to assert
        # attribute emission. Passing slot= would leak it through {{ attrs }}.
        html = _render(
            "atoms.link",
            href="https://free.law",
            target="_blank",
            **{"class": "text-xs"},
        )

        open_tag = re.search(r"<a\b[^>]*>", html).group(0)

        self.assertEqual(_attr_count(open_tag, "href", "https://free.law"), 1)
        self.assertEqual(_attr_count(open_tag, "target", "_blank"), 1)
        self.assertEqual(_attr_count(open_tag, "class"), 1)
        self.assertIn("text-xs", open_tag)
        self.assertNotIn(" slot=", open_tag)

    def test_other_supported_attrs_are_preserved(self):
        html = _render(
            "atoms.link",
            href="/help/",
            **{"data-testid": "help-link", "aria-label": "Help pages"},
        )

        open_tag = re.search(r"<a\b[^>]*>", html).group(0)

        self.assertEqual(_attr_count(open_tag, "href", "/help/"), 1)
        self.assertIn('data-testid="help-link"', open_tag)
        self.assertIn('aria-label="Help pages"', open_tag)
        self.assertEqual(_attr_count(open_tag, "href"), 1)

    def test_external_icon_does_not_leak_as_html_attribute(self):
        # Boolean-ish Cotton props must be declared in c-vars; otherwise
        # {{ attrs }} forwards external_icon="true" onto the <a> tag.
        html = _render(
            "atoms.link",
            href="https://free.law",
            target="_blank",
            external_icon=True,
        )

        open_tag = re.search(r"<a\b[^>]*>", html).group(0)

        self.assertEqual(_attr_count(open_tag, "href", "https://free.law"), 1)
        self.assertEqual(_attr_count(open_tag, "target", "_blank"), 1)
        self.assertNotRegex(open_tag, r"\bexternal_icon\b")
        # Icon still renders for target=_blank + external_icon truthy.
        self.assertIn("<svg", html)
