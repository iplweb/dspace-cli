"""news and texts commands: the Site metadata of dspace-iplweb."""

import json

import pytest
from conftest import invoke

from dspace_cli import cli as cli_module
from dspace_cli import cms


def item(**kw):
    base = {
        "id": "abc123def456",
        "title": "Nowa wersja",
        "date": "2026-12-05",
        "html": "<p>Tekst</p>",
        "lang": "",
        "pinned": False,
        "hidden": False,
        "slug": "nowa-wersja",
    }
    return base | kw


def store(fake, *values, raw=()):
    fake.site_metadata["dspace.cms.news"] = [
        {"value": json.dumps(v), "language": None} for v in values
    ] + [{"value": r, "language": None} for r in raw]


@pytest.fixture
def tty(monkeypatch):
    monkeypatch.setattr(cli_module, "stdin_is_tty", lambda: True)


# --- model ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "title,slug",
    [
        ("Nowa wersja – Łódź 2026", "nowa-wersja-lodz-2026"),
        ("Straße & Æther, Øre, Đak", "strasse-aether-ore-dak"),
        ("  --Zażółć gęślą jaźń--  ", "zazolc-gesla-jazn"),
        ("!!!", ""),
        ("a" * 79 + " b", "a" * 79),
    ],
)
def test_slugify(title, slug):
    assert cms.slugify(title) == slug


def test_unique_slug():
    assert cms.unique_slug("Abc", []) == "abc"
    assert cms.unique_slug("Abc", ["abc", "abc-2"]) == "abc-3"
    assert cms.unique_slug("!!!", []) == "news"
    long = "x" * 80
    assert cms.unique_slug(long, [long]) == "x" * 78 + "-2"


def test_validate_matches_model():
    ok = cms.NewsItem(**item())
    assert cms.validate(ok) == []
    bad = cms.NewsItem(
        **item(id="no spaces", title=" ", date="2026-02-30", lang="PL", slug="A-")
    )
    assert cms.validate(bad) == ["id", "title-required", "date", "lang", "slug"]
    assert cms.validate(cms.NewsItem(**item(title="t" * 201))) == ["title-too-long"]
    # JavaScript counts UTF-16 units: an emoji is 2
    assert cms.validate(cms.NewsItem(**item(html="😀" * 10001))) == ["html-too-long"]
    other = cms.NewsItem(**item(id="other"))
    assert cms.validate(ok, [other]) == ["slug-taken"]
    assert cms.validate(cms.NewsItem(**item(lang="pt-BR"))) == []


def test_parse_keeps_invalid_and_duplicates():
    values = [
        json.dumps(item()),
        "not json",
        json.dumps(item(title="Dup")),  # same id: invalid
        json.dumps(item(id="x2", slug="", title="Bez adresu", pinned="yes")),
    ]
    news = cms.parse_news(values)
    assert [i.slug for i in news.items] == ["nowa-wersja", "bez-adresu"]
    assert news.items[1].pinned is False and news.items[1].index == 3
    assert [i for i, _ in news.invalid] == [1, 2]


def test_serialize_like_json_stringify():
    it = cms.NewsItem(**item(title=" Łódź  ", html='<p a="1">ż\n</p>'))
    assert it.serialize() == (
        '{"id":"abc123def456","title":"Łódź","date":"2026-12-05",'
        '"html":"<p a=\\"1\\">ż\\n</p>","lang":"","pinned":false,"hidden":false,'
        '"slug":"nowa-wersja"}'
    )


def test_sort_pinned_then_newest():
    items = [
        cms.NewsItem(**item(id="a", slug="a", title="B", date="2026-01-01")),
        cms.NewsItem(**item(id="b", slug="b", title="A", date="2026-01-01")),
        cms.NewsItem(**item(id="c", slug="c", date="2026-05-01")),
        cms.NewsItem(**item(id="d", slug="d", date="2025-01-01", pinned=True)),
    ]
    assert [i.id for i in cms.sort_news(items)] == ["d", "c", "b", "a"]


