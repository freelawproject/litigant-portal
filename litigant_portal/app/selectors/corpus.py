from __future__ import annotations

import re
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

import yaml
from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)
from pypdf import PdfReader

from litigant_portal.app.models.choices import (
    ContactKind,
    JurisdictionLevel,
    State,
)
from litigant_portal.state.models import VariableDataType
from litigant_portal.state.rules import (
    LAYOUT_BLOCKS,
    condition_leaves,
    condition_names,
    default_layout,
    variable_value_validate,
)
from litigant_portal.state.types import ConditionType

CORPUS_DIR = settings.BASE_DIR / "corpus"
FORMS_DIR = CORPUS_DIR / "forms"
COURTS_DIR = CORPUS_DIR / "courts"
VARIABLES_PATH = CORPUS_DIR / "variables.yml"


# -----------------------------------------------------------------------------
# Corpus schemas
# -----------------------------------------------------------------------------


SLUG_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
TEMPLATE_VARIABLE_PATTERN = re.compile(r"\{([a-z0-9_]+)(?::[^}]*)?\}")

SlugField = Annotated[str, Field(pattern=SLUG_PATTERN.pattern)]
VariableNameField = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$")]


InterviewReferenceField = Annotated[
    str,
    Field(
        pattern=r"^docassemble\.[A-Za-z_][A-Za-z0-9_]*"
        r":data/questions/[A-Za-z0-9_\-./]+\.yml$",
        max_length=255,
    ),
]

InterviewVariableField = Annotated[
    str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
]


def _none_is_empty(empty):
    """A before-validator: a bare YAML key (``layout:``) reads as None and
    means the same as leaving it out."""

    def validate(cls, value):
        return empty() if value is None else value

    return classmethod(validate)


COURT_SOURCE_SLUG = "court"

ValueType = bool | int | float | str


def _variable_value_problem(value, variable) -> str | None:
    """Why ``value`` is not a legal value for ``variable``, or None.

    Adapts ``variable_value_validate`` (the single source of truth for legal
    values) to the message-string shape these validators embed in their own
    errors. ``variable`` is a schema, so its choices are ChoiceSchema
    objects; the service takes the stored {value, label} dict shape.
    """
    try:
        variable_value_validate(
            data_type=variable.data_type,
            choices=[c.model_dump() for c in variable.choices or []],
            value=value,
        )
    except DjangoValidationError as exc:
        return exc.messages[0]
    return None


class BaseSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SourceSchema(BaseSchema):
    """A block the assistant can cite. ``id`` is the citation target stored
    in user threads, so it is authored by hand and never renamed."""

    id: SlugField


def _duplicate_ids(scope: str, ids: list[str]) -> None:
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    if duplicates:
        raise ValueError(f"duplicate ids in {scope}: {duplicates}")


# Variables


class ChoiceSchema(BaseSchema):
    """Populates one ``Variable.choices`` entry."""

    value: str = Field(min_length=1)
    label: str = Field(min_length=1)


class VariableSchema(BaseSchema):
    """Populates a ``Variable`` row. ``help_text`` and ``required`` are
    glossary facts, not page ones: a variable means the same wherever it
    is asked, so the pages that place it share both (#1014)."""

    name: VariableNameField
    label: str = Field(min_length=1)
    question: str = ""
    help_text: str = ""
    required: bool = False
    data_type: VariableDataType = VariableDataType.TEXT
    choices: list[ChoiceSchema] = []
    default: ValueType | None = None
    is_global: bool = Field(default=False, alias="global")
    is_private: bool = Field(default=False, alias="private")
    asked_when: ConditionType | None = None

    @model_validator(mode="after")
    def _choices_iff_choice_type(self):
        """Validates:
        - choice-typed variables declare choices, and only they do
        - choice values are unique
        """
        if self.data_type == "choice":
            if not self.choices:
                raise ValueError("choice-typed variable must declare choices")
            values = [c.value for c in self.choices]
            if len(values) != len(set(values)):
                raise ValueError("choice values must be unique")
        elif self.choices:
            raise ValueError("only choice-typed variables take choices")
        return self

    @model_validator(mode="after")
    def _default_is_legal(self):
        """Validates:
        - default is a legal value for the variable's data type
        """
        if self.default is None:
            return self
        problem = _variable_value_problem(self.default, self)
        if problem is not None:
            raise ValueError(f"default {self.default!r} {problem}")
        return self


