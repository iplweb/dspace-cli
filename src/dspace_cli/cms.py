"""News and site texts of a dspace-iplweb installation (Site metadata).

dspace-iplweb (and dspace-plain's iplweb-news / iplweb-site-texts plugins)
keep these on the DSpace *Site* object:

- ``dspace.cms.news``: news ("Aktualności"), a repeatable field, one value
  per item, each a JSON object ``{id,title,date,html,lang,pinned,hidden,slug}``
  stored without a metadata language. The parsing, checks, limits, slugs and
  ordering here are a port of dspace-plain's
  ``contrib/plugins/iplweb-news/model.mjs`` (itself a port of dspace-iplweb's
  ``news.model.ts``), so a value written here is one the UIs accept.
- ``dspace.cms.*`` site texts (and ``dc.rights``): one value per UI language;
  ``dspace.cms.robots`` one value for all languages.

Writes change single values with JSON Patch operations on their index in the
field (``replace /metadata/F/i``, ``remove /metadata/F/i``, ``add
/metadata/F/-``), as DSpace's ``DSpaceObjectMetadata*Operation`` implement
them. Indexes are positions in the list of values of every language, so the
Site is read with ``projection=allLanguages``. (A ``replace`` of a whole field
keeps only its first value on DSpace 10: never used.)
"""

from __future__ import annotations

import json
import re
import secrets
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from html.parser import HTMLParser
from typing import Any

from .client import DSpaceClient
from .errors import AccessDenied, DSpaceError, UsageError

NEWS_FIELD = "dspace.cms.news"

# NEWS_LIMITS of model.mjs. Lengths are JavaScript string lengths (UTF-16).
LIMIT_TITLE = 200
LIMIT_SLUG = 80
LIMIT_HTML = 20000
LIMIT_ITEMS = 100
LIMIT_TOTAL = 200000

ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
SLUG_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
LANG_RE = re.compile(r"[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})?")
DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")

# Markup the pages remove when they show a text (plugins/common/sanitize.mjs,
# dspace-iplweb sanitizeNewsHtml). Not removed here: only reported.
UNSAFE_RE = re.compile(
    r"<\s*(script|style|iframe|object|embed|svg|math|form|frame|frameset)\b"
    r"|\son[a-z]+\s*="
    r"|javascript\s*:",
    re.IGNORECASE,
)

PLAIN_CACHE_NOTE = (
    "dspace-plain keeps the Site object in its cache: its pages show the change "
    "within about 6 minutes (SHARED_TTL_MS 5 min + CACHE_TTL_MS 60 s by default), "
    "or at once after a restart of the frontend. The Angular UI shows it at the "
    "next page load."
)


def js_len(text: str) -> int:
    """Length of a string as JavaScript counts it (UTF-16 code units)."""
    return len(text.encode("utf-16-le")) // 2


# White space of JavaScript's String.prototype.trim().
JS_SPACE = (
    " \t\n\r\f\v\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006"
    "\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
)


def js_trim(text: str) -> str:
    """text.trim() of JavaScript."""
    return text.strip(JS_SPACE)


def unsafe_markup(html: str) -> list[str]:
    """Pieces of markup the pages will remove when showing the text."""
    found = []
    for m in UNSAFE_RE.finditer(html):
        piece = re.sub(r"\s+", "", m.group(0)).lower()
        if piece not in found:
            found.append(piece)
    return found


# --- News model ---------------------------------------------------------------


def is_iso_date(value: str) -> bool:
    m = DATE_RE.fullmatch(value or "")
    if not m:
        return False
    try:
        date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return False
    return True


_SPECIAL = str.maketrans(
    {
        "ł": "l",
        "Ł": "l",
        "ß": "ss",
        "ẞ": "ss",
        "æ": "ae",
        "Æ": "ae",
        "ø": "o",
        "Ø": "o",
        "đ": "d",
        "Đ": "d",
    }
)


def slugify(text: str) -> str:
    """Lower-case ASCII address part.

    "Nowa wersja – Łódź 2026" → "nowa-wersja-lodz-2026" (slugify of model.mjs).
    """
    s = unicodedata.normalize("NFKD", str(text or "").translate(_SPECIAL))
    s = re.sub("[\u0300-\u036f]", "", s).lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s[:LIMIT_SLUG].rstrip("-")


