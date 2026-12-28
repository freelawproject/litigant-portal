from collections.abc import Collection
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from datetime import datetime
from typing import Literal

from django.db import transaction
from django.db.models import Max
from django.utils import timezone
from django.utils.text import slugify
from pydantic import JsonValue

from litigant_portal.app.cache import (
    COURT_SWITCHER_CHOICES_CACHE_KEY,
    TOPIC_FLOW_LIST_CACHE_KEY,
    TOPIC_LIST_CACHE_KEY,
)
from litigant_portal.app.models import UserIdentity
from litigant_portal.app.services.utils import busts_cache
from litigant_portal.state.models import (
    FlowViewState,
    Topic,
    TopicFlow,
    Variable,
    VariableAnswer,
)
from litigant_portal.state.projector import project
from litigant_portal.state.reducer import reduce
from litigant_portal.state.rules import variable_value_validate
from litigant_portal.state.selectors import (
    FlowStateType,
    court_rules,
    flow_next_component,
    flow_state,
    state_snapshot,
)
from litigant_portal.state.types import (
    ActionType,
    ConfirmFactsActionType,
    FactInputType,
    MarkViewedActionType,
    SetFactsActionType,
)


def _topic_unique_slug(*, title: str) -> str:
    base = slugify(title)[:64] or "topic"
    slug, n = base, 2
    while Topic.objects.filter(slug=slug).exists():
        suffix = f"-{n}"
        slug, n = base[: 64 - len(suffix)] + suffix, n + 1
    return slug


@busts_cache(
    TOPIC_LIST_CACHE_KEY,
    TOPIC_FLOW_LIST_CACHE_KEY,
    COURT_SWITCHER_CHOICES_CACHE_KEY,
)
def topic_create(**fields) -> Topic:
    """
    Create a topic, appended to the display order.
    """
    last = Topic.objects.aggregate(m=Max("order"))["m"]
    return Topic.objects.create(
        slug=_topic_unique_slug(title=fields["title"]),
        order=0 if last is None else last + 1,
        **fields,
    )


@busts_cache(
    TOPIC_LIST_CACHE_KEY,
    TOPIC_FLOW_LIST_CACHE_KEY,
    COURT_SWITCHER_CHOICES_CACHE_KEY,
)
def topic_update(*, topic: Topic, **fields) -> Topic:
    """
    Update a topic's editable fields.
    """
    for name, value in fields.items():
        setattr(topic, name, value)
    topic.save(update_fields=[*fields, "updated_at"])
    return topic


@busts_cache(
    TOPIC_LIST_CACHE_KEY,
    TOPIC_FLOW_LIST_CACHE_KEY,
    COURT_SWITCHER_CHOICES_CACHE_KEY,
)
def topic_delete(*, topic: Topic) -> None:
    topic.delete()


@dataclass(frozen=True)
class StateChangeType:
    answers: dict[str, VariableAnswer]
    changed_names: set[str]
    value_changed_names: set[str]
    current: FlowStateType | None = None