def _condition_resolves(
    condition: ConditionType | None,
    variables: dict[str, VariableSchema],
    label: str,
) -> None:
    """
    Check every comparison against the glossary, including nested ones.
    """
    for leaf in condition_leaves(condition):
        variable = variables.get(leaf.variable)
        if variable is None:
            raise ValueError(
                f"{label}: names unknown variable {leaf.variable!r}"
            )
        problem = _variable_value_problem(leaf.value, variable)
        if problem is not None:
            raise ValueError(f"{label}: {leaf.variable} {problem}")


class VariablesSchema(BaseSchema):
    """Populates the ``Variable`` table."""

    variables: list[VariableSchema] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_names(self):
        """Validates:
        - variable names are unique
        """
        names = [v.name for v in self.variables]
        if len(names) != len(set(names)):
            duplicates = sorted({n for n in names if names.count(n) > 1})
            raise ValueError(f"duplicate variable names: {duplicates}")
        return self

    @model_validator(mode="after")
    def _conditions_resolve(self):
        """
        Validate condition references, operand types, and dependency cycles.
        """
        by_name = {v.name: v for v in self.variables}
        for variable in self.variables:
            _condition_resolves(
                variable.asked_when, by_name, f"{variable.name}: asked_when"
            )
        graph = {v.name: condition_names(v.asked_when) for v in self.variables}
        try:
            tuple(TopologicalSorter(graph).static_order())
        except CycleError as exc:
            raise ValueError(
                f"when cycle: {' -> '.join(exc.args[1])}"
            ) from exc
        return self


# Forms


class FormFieldMappingSchema(BaseSchema):
    """Populates a ``FormField`` row."""

    pdf_field: str = Field(min_length=1)
    template: str = ""
    checked: bool | None = None
    checked_when: ConditionType | None = None

    @model_validator(mode="after")
    def _one_mode(self):
        """Validates:
        - checked and checked_when do not combine
        - a checkbox mapping carries no template
        """
        if self.checked is not None and self.checked_when is not None:
            raise ValueError(
                f"pdf_field {self.pdf_field!r}: checked and checked_when "
                "do not combine"
            )
        if self.template and not self.is_text:
            raise ValueError(
                f"pdf_field {self.pdf_field!r}: a checkbox mapping takes "
                "no template"
            )
        return self

    @property
    def is_text(self) -> bool:
        """A text-fill mapping, as opposed to a checkbox one."""
        return self.checked is None and self.checked_when is None


class FormSchema(BaseSchema):
    """Populates a ``Form`` row. ``url`` is the court's own copy of the
    blank form, for a litigant who wants it from the source."""

    name: str = Field(min_length=1)
    url: str = Field(default="", max_length=500)
    fields: list[FormFieldMappingSchema]

    @field_validator("url")
    @classmethod
    def _absolute_http(cls, value):
        """Blank or an absolute http(s) url: the row's ``URLField`` never
        runs on sync, so the schema is the only check before the page
        shows it as a link."""
        if value == "":
            return value
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError("url must be absolute, http or https")
        return value

    @model_validator(mode="after")
    def _unique_pdf_fields(self):
        """Validates:
        - each pdf_field is mapped at most once
        """
        names = [m.pdf_field for m in self.fields]
        duplicates = sorted({n for n in names if names.count(n) > 1})
        if duplicates:
            raise ValueError(f"pdf_field mapped more than once: {duplicates}")
        return self


# Courts