def unique_slug(wanted: str, taken: set[str] | list[str]) -> str:
    """A slug not used by another item: "abc", "abc-2", "abc-3", ..."""
    used = set(taken)
    base = slugify(wanted) or "news"
    if base not in used:
        return base
    i = 2
    while True:
        suffix = f"-{i}"
        candidate = base[: LIMIT_SLUG - len(suffix)].rstrip("-") + suffix
        if candidate not in used:
            return candidate
        i += 1


def new_id() -> str:
    """A new random id (12 characters a-z0-9, as dspace-iplweb)."""
    chars = "abcdefghijklmnopqrstuvwxyz0123456789"
    return "".join(secrets.choice(chars) for _ in range(12))


@dataclass
class NewsItem:
    id: str
    title: str
    date: str
    html: str = ""
    lang: str = ""
    pinned: bool = False
    hidden: bool = False
    slug: str = ""
    # Not in the news list and the home page block, but its page is there.
    # None: the key is not stored (values written before it existed).
    unlisted: bool | None = None
    # Keys this version does not know: written back as they were.
    extra: dict[str, Any] = field(default_factory=dict)
    # Position of the stored value in the field (None: not stored yet).
    index: int | None = field(default=None, compare=False)

    def serialize(self) -> str:
        """The stored form: the keys of serializeNewsItem in its order, then
        ``unlisted`` (when set) and unknown keys as they were."""
        data: dict[str, Any] = {
            "id": self.id,
            "title": js_trim(self.title),
            "date": self.date,
            "html": self.html,
            "lang": self.lang,
            "pinned": bool(self.pinned),
            "hidden": bool(self.hidden),
            "slug": self.slug,
        }
        if self.unlisted is not None:
            data["unlisted"] = bool(self.unlisted)
        for key, value in self.extra.items():
            data.setdefault(key, value)
        return json.dumps(data, ensure_ascii=False, separators=(",", ":"))

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "date": self.date,
            "html": self.html,
            "lang": self.lang,
            "pinned": self.pinned,
            "hidden": self.hidden,
            "unlisted": bool(self.unlisted),
            "slug": self.slug,
        }


ERROR_TEXT = {
    "id": "the id must be 1-64 characters A-Z a-z 0-9 _ -",
    "title-required": "the title is empty",
    "title-too-long": f"the title is longer than {LIMIT_TITLE} characters",
    "date": "the date must be a real date written yyyy-mm-dd",
    "html-too-long": f"the text is longer than {LIMIT_HTML} characters",
    "lang": "the language must be a UI language code (pl, en, pt-BR) or empty "
    "for all languages",
    "slug": "the address (slug) must be lower-case letters, digits and single "
    f"hyphens, at most {LIMIT_SLUG} characters",
    "slug-taken": "another item already has this address (slug)",
}


def validate(item: NewsItem, others: list[NewsItem] | None = None) -> list[str]:
    """Problems of an item (validateNewsItem); empty = fine."""
    errors = []
    if not ID_RE.fullmatch(item.id or ""):
        errors.append("id")
    title = js_trim(item.title or "")
    if not title:
        errors.append("title-required")
    elif js_len(title) > LIMIT_TITLE:
        errors.append("title-too-long")
    if not is_iso_date(item.date):
        errors.append("date")
    if js_len(item.html or "") > LIMIT_HTML:
        errors.append("html-too-long")
    if item.lang != "" and not LANG_RE.fullmatch(item.lang or ""):
        errors.append("lang")
    if not SLUG_RE.fullmatch(item.slug or "") or len(item.slug) > LIMIT_SLUG:
        errors.append("slug")
    elif any(o.id != item.id and o.slug == item.slug for o in others or []):
        errors.append("slug-taken")
    return errors


KNOWN_KEYS = (
    "id",
    "title",
    "date",
    "html",
    "lang",
    "pinned",
    "hidden",
    "slug",
    "unlisted",
)


def parse_value(value: Any) -> NewsItem | None:
    """One stored value as a news item, or None when it is not one (parseNewsValue)."""
    if not isinstance(value, str) or js_len(value) > LIMIT_HTML + 2000:
        return None
    try:
        raw = json.loads(value)
    except ValueError:
        return None  # not JSON: kept as an invalid value
    if not isinstance(raw, dict):
        return None

    def s(key: str) -> str:
        v = raw.get(key)
        return v if isinstance(v, str) else ""

    item = NewsItem(
        id=s("id"),
        title=js_trim(s("title")),
        date=s("date"),
        html=s("html"),
        lang=s("lang"),
        pinned=raw.get("pinned") is True,
        hidden=raw.get("hidden") is True,
        slug=s("slug"),
        unlisted=(raw["unlisted"] is True) if "unlisted" in raw else None,
        extra={k: v for k, v in raw.items() if k not in KNOWN_KEYS},
    )
    if not item.slug and item.title:
        item.slug = slugify(item.title) or item.id.lower()
    return None if validate(item) else item


