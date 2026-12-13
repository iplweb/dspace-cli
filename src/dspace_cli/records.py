"""Import records: reading and normalising the input file.

The input is a JSON array of records, an object ``{"records": [...]}``, or
JSON Lines (one record per line). A record is an object whose keys with a dot
are metadata fields (``dc.title``, ``dc.contributor.author`` — a trailing
``[]`` is ignored) and whose other keys are:

- ``file``: path of the file to upload, relative to ``--files-dir`` (or a list
  of paths; ``files`` is accepted too);
- ``collection``: handle, UUID, URL, name or path of the target collection (else
  ``--collection``);
- ``id``: your own identifier of the record, shown in messages and the log;
- ``metadata``: an object with more fields, merged with the top-level ones.

A value is a string (a number is taken as text), an object ``{"value": …,
"language": …}``, or a list of those. Empty values are dropped.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import UsageError

FIELD_RE = re.compile(
    r"^[A-Za-z][A-Za-z0-9]*\.[A-Za-z][A-Za-z0-9_-]*(\.[A-Za-z0-9_-]+)?$"
)
RESERVED = {"file", "files", "collection", "id", "metadata"}

Value = dict[str, Any]  # {"value": str, "language": str | None}


@dataclass
class Record:
    index: int
    id: str | None
    metadata: dict[str, list[Value]]
    files: list[str]
    collection: str | None
    warnings: list[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        title = (self.metadata.get("dc.title") or [{}])[0].get("value")
        name = self.id or (self.files[0] if self.files else None)
        parts = [f"#{self.index}"]
        if name:
            parts.append(str(name))
        if title:
            short = title if len(title) <= 60 else title[:57] + "..."
            parts.append(f"“{short}”")
        return " ".join(parts)

    def metadata_key(self) -> str:
        """sha256 of the metadata: the record's identity when it has no file."""
        canonical = json.dumps(self.metadata, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _values(raw: Any, field_name: str, warnings: list[str]) -> list[Value]:
    items = raw if isinstance(raw, list) else [raw]
    out: list[Value] = []
    for item in items:
        if item is None:
            continue
        if isinstance(item, dict):
            value = item.get("value")
            language = item.get("language") or None
        elif isinstance(item, str | int | float) and not isinstance(item, bool):
            value, language = item, None
        else:
            warnings.append(
                f"{field_name}: ignored a value of type {type(item).__name__}"
            )
            continue
        if value is None:
            continue
        text = str(value).strip()
        if text:
            out.append({"value": text, "language": str(language) if language else None})
    return out


def normalise(raw: Any, index: int) -> Record:
    if not isinstance(raw, dict):
        raise UsageError(f"record #{index} is not a JSON object")
    warnings: list[str] = []
    metadata: dict[str, list[Value]] = {}
    sources = [raw]
    if isinstance(raw.get("metadata"), dict):
        sources.append(raw["metadata"])
    for source in sources:
        for key, value in source.items():
            if source is raw and key in RESERVED:
                continue
            name = key.removesuffix("[]").strip()
            if not FIELD_RE.match(name):
                warnings.append(f"ignored key {key!r} (not a metadata field)")
                continue
            values = _values(value, name, warnings)
            if values:
                metadata.setdefault(name, []).extend(values)
    files_raw = raw.get("files", raw.get("file"))
    files = [files_raw] if isinstance(files_raw, str) else list(files_raw or [])
    if not all(isinstance(f, str) and f.strip() for f in files):
        raise UsageError(f"record #{index}: 'file' must be a path or a list of paths")
    collection = raw.get("collection")
    if collection is not None and not isinstance(collection, str):
        raise UsageError(
            f"record #{index}: 'collection' must be a handle, UUID, name or path"
        )
    rid = raw.get("id")
    return Record(
        index=index,
        id=str(rid) if rid is not None else None,
        metadata=metadata,
        files=[f.strip() for f in files],
        collection=collection.strip() if collection else None,
        warnings=warnings,
    )


def load_records(path: Path) -> list[Record]:
    try:
        text = path.read_text("utf-8")
    except OSError as exc:
        raise UsageError(f"cannot read {path}: {exc.strerror or exc}") from exc
    data: Any
    try:
        data = json.loads(text)
    except ValueError as first:
        # JSON Lines?
        data = []
        for line in text.splitlines():
            if not line.strip():
                continue
            try:
                data.append(json.loads(line))
            except ValueError:
                raise UsageError(f"{path} is not JSON or JSON Lines: {first}") from None
    if isinstance(data, dict):
        if isinstance(data.get("records"), list):
            data = data["records"]
        else:
            data = [data]
    if not isinstance(data, list):
        raise UsageError(f"{path}: expected a list of records")
    return [normalise(raw, i) for i, raw in enumerate(data, 1)]


def file_digests(path: Path) -> tuple[str, str, int]:
    """(sha256, md5, size) of a file."""
    sha = hashlib.sha256()
    md5 = hashlib.md5(usedforsecurity=False)
    size = 0
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            sha.update(chunk)
            md5.update(chunk)
            size += len(chunk)
    return sha.hexdigest(), md5.hexdigest(), size