class ContactSchema(SourceSchema):
    """Populates a ``Contact`` row."""

    name: str = Field(min_length=1)
    phone: str = ""
    email: str = ""
    url: str = ""
    address: str = Field("", max_length=255)
    hours: str = Field("", max_length=255)
    note: str = ""
    kind: ContactKind | Literal[""] = ""


class ResourceSchema(SourceSchema):
    """Populates a ``Resource`` row."""

    label: str = Field(min_length=1)
    url: str = Field(min_length=1)
    note: str = ""


# A file in the court's own ``branding/`` folder: a slug name (the directory
# check holds every corpus path to that), no subfolders, no way out of the
# folder, and SVG or PNG only.
BrandingPathField = Annotated[
    str, Field(pattern=r"^branding/[a-z0-9][a-z0-9_-]*\.(svg|png)$")
]


class BrandingSchema(BaseSchema):
    """Populates the ``Site`` singleton's header branding. Every key is
    optional. ``name`` replaces ``court_name`` in the header only, for an
    instance branded under a different body than the court that handles
    the case. Without a logo the header shows the name as text, and a name
    image takes the name as its alt text, so it requires one."""

    name: str = ""
    logo: BrandingPathField | None = None
    name_image: BrandingPathField | None = None

    @model_validator(mode="after")
    def _name_image_has_its_name(self):
        """Validates:
        - a name_image comes with the name it shows, its alt text
        """
        if self.name_image is not None and not self.name:
            raise ValueError(
                "branding name_image needs name: the words in the image, "
                "used as its alt text"
            )
        return self

    @property
    def paths(self) -> list[str]:
        return [p for p in (self.logo, self.name_image) if p is not None]


class CourtSchema(BaseSchema):
    """Populates the ``Site`` singleton's court fields and branding,
    ``Contact``, and ``Resource`` rows."""

    name: str = Field(min_length=1)
    court_name: str = Field(min_length=1)
    jurisdiction_level: JurisdictionLevel | Literal[""] = ""
    state: State | Literal[""] = ""
    official_url: str = ""
    official_resources_url: str = ""
    # The court's own addition to the Terms of Use. One line per paragraph.
    terms_addendum: str = ""
    contacts: list[ContactSchema] = []
    resources: list[ResourceSchema] = []
    branding: BrandingSchema = Field(default_factory=BrandingSchema)

    @property
    def source_ids(self) -> list[str]:
        """Contact and resource ids, in document order. One namespace per
        court because both cite as ``court/<id>``."""
        return [c.id for c in self.contacts] + [r.id for r in self.resources]

    @model_validator(mode="after")
    def _unique_source_ids(self):
        """Validates:
        - contact and resource ids are unique within the court
        - contact names and resource labels are unique within the court,
          since each is a unique column and the sync would merge the rows
        """
        _duplicate_ids("court", self.source_ids)
        for scope, values in (
            ("contact names", [c.name for c in self.contacts]),
            ("resource labels", [r.label for r in self.resources]),
        ):
            duplicates = sorted({v for v in values if values.count(v) > 1})
            if duplicates:
                raise ValueError(f"duplicate {scope} in court: {duplicates}")
        return self


# Topics


class TopicSchema(BaseSchema):
    """Populates a ``Topic`` row."""

    title: str = Field(min_length=1)
    subtitle: str = ""
    description: str = ""
    icon: str = ""
    meta_description: str = ""
    prompts: list[str] = []
    order: int = 0


# Flows


class SectionSchema(SourceSchema):
    """Populates a ``TopicFlowSection`` row."""

    heading: str = Field(min_length=1)
    content: str = Field(min_length=1)
    when: ConditionType | None = None


class InterviewPageSchema(SourceSchema):
    """
    A question group shared by guided pages, chat, and document prefill.
    """

    id: SlugField = Field(max_length=64)
    title: str = Field(min_length=1)
    legacy_anchor: str = Field(
        default="", pattern=r"^(interview-[1-9][0-9]*)?$", max_length=64
    )
    description: str = ""
    variables: list[VariableNameField] = Field(min_length=1)
    when: ConditionType | None = None


