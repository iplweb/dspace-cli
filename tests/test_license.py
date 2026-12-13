"""The deposit licence of `import` (prompt, --accept-license, 'always'),
the `license` commands and `form show`."""

import json
import stat

import pytest
from conftest import invoke
from fake_dspace import COLL, COLL2, DEFAULT_LICENSE

from dspace_cli import cli as cli_module
from dspace_cli.licenses import license_hash


@pytest.fixture
def tty(monkeypatch):
    """Pretend stdin is a terminal (answers come from CliRunner's input)."""
    monkeypatch.setattr(cli_module, "stdin_is_tty", lambda: True)


@pytest.fixture
def records(tmp_path):
    (tmp_path / "a.pdf").write_bytes(b"%PDF-1.7 a")
    (tmp_path / "b.pdf").write_bytes(b"%PDF-1.7 b")
    (tmp_path / "c.pdf").write_bytes(b"%PDF-1.7 c")

    n = iter(range(1, 100))

    def write(*recs):
        path = tmp_path / f"records-{next(n)}.json"
        path.write_text(json.dumps(list(recs)))
        return path

    return write


def rec(file, collection="123456789/7", title=None):
    return {
        "dc.title": title or file,
        "dc.date.issued": "2024",
        "file": file,
        "collection": collection,
    }


def store_file(config_dir):
    return config_dir / "licenses.json"


def writes(fake):
    return [c for c in fake.calls if c[0] != "GET" and not c[1].startswith("/authn")]


def log_entries(path):
    log = path.with_name(path.stem + ".import-log.jsonl")
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text().splitlines()]


# --- Without a terminal ------------------------------------------------------


def test_no_tty_without_flag_writes_nothing(logged_in, runner, records, config_dir):
    path = records(rec("a.pdf"), rec("b.pdf", "123456789/8"))
    r = invoke(runner, "import", str(path))
    assert r.exit_code == 2, r.output
    assert "has not been accepted and there is no terminal" in r.output
    assert "Artykuły (123456789/7)" in r.output
    assert "Rozdziały (123456789/8)" in r.output
    assert "--accept-license" in r.output
    assert writes(logged_in) == []
    assert log_entries(path) == []
    assert not store_file(config_dir).exists()


def test_no_tty_with_flag(logged_in, runner, records, config_dir):
    path = records(rec("a.pdf"))
    r = invoke(runner, "import", str(path), "--accept-license")
    assert r.exit_code == 0, r.output
    assert "deposited: 1" in r.output
    assert "accepted (--accept-license)" in r.output
    assert DEFAULT_LICENSE not in r.output  # not shown with the flag
    last = log_entries(path)[-1]
    assert last["status"] == "deposited"
    assert last["license_granted"] is True
    assert last["license_accepted"] == "--accept-license"
    assert last["license_sha256"] == license_hash(DEFAULT_LICENSE)
    assert not store_file(config_dir).exists()  # the flag is not remembered


def test_collection_without_licence_step_needs_nothing(logged_in, runner, records):
    logged_in.no_license_step.add(COLL)
    path = records(rec("a.pdf"))
    r = invoke(runner, "import", str(path))
    assert r.exit_code == 0, r.output
    assert "deposited: 1" in r.output and "licence" not in r.output
    assert "license_granted" not in log_entries(path)[-1]


# --- Prompt -------------------------------------------------------------------


def test_yes_accepts_for_this_run_only(logged_in, runner, records, config_dir, tty):
    path = records(rec("a.pdf"), rec("b.pdf"))
    r = invoke(runner, "import", str(path), input="y\n")
    assert r.exit_code == 0, r.output
    assert r.output.count("Accept? [y]es / [n]o / [a]lways") == 1  # once per coll.
    assert "Deposit licence of Artykuły (123456789/7)" in r.output
    assert DEFAULT_LICENSE in r.output and "repository default" in r.output
    assert "accepted for this run" in r.output and "deposited: 2" in r.output
    done = [e for e in log_entries(path) if e["status"] == "deposited"]
    assert [e["license_accepted"] for e in done] == ["yes", "yes"]
    assert not store_file(config_dir).exists()
    # The next run asks again.
    path = records(rec("c.pdf"))
    r = invoke(runner, "import", str(path), input="y\n")
    assert r.exit_code == 0 and "Accept?" in r.output


