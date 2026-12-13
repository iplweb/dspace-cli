"""Communities and collections by name or path, besides UUID and handle.

A reference is resolved in this order:

1. a UUID, a handle (``123456789/7``, ``hdl:…``) or a URL: as before, through
   ``pid/find``. A bare handle-like value (``2024/25``) that is no handle in
   the repository is then tried as a path;
2. otherwise a name or a path ``Community/Subcommunity/Collection``, matched
   against the end of each object's full path from its top community (so
   ``Artykuły``, ``Publikacje pracowników/Artykuły`` and the full path all
   work). A ``/`` inside a name is written ``\\/``, a backslash ``\\\\``.

Names are compared twice: first exactly (after Unicode NFC normalization and
trimming), then ignoring case and runs of whitespace. The first comparison
that finds anything decides: one object is the answer, several are an error
listing them with their full paths and handles. When none is found, the error
names the closest names.

The tree is read once per :class:`Resolver` (``core/communities/search/top``,
then the subcommunities and collections of each community) and kept for the
rest of the run.
"""

from __future__ import annotations

import difflib
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from .client import HANDLE_RE, UUID_RE, DSpaceClient
from .errors import NotFound, UsageError

COLLECTION = ("collection",)
CONTAINER = ("community", "collection")
MAX_LISTED = 10


@dataclass(frozen=True)
class Node:
    type: str  # "community" or "collection"
    uuid: str
    name: str
    handle: str | None
    path: tuple[str, ...]  # names from the top community down to this one

    @property
    def display(self) -> str:
        """The full path, written so that it can be given back as a reference."""
        return join_path(self.path)

    def describe(self) -> str:
        return f"{self.display}  ({self.handle or 'no handle'}, {self.uuid})"


def split_path(ref: str) -> list[str]:
    """Segments of ``A/B\\/C`` (``\\/`` is a slash in a name, ``\\\\`` a backslash)."""
    segments: list[str] = []
    cur: list[str] = []
    i = 0
    while i < len(ref):
        c = ref[i]
        if c == "\\" and i + 1 < len(ref) and ref[i + 1] in "/\\":
            cur.append(ref[i + 1])
            i += 2
            continue
        if c == "/":
            segments.append("".join(cur))
            cur = []
        else:
            cur.append(c)
        i += 1
    segments.append("".join(cur))
    segments = [s.strip() for s in segments]
    # A leading or trailing slash is harmless; an empty name in between is not.
    while segments and not segments[0]:
        segments.pop(0)
    while segments and not segments[-1]:
        segments.pop()
    if not segments:
        raise UsageError(f"{ref!r} is not a collection name or path")
    if any(not s for s in segments):
        raise UsageError(f"{ref!r} has an empty name between two slashes")
    return segments


def join_path(names: Iterable[str]) -> str:
    return "/".join(n.replace("\\", "\\\\").replace("/", "\\/") for n in names)


def exact(s: str) -> str:
    return unicodedata.normalize("NFC", s).strip()


def loose(s: str) -> str:
    return " ".join(unicodedata.normalize("NFC", s).casefold().split())


def is_id(ref: str) -> bool:
    """Whether REF is given as a UUID, a handle or a URL (not as a name)."""
    ref = ref.strip()
    return bool(
        UUID_RE.fullmatch(ref)
        or HANDLE_RE.match(ref)
        or ref.startswith(("http://", "https://", "hdl:", "info:hdl/"))
    )


class Resolver:
    """Finds communities and collections by UUID, handle, URL, name or path."""

    def __init__(self, client: DSpaceClient):
        self.client = client
        self._nodes: list[Node] | None = None

    # --- The tree -----------------------------------------------------------

    def nodes(self) -> list[Node]:
        if self._nodes is None:
            nodes: list[Node] = []
            seen: set[str] = set()
            for top in self.client.paginate(
                "core/communities/search/top", "communities"
            ):
                self._walk(top, (), nodes, seen)
            self._nodes = nodes
        return self._nodes

    def _walk(
        self,
        community: dict[str, Any],
        parent: tuple[str, ...],
        nodes: list[Node],
        seen: set[str],
    ) -> None:
        uuid = community["uuid"]
        if uuid in seen:
            return
        seen.add(uuid)
        path = (*parent, community.get("name") or "")
        nodes.append(_node("community", community, path))
        for c in self.client.paginate(
            f"core/communities/{uuid}/collections", "collections"
        ):
            if c["uuid"] not in seen:
                seen.add(c["uuid"])
                nodes.append(_node("collection", c, (*path, c.get("name") or "")))
        for sub in self.client.paginate(
            f"core/communities/{uuid}/subcommunities", "subcommunities"
        ):
            self._walk(sub, path, nodes, seen)

    # --- Lookup -------------------------------------------------------------

    def resolve(self, ref: str, types: tuple[str, ...] = COLLECTION) -> str:
        """The UUID of the object REF (UUID, handle, URL, name or path)."""
        ref = ref.strip()
        if is_id(ref):
            try:
                return self.client.resolve(ref)
            except NotFound:
                # "2024/25" looks like a handle; it may be a path all the same.
                if not HANDLE_RE.match(ref):
                    raise
                try:
                    return self.find(ref, types).uuid
                except NotFound:
                    raise NotFound(
                        f"no handle {ref} and no {_what(types)} of that name", 404
                    ) from None
        return self.find(ref, types).uuid

    def find(self, ref: str, types: tuple[str, ...] = COLLECTION) -> Node:
        """The object whose path ends with the names of REF."""
        segments = split_path(ref)
        candidates = [n for n in self.nodes() if n.type in types]
        for norm in (exact, loose):
            want = [norm(s) for s in segments]
            found = [
                n
                for n in candidates
                if len(n.path) >= len(want)
                and [norm(p) for p in n.path[-len(want) :]] == want
            ]
            if len(found) == 1:
                return found[0]
            if found:
                raise UsageError(
                    f"{ref!r} matches {len(found)} {_what(types, plural=True)}:\n"
                    + _listing(found),
                    hint="give more of the path (Community/Collection) "
                    "or the handle; `dspace-cli collections` shows them all",
                )
        close = _close(segments[-1], candidates)
        message = f"no {_what(types)} named {ref!r}"
        if close:
            message += "; similar names:\n" + _listing(close)
        raise NotFound(message, 404, hint="dspace-cli collections")


def _node(kind: str, obj: dict[str, Any], path: tuple[str, ...]) -> Node:
    return Node(
        type=kind,
        uuid=obj["uuid"],
        name=obj.get("name") or "",
        handle=obj.get("handle"),
        path=path,
    )


def _what(types: tuple[str, ...], plural: bool = False) -> str:
    words = {"collection": "collections", "community": "communities"}
    return " or ".join(words[t] if plural else t for t in reversed(types))


def _listing(nodes: list[Node]) -> str:
    lines = [f"  {n.describe()}" for n in nodes[:MAX_LISTED]]
    if len(nodes) > MAX_LISTED:
        lines.append(f"  … and {len(nodes) - MAX_LISTED} more")
    return "\n".join(lines)


def _close(name: str, candidates: list[Node]) -> list[Node]:
    """Objects whose name is like NAME: contains it, or is close to it."""
    want = loose(name)
    names = {loose(n.name) for n in candidates}
    near = set(difflib.get_close_matches(want, names, n=5, cutoff=0.6))
    near |= {n for n in names if want and want in n}
    return [n for n in candidates if loose(n.name) in near]