class PacketEntrySchema(BaseSchema):
    """Populates a ``TopicFlowFormCondition`` row."""

    form: SlugField
    when: ConditionType | None = None


class DeadlineSchema(SourceSchema):
    """Populates a ``TopicFlowDeadline`` row."""

    label: str = Field(min_length=1)
    description: str = ""
    offset_days: int
    offset_from: VariableNameField
    when: ConditionType | None = None


class LinkSchema(SourceSchema):
    """Populates a ``TopicFlowLink`` row."""

    name: str = Field(min_length=1)
    url: str = Field(min_length=1)


class HandoffSchema(BaseSchema):
    """Populates ``TopicFlow.interview_reference`` and
    ``interview_prefill``: the docassemble interview the packet opens, and
    which glossary variables are sent as which interview variables."""

    interview_reference: InterviewReferenceField
    interview_prefill: dict[VariableNameField, InterviewVariableField] = Field(
        default_factory=dict
    )

    _prefill_none = field_validator("interview_prefill", mode="before")(
        _none_is_empty(dict)
    )


class FlowSchema(BaseSchema):
    """Populates a ``TopicFlow`` row. ``layout`` orders the page: section
    ids and block names, every section exactly once. Absent, the page is
    every section in order and then the blocks. ``contacts`` and
    ``resources`` pick which of the court's entries the page shows, in that
    order, by id. Absent, it shows all of them."""

    name: str = Field(min_length=1)
    enabled: bool = False
    order: int = 0
    sections: list[SectionSchema] = Field(min_length=1)
    layout: list[SlugField] = []
    handoff: HandoffSchema | None = None
    interview: list[InterviewPageSchema] = []
    packet: list[PacketEntrySchema] = []
    deadlines: list[DeadlineSchema] = []
    links: list[LinkSchema] = []
    contacts: list[SlugField] = []
    resources: list[SlugField] = []

    _lists_none = field_validator(
        "layout", "contacts", "resources", mode="before"
    )(_none_is_empty(list))

    @property
    def resolved_layout(self) -> list[str]:
        """The authored layout, or the default when none is authored."""
        return list(self.layout) or default_layout(s.id for s in self.sections)

    @property
    def court_entry_ids(self) -> list[str]:
        """The court contacts and resources this flow chooses, by id."""
        return [*self.contacts, *self.resources]

    def unasked_decision_variables(self, variables) -> list[str]:
        """
        Decision inputs with no question placement, reported by corpus.W001.
        """
        asked = {name for page in self.interview for name in page.variables}
        decided = (
            {deadline.offset_from for deadline in self.deadlines}
            | {
                dependency
                for item in (
                    *self.sections,
                    *self.interview,
                    *self.packet,
                    *self.deadlines,
                )
                for dependency in condition_names(item.when)
            }
            | {
                dependency
                for name in asked
                if name in variables
                for dependency in condition_names(variables[name].asked_when)
            }
        )
        return sorted(decided - asked)

    @model_validator(mode="after")
    def _unique_source_ids(self):
        """
        Validates:
        - section, group, legacy anchor, deadline, link ids and form slugs
          are unique within the flow (a packet entry cites its form slug)
        - sections and groups cannot take block names; sections also
          cannot take legacy numeric group anchors
        """
        ids = (
            [s.id for s in self.sections]
            + [page.id for page in self.interview]
            + [
                page.legacy_anchor
                for page in self.interview
                if page.legacy_anchor
            ]
            + [d.id for d in self.deadlines]
            + [link.id for link in self.links]
            + sorted({entry.form for entry in self.packet})
        )
        _duplicate_ids("flow", ids)
        reserved = sorted(
            {
                source.id
                for source in (*self.sections, *self.interview)
                if source.id in LAYOUT_BLOCKS
                or (
                    isinstance(source, SectionSchema)
                    and re.fullmatch(r"interview-[0-9]+", source.id)
                )
            }
        )
        if reserved:
            raise ValueError(
                f"section ids reserved for generated components: {reserved}"
            )
        return self

    @model_validator(mode="after")
    def _layout_resolves(self):
        """
        Validates, when a layout is authored:
        - every name is a section id or a block name
        - every section id appears exactly once
        - every block name appears at most once
        - a block the flow has content for (question groups, packet
          entries, deadlines, chosen contacts or resources) appears, or
          that content never renders
        - a placed interview block has at least one question group
        """
        if not self.layout:
            return self
        section_ids = {s.id for s in self.sections}
        known = section_ids | set(LAYOUT_BLOCKS)
        unknown = sorted(set(self.layout) - known)
        if unknown:
            raise ValueError(f"layout names unknown entries: {unknown}")
        repeated = sorted(
            {name for name in self.layout if self.layout.count(name) > 1}
        )
        if repeated:
            raise ValueError(f"layout places more than once: {repeated}")
        missing = sorted(section_ids - set(self.layout))
        if missing:
            raise ValueError(f"layout is missing sections: {missing}")
        filled = {
            "interview": self.interview,
            "packet": self.packet,
            "calendar": self.deadlines,
            "contacts": self.contacts,
            "resources": self.resources,
        }
        unplaced = sorted(
            block
            for block, content in filled.items()
            if content and block not in self.layout
        )
        if unplaced:
            raise ValueError(
                f"layout is missing blocks with content: {unplaced}"
            )
        if "interview" in self.layout and not self.interview:
            raise ValueError(
                "layout places interview but has no question groups"
            )
        return self

    @model_validator(mode="after")
    def _no_duplicate_court_entries(self):
        """Validates:
        - each contact and resource is chosen at most once
        """
        _duplicate_ids("flow contacts and resources", self.court_entry_ids)
        return self

    @model_validator(mode="after")
    def _no_duplicate_packet_entries(self):
        """Validates:
        - a form repeats in the packet only under different conditions
        """
        seen = set()
        for entry in self.packet:
            when = entry.when
            key = (entry.form, when.model_dump_json() if when else None)
            if key in seen:
                raise ValueError(
                    f"duplicate packet entry for form {entry.form!r}; repeating "
                    "a form is only allowed under different conditions"
                )
            seen.add(key)
        return self

    @model_validator(mode="after")
    def _no_duplicate_placements(self):
        """Validates:
        - each variable is placed on at most one interview page
        """
        placed = set()
        for page in self.interview:
            for name in page.variables:
                if name in placed:
                    raise ValueError(
                        f"variable {name} placed on more than one page"
                    )
                placed.add(name)
        return self