@dataclass
class News:
    items: list[NewsItem]
    # (index, value) of stored values that are not valid items: never touched.
    invalid: list[tuple[int, str]]

    def find(self, ref: str) -> NewsItem:
        for item in self.items:
            if item.slug == ref:
                return item
        for item in self.items:
            if item.id == ref:
                return item
        raise UsageError(
            f"no news item with the address (slug) or id {ref!r}",
            hint="dspace-cli news list --all",
        )

    def size(self, items: list[NewsItem] | None = None) -> int:
        """Characters all values take (storedSize)."""
        items = self.items if items is None else items
        return sum(js_len(i.serialize()) for i in items) + sum(
            js_len(v) for _, v in self.invalid
        )


def parse_news(values: list[Any]) -> News:
    """Stored values: valid items (unique ids and slugs, first wins), the rest."""
    items: list[NewsItem] = []
    invalid: list[tuple[int, str]] = []
    ids: set[str] = set()
    slugs: set[str] = set()
    for index, value in enumerate(values):
        item = parse_value(value)
        if item is None or item.id in ids or item.slug in slugs:
            invalid.append((index, value if isinstance(value, str) else str(value)))
            continue
        item.index = index
        ids.add(item.id)
        slugs.add(item.slug)
        items.append(item)
    return News(items, invalid)


def sort_news(items: list[NewsItem]) -> list[NewsItem]:
    """Pinned first, then newest first, then by title (sortNews)."""
    by_title = sorted(items, key=lambda i: i.title.casefold())
    by_date = sorted(by_title, key=lambda i: i.date, reverse=True)
    return sorted(by_date, key=lambda i: not i.pinned)


def visible_news(items: list[NewsItem], lang: str | None) -> list[NewsItem]:
    """What visitors see: not hidden; with a language, for it or for all."""
    return sort_news(
        [
            i
            for i in items
            if not i.hidden
            and not i.unlisted
            and (lang is None or i.lang == "" or i.lang == lang)
        ]
    )


def check_items(news: News, items: list[NewsItem]) -> None:
    """The checks the UI makes before saving the whole list `items`."""
    for item in items:
        others = [o for o in items if o is not item]
        problems = validate(item, others)
        if any(o.id == item.id for o in others):
            raise UsageError(f"two news items have the id {item.id!r}")
        if problems:
            raise UsageError(
                f"news item {item.slug or item.title!r}: "
                + "; ".join(ERROR_TEXT[p] for p in problems)
            )
    if len(items) > LIMIT_ITEMS:
        raise UsageError(
            f"at most {LIMIT_ITEMS} news items (the Site object is sent with every "
            "page)",
            hint="delete old items",
        )
    total = news.size(items)
    if total > LIMIT_TOTAL:
        raise UsageError(
            f"all news together would take {total} characters, more than {LIMIT_TOTAL}",
            hint="delete old items or shorten the text",
        )


def news_operations(news: News, items: list[NewsItem]) -> list[dict[str, Any]]:
    """JSON Patch turning the stored items into `items`: per value, by index.

    Items are compared field by field with the stored ones (`items` holds
    changed copies, see dataclasses.replace). Changed items: ``replace`` at
    their index; new ones: ``add`` at the end;
    deleted ones: ``remove`` at their index, highest index first (so the
    others keep theirs). Invalid stored values are left alone.
    """
    ops: list[dict[str, Any]] = []
    by_id = {i.id: i for i in items}
    stored = {i.id: i for i in news.items}
    for old in news.items:
        new = by_id.get(old.id)
        if new is not None and new != old:
            ops.append(
                {
                    "op": "replace",
                    "path": f"/metadata/{NEWS_FIELD}/{old.index}",
                    "value": {"value": new.serialize(), "language": None},
                }
            )
    for item in items:
        if item.id not in stored:
            ops.append(
                {
                    "op": "add",
                    "path": f"/metadata/{NEWS_FIELD}/-",
                    "value": {"value": item.serialize(), "language": None},
                }
            )
    removed = sorted(
        (
            old.index
            for old in news.items
            if old.id not in by_id and old.index is not None
        ),
        reverse=True,
    )
    ops.extend({"op": "remove", "path": f"/metadata/{NEWS_FIELD}/{i}"} for i in removed)
    return ops


# --- Site texts -----------------------------------------------------------------