def test_front_matter_round_trip():
    it = cms.NewsItem(**item(title='Tytuł: "cytat"', lang="pl", hidden=True))
    back = cms.from_front_matter(cms.to_front_matter(it), "x.html")
    assert cms.NewsItem(**back) == it
    with pytest.raises(cms.UsageError, match="front matter"):
        cms.from_front_matter("<p>x</p>", "x.html")
    with pytest.raises(cms.UsageError, match="line 2"):
        cms.from_front_matter("---\ncolour: red\n---\n", "x.html")


# --- news commands ---------------------------------------------------------------


def test_list_and_show_anonymous(configured, runner):
    store(
        configured,
        item(),
        item(id="h1", slug="ukryta", title="Ukryta", hidden=True),
        item(id="e1", slug="english", title="English", lang="en", pinned=True),
        raw=["broken"],
    )
    r = invoke(runner, "news", "list", "--json")
    assert [i["slug"] for i in json.loads(r.output)] == ["english", "nowa-wersja"]
    r = invoke(runner, "news", "list", "--all", "--lang", "pl", "--json")
    assert [i["slug"] for i in json.loads(r.output)] == ["nowa-wersja", "ukryta"]
    r = invoke(runner, "news", "list", "--all")
    assert r.exit_code == 0 and "ukryta" in r.output and "hidden" in r.output
    assert "1 stored value(s)" in r.output
    r = invoke(runner, "news", "show", "nowa-wersja")
    assert "Tekst" in r.output and "<p>" not in r.output
    assert "https://repo.test/news/nowa-wersja" in r.output
    r = invoke(runner, "news", "show", "abc123def456", "--html")
    assert r.output == "<p>Tekst</p>\n"
    r = invoke(runner, "news", "show", "nope")
    assert r.exit_code == 2 and "no news item" in r.output
    assert all(m == "GET" for m, _ in configured.calls)


def test_add_appends_one_value(logged_in, runner):
    store(logged_in, item(), raw=["broken"])
    r = invoke(
        runner,
        "news",
        "add",
        "--title",
        "Nowa wersja",
        "--date",
        "2026-12-10",
        "--lang",
        "pl",
        "--html",
        "  <p>Druga</p>\n",
        "--pinned",
    )
    assert r.exit_code == 0, r.output
    assert "dspace-plain keeps the Site object" in r.output
    (ops,) = logged_in.site_patches
    assert [(o["op"], o["path"]) for o in ops] == [
        ("add", "/metadata/dspace.cms.news/-")
    ]
    assert ops[0]["value"]["language"] is None
    stored = logged_in.site_metadata["dspace.cms.news"]
    assert stored[1]["value"] == "broken"  # untouched
    new = json.loads(stored[2]["value"])
    assert list(new) == list(item())  # key order of serializeNewsItem
    assert new["slug"] == "nowa-wersja-2" and new["pinned"] and new["lang"] == "pl"
    assert new["html"] == "<p>Druga</p>"
    assert len(new["id"]) == 12 and new["id"].isalnum()
    # what the UI's parser accepts
    assert cms.parse_value(stored[2]["value"]) is not None


def test_add_html_file_and_warning(logged_in, runner, tmp_path):
    f = tmp_path / "a.html"
    f.write_text("<p onclick='x()'>Hi</p><script>bad()</script>", "utf-8")
    r = invoke(runner, "news", "add", "--title", "Hi", "--html-file", str(f))
    assert r.exit_code == 0, r.output
    assert "Warning" in r.output and "<script" in r.output and "onclick=" in r.output
    # not sanitized here: the pages do it
    assert "<script>" in logged_in.news_values()[0]["html"]


def test_add_checks(logged_in, runner):
    store(logged_in, item())
    r = invoke(
        runner, "news", "add", "--title", "X", "--slug", "nowa-wersja", "--html", "x"
    )
    assert r.exit_code == 2 and "already has this address" in r.output
    r = invoke(
        runner, "news", "add", "--title", "X", "--date", "5.12.2026", "--html", "x"
    )
    assert r.exit_code == 2 and "yyyy-mm-dd" in r.output
    r = invoke(runner, "news", "add", "--title", "X", "--html", "x" * 20001)
    assert r.exit_code == 2 and "longer than 20000" in r.output
    r = invoke(runner, "news", "add", "--title", "X")
    assert r.exit_code == 2
    assert logged_in.site_patches == []


