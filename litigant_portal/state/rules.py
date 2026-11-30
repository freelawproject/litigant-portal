from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from datetime import date, datetime
from graphlib import TopologicalSorter
from typing import assert_never

from django.core.exceptions import ValidationError
from pydantic import JsonValue, TypeAdapter

from litigant_portal.state.types import (
    AllConditionType,
    AnyConditionType,
    ComparisonConditionType,
    ConditionType,
    NotConditionType,
)

_condition_adapter = TypeAdapter(ConditionType | None)

LAYOUT_BLOCKS = ("interview", "packet", "calendar", "contacts", "resources")


def default_layout(section_keys: Iterable[str]) -> list[str]:
    """
    Default to authored sections followed by the standard output blocks.
    """
    return [*section_keys, *LAYOUT_BLOCKS]


def parse_condition(value: JsonValue) -> ConditionType | None:
    return _condition_adapter.validate_python(value)


def condition_leaves(
    condition: ConditionType | None,
) -> Iterator[ComparisonConditionType]:
    match condition:
        case ComparisonConditionType():
            yield condition
        case AllConditionType():
            for child in condition.all:
                yield from condition_leaves(child)
        case AnyConditionType():
            for child in condition.any:
                yield from condition_leaves(child)
        case NotConditionType():
            yield from condition_leaves(condition.not_)
        case None:
            return
        case _:
            assert_never(condition)


def condition_names(condition: ConditionType | None) -> set[str]:
    return {leaf.variable for leaf in condition_leaves(condition)}


def applicable_facts(
    facts: Mapping[str, JsonValue],
    conditions: Mapping[str, ConditionType | None],
) -> dict[str, JsonValue]:
    """
    Evaluate dependencies first so hidden facts stay unknown downstream.

    Corpus validation rejects cycles. Missing prerequisites are left out,
    including references absent from this snapshot's glossary.
    """
    graph = {
        name: condition_names(condition)
        for name, condition in conditions.items()
    }
    applicable: dict[str, JsonValue] = {}
    for name in TopologicalSorter(graph).static_order():
        value = facts.get(name)
        if value is not None and condition_matches(
            conditions.get(name), applicable
        ):
            applicable[name] = value
    return applicable


def condition_matches(
    condition: ConditionType | None, facts: Mapping[str, JsonValue]
) -> bool:
    """
    Only a true condition permits content; unknown prerequisites do not.

    Callers supply applicable facts. An absent or cleared fact remains
    unknown under negation, so unanswered gates cannot reveal a path.
    """
    return condition is None or _evaluate(condition, facts) is True


def _evaluate(
    condition: ConditionType, facts: Mapping[str, JsonValue]
) -> bool | None:
    match condition:
        case ComparisonConditionType():
            value = facts.get(condition.variable)
            if value is None:
                return None
            matches = value == condition.value
            return matches if condition.operator == "equals" else not matches
        case AllConditionType():
            values = [_evaluate(child, facts) for child in condition.all]
            if False in values:
                return False
            return None if None in values else True
        case AnyConditionType():
            values = [_evaluate(child, facts) for child in condition.any]
            if True in values:
                return True
            return None if None in values else False
        case NotConditionType():
            value = _evaluate(condition.not_, facts)
            return None if value is None else not value
        case _:
            assert_never(condition)


def variable_value_validate(
    *, data_type: str, choices: list[dict] | None, value: JsonValue
) -> JsonValue:
    """
    Check a raw value against a variable's data_type and choices.

    The one place that decides whether a value is legal, for both the
    answer-writing path and the corpus loader. No ORM access or Django
    initialization is needed. ``choices`` contains stored {value, label}
    dicts. Returns the value unchanged when valid; None always passes (it
    clears the answer). Raises ValidationError otherwise, worded as a
    fragment so callers can embed it in a fuller sentence.
    """
    if value is None:
        return None

    if data_type == "number":
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ValidationError("must be a number")
    elif data_type == "boolean":
        if not isinstance(value, bool):
            raise ValidationError("must be true or false")
    elif data_type in ("date", "datetime"):
        parser = (
            date.fromisoformat
            if data_type == "date"
            else datetime.fromisoformat
        )
        try:
            if not isinstance(value, str):
                raise TypeError("Expected a date string")
            parser(value)
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                f"must be an ISO {data_type} string"
            ) from exc
    elif data_type == "choice":
        values = [c["value"] for c in choices or []]
        if value not in values:
            raise ValidationError(f"must be one of {values}")
    elif not isinstance(value, str):
        raise ValidationError("must be a string")

    return value