# Corpus


class CorpusSchema(BaseSchema):
    """The whole corpus, cross-checked."""

    variables: dict[VariableNameField, VariableSchema]
    forms: dict[SlugField, FormSchema]
    form_acro_fields: dict[str, dict[str, str]]
    courts: dict[SlugField, CourtSchema]
    topics: dict[tuple[SlugField, SlugField], TopicSchema]
    flows: dict[tuple[SlugField, SlugField, SlugField], FlowSchema]

    @model_validator(mode="after")
    def _variables_resolve(self):
        VariablesSchema(variables=list(self.variables.values()))
        return self

    @model_validator(mode="after")
    def _forms_resolve(self):
        """Validates:
        - each form has its matching ``<slug>.pdf``
        - each mapped pdf_field exists in the PDF's AcroForm
        - each checkbox mapping declares checked or checked_when, and
          only checkbox mappings do
        - each template placeholder names a known variable
        - each checked_when names a known variable and a legal value
        - each PDF has its matching form document
        """
        variables = set(self.variables)
        for slug, form in sorted(self.forms.items()):
            if slug not in self.form_acro_fields:
                raise ValueError(
                    f"form {slug}: no matching {slug}.pdf in the corpus"
                )
            pdf_fields = self.form_acro_fields[slug]
            for mapping in form.fields:
                if mapping.pdf_field not in pdf_fields:
                    raise ValueError(
                        f"form {slug}: pdf_field {mapping.pdf_field!r} "
                        f"does not exist in {slug}.pdf"
                    )
                is_checkbox = pdf_fields[mapping.pdf_field] == "/Btn"
                if is_checkbox and mapping.is_text:
                    raise ValueError(
                        f"form {slug}: {mapping.pdf_field!r} is a checkbox; "
                        "declare checked or checked_when"
                    )
                if not is_checkbox and not mapping.is_text:
                    raise ValueError(
                        f"form {slug}: {mapping.pdf_field!r} is not a "
                        "checkbox; it takes a template only"
                    )
                unknown = sorted(
                    set(TEMPLATE_VARIABLE_PATTERN.findall(mapping.template))
                    - variables
                )
                if unknown:
                    raise ValueError(
                        f"form {slug}: template references unknown "
                        f"variable {unknown[0]}"
                    )
                _condition_resolves(
                    mapping.checked_when,
                    self.variables,
                    f"form {slug}: {mapping.pdf_field}: checked_when",
                )
        for stem in sorted(set(self.form_acro_fields) - set(self.forms)):
            raise ValueError(f"{stem}.pdf: no matching form document")
        return self

    @model_validator(mode="after")
    def _flows_resolve(self):
        """Validates, per flow:
        - packet entries name known forms
        - interview pages place known variables
        - handoff prefill keys are known variables
        - condition variables exist and their values are legal
        - deadline offset_from names a date variable
        - every consumed variable (by a form, a deadline or the handoff
          prefill) is placed in the interview
        - gate variables are placed before the variables they gate
        - condition variables are placed before variables only their
          conditional forms consume
        """
        for key, flow in sorted(self.flows.items()):
            self._flow_resolves("/".join(key), flow, self.variables)
        return self

    def _flow_resolves(self, label, flow, variables):
        for entry in flow.packet:
            if entry.form not in self.forms:
                raise ValueError(
                    f"flow {label}: packet names unknown form {entry.form}"
                )

        position = {
            name: index
            for index, name in enumerate(
                name for page in flow.interview for name in page.variables
            )
        }
        for name in position:
            if name not in variables:
                raise ValueError(
                    f"flow {label}: interview places unknown variable {name}"
                )
        consumed: set[str] = set()
        unconditional: set[str] = set()
        conditional: list[tuple[str, set[str]]] = []
        for kind, items in (
            ("section", flow.sections),
            ("page", flow.interview),
            ("deadline", flow.deadlines),
        ):
            for number, item in enumerate(items, 1):
                _condition_resolves(
                    item.when, variables, f"flow {label}: {kind} {number}"
                )
                consumed |= condition_names(item.when)
                unconditional |= condition_names(item.when)
        if flow.handoff is not None:
            prefilled = set(flow.handoff.interview_prefill)
            unknown = sorted(prefilled - set(variables))
            if unknown:
                raise ValueError(
                    f"flow {label}: handoff prefill names unknown "
                    f"variables {unknown}"
                )
            consumed |= prefilled
            unconditional |= prefilled
        for entry in flow.packet:
            form_names: set[str] = set()
            for mapping in self.forms[entry.form].fields:
                form_names |= set(
                    TEMPLATE_VARIABLE_PATTERN.findall(mapping.template)
                )
                form_names |= condition_names(mapping.checked_when)
            form_names &= set(variables)
            consumed |= form_names
            if entry.when is None:
                unconditional |= form_names
                continue
            _condition_resolves(
                entry.when, variables, f"flow {label}: packet {entry.form}"
            )
            dependencies = condition_names(entry.when)
            consumed |= dependencies
            unconditional |= dependencies
            conditional.extend(
                (name, form_names) for name in sorted(dependencies)
            )
        for deadline in flow.deadlines:
            variable = variables.get(deadline.offset_from)
            if variable is None:
                raise ValueError(
                    f"flow {label}: deadline offset_from names unknown "
                    f"variable {deadline.offset_from}"
                )
            if variable.data_type not in ("date", "datetime"):
                raise ValueError(
                    f"flow {label}: deadline offset_from "
                    f"{deadline.offset_from} is {variable.data_type}, "
                    f"not a date"
                )
            consumed.add(deadline.offset_from)
            unconditional.add(deadline.offset_from)

        missing = sorted(consumed - set(position))
        if missing:
            raise ValueError(
                f"flow {label}: consumed but not on any interview page: "
                f"{missing}"
            )
        for name in sorted(position, key=position.get):
            for gate in sorted(condition_names(variables[name].asked_when)):
                if gate not in position:
                    raise ValueError(
                        f"flow {label}: {name} is gated on {gate}, which is "
                        f"not placed"
                    )
                if position[gate] > position[name]:
                    raise ValueError(
                        f"flow {label}: gate variable {gate} must be placed "
                        f"before {name}"
                    )
        for page in flow.interview:
            for gate in sorted(condition_names(page.when)):
                if position[gate] >= min(
                    position[name] for name in page.variables
                ):
                    raise ValueError(
                        f"flow {label}: page condition variable {gate} must "
                        f"be placed before page {page.title!r}"
                    )
        for condition, form_names in conditional:
            for name in sorted(form_names - unconditional):
                if position[name] < position[condition]:
                    raise ValueError(
                        f"flow {label}: condition variable {condition} must "
                        f"be placed before {name}, which only its "
                        f"conditional form consumes"
                    )

    @model_validator(mode="after")
    def _source_ids_resolve(self):
        """Validates:
        - contact and resource ids are unique across every court, because
          the sync upserts them globally and multi-court mode loads them all
        - no topic takes the reserved ``court`` slug
        - every contact and resource a flow chooses belongs to its court
        """
        owners: dict[str, list[str]] = {}
        for court_slug, court in sorted(self.courts.items()):
            for source_id in court.source_ids:
                owners.setdefault(source_id, []).append(court_slug)
        for source_id, court_slugs in sorted(owners.items()):
            if len(court_slugs) > 1:
                raise ValueError(
                    f"contact or resource id {source_id!r} is defined by "
                    f"more than one court: {court_slugs}"
                )
        for court_slug, topic_slug in sorted(self.topics):
            if topic_slug == COURT_SOURCE_SLUG:
                raise ValueError(
                    f"court {court_slug}: topic slug {topic_slug!r} is "
                    "reserved for court-level citations"
                )
        for key, flow in sorted(self.flows.items()):
            court = self.courts[key[0]]
            for scope, chosen, entries in (
                ("contacts", flow.contacts, court.contacts),
                ("resources", flow.resources, court.resources),
            ):
                unknown = sorted(set(chosen) - {entry.id for entry in entries})
                if unknown:
                    raise ValueError(
                        f"flow {'/'.join(key)}: {scope} not defined by its "
                        f"court: {unknown}"
                    )
        return self

    @model_validator(mode="after")
    def _no_orphans(self):
        """Validates:
        - every form is referenced by some flow's packet
        - topic slugs are unique across courts
        """
        referenced = {
            entry.form for flow in self.flows.values() for entry in flow.packet
        }
        for slug in sorted(set(self.forms) - referenced):
            raise ValueError(
                f"form {slug}: not referenced by any flow's packet"
            )
        by_topic: dict[str, list[str]] = {}
        for court_slug, topic_slug in self.topics:
            by_topic.setdefault(topic_slug, []).append(court_slug)
        for topic_slug, court_slugs in sorted(by_topic.items()):
            if len(court_slugs) > 1:
                raise ValueError(
                    f"topic {topic_slug} is defined by more than one "
                    f"court: {sorted(court_slugs)}"
                )
        return self


