"""Render tests for c-atoms.link.

href, class, and target are written on the anchor and must not be repeated
by {{ attrs }}. Declaring them in c-vars keeps them out of attrs.
"""

import re

from django.test import RequestFactory, SimpleTestCase
from django_cotton.utils import render_component


class LinkAtomTests(SimpleTestCase):
    def test_href_class_and_target_each_appear_once(self):
        html = render_component(
            RequestFactory().get("/"),
            "atoms.link",
            {
                "href": "/help",
                "class": "font-medium",
                "target": "_blank",
            },
        )
        anchor = re.search(r"<a\b[^>]*>", html, re.DOTALL)
        self.assertIsNotNone(anchor)
        tag = anchor.group(0)

        self.assertEqual(len(re.findall(r"\bhref=", tag)), 1)
        self.assertEqual(len(re.findall(r"\bclass=", tag)), 1)
        self.assertEqual(len(re.findall(r"\btarget=", tag)), 1)
        self.assertIn('href="/help"', tag)
        self.assertIn("font-medium", tag)
        self.assertIn('target="_blank"', tag)