@dataclass(frozen=True)
class SiteText:
    key: str
    name: str
    label: str
    format: str  # "html" or "text"
    shown: str
    single: bool = False  # one value for every language


SITE_TEXTS = [
    SiteText(
        "dspace.cms.home-header",
        "home-header",
        "Home page header",
        "html",
        "home page, above the banner",
    ),
    SiteText(
        "dspace.cms.home-news",
        "home-news",
        "Home page text",
        "html",
        "home page, over the banner",
    ),
    SiteText(
        "dspace.cms.footer",
        "footer",
        "Footer",
        "html",
        "every page, above the bottom footer bar",
    ),
    SiteText(
        "dspace.cms.footer-bottom",
        "footer-bottom",
        "Bottom footer bar",
        "html",
        "every page, the bar at the bottom (the standard bar when empty)",
    ),
    SiteText(
        "dspace.cms.privacy-statement",
        "privacy-statement",
        "Privacy statement",
        "html",
        "/info/privacy",
    ),
    SiteText(
        "dc.rights",
        "end-user-agreement",
        "End user agreement",
        "html",
        "/info/end-user-agreement",
    ),
    SiteText(
        "dspace.cms.deposit-license",
        "deposit-license",
        "Deposit licence",
        "text",
        "licence step of a new submission",
    ),
    SiteText(
        "dspace.cms.robots",
        "robots",
        "robots.txt",
        "text",
        "/robots.txt (dspace-plain)",
        single=True,
    ),
]


def site_text(ref: str) -> SiteText:
    """A site text by its short name ("footer") or Site field ("dspace.cms.footer")."""
    for t in SITE_TEXTS:
        if ref in (t.key, t.name):
            return t
    names = ", ".join(t.name for t in SITE_TEXTS)
    raise UsageError(f"no site text {ref!r}", hint=f"one of: {names}")


def text_values(site: dict[str, Any], key: str) -> list[dict[str, Any]]:
    """The values of a field with their index: [{index, value, language}]."""
    return [
        {"index": i, "value": str(v.get("value") or ""), "language": v.get("language")}
        for i, v in enumerate((site.get("metadata") or {}).get(key) or [])
    ]


def text_operations(
    site: dict[str, Any], text: SiteText, lang: str | None, value: str | None
) -> list[dict[str, Any]]:
    """JSON Patch setting (value) or clearing (None) the text in one language.

    Language texts: the value in exactly that language is replaced (or added,
    or removed); other languages are not touched. robots.txt: one value without
    a language, written over the first one (the others removed).
    """
    values = text_values(site, text.key)
    path = f"/metadata/{text.key}"
    if text.single:
        ops: list[dict[str, Any]] = []
        keep = None
        if value is not None and values:
            keep = values[0]["index"]
            ops.append(
                {
                    "op": "replace",
                    "path": f"{path}/{keep}",
                    "value": {"value": value, "language": None},
                }
            )
        elif value is not None:
            ops.append(
                {
                    "op": "add",
                    "path": f"{path}/-",
                    "value": {"value": value, "language": None},
                }
            )
        ops.extend(
            {"op": "remove", "path": f"{path}/{v['index']}"}
            for v in sorted(values, key=lambda v: -v["index"])
            if v["index"] != keep
        )
        return ops
    mine = [v for v in values if (v["language"] or None) == (lang or None)]
    if value is None:
        return [
            {"op": "remove", "path": f"{path}/{v['index']}"}
            for v in sorted(mine, key=lambda v: -v["index"])
        ]
    if not mine:
        return [
            {
                "op": "add",
                "path": f"{path}/-",
                "value": {"value": value, "language": lang or None},
            }
        ]
    ops = [
        {
            "op": "replace",
            "path": f"{path}/{mine[0]['index']}",
            "value": {"value": value, "language": lang or None},
        }
    ]
    ops.extend(
        {"op": "remove", "path": f"{path}/{v['index']}"}
        for v in sorted(mine[1:], key=lambda v: -v["index"])
    )
    return ops


# --- Site object ----------------------------------------------------------------


def load_site(client: DSpaceClient) -> dict[str, Any]:
    """The Site object with the values of every language (not from a cache)."""
    data = client.get("core/sites") or {}
    sites = (data.get("_embedded") or {}).get("sites") or []
    if not sites:
        raise DSpaceError("DSpace has no Site object")
    uuid = sites[0]["uuid"]
    return client.get(f"core/sites/{uuid}", {"projection": "allLanguages"}) or {}