# -----------------------------------------------------------------------------
# Corpus loaders
# -----------------------------------------------------------------------------


def corpus_parse_yaml(path: Path, model: type[BaseSchema]):
    """Parse and validate one YAML document."""
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError(f"{path}: cannot load: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: top level must be a mapping")
    try:
        return model.model_validate(raw)
    except ValidationError as exc:
        raise ValueError(f"{path}: {exc}") from exc


def corpus_load_variables(
    path: Path | None = None,
) -> dict[str, VariableSchema]:
    """
    Every variable, app-wide, by name.
    """
    doc = corpus_parse_yaml(path or VARIABLES_PATH, VariablesSchema)
    return {v.name: v for v in doc.variables}


def corpus_load_forms(directory: Path | None = None) -> dict[str, FormSchema]:
    """
    Every form document, by form slug.
    """
    return {
        path.stem: corpus_parse_yaml(path, FormSchema)
        for path in sorted((directory or FORMS_DIR).glob("*.yml"))
    }


def corpus_load_form_acro_fields(
    directory: Path | None = None,
) -> dict[str, dict[str, str]]:
    """
    Every fillable PDF's AcroForm field types by name, by form slug.
    """
    pdfs = {}
    for path in sorted((directory or FORMS_DIR).glob("*.pdf")):
        try:
            reader = PdfReader(path)
        except Exception as exc:
            raise ValueError(f"{path}: cannot read PDF: {exc}") from exc
        pdfs[path.stem] = {
            name: str(field.field_type)
            for name, field in (reader.get_fields() or {}).items()
        }
    return pdfs


