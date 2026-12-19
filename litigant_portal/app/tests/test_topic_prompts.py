"""Tests for ``topic_prompts``: which corpus prompts the chat and the home
page suggest. DB-free; the topics are stand-ins for ``topic_list()``."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from litigant_portal.app.views.utils import topic_prompts


def _prompts(*prompt_lists, limit=2):
    topics = [SimpleNamespace(prompts=list(p)) for p in prompt_lists]
    with patch(
        "litigant_portal.app.views.utils.topic_list", return_value=topics
    ):
        return topic_prompts(limit=limit)


@pytest.mark.parametrize(
    ("prompt_lists", "expected"),
    [
        ((["a1", "a2", "a3"],), ["a1", "a2"]),
        ((["a1", "a2"], ["b1", "b2"]), ["a1", "b1"]),
        (([], ["b1", "b2"], ["c1"]), ["b1", "c1"]),
        ((["a1"], ["b1", "b2"]), ["a1", "b1"]),
        ((["a1"],), ["a1"]),
        (([], []), []),
        ((), []),
    ],
    ids=[
        "one-topic-gives-its-first-two",
        "two-topics-give-the-first-of-each",
        "a-topic-with-no-prompts-is-skipped",
        "second-round-not-reached",
        "fewer-prompts-than-the-limit",
        "no-prompts-stored",
        "no-topics",
    ],
)
def test_prompts_take_the_first_of_each_topic_before_the_second(
    prompt_lists, expected
):
    assert _prompts(*prompt_lists) == expected


def test_one_topic_fills_the_limit_from_its_later_prompts():
    prompts = _prompts(["a1", "a2", "a3"], ["b1"], limit=4)
    assert prompts == ["a1", "b1", "a2", "a3"]