def load_news(site: dict[str, Any]) -> News:
    values = [
        v.get("value") for v in (site.get("metadata") or {}).get(NEWS_FIELD) or []
    ]
    return parse_news(values)


def patch_site(
    client: DSpaceClient, site: dict[str, Any], ops: list[dict[str, Any]]
) -> dict[str, Any]:
    """Send the patch; explain a missing field or a non-administrator."""
    fields = sorted({op["path"].split("/")[2] for op in ops})
    try:
        return client.patch(f"core/sites/{site['uuid']}", ops) or {}
    except AccessDenied as exc:
        raise AccessDenied(
            f"{exc}: only site administrators may change the Site object",
            exc.status,
        ) from None
    except DSpaceError as exc:
        if exc.status in (400, 422):
            missing = missing_fields(client, fields)
            if missing:
                raise DSpaceError(
                    f"this DSpace has no metadata field {', '.join(missing)}",
                    exc.status,
                    hint="the field comes with dspace-iplweb (registry file "
                    "iplweb-cms-types.xml); a stock DSpace lacks it",
                ) from None
        raise


def missing_fields(client: DSpaceClient, fields: list[str]) -> list[str]:
    missing = []
    for name in fields:
        data = (
            client.get("core/metadatafields/search/byFieldName", {"exactName": name})
            or {}
        )
        if not (data.get("_embedded") or {}).get("metadatafields"):
            missing.append(name)
    return missing


# --- Text of HTML -----------------------------------------------------------------


class _Text(HTMLParser):
    BLOCK = {
        "p",
        "div",
        "br",
        "li",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "tr",
        "blockquote",
        "ul",
        "ol",
        "pre",
        "hr",
        "figure",
        "figcaption",
        "table",
    }
    DROP = {"script", "style", "template", "noscript", "svg", "math"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.drop = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in self.DROP:
            self.drop += 1
        elif tag == "li":
            self.parts.append("\n- ")
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.DROP:
            self.drop = max(0, self.drop - 1)
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.drop:
            self.parts.append(re.sub(r"\s+", " ", data))


def html_to_text(html: str) -> str:
    """Readable text of an HTML fragment (paragraphs kept), for the terminal."""
    p = _Text()
    p.feed(html or "")
    p.close()
    lines = [line.strip() for line in "".join(p.parts).split("\n")]
    text = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


# --- Files with front matter (news export / import) -------------------------------

FRONT_KEYS = ("id", "title", "date", "lang", "pinned", "hidden", "unlisted", "slug")
FLAG_KEYS = ("pinned", "hidden", "unlisted")


def to_front_matter(item: NewsItem) -> str:
    lines = ["---"]
    for key in FRONT_KEYS:
        value = getattr(item, key)
        if value is None:
            continue  # unlisted not stored
        if isinstance(value, bool):
            text = "true" if value else "false"
        else:
            text = json.dumps(value, ensure_ascii=False)
        lines.append(f"{key}: {text}")
    lines.append("---")
    return "\n".join(lines) + "\n" + item.html + ("\n" if item.html else "")


def from_front_matter(text: str, name: str) -> dict[str, Any]:
    """Fields of a news file: front matter between --- lines, then the HTML."""
    text = text.lstrip("\ufeff").replace("\r\n", "\n")
    if not text.startswith("---\n"):
        raise UsageError(f"{name}: no front matter (the file must start with ---)")
    end = text.find("\n---\n", 3)
    if end < 0:
        if text.endswith("\n---"):
            end = len(text) - 4
        else:
            raise UsageError(f"{name}: the front matter has no closing ---")
    head, body = text[4:end], text[end + 5 :]
    fields: dict[str, Any] = {}
    for n, line in enumerate(head.split("\n"), start=2):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, raw = line.partition(":")
        key, raw = key.strip(), raw.strip()
        if not sep or key not in FRONT_KEYS:
            raise UsageError(
                f"{name}, line {n}: expected 'key: value' with key one of "
                + ", ".join(FRONT_KEYS)
            )
        if key in FLAG_KEYS:
            if raw not in ("true", "false"):
                raise UsageError(f"{name}, line {n}: {key} must be true or false")
            fields[key] = raw == "true"
        elif raw.startswith('"'):
            try:
                fields[key] = json.loads(raw)
            except ValueError:
                raise UsageError(f"{name}, line {n}: bad quoted value") from None
            if not isinstance(fields[key], str):
                raise UsageError(f"{name}, line {n}: bad quoted value")
        else:
            fields[key] = raw
    fields["html"] = js_trim(body)
    return fields