def test_no_skips_the_collection_others_go_on(logged_in, runner, records, tty):
    long_text = "Licence of the chapters collection. " + "Clause. " * 60 + "END."
    logged_in.licenses[COLL2] = long_text
    path = records(rec("a.pdf"), rec("b.pdf", "123456789/8"), rec("c.pdf"))
    # Asked in the order the collections first appear: Artykuły, then Rozdziały.
    r = invoke(runner, "import", str(path), input="y\nn\n")
    assert r.exit_code == 1, r.output
    assert "collection's own licence" in r.output
    assert long_text in r.output  # shown whole, not cropped
    assert "1 record of it will not be written" in r.output
    assert "not written: you did not accept the deposit licence of Rozdziały" in (
        r.output
    )
    assert "deposited: 2" in r.output and "license-declined: 1" in r.output
    # No workspace item for the declined collection: two creations, for a and c.
    posts = [c for c in logged_in.calls if c == ("POST", "/submission/workspaceitems")]
    assert len(posts) == 2
    assert [e["files"] for e in log_entries(path) if e["status"] == "deposited"] == [
        ["a.pdf"],
        ["c.pdf"],
    ]  # nothing logged for b.pdf


def test_invalid_answer_asks_again(logged_in, runner, records, tty):
    path = records(rec("a.pdf"))
    r = invoke(runner, "import", str(path), input="maybe\nYES\n")
    assert r.exit_code == 0, r.output
    assert "Please answer y (yes), n (no) or a (always)." in r.output
    assert r.output.count("Accept?") == 2


def test_always_is_remembered_until_the_text_changes(
    logged_in, runner, records, config_dir, tty, monkeypatch
):
    path = records(rec("a.pdf"))
    r = invoke(runner, "import", str(path), input="a\n")
    assert r.exit_code == 0, r.output
    assert "remembered until its text changes" in r.output
    f = store_file(config_dir)
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    data = json.loads(f.read_text())
    entry = data["profiles"]["t"][COLL]
    assert data["version"] == 1
    assert entry["sha256"] == license_hash(DEFAULT_LICENSE)
    assert entry["handle"] == "123456789/7" and entry["collection"] == "Artykuły"
    assert entry["custom"] is False and entry["accepted"]
    assert log_entries(path)[-1]["license_accepted"] == "always"

    # Same text: neither shown nor asked, also without a terminal.
    monkeypatch.setattr(cli_module, "stdin_is_tty", lambda: False)
    path = records(rec("b.pdf"))
    r = invoke(runner, "import", str(path))
    assert r.exit_code == 0, r.output
    assert "Accept?" not in r.output and DEFAULT_LICENSE not in r.output
    assert "accepted with 'always' on" in r.output and "text unchanged" in r.output

    # The text changes: without a terminal the run stops before writing.
    logged_in.default_license = DEFAULT_LICENSE + " Amended."
    n_writes = len(writes(logged_in))
    path = records(rec("c.pdf"))
    r = invoke(runner, "import", str(path))
    assert r.exit_code == 2 and "no terminal" in r.output
    assert len(writes(logged_in)) == n_writes

    # In a terminal it is shown again, saying it changed; yes keeps the old entry.
    monkeypatch.setattr(cli_module, "stdin_is_tty", lambda: True)
    r = invoke(runner, "import", str(path), input="y\n")
    assert r.exit_code == 0, r.output
    assert "has changed" in r.output and "Amended." in r.output
    assert json.loads(f.read_text())["profiles"]["t"][COLL]["sha256"] == (
        license_hash(DEFAULT_LICENSE)
    )


def test_always_again_after_change_stores_the_new_hash(
    logged_in, runner, records, config_dir, tty
):
    invoke(runner, "import", str(records(rec("a.pdf"))), input="a\n")
    logged_in.default_license = "New licence."
    r = invoke(runner, "import", str(records(rec("b.pdf"))), input="a\n")
    assert r.exit_code == 0 and "has changed" in r.output
    entry = json.loads(store_file(config_dir).read_text())["profiles"]["t"][COLL]
    assert entry["sha256"] == license_hash("New licence.")