def corpus_load_courts(
    directory: Path | None = None, *, with_topics: bool = False
) -> dict[str, CourtSchema]:
    """
    Every court document, by court slug. Each branding path must name a
    file in that court's folder, since the sync copies it to storage.
    ``with_topics`` keeps only courts that have at least one topic: the QA
    court switcher's choices (#886), since a strict sync to a court with no
    topics deletes every Topic row and nothing would remember the switch.
    """
    courts = {}
    for path in sorted((directory or COURTS_DIR).glob("*/court.yml")):
        court = corpus_parse_yaml(path, CourtSchema)
        missing = [
            p for p in court.branding.paths if not (path.parent / p).is_file()
        ]
        if missing:
            raise ValueError(f"{path}: branding files not found: {missing}")
        courts[path.parts[-2]] = court
    if with_topics:
        on = {court for court, _topic in corpus_load_topics(directory)}
        courts = {slug: court for slug, court in courts.items() if slug in on}
    return courts


def corpus_load_topics(
    directory: Path | None = None,
) -> dict[tuple[str, str], TopicSchema]:
    """
    Every topic document, by (court, topic) slug.
    """
    return {
        (path.parts[-4], path.parts[-2]): corpus_parse_yaml(path, TopicSchema)
        for path in sorted(
            (directory or COURTS_DIR).glob("*/topics/*/topic.yml")
        )
    }


def corpus_load_flows(
    directory: Path | None = None,
) -> dict[tuple[str, str, str], FlowSchema]:
    """
    Every flow document, by (court, topic, flow) slug.
    """
    return {
        (path.parts[-5], path.parts[-3], path.stem): corpus_parse_yaml(
            path, FlowSchema
        )
        for path in sorted(
            (directory or COURTS_DIR).glob("*/topics/*/flows/*.yml")
        )
    }


def corpus_load(*, root: Path | None = None) -> CorpusSchema:
    """
    Load and validate the whole content corpus from the given root.
    """
    forms = root / "forms" if root is not None else FORMS_DIR
    courts = root / "courts" if root is not None else COURTS_DIR
    return CorpusSchema(
        variables=corpus_load_variables(
            root / "variables.yml" if root is not None else VARIABLES_PATH
        ),
        forms=corpus_load_forms(forms),
        form_acro_fields=corpus_load_form_acro_fields(forms),
        courts=corpus_load_courts(courts),
        topics=corpus_load_topics(courts),
        flows=corpus_load_flows(courts),
    )
