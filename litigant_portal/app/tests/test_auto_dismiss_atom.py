"""DB-free test for the c-atoms.auto-dismiss atom.

The atom turns its timeout into a CSS class, so a timeout with no rule in
main.css falls back to the default without any error.
"""

import re
from pathlib import Path

TEMPLATES_PATH = Path("litigant_portal/app/templates")
CSS_PATH = Path("litigant_portal/app/src/main.css")
DEFAULT_TIMEOUT = "1500"

TIMEOUT_RE = re.compile(r'<c-atoms\.auto-dismiss\b[^>]*\btimeout="([^"]*)"')


def _timeouts_used():
    return {
        timeout
        for path in TEMPLATES_PATH.rglob("*.html")
        for timeout in TIMEOUT_RE.findall(path.read_text())
    }


def test_every_timeout_a_template_passes_has_a_css_rule():
    css = CSS_PATH.read_text()
    timeouts = _timeouts_used() - {DEFAULT_TIMEOUT}

    assert timeouts
    assert {t for t in timeouts if f".auto-dismiss-{t} {{" not in css} == set()
