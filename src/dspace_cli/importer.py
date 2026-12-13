"""Import records as DSpace submissions.

For each record, as dspace-angular does for a new submission:

1. ``POST submission/workspaceitems?owningCollection=<uuid>`` with ``{}``;
2. one ``PATCH submission/workspaceitems/<id>`` with
   ``add /sections/<form section>/<field>`` for each field;
3. ``POST submission/workspaceitems/<id>`` multipart ``file`` per file;
4. (``--force-metadata``) ``PATCH core/items/<uuid>`` with the fields that
   no form section holds, while the item is still the submitter's;
5. deposit: ``add /sections/license/granted`` and
   ``POST workflow/workflowitems`` (text/uri-list: the workspace item), or
   leave it in the workspace.

The log (JSON Lines) gets one entry per step that matters: "created" right
after the workspace item exists, then "deposited", "archived", "workspace",
"failed" or "invalid". The record's key is the sha256 of its first file (of
its metadata without a file); a key whose last entry is done is skipped, and a
record whose last entry is "created"/"failed" continues in the same workspace
item.
"""

from __future__ import annotations

import json
import mimetypes
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .client import DSpaceClient
from .errors import AuthRequired, DSpaceCliError, DSpaceError, NotFound, UsageError
from .forms import (
    DATE_RE,
    FieldSpec,
    FormSpec,
    check_regex,
    load_form_spec,
    match_vocabulary,
    vocabulary_entries,
)
from .records import Record, Value, file_digests

DONE = {"deposited", "archived", "workspace"}
RESUMABLE = {"created", "failed"}
# Validation messages fixed by the deposit itself (license granted then).
LICENSE_ERRORS = (
    "error.validation.license.required",
    "error.validation.license.notgranted",
)
# Maintained by DSpace; never written by an import.
PROTECTED = {
    "dc.date.accessioned",
    "dc.date.available",
    "dc.description.provenance",
    "dspace.entity.type",
}

Reporter = Callable[[str, str], None]  # (level, message); level: info|ok|warn|error


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class ImportLog:
    """Append-only JSON Lines log; the last entry of a key is its state."""

    def __init__(self, path: Path | None):
        self.path = path
        self.state: dict[str, dict[str, Any]] = {}
        if path and path.exists():
            for n, line in enumerate(path.read_text("utf-8").splitlines(), 1):
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line)
                except ValueError as exc:
                    raise UsageError(f"{path}:{n}: not a JSON line ({exc})") from exc
                if isinstance(entry, dict) and entry.get("key"):
                    self.state[entry["key"]] = entry

    def last(self, key: str) -> dict[str, Any] | None:
        return self.state.get(key)

    def write(self, entry: dict[str, Any]) -> None:
        entry = {"time": now_iso(), **entry}
        self.state[entry["key"]] = entry
        if self.path is None:
            return
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


@dataclass
class FileInfo:
    path: Path
    name: str
    sha256: str
    md5: str
    size: int
    mimetype: str


@dataclass
class Plan:
    """What one record becomes: validated, before anything is written."""

    record: Record
    key: str
    collection_uuid: str | None = None
    collection_name: str | None = None
    form: FormSpec | None = None
    files: list[FileInfo] = field(default_factory=list)
    # section -> field -> values
    sections: dict[str, dict[str, list[Value]]] = field(default_factory=dict)
    extra: dict[str, list[Value]] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class Summary:
    counts: Counter = field(default_factory=Counter)

    @property
    def failed(self) -> int:
        return self.counts["failed"] + self.counts["invalid"]


