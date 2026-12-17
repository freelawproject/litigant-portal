"""Render tests for c-atoms.checkbox.

A default of checked="false" is a non-empty string, and {% if checked %}
treats that as checked. The atom stays unchecked unless checked is passed.
"""

import re

from django.test import RequestFactory, SimpleTestCase
from django_cotton.utils import render_component


def _input(html):
    match = re.search(r"<input\b[^>]*>", html, re.DOTALL)
    assert match, html
    return match.group(0)


class CheckboxAtomTests(SimpleTestCase):
    def test_checkbox_defaults_to_unchecked(self):
        html = render_component(
            RequestFactory().get("/"),
            "atoms.checkbox",
            {"id": "demo", "label": "Default checkbox"},
        )
        tag = _input(html)

        self.assertNotRegex(tag, r"\bchecked\b")

    def test_passing_checked_renders_the_attribute_once(self):
        html = render_component(
            RequestFactory().get("/"),
            "atoms.checkbox",
            {"id": "demo", "label": "Checked", "checked": True},
        )
        tag = _input(html)

        self.assertEqual(len(re.findall(r"\bchecked\b", tag)), 1)
