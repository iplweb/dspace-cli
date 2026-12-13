"""Deposit licences: the collection's text and the stored "always" acceptances.

A submission to a collection whose submission definition has a licence step is
deposited only with the licence granted. ``GET core/collections/<uuid>/license``
gives the text (the collection's own, ``custom: true``, else the repository's
default licence, ``custom: false``).

When the user answers "always" to the licence prompt of ``import``, the
acceptance is kept in ``licenses.json`` in the config directory (mode 600),
per profile and collection UUID, with the sha256 of the licence text. It holds
only while that text is unchanged::

    {
      "version": 1,
      "profiles": {
        "apoz": {
          "c197ca47-…": {
            "sha256": "5f0c…",
            "collection": "Artykuły",
            "handle": "123456789/7",
            "custom": false,
            "accepted": "2026-12-13T15:02:11+00:00",
            "rest": "https://repozytorium-apoz.iplweb.pl/server/api"
          }
        }
      }
    }
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .client import DSpaceClient
from .config import check_profile_name, config_dir, write_private
from .errors import ConfigError, NotFound

FORMAT_VERSION = 1


@dataclass
class License:
    text: str
    custom: bool

    @property
    def sha256(self) -> str:
        return license_hash(self.text)


def license_hash(text: str) -> str:
    """sha256 (hex) of the licence text exactly as DSpace gives it (UTF-8)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def fetch_license(client: DSpaceClient, collection_uuid: str) -> License:
    """The deposit licence of a collection (its own, else the repository's)."""
    try:
        data = client.get(f"core/collections/{collection_uuid}/license") or {}
    except NotFound:
        data = {}
    return License(text=str(data.get("text") or ""), custom=bool(data.get("custom")))


@dataclass
class Acceptance:
    sha256: str
    accepted: str
    collection: str | None = None
    handle: str | None = None
    custom: bool | None = None
    rest: str | None = None


class LicenseStore:
    """``licenses.json``: "always" acceptances per profile and collection UUID."""

    def __init__(self, path: Path | None = None):
        self.path = path or config_dir() / "licenses.json"
        self._data: dict[str, Any] | None = None

    def _load(self) -> dict[str, Any]:
        if self._data is None:
            try:
                data = json.loads(self.path.read_text("utf-8"))
            except FileNotFoundError:
                data = {}
            except (OSError, ValueError) as exc:
                raise ConfigError(
                    f"cannot read {self.path}: {exc}",
                    hint="fix or delete the file (it only holds licence acceptances)",
                ) from exc
            if not isinstance(data, dict) or not isinstance(
                data.get("profiles", {}), dict
            ):
                raise ConfigError(f"{self.path}: not a licence acceptance file")
            data.setdefault("version", FORMAT_VERSION)
            data.setdefault("profiles", {})
            self._data = data
        return self._data

    def _save(self) -> None:
        data = self._load()
        data["profiles"] = {k: v for k, v in sorted(data["profiles"].items()) if v}
        write_private(self.path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")

    def all(self, profile: str) -> dict[str, Acceptance]:
        raw = self._load()["profiles"].get(check_profile_name(profile)) or {}
        out = {}
        for uuid, entry in raw.items():
            if isinstance(entry, dict) and entry.get("sha256"):
                fields = Acceptance.__dataclass_fields__
                out[uuid] = Acceptance(
                    **{k: v for k, v in entry.items() if k in fields}  # type: ignore[arg-type]
                )
        return out

    def get(self, profile: str, collection_uuid: str) -> Acceptance | None:
        return self.all(profile).get(collection_uuid)

    def accept(
        self,
        profile: str,
        collection_uuid: str,
        license: License,
        *,
        collection: str | None = None,
        handle: str | None = None,
        rest: str | None = None,
    ) -> Acceptance:
        entry = Acceptance(
            sha256=license.sha256,
            accepted=datetime.now(UTC).isoformat(timespec="seconds"),
            collection=collection,
            handle=handle,
            custom=license.custom,
            rest=rest,
        )
        profiles = self._load()["profiles"]
        profiles.setdefault(check_profile_name(profile), {})[collection_uuid] = {
            k: v for k, v in asdict(entry).items() if v is not None
        }
        self._save()
        return entry

    def forget(self, profile: str, collection: str | None = None) -> list[str]:
        """Drop the acceptances of a profile (one collection: UUID or handle).

        Returns the UUIDs dropped.
        """
        profiles = self._load()["profiles"]
        raw = profiles.get(check_profile_name(profile)) or {}
        if collection is None:
            dropped = list(raw)
        else:
            key = collection.strip().lower()
            dropped = [
                u
                for u, e in raw.items()
                if u.lower() == key or str(e.get("handle") or "").lower() == key
            ]
        for u in dropped:
            raw.pop(u)
        if dropped:
            self._save()
        return dropped