class Importer:
    def __init__(
        self,
        client: DSpaceClient,
        *,
        files_dir: Path,
        deposit: bool = True,
        dry_run: bool = False,
        force_metadata: bool = False,
        default_collection: str | None = None,
        log: ImportLog | None = None,
        ui_url: str | None = None,
        report: Reporter | None = None,
    ):
        self.client = client
        self.files_dir = files_dir
        self.deposit = deposit
        self.dry_run = dry_run
        self.force_metadata = force_metadata
        self.default_collection = default_collection
        self.log = log or ImportLog(None)
        self.ui_url = (ui_url or "").rstrip("/")
        self.report = report or (lambda level, msg: None)
        self._collections: dict[str, tuple[str, str | None]] = {}
        self._forms: dict[str, FormSpec] = {}
        self._submittable: set[str] | None = None

    # --- Collections and forms ----------------------------------------------

    def submittable(self) -> set[str]:
        if self._submittable is None:
            self._submittable = {
                c["uuid"]
                for c in self.client.paginate(
                    "core/collections/search/findSubmitAuthorized", "collections"
                )
            }
        return self._submittable

    def collection(self, ref: str) -> tuple[str, str | None]:
        if ref not in self._collections:
            try:
                uuid = self.client.resolve(ref)
                coll = self.client.get(f"core/collections/{uuid}") or {}
            except NotFound:
                raise UsageError(f"collection {ref} not found") from None
            if coll.get("type") not in (None, "collection"):
                raise UsageError(f"{ref} is a {coll.get('type')}, not a collection")
            self._collections[ref] = (uuid, coll.get("name"))
        return self._collections[ref]

    def form(self, uuid: str) -> FormSpec:
        if uuid not in self._forms:
            self._forms[uuid] = load_form_spec(self.client, uuid)
        return self._forms[uuid]

    # --- Validation ---------------------------------------------------------

    def plan(self, record: Record) -> Plan:
        """Local part: files, digests, the record's key."""
        plan = Plan(record=record, key="")
        plan.warnings += record.warnings
        for rel in record.files:
            path = Path(rel).expanduser()
            if not path.is_absolute():
                path = self.files_dir / path
            if not path.is_file():
                plan.errors.append(f"file not found: {path}")
                continue
            sha, md5, size = file_digests(path)
            mimetype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            plan.files.append(FileInfo(path, path.name, sha, md5, size, mimetype))
        plan.key = plan.files[0].sha256 if plan.files else record.metadata_key()
        return plan

    def validate(self, plan: Plan) -> None:
        """Check the record against DSpace (collection, form); fills ``plan``."""
        record = plan.record
        if not record.metadata:
            plan.errors.append("no metadata")
        ref = record.collection or self.default_collection
        if not ref:
            plan.errors.append(
                "no collection (give 'collection' in the record or --collection)"
            )
            return
        try:
            plan.collection_uuid, plan.collection_name = self.collection(ref)
        except UsageError as exc:
            plan.errors.append(str(exc))
            return
        if plan.collection_uuid not in self.submittable():
            plan.errors.append(
                f"you may not submit to collection {plan.collection_name or ref} "
                f"({plan.collection_uuid})"
            )
            return
        plan.form = form = self.form(plan.collection_uuid)
        self._map_fields(plan, form)
        upload = form.upload
        if plan.files and upload is None:
            plan.errors.append(
                f"the submission of this collection ({form.definition}) "
                "has no upload step"
            )
        if upload and upload.mandatory and not plan.files and not record.files:
            plan.errors.append("this collection requires a file")

    def _map_fields(self, plan: Plan, form: FormSpec) -> None:
        md = plan.record.metadata
        types = [v["value"] for v in md.get("dc.type", [])]
        not_in_form = []
        for name, values in md.items():
            if name in PROTECTED:
                plan.errors.append(
                    f"{name} is maintained by DSpace and cannot be imported"
                )
                continue
            spec = form.fields.get(name)
            if spec is None:
                not_in_form.append(name)
                continue
            values = self._check_values(plan, spec, values, types)
            if values:
                plan.sections.setdefault(spec.section, {})[name] = values
        if not_in_form:
            listed = ", ".join(sorted(not_in_form))
            if self.force_metadata:
                plan.warnings.append(
                    "not in the submission form, written to the item directly: "
                    f"{listed}"
                )
                plan.extra = {n: md[n] for n in not_in_form}
            else:
                plan.errors.append(
                    f"not in the submission form of {form.definition}: {listed} "
                    "(use --force-metadata to write them to the item anyway)"
                )
        for req in form.required:
            if req.type_bind and not set(types) & set(req.type_bind):
                continue
            if not any(alt in md for alt in req.alternatives):
                label = req.label or req.metadata
                plan.errors.append(
                    f"required field missing: {label} ({' or '.join(req.alternatives)})"
                )

    def _check_values(
        self, plan: Plan, spec: FieldSpec, values: list[Value], types: list[str]
    ) -> list[Value]:
        name = spec.metadata
        if spec.type_bind and not set(types) & set(spec.type_bind):
            plan.warnings.append(
                f"{name} is shown in the form only for dc.type "
                f"{', '.join(spec.type_bind)}"
            )
        if len(values) > 1 and not spec.repeatable:
            plan.errors.append(f"{name} takes one value, the record has {len(values)}")
        out = []
        for v in values:
            text = v["value"]
            if spec.input_type == "date" and not DATE_RE.match(text):
                plan.errors.append(
                    f"{name}: {text!r} is not a date (YYYY, YYYY-MM or YYYY-MM-DD)"
                )
                continue
            if spec.regex and check_regex(spec.regex, text) is False:
                plan.errors.append(
                    f"{name}: {text!r} does not match the form's pattern {spec.regex}"
                )
                continue
            if spec.vocabulary and spec.closed:
                entries = vocabulary_entries(self.client, plan.form, spec.vocabulary)  # type: ignore[arg-type]
                if entries:
                    matched = match_vocabulary(text, entries)
                    if matched is None:
                        allowed = ", ".join(str(e.get("value")) for e in entries[:20])
                        plan.errors.append(
                            f"{name}: {text!r} is not one of the allowed values "
                            f"({allowed})"
                        )
                        continue
                    if matched != text:
                        plan.warnings.append(f"{name}: {text!r} stored as {matched!r}")
                    v = {**v, "value": matched}
            out.append(v)
        return out

    # --- Writing ------------------------------------------------------------

    def _ws(self, ws_id: int | str) -> dict[str, Any]:
        return (
            self.client.get(
                f"submission/workspaceitems/{ws_id}", {"embed": ["item", "collection"]}
            )
            or {}
        )

    def _entry(self, plan: Plan, status: str, **extra: Any) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "key": plan.key,
            "status": status,
            "record": plan.record.index,
            "id": plan.record.id,
            "title": (plan.record.metadata.get("dc.title") or [{}])[0].get("value"),
            "files": [f.name for f in plan.files] or plan.record.files,
            "sha256": plan.files[0].sha256 if plan.files else None,
            "collection": plan.collection_uuid,
        }
        entry.update({k: v for k, v in extra.items() if v is not None})
        return entry

    def _resume(self, plan: Plan, prev: dict[str, Any]) -> dict[str, Any] | None:
        """The workspace item of an earlier, unfinished run, if it is still one."""
        ws_id = prev.get("workspace_item")
        if ws_id is None:
            return None
        try:
            ws = self._ws(ws_id)
        except NotFound:
            ws = None
        if ws:
            self.report("info", f"continuing in workspace item {ws_id}")
            return ws
        item_uuid = prev.get("item")
        if item_uuid:
            try:
                item = self.client.get(f"core/items/{item_uuid}") or {}
            except NotFound:
                item = {}
            if item:
                # Submitted (or archived) outside this tool since the last run.
                return {"_submitted": item}
        return None

    def write(self, plan: Plan) -> str:
        """Create (or continue) the submission. Returns the final status."""
        prev = self.log.last(plan.key)
        ws: dict[str, Any] | None = None
        if prev and prev.get("status") in RESUMABLE:
            ws = self._resume(plan, prev)
            if ws and "_submitted" in ws:
                item = ws["_submitted"]
                status = "archived" if item.get("inArchive") else "deposited"
                self.log.write(
                    self._entry(
                        plan,
                        status,
                        item=item.get("uuid"),
                        handle=item.get("handle"),
                        note="submitted outside dspace-cli",
                    )
                )
                self.report("ok", f"already submitted (item {item.get('uuid')})")
                return status
        if ws is None:
            ws = (
                self.client.post_json(
                    "submission/workspaceitems",
                    {},
                    params={
                        "owningCollection": plan.collection_uuid,
                        "embed": ["item", "collection"],
                    },
                )
                or {}
            )
            if ws.get("id") is None:
                raise DSpaceError("DSpace created no workspace item")
        ws_id = ws["id"]
        item_uuid = ((ws.get("_embedded") or {}).get("item") or {}).get("uuid")
        self.log.write(
            self._entry(plan, "created", workspace_item=ws_id, item=item_uuid)
        )
        try:
            return self._fill_and_submit(plan, ws, ws_id, item_uuid)
        except DSpaceCliError as exc:
            self.log.write(
                self._entry(
                    plan, "failed", workspace_item=ws_id, item=item_uuid, error=str(exc)
                )
            )
            raise

    def _fill_and_submit(
        self, plan: Plan, ws: dict[str, Any], ws_id: Any, item_uuid: str | None
    ) -> str:
        path = f"submission/workspaceitems/{ws_id}"
        current = ws.get("sections") or {}
        ops: list[dict[str, Any]] = []
        for section, values in plan.sections.items():
            have = (
                current.get(section) if isinstance(current.get(section), dict) else {}
            )
            for name, vals in values.items():
                if have.get(name):
                    ops.append({"op": "remove", "path": f"/sections/{section}/{name}"})
                ops.append(
                    {
                        "op": "add",
                        "path": f"/sections/{section}/{name}",
                        "value": [_patch_value(v) for v in vals],
                    }
                )
        if ops:
            self.client.patch(path, ops)
        uploaded = {
            ((f.get("checkSum") or {}).get("value") or "").lower()
            for f in ((current.get("upload") or {}).get("files") or [])
        }
        for f in plan.files:
            if f.md5 in uploaded:
                self.report("info", f"{f.name} already uploaded")
                continue
            self.report("info", f"uploading {f.name} ({_size(f.size)})")
            self.client.post_file(path, f.name, f.path.read_bytes(), f.mimetype)
        if plan.extra:
            if not item_uuid:
                raise DSpaceError("the workspace item has no item to write metadata to")
            self._force_metadata(item_uuid, plan.extra)
        ws = self._ws(ws_id)
        errors = [
            e
            for e in ws.get("errors") or []
            if self.deposit is False or e.get("message") not in LICENSE_ERRORS
        ]
        edit_url = f"{self.ui_url}/workspaceitems/{ws_id}/edit" if self.ui_url else None
        if not self.deposit:
            for e in errors:
                if e.get("message") not in LICENSE_ERRORS:
                    self.report(
                        "warn",
                        f"DSpace: {e.get('message')} {', '.join(e.get('paths') or [])}",
                    )
            self.log.write(
                self._entry(
                    plan,
                    "workspace",
                    workspace_item=ws_id,
                    item=item_uuid,
                    url=edit_url,
                )
            )
            self.report(
                "ok",
                f"left in your workspace: workspace item {ws_id}"
                + (f" — {edit_url}" if edit_url else ""),
            )
            return "workspace"
        if errors:
            listed = "; ".join(
                f"{e.get('message')} ({', '.join(e.get('paths') or [])})"
                for e in errors
            )
            raise DSpaceError(
                f"DSpace reports problems, not deposited: {listed}",
                hint=f"fix workspace item {ws_id}"
                + (f" at {edit_url}" if edit_url else ""),
            )
        sections = ws.get("sections") or {}
        if "license" in sections and not (sections.get("license") or {}).get("granted"):
            self.client.patch(
                path,
                [{"op": "add", "path": "/sections/license/granted", "value": "true"}],
            )
        href = ((ws.get("_links") or {}).get("self") or {}).get(
            "href"
        ) or self.client.url(path)
        wf = self.client.post_uri_list("workflow/workflowitems", [href])
        item: dict[str, Any] = {}
        if item_uuid:
            try:
                item = self.client.get(f"core/items/{item_uuid}") or {}
            except (NotFound, DSpaceError) as exc:
                # In review the submitter may no longer read the item.
                self.report(
                    "info", f"item {item_uuid} not readable after deposit: {exc}"
                )
        if item.get("inArchive"):
            status = "archived"
            msg = "archived (the collection has no review workflow)"
        else:
            status = "deposited"
            msg = "deposited: waiting for review in the collection's workflow"
        self.log.write(
            self._entry(
                plan,
                status,
                item=item_uuid,
                workflow_item=(wf or {}).get("id"),
                handle=item.get("handle"),
                license_granted="license" in sections,
            )
        )
        self.report("ok", msg + (f" (item {item_uuid})" if item_uuid else ""))
        return status

    def _force_metadata(self, item_uuid: str, extra: dict[str, list[Value]]) -> None:
        item = self.client.get(f"core/items/{item_uuid}") or {}
        have = item.get("metadata") or {}
        ops: list[dict[str, Any]] = []
        for name, values in extra.items():
            if have.get(name):
                ops.append({"op": "remove", "path": f"/metadata/{name}"})
            # One value per "add": DSpace keeps only the first of a list there.
            ops += [
                {"op": "add", "path": f"/metadata/{name}/-", "value": _patch_value(v)}
                for v in values
            ]
        if ops:
            self.client.patch(f"core/items/{item_uuid}", ops)

    # --- Run ----------------------------------------------------------------

    def run(self, records: list[Record]) -> Summary:
        summary = Summary()
        total = len(records)
        for record in records:
            self.report("head", f"[{record.index}/{total}] {record.label}")
            status = self.process(record)
            summary.counts[status] += 1
        return summary

    def process(self, record: Record) -> str:
        plan = self.plan(record)
        prev = self.log.last(plan.key)
        if prev and prev.get("status") in DONE and not plan.errors:
            where = prev.get("item") or f"workspace item {prev.get('workspace_item')}"
            self.report("ok", f"skipped: already imported ({prev['status']}, {where})")
            return "skipped"
        try:
            self.validate(plan)
        except AuthRequired:
            raise
        except DSpaceCliError as exc:
            plan.errors.append(str(exc))
        for w in plan.warnings:
            self.report("warn", w)
        if plan.errors:
            for e in plan.errors:
                self.report("error", e)
            if not self.dry_run and plan.key:
                self.log.write(self._entry(plan, "invalid", errors=plan.errors))
            return "invalid"
        if self.dry_run:
            fields = sum(len(v) for v in plan.sections.values()) + len(plan.extra)
            sections = ", ".join(plan.sections) or "-"
            files = (
                ", ".join(f"{f.name} ({_size(f.size)})" for f in plan.files)
                or "no file"
            )
            action = "deposit" if self.deposit else "leave in workspace"
            self.report(
                "ok",
                f"OK: {fields} fields ({sections}), {files} -> "
                f"{plan.collection_name} "
                f"[{plan.form.definition if plan.form else '?'}], {action}",
            )
            return "valid"
        started = time.monotonic()
        try:
            status = self.write(plan)
        except AuthRequired:
            raise
        except DSpaceCliError as exc:
            self.report("error", str(exc) + (f" — {exc.hint}" if exc.hint else ""))
            return "failed"
        self.report("info", f"done in {time.monotonic() - started:.1f} s")
        return status


def _patch_value(v: Value) -> dict[str, Any]:
    out: dict[str, Any] = {"value": v["value"]}
    if v.get("language"):
        out["language"] = v["language"]
    return out


def _size(n: int) -> str:
    for unit in ("B", "kB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024  # type: ignore[assignment]
    return f"{n} B"