@transaction.atomic
def _state_apply(
    *,
    identity: UserIdentity,
    action: ActionType,
    flow: TopicFlow | None = None,
    current: FlowStateType | None = None,
) -> StateChangeType:
    """
    Serialize a domain transition and persist only its changed facts.

    Lock the owner, including for first writes where no answer row exists.
    Django assigns persisted timestamps; subsequent snapshots read those
    timestamps for confirmation and concurrency checks.

    Guided submissions supply a snapshot already read under the owner lock.
    Reuse it across their fact and acknowledgment writes, then reproject
    the persisted values without another database read.
    """
    if current is None:
        UserIdentity.objects.select_for_update().get(pk=identity.pk)
        answers = {
            answer.variable.name: answer
            for answer in VariableAnswer.objects.filter(
                identity=identity
            ).select_related("variable")
        }
        viewed = (
            FlowViewState.objects.filter(identity=identity, flow=flow)
            .values_list("viewed", flat=True)
            .first()
            if flow is not None
            else None
        )
        current_state = state_snapshot(
            flow=flow, answers=answers.values(), viewed=viewed
        )
    else:
        current_state = current.state
        answers = current.answers.copy()
    variables = {}
    if isinstance(action, SetFactsActionType):
        variables = (
            current.variables
            if current is not None
            else {
                variable.name: variable
                for variable in Variable.objects.filter(name__in=action.facts)
            }
        )
        missing = sorted(set(action.facts) - variables.keys())
        if missing:
            raise Variable.DoesNotExist(
                f"No glossary variable named {missing}"
            )
        for name, fact in action.facts.items():
            variable = variables[name]
            variable_value_validate(
                data_type=variable.data_type,
                choices=variable.choices,
                value=fact.value,
            )
    elif isinstance(action, ConfirmFactsActionType):
        if flow is None:
            raise ValueError("Confirmation requires the review card's flow.")
        rules = court_rules(
            flow=flow, variables=Variable.objects.filter(in_schema=True)
        )
        # Use the locked snapshot, including question-group conditions,
        # so an older card cannot confirm answers that are now hidden.
        applicable = set(
            project(current_state, rules, timezone.localdate()).answered
        )
        action = action.model_copy(
            update={
                "names": tuple(
                    name for name in action.names if name in applicable
                )
            }
        )
    next_state = reduce(current_state, action)
    changed: set[str] = set()
    value_changed: set[str] = set()
    for name, fact in next_state.facts.items():
        previous = current_state.facts.get(name)
        if fact == previous:
            continue
        changed.add(name)
        if previous is None or previous.value != fact.value:
            value_changed.add(name)
        fields = fact.model_dump()
        if previous is None:
            answers[name] = VariableAnswer.objects.create(
                identity=identity, variable=variables[name], **fields
            )
            continue
        updated_fields = [
            field
            for field, value in fields.items()
            if value != getattr(previous, field)
        ]
        answer = answers[name]
        for field in updated_fields:
            setattr(answer, field, fields[field])
        answer.save(update_fields=updated_fields)
    if next_state.viewed != current_state.viewed:
        FlowViewState.objects.update_or_create(
            identity=identity,
            flow=flow,
            defaults={"viewed": next_state.viewed},
        )
    if current is not None:
        persisted = state_snapshot(
            flow=flow, answers=answers.values(), viewed=next_state.viewed
        )
        current = replace(
            current,
            state=persisted,
            answers=answers,
            projection=project(
                persisted,
                current.rules,
                current.projection.as_of,
                limit=current.projection_limit,
            ),
        )
    return StateChangeType(answers, changed, value_changed, current)


def variable_answer_set(
    *,
    identity: UserIdentity,
    variable: Variable,
    value: JsonValue,
    reviewed: bool = False,
    evidence: dict[str, str | None] | None = None,
) -> VariableAnswer:
    """
    Upsert an identity's answer to a variable.

    Validate first. Unchanged values can gain missing evidence but keep
    existing evidence and their timestamp; only an explicit human
    confirmation can update reviewed. Changed values replace evidence and
    use the caller's reviewed status, defaulting to False for AI writes.
    Only reviewed answers may reach docassemble prefill.
    """
    change = _state_apply(
        identity=identity,
        action=SetFactsActionType(
            actor="human" if reviewed else "assistant",
            facts={
                variable.name: FactInputType(value=value, evidence=evidence)
            },
            at=timezone.now(),
        ),
    )
    return change.answers[variable.name]