def test_workspace_mode_asks_and_grants(logged_in, runner, records, tty):
    path = records(rec("a.pdf"))
    r = invoke(runner, "import", str(path), "--workspace", input="y\n")
    assert r.exit_code == 0, r.output
    (ws,) = logged_in.ws.values()
    assert ws["sections"]["license"]["granted"] is True
    assert log_entries(path)[-1]["status"] == "workspace"


def test_workspace_mode_no_creates_nothing(logged_in, runner, records, tty):
    path = records(rec("a.pdf"))
    r = invoke(runner, "import", str(path), "--workspace", input="n\n")
    assert r.exit_code == 1 and "license-declined: 1" in r.output
    assert writes(logged_in) == [] and log_entries(path) == []


def test_invalid_and_done_records_are_not_asked_about(logged_in, runner, records, tty):
    path = records(rec("missing.pdf"), rec("a.pdf", "123456789/8"))
    r = invoke(runner, "import", str(path), "--accept-license")
    assert r.exit_code == 1  # missing.pdf is invalid
    # a.pdf is done, missing.pdf invalid: nothing to accept, no question.
    r = invoke(runner, "import", str(path), input="")
    assert "Accept?" not in r.output and "skipped: 1" in r.output


# --- Dry run ------------------------------------------------------------------


def test_dry_run_never_asks_or_writes(logged_in, runner, records, config_dir, tty):
    path = records(rec("a.pdf"), rec("b.pdf", "123456789/8"))
    r = invoke(runner, "import", str(path), "--dry-run", input="")
    assert r.exit_code == 0, r.output
    assert "Accept?" not in r.output
    assert "Artykuły (123456789/7): not accepted yet; a real run asks" in r.output
    assert writes(logged_in) == [] and not store_file(config_dir).exists()

    invoke(runner, "import", str(records(rec("c.pdf"))), input="a\n")
    n_writes = len(writes(logged_in))
    logged_in.licenses[COLL2] = "Chapters."
    r = invoke(runner, "import", str(path), "--dry-run", input="")
    assert "Artykuły (123456789/7): accepted with 'always'" in r.output
    assert "Rozdziały (123456789/8): not accepted yet" in r.output
    logged_in.default_license = "Changed."
    r = invoke(runner, "import", str(path), "--dry-run", input="")
    assert "text changed since you accepted it with 'always'" in r.output
    assert len(writes(logged_in)) == n_writes


def test_dry_run_without_tty_says_a_real_run_would_stop(logged_in, runner, records):
    path = records(rec("a.pdf"))
    r = invoke(runner, "import", str(path), "--dry-run")
    assert r.exit_code == 0, r.output
    assert "a real run stops: no terminal to ask on (use --accept-license)" in (
        r.output
    )
    r = invoke(runner, "import", str(path), "--dry-run", "--accept-license")
    assert "accepted (--accept-license)" in r.output
    assert writes(logged_in) == []


# --- license list / show / forget --------------------------------------------


def test_license_commands(logged_in, runner, records, config_dir, tty):
    r = invoke(runner, "license", "list")
    assert r.exit_code == 0 and "No licences accepted" in r.output
    invoke(
        runner,
        "import",
        str(records(rec("a.pdf"), rec("b.pdf", "123456789/8"))),
        input="a\na\n",
    )
    rows = json.loads(invoke(runner, "license", "list", "--json").output)
    assert {r["handle"]: r["status"] for r in rows} == {
        "123456789/7": "valid",
        "123456789/8": "valid",
    }
    logged_in.licenses[COLL2] = "Changed chapters licence."
    r = invoke(runner, "license", "list")
    assert "changed" in r.output and "Rozdziały" in r.output
    rows = json.loads(invoke(runner, "license", "list", "--no-check", "--json").output)
    assert {r["status"] for r in rows} == {"not checked"}

    r = invoke(runner, "license", "show", "123456789/8")
    assert r.exit_code == 0
    assert "Changed chapters licence." in r.output
    assert "collection's own licence" in r.output and "has changed" in r.output
    data = json.loads(invoke(runner, "license", "show", COLL, "--json").output)
    assert data["always"]["valid"] is True
    assert data["sha256"] == license_hash(DEFAULT_LICENSE) and not data["custom"]

    r = invoke(runner, "license", "forget", "123456789/8")
    assert r.exit_code == 0 and "Forgot" in r.output
    assert list(json.loads(store_file(config_dir).read_text())["profiles"]["t"]) == [
        COLL
    ]
    r = invoke(runner, "license", "forget", "123456789/8")
    assert r.exit_code == 4 and "no licence accepted" in r.output
    r = invoke(runner, "license", "forget")
    assert r.exit_code == 0 and "Forgot 1 licence acceptance " in r.output
    assert json.loads(store_file(config_dir).read_text())["profiles"] == {}
    assert stat.S_IMODE(store_file(config_dir).stat().st_mode) == 0o600


