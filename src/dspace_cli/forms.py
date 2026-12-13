"""A collection's submission definition and forms, read from the REST API.

``GET config/submissiondefinitions/search/findByCollection?uuid=…`` gives the
steps (sections) of the submission; each ``submission-form`` section has a
form (``GET config/submissionforms/<id>``) whose rows hold the fields. A field
lists one or more metadata names (``selectableMetadata``; several for a
"qualdrop" field such as the stock "Identifiers"). A value of field F goes into
the workspace item with ``add /sections/<section>/<F>``.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

from .client import DSpaceClient
from .errors import DSpaceError

logger = logging.getLogger(__name__)

DATE_RE = re.compile(r"^\d{4}(-(0[1-9]|1[0-2])(-(0[1-9]|[12]\d|3[01]))?)?$")
MAX_VOCABULARY = 2000


@dataclass
class FieldSpec:
    metadata: str
    section: str
    label: str | None = None
    required: bool = False
    repeatable: bool = False
    input_type: str | None = None
    type_bind: list[str] = field(default_factory=list)
    regex: str | None = None
    vocabulary: str | None = None
    closed: bool = False
    # All metadata names of the form field (more than one for qualdrop fields).
    alternatives: list[str] = field(default_factory=list)


@dataclass
class SectionSpec:
    id: str
    type: str | None
    mandatory: bool
    form: str | None = None
    # The form's fields in form order (submission-form sections only).
    fields: list[FieldSpec] = field(default_factory=list)


@dataclass
class FormSpec:
    definition: str | None
    sections: list[SectionSpec]
    fields: dict[str, FieldSpec]
    # One entry per required form field (any of its alternatives satisfies it).
    required: list[FieldSpec]
    vocabularies: dict[str, list[dict[str, Any]]] = field(default_factory=dict)

    def section_of(self, kind: str) -> SectionSpec | None:
        return next((s for s in self.sections if s.type == kind), None)

    @property
    def upload(self) -> SectionSpec | None:
        return self.section_of("upload")

    @property
    def license(self) -> SectionSpec | None:
        return self.section_of("license")


def _list(data: Any, key: str) -> list[dict[str, Any]]:
    """A list embedded either directly or as a page (``{_embedded: {key: [...]}}``)."""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        return (data.get("_embedded") or {}).get(key, [])
    return []


def _last_segment(href: str) -> str:
    return urlparse(href).path.rstrip("/").rsplit("/", 1)[-1]


def parse_form(
    section: str, form: dict[str, Any]
) -> tuple[list[FieldSpec], list[FieldSpec]]:
    """Field specs of one form: (one per metadata name, one per required field)."""
    out: list[FieldSpec] = []
    required: list[FieldSpec] = []
    for row in form.get("rows") or []:
        for f in row.get("fields") or []:
            sms = f.get("selectableMetadata") or []
            names = [sm["metadata"] for sm in sms if sm.get("metadata")]
            if not names:
                continue  # an entity relationship, not a metadata field
            vocab = next(
                (
                    sm.get("controlledVocabulary")
                    for sm in sms
                    if sm.get("controlledVocabulary")
                ),
                None,
            )
            closed = any(sm.get("closed") for sm in sms)
            input_ = f.get("input") or {}
            type_bind = [str(t) for t in (f.get("typeBind") or [])]
            specs = [
                FieldSpec(
                    metadata=name,
                    section=section,
                    label=f.get("label"),
                    required=bool(f.get("mandatory")),
                    repeatable=bool(f.get("repeatable")),
                    input_type=input_.get("type"),
                    type_bind=type_bind,
                    regex=input_.get("regex"),
                    vocabulary=vocab,
                    closed=closed,
                    alternatives=names,
                )
                for name in names
            ]
            out += specs
            if specs[0].required:
                required.append(specs[0])
    return out, required


def load_form_spec(client: DSpaceClient, collection_uuid: str) -> FormSpec:
    definition = (
        client.get(
            "config/submissiondefinitions/search/findByCollection",
            {"uuid": collection_uuid, "embed": "sections"},
        )
        or {}
    )
    raw_sections = _list(
        (definition.get("_embedded") or {}).get("sections"), "sections"
    )
    if not raw_sections:
        href = ((definition.get("_links") or {}).get("sections") or {}).get("href")
        if href:
            raw_sections = list(client.paginate(href, "sections"))
    sections: list[SectionSpec] = []
    fields: dict[str, FieldSpec] = {}
    required: list[FieldSpec] = []
    for s in raw_sections:
        stype = s.get("sectionType")
        spec = SectionSpec(id=s["id"], type=stype, mandatory=bool(s.get("mandatory")))
        sections.append(spec)
        if stype != "submission-form":
            continue
        href = ((s.get("_links") or {}).get("config") or {}).get("href")
        form_id = _last_segment(href) if href else s["id"]
        spec.form = form_id
        form = client.get(f"config/submissionforms/{form_id}") or {}
        specs, req = parse_form(s["id"], form)
        spec.fields = specs
        for fs in specs:
            fields.setdefault(fs.metadata, fs)
        required += req
    return FormSpec(
        definition=definition.get("name") or definition.get("id"),
        sections=sections,
        fields=fields,
        required=required,
    )


def vocabulary_entries(
    client: DSpaceClient, spec: FormSpec, name: str
) -> list[dict[str, Any]]:
    if name not in spec.vocabularies:
        try:
            entries = []
            for e in client.paginate(
                f"submission/vocabularies/{name}/entries", "entries", size=500
            ):
                entries.append(e)
                if len(entries) >= MAX_VOCABULARY:
                    break
        except DSpaceError as exc:
            # Not readable (or not a flat list): values are not checked.
            logger.info("vocabulary %s not readable: %s", name, exc)
            entries = []
        spec.vocabularies[name] = entries
    return spec.vocabularies[name]


def match_vocabulary(value: str, entries: list[dict[str, Any]]) -> str | None:
    """The stored value of a closed list that ``value`` means, or None.

    Exact stored value, else the same ignoring case, else a displayed label,
    else a language-like prefix ("en" -> "en_US" when that is the only one).
    """
    stored = [str(e.get("value")) for e in entries if e.get("value") is not None]
    if value in stored:
        return value
    low = value.lower()
    for v in stored:
        if v.lower() == low:
            return v
    for e in entries:
        if str(e.get("display") or "").lower() == low and e.get("value") is not None:
            return str(e["value"])
    prefixed = [v for v in stored if re.split(r"[_-]", v.lower())[0] == low]
    if len(prefixed) == 1:
        return prefixed[0]
    return None


def check_regex(pattern: str, value: str) -> bool | None:
    """Whether the value matches the field's (Java) regex; None if not checkable."""
    try:
        return re.fullmatch(pattern, value) is not None
    except re.error:
        return None