def variable_answer_confirm(
    *,
    identity: UserIdentity,
    flow: TopicFlow,
    names: list[str],
    as_of: datetime,
) -> int:
    """
    Confirm named answers currently shown by the review card's flow.

    ``as_of`` is when the surface the person confirmed from read the
    answers; a row written after it shows a value the person never saw,
    so it stays unconfirmed. Returns how many rows changed;
    already-reviewed rows do not count. Cleared answers (value None) and
    out-of-schema variables are skipped, as are answers outside the flow's
    applicable question groups. Only ever called from a
    session-authenticated page view, never from an agent tool: reviewed
    answers reach the docassemble prefill, and the model must not confirm
    what it wrote itself.
    """
    change = _state_apply(
        identity=identity,
        flow=flow,
        action=ConfirmFactsActionType(
            actor="human", names=tuple(names), as_of=as_of
        ),
    )
    return len(change.changed_names)


def variable_answer_set_many(
    *,
    identity: UserIdentity,
    values: dict[str, JsonValue],
    reviewed: bool = False,
) -> int:
    """
    Upsert answers keyed by variable name; return how many were processed.

    Raises ``Variable.DoesNotExist`` if a name has no glossary row. That is
    a corpus-sync failure, not litigant input, so it must surface rather
    than drop the answer silently. All-or-nothing: one invalid value rolls
    the whole batch back.
    """
    _state_apply(
        identity=identity,
        action=SetFactsActionType(
            actor="human" if reviewed else "assistant",
            facts={
                name: FactInputType(value=value)
                for name, value in values.items()
            },
            at=timezone.now(),
        ),
    )
    return len(values)


def variable_answers_record(
    *, identity: UserIdentity, facts: dict[str, FactInputType]
) -> StateChangeType:
    """
    Save an assistant's valid facts as one unconfirmed batch.

    The tool reports invalid siblings before submitting this batch. The
    boundary revalidates against the current glossary under the owner lock.
    """
    if not facts:
        return StateChangeType({}, set(), set())
    return _state_apply(
        identity=identity,
        action=SetFactsActionType(
            actor="assistant", facts=facts, at=timezone.now()
        ),
    )


@dataclass(frozen=True)
class FlowSubmissionType:
    current: FlowStateType
    status: Literal[
        "accepted",
        "errors",
        "invalid",
        "unavailable",
        "stale",
        "blocked",
        "conflict",
    ]
    next_component_id: str | None = None
    invalid_names: frozenset[str] = frozenset()
    revealed_names: frozenset[str] = frozenset()
    saved_names: frozenset[str] = frozenset()
    conflicted_names: frozenset[str] = frozenset()
    as_of: datetime = dataclass_field(default_factory=timezone.now)