def test_add_limits(logged_in, runner):
    store(logged_in, *[item(id=f"i{n}", slug=f"s{n}") for n in range(100)])
    r = invoke(runner, "news", "add", "--title", "X", "--html", "x")
    assert r.exit_code == 2 and "at most 100" in r.output
    store(
        logged_in,
        *[item(id=f"i{n}", slug=f"s{n}", html="x" * 19000) for n in range(10)],
    )
    r = invoke(runner, "news", "add", "--title", "X", "--html", "x" * 19000)
    assert r.exit_code == 2 and "more than 200000" in r.output
    assert logged_in.site_patches == []


def test_add_needs_login(configured, runner):
    r = invoke(runner, "news", "add", "--title", "X", "--html", "x")
    assert r.exit_code == 3


def test_add_not_admin(logged_in, runner):
    logged_in.site_admin = False
    r = invoke(runner, "news", "add", "--title", "X", "--html", "x")
    assert r.exit_code == 3 and "site administrators" in r.output


def test_add_field_missing(logged_in, runner):
    logged_in.registry.discard("dspace.cms.news")
    r = invoke(runner, "news", "add", "--title", "X", "--html", "x")
    assert r.exit_code == 1 and "no metadata field dspace.cms.news" in r.output
    assert "iplweb-cms-types.xml" in r.output


def test_edit_replaces_only_that_value(logged_in, runner):
    first = item(id="a1", slug="a")
    store(logged_in, first, item(), raw=["broken"])
    r = invoke(
        runner, "news", "edit", "nowa-wersja", "--title", "Inna", "--lang", "all"
    )
    assert r.exit_code == 0, r.output
    (ops,) = logged_in.site_patches
    assert [(o["op"], o["path"]) for o in ops] == [
        ("replace", "/metadata/dspace.cms.news/1")
    ]
    vals = logged_in.site_metadata["dspace.cms.news"]
    assert json.loads(vals[0]["value"]) == first
    edited = json.loads(vals[1]["value"])
    assert edited["title"] == "Inna" and edited["slug"] == "nowa-wersja"
    assert vals[2]["value"] == "broken"
    r = invoke(runner, "news", "edit", "nowa-wersja", "--slug", "a")
    assert r.exit_code == 2 and "already has this address" in r.output
    r = invoke(runner, "news", "edit", "nowa-wersja")
    assert r.exit_code == 2 and "nothing to change" in r.output


def test_flags_and_nothing_changed(logged_in, runner):
    store(logged_in, item())
    for cmd, key, value in [
        ("pin", "pinned", True),
        ("hide", "hidden", True),
        ("unpin", "pinned", False),
        ("unhide", "hidden", False),
    ]:
        r = invoke(runner, "news", cmd, "nowa-wersja")
        assert r.exit_code == 0, r.output
        assert logged_in.news_values()[0][key] is value
    patches = len(logged_in.site_patches)
    r = invoke(runner, "news", "unhide", "nowa-wersja")
    assert r.exit_code == 0 and "nothing changed" in r.output
    assert len(logged_in.site_patches) == patches


def test_delete(logged_in, runner, tty):
    store(logged_in, item(id="a1", slug="a"), item(), item(id="c1", slug="c"))
    r = invoke(runner, "news", "delete", "nowa-wersja", input="n\n")
    assert r.exit_code == 1 and logged_in.site_patches == []
    r = invoke(runner, "news", "delete", "nowa-wersja", input="y\n")
    assert r.exit_code == 0, r.output
    assert logged_in.site_patches[-1] == [
        {"op": "remove", "path": "/metadata/dspace.cms.news/1"}
    ]
    assert [v["slug"] for v in logged_in.news_values()] == ["a", "c"]