def test_config_remove_forgets_acceptances(logged_in, runner, records, config_dir, tty):
    invoke(runner, "import", str(records(rec("a.pdf"))), input="a\n")
    assert json.loads(store_file(config_dir).read_text())["profiles"]["t"]
    invoke(runner, "config", "remove", "t")
    assert json.loads(store_file(config_dir).read_text())["profiles"] == {}


def test_corrupt_store_is_an_error(logged_in, runner, records, config_dir, tty):
    store_file(config_dir).write_text("{not json")
    r = invoke(runner, "license", "list")
    assert r.exit_code == 2 and "cannot read" in r.output


# --- form show ----------------------------------------------------------------


def test_form_show(logged_in, runner):
    r = invoke(runner, "form", "show", "123456789/7")
    assert r.exit_code == 0, r.output
    out = r.output
    assert "submission definition: traditional" in out
    assert "traditionalpageone" in out and "dc.contributor.author" in out
    assert "common_iso_languages: en, pl, de_DE" in out
    assert "deposit licence" in out and "file upload" in out
    assert "Book chapter" in out  # type-bind
    assert "--force-metadata" in out
    data = json.loads(invoke(runner, "form", "show", COLL, "--json").output)
    assert data["collection"]["handle"] == "123456789/7"
    assert [s["id"] for s in data["sections"]] == [
        "collection",
        "traditionalpageone",
        "traditionalpagetwo",
        "upload",
        "license",
    ]
    fields = {f["metadata"]: f for s in data["sections"] for f in s["fields"]}
    assert fields["dc.title"]["required"] and not fields["dc.title"]["repeatable"]
    assert fields["dc.contributor.author"]["repeatable"]
    assert fields["dc.date.issued"]["input_type"] == "date"
    assert fields["dc.identifier.doi"]["alternatives"] == [
        "dc.identifier.isbn",
        "dc.identifier.doi",
        "dc.identifier.uri",
    ]
    lang = fields["dc.language.iso"]
    assert lang["vocabulary"] == "common_iso_languages" and lang["closed"]
    assert {"value": "de_DE", "display": "German"} in lang["values"]
    assert "dc.date.accessioned" in data["protected"]
    data = json.loads(
        invoke(runner, "form", "show", COLL, "--json", "--no-values").output
    )
    fields = {f["metadata"]: f for s in data["sections"] for f in s["fields"]}
    assert fields["dc.language.iso"]["values"] is None


def test_form_show_needs_login(configured, runner):
    r = invoke(runner, "form", "show", "123456789/7")
    assert r.exit_code == 3


def test_form_show_by_name_and_path(logged_in, runner):
    for ref in ("Artykuły", "Publikacje pracowników/Artykuły", "artykuły"):
        data = json.loads(invoke(runner, "form", "show", ref, "--json").output)
        assert data["collection"]["handle"] == "123456789/7", ref
    r = invoke(runner, "form", "show", "Artykuy")
    assert r.exit_code == 4
    assert "no collection named 'Artykuy'" in r.output
    assert "Publikacje pracowników/Artykuły  (123456789/7" in r.output


def test_license_show_and_forget_by_name(logged_in, runner, records, config_dir, tty):
    invoke(runner, "import", str(records(rec("b.pdf", "Rozdziały"))), input="a\n")
    r = invoke(runner, "license", "show", "Rozdziały")
    assert r.exit_code == 0 and "123456789/8" in r.output
    r = invoke(runner, "license", "forget", "Publikacje pracowników/Rozdziały")
    assert r.exit_code == 0 and "Forgot" in r.output
    assert json.loads(store_file(config_dir).read_text())["profiles"] == {}