@transaction.atomic
def topic_flow_submit(
    *,
    identity: UserIdentity,
    flow: TopicFlow,
    component_id: str,
    signature: str,
    action: str,
    as_of: datetime | None = None,
    values: dict[str, JsonValue] | None = None,
    invalid_names: Collection[str] = (),
    limit: int = 1,
    field_name: str = "",
    field_as_of: dict[str, datetime] | None = None,
) -> FlowSubmissionType:
    """
    Validate and apply a section action or save and confirm one field.

    The caller parses form values and supplies names that failed parsing.
    Eligibility, content freshness, writes, and progression share one owner
    lock. A successful save acknowledges only the content originally shown,
    so newly revealed questions still participate in computed completion.
    Field saves do not acknowledge the section. Per-field timestamps retain
    a draft's freshness independently of its siblings, falling back to the
    form's ``as_of``. Saves retain answers written after that time. The result's
    timestamp is captured under the lock, after any writes, for a retry.
    """
    UserIdentity.objects.select_for_update().get(pk=identity.pk)
    current = flow_state(identity=identity, flow=flow, limit=limit)
    if not component_id or action not in {"save", "continue", "confirm_field"}:
        return FlowSubmissionType(current, "invalid")
    if action != "continue" and (
        as_of is None or timezone.is_naive(as_of) or as_of > timezone.now()
    ):
        return FlowSubmissionType(current, "invalid")
    component = next(
        (c for c in current.projection.components if c.id == component_id),
        None,
    )
    if component is None:
        return FlowSubmissionType(current, "unavailable")
    values = values or {}
    invalid_names = frozenset(invalid_names)
    field_as_of = field_as_of or {}
    if (
        field_as_of.keys() - set(component.variables)
        or any(
            timezone.is_naive(stamp) or stamp > timezone.now()
            for stamp in field_as_of.values()
        )
        or (
            action == "confirm_field"
            and (
                field_name not in component.variables
                or set(values) | invalid_names != {field_name}
            )
        )
    ):
        return FlowSubmissionType(current, "invalid")
    conflicted = frozenset(
        name
        for name in set(values) | invalid_names
        if as_of is not None
        and (fact := current.state.facts.get(name)) is not None
        and fact.updated_at > field_as_of.get(name, as_of)
    )
    if signature != component.signature:
        return FlowSubmissionType(
            current,
            "stale",
            invalid_names=(invalid_names - conflicted)
            & set(component.variables),
            conflicted_names=conflicted,
        )
    if (
        (set(values) | invalid_names) - set(component.variables)
        or (action == "save" and not component.variables)
        or (action == "continue" and (values or invalid_names))
    ):
        return FlowSubmissionType(current, "invalid")
    if action == "continue" and not component.can_continue:
        return FlowSubmissionType(current, "blocked")

    invalid_names -= conflicted
    values = {
        name: value for name, value in values.items() if name not in conflicted
    }
    asked_before = set(current.projection.applicable_variables)
    if values:
        change = _state_apply(
            identity=identity,
            flow=flow,
            current=current,
            action=SetFactsActionType(
                actor="human",
                facts={
                    name: FactInputType(value=value)
                    for name, value in values.items()
                },
                at=timezone.now(),
            ),
        )
        assert change.current is not None
        current = change.current
    applicable = set(current.projection.applicable_variables)
    invalid_names = invalid_names & applicable
    revealed = frozenset(applicable - asked_before)
    if invalid_names or conflicted:
        return FlowSubmissionType(
            current,
            "conflict" if conflicted else "errors",
            invalid_names=invalid_names,
            revealed_names=revealed,
            saved_names=frozenset(values),
            conflicted_names=conflicted,
        )
    if action == "confirm_field":
        return FlowSubmissionType(
            current,
            "accepted",
            revealed_names=revealed,
            saved_names=frozenset(values),
        )
    change = _state_apply(
        identity=identity,
        flow=flow,
        current=current,
        action=MarkViewedActionType(
            actor="human",
            component_id=component.id,
            signature=component.signature,
        ),
    )
    assert change.current is not None
    current = change.current
    return FlowSubmissionType(
        current,
        "accepted",
        flow_next_component(current, component_id),
        revealed_names=revealed,
        saved_names=frozenset(values),
    )


def identity_state_merge(
    *, source_identity: UserIdentity, target_identity: UserIdentity
) -> int:
    """
    Transfer answers and flow views, preserving the target's existing rows.

    The account's answers win so anonymous values cannot replace confirmed
    facts used to prefill court forms.
    The identity service holds both owner locks in its transaction and
    deletes the source afterward. Conflicting source rows stay on that
    identity and are removed by cascade. Return the number of answers moved.
    """
    answered = set(
        target_identity.variable_answers.values_list("variable_id", flat=True)
    )
    moved = source_identity.variable_answers.exclude(
        variable_id__in=answered
    ).update(identity=target_identity)
    identity_flow_views_merge(
        source_identity=source_identity, target_identity=target_identity
    )
    return moved


def identity_flow_views_merge(
    *, source_identity: UserIdentity, target_identity: UserIdentity
) -> int:
    """
    Transfer flow views for flows the target has no view of yet.

    The caller holds both owner locks. Return the number of views moved.
    """
    return source_identity.flow_views.exclude(
        flow_id__in=target_identity.flow_views.values("flow_id")
    ).update(identity=target_identity)


def identity_state_reset(*, identity: UserIdentity) -> None:
    """
    Clear answers and flow views within the caller's locked identity reset.
    """
    identity.variable_answers.all().delete()
    identity.flow_views.all().delete()