def test_delete_without_tty_needs_yes(logged_in, runner):
    store(logged_in, item())
    r = invoke(runner, "news", "delete", "nowa-wersja")
    assert r.exit_code == 2 and "--yes" in r.output
    r = invoke(runner, "news", "delete", "nowa-wersja", "--yes")
    assert r.exit_code == 0 and logged_in.site_metadata["dspace.cms.news"] == []


def test_export_import(logged_in, runner, tmp_path):
    store(logged_in, item(id="a1", slug="a", title="A"), item(), raw=["broken"])
    d = tmp_path / "news"
    r = invoke(runner, "news", "export", str(d))
    assert r.exit_code == 0, r.output
    assert sorted(p.name for p in d.iterdir()) == ["a.html", "nowa-wersja.html"]
    # unchanged files: nothing to write
    r = invoke(runner, "news", "import", str(d))
    assert r.exit_code == 0 and "Nothing to change" in r.output
    assert logged_in.site_patches == []
    f = d / "nowa-wersja.html"
    f.write_text(f.read_text("utf-8").replace("Tekst", "Zmieniony"), "utf-8")
    (d / "kolejna.html").write_text(
        '---\ntitle: "Kolejna"\ndate: 2026-12-12\nlang: pl\n---\n<p>Nowa</p>\n',
        "utf-8",
    )
    (d / "a.html").unlink()
    r = invoke(runner, "news", "import", str(d), "--dry-run")
    assert r.exit_code == 0 and "changed  nowa-wersja" in r.output
    assert "new      kolejna" in r.output and "kept: a" in r.output
    assert logged_in.site_patches == []
    r = invoke(runner, "news", "import", str(d), "--delete-missing", "--yes")
    assert r.exit_code == 0, r.output
    (ops,) = logged_in.site_patches
    assert [(o["op"], o["path"]) for o in ops] == [
        ("replace", "/metadata/dspace.cms.news/1"),
        ("add", "/metadata/dspace.cms.news/-"),
        ("remove", "/metadata/dspace.cms.news/0"),
    ]
    vals = logged_in.site_metadata["dspace.cms.news"]
    assert json.loads(vals[0]["value"])["html"] == "<p>Zmieniony</p>"
    assert vals[1]["value"] == "broken"
    assert json.loads(vals[2]["value"])["slug"] == "kolejna"


def test_import_rejects_bad_file(logged_in, runner, tmp_path):
    (tmp_path / "x.html").write_text("---\ntitle: X\ndate: jutro\n---\n", "utf-8")
    r = invoke(runner, "news", "import", str(tmp_path))
    assert r.exit_code == 2 and "yyyy-mm-dd" in r.output


# --- texts -------------------------------------------------------------------------


def test_texts_list_show(configured, runner):
    configured.site_metadata["dspace.cms.footer"] = [
        {"value": "<p>Stopka</p>", "language": "pl"},
        {"value": "<p>Footer</p>", "language": "en"},
    ]
    r = invoke(runner, "texts", "list", "--json")
    rows = {row["name"]: row for row in json.loads(r.output)}
    assert rows["footer"]["languages"] == ["pl", "en"]
    assert (
        rows["robots"]["single"] and rows["end-user-agreement"]["field"] == "dc.rights"
    )
    r = invoke(runner, "texts", "show", "dspace.cms.footer", "--lang", "pl")
    assert r.output == "<p>Stopka</p>\n"
    r = invoke(runner, "texts", "show", "footer")
    assert "--- pl" in r.output and "<p>Footer</p>" in r.output
    r = invoke(runner, "texts", "show", "nope")
    assert r.exit_code == 2 and "one of:" in r.output


def test_texts_set_one_language(logged_in, runner):
    logged_in.site_metadata["dspace.cms.footer"] = [
        {"value": "<p>Stopka</p>", "language": "pl"},
        {"value": "<p>Footer</p>", "language": "en"},
    ]
    r = invoke(runner, "texts", "set", "footer", "--lang", "en", "--text", "<p>New</p>")
    assert r.exit_code == 0, r.output
    assert logged_in.site_patches[-1] == [
        {
            "op": "replace",
            "path": "/metadata/dspace.cms.footer/1",
            "value": {"value": "<p>New</p>", "language": "en"},
        }
    ]
    r = invoke(runner, "texts", "set", "footer", "--lang", "de", "--text", "<p>De</p>")
    assert r.exit_code == 0
    assert logged_in.site_metadata["dspace.cms.footer"] == [
        {"value": "<p>Stopka</p>", "language": "pl"},
        {"value": "<p>New</p>", "language": "en"},
        {"value": "<p>De</p>", "language": "de"},
    ]
    r = invoke(runner, "texts", "set", "footer", "--text", "x")
    assert r.exit_code == 2 and "--lang" in r.output


def test_texts_robots_and_clear(logged_in, runner, tmp_path):
    f = tmp_path / "robots.txt"
    f.write_text("User-agent: *\nSitemap: {sitemap}\n", "utf-8")
    r = invoke(runner, "texts", "set", "robots", "--file", str(f))
    assert r.exit_code == 0, r.output
    assert logged_in.site_metadata["dspace.cms.robots"] == [
        {"value": "User-agent: *\nSitemap: {sitemap}", "language": None}
    ]
    logged_in.site_metadata["dspace.cms.robots"].append(
        {"value": "old", "language": "pl"}
    )
    r = invoke(runner, "texts", "set", "robots", "--text", "User-agent: *")
    assert logged_in.site_metadata["dspace.cms.robots"] == [
        {"value": "User-agent: *", "language": None}
    ]
    r = invoke(runner, "texts", "clear", "robots", "--yes")
    assert r.exit_code == 0 and logged_in.site_metadata["dspace.cms.robots"] == []
    r = invoke(runner, "texts", "clear", "robots", "--yes")
    assert "already empty" in r.output


def test_texts_clear_language(logged_in, runner, tty):
    logged_in.site_metadata["dc.rights"] = [
        {"value": "<p>Umowa</p>", "language": "pl"},
        {"value": "<p>Agreement</p>", "language": "en"},
    ]
    r = invoke(
        runner, "texts", "clear", "end-user-agreement", "--lang", "pl", input="y\n"
    )
    assert r.exit_code == 0, r.output
    assert logged_in.site_metadata["dc.rights"] == [
        {"value": "<p>Agreement</p>", "language": "en"}
    ]


def test_unknown_keys_kept_and_unlisted(logged_in, runner):
    store(logged_in, item(future={"x": 1}), item(id="u1", slug="u", unlisted=True))
    r = invoke(runner, "news", "list", "--json")
    assert [i["slug"] for i in json.loads(r.output)] == ["nowa-wersja"]
    r = invoke(runner, "news", "list", "--all")
    assert "unlisted" in r.output and "1 unlisted" in r.output
    r = invoke(runner, "news", "edit", "nowa-wersja", "--title", "Inna", "--unlisted")
    assert r.exit_code == 0, r.output
    edited = logged_in.news_values()[0]
    assert edited["future"] == {"x": 1} and edited["unlisted"] is True
    r = invoke(runner, "news", "relist", "u")
    assert r.exit_code == 0 and logged_in.news_values()[1]["unlisted"] is False
    r = invoke(runner, "news", "unlist", "u")
    assert logged_in.news_values()[1]["unlisted"] is True
    r = invoke(runner, "news", "show", "u", "--json")
    assert json.loads(r.output)["unlisted"] is True
    # values without the key keep not having it
    r = invoke(runner, "news", "add", "--title", "Bez", "--html", "x")
    assert "unlisted" not in logged_in.news_values()[2]


def test_front_matter_unlisted():
    it = cms.NewsItem(**item(unlisted=True))
    text = cms.to_front_matter(it)
    assert "unlisted: true" in text
    assert cms.from_front_matter(text, "x.html")["unlisted"] is True
    assert "unlisted" not in cms.to_front_matter(cms.NewsItem(**item()))
