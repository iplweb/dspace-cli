import json

import pytest
from fake_dspace import COLL, COLL2, EMAIL, PASSWORD, REST

from dspace_cli.client import DSpaceClient
from dspace_cli.errors import UsageError
from dspace_cli.forms import match_vocabulary
from dspace_cli.importer import Importer, ImportLog
from dspace_cli.records import load_records


def record(**extra):
    r = {
        "id": "r1",
        "dc.title": "Fire safety of wooden buildings",
        "dc.contributor.author[]": ["Kowalski, Jan", "Nowak, Anna"],
        "dc.date.issued": "2024-05",
        "dc.identifier.doi": "10.1234/abc",
        "dc.language.iso": "en",
        "dc.subject": ["fire", "wood"],
        "dc.description.abstract": {"value": "About fire.", "language": "en"},
        "file": "paper.pdf",
        "collection": "123456789/7",
    }
    r.update(extra)
    return r


@pytest.fixture
def workdir(tmp_path):
    (tmp_path / "pdf").mkdir()
    (tmp_path / "pdf" / "paper.pdf").write_bytes(b"%PDF-1.7 one")
    (tmp_path / "pdf" / "other.pdf").write_bytes(b"%PDF-1.7 two")
    return tmp_path


def write_records(workdir, recs):
    path = workdir / "records.json"
    path.write_text(json.dumps(recs))
    return path


@pytest.fixture
def client(fake):
    c = DSpaceClient(REST)
    c.login(EMAIL, PASSWORD)
    yield c
    c.close()


def run(client, workdir, recs, **kw):
    kw.setdefault("accept_license", True)
    messages = []
    log = kw.pop("log", None) or ImportLog(workdir / "log.jsonl")
    imp = Importer(
        client,
        files_dir=workdir / "pdf",
        log=log,
        ui_url="https://repo.test",
        report=lambda lv, m: messages.append((lv, m)),
        **kw,
    )
    summary = imp.run(load_records(write_records(workdir, recs)))
    return summary, messages, log


def test_load_records_forgiving(tmp_path):
    p = tmp_path / "r.json"
    p.write_text(
        json.dumps(
            {
                "records": [
                    {
                        "dc.title": "A",
                        "dc.subject[]": "x",
                        "year": 1,
                        "dc.date.issued": 2024,
                        "dc.publisher": "",
                        "metadata": {"dc.subject": ["y"]},
                    }
                ]
            }
        )
    )
    (r,) = load_records(p)
    assert r.metadata == {
        "dc.title": [{"value": "A", "language": None}],
        "dc.subject": [
            {"value": "x", "language": None},
            {"value": "y", "language": None},
        ],
        "dc.date.issued": [{"value": "2024", "language": None}],
    }
    assert any("year" in w for w in r.warnings)
    p.write_text('{"dc.title": "A"}\n{"dc.title": "B"}\n')
    assert [r.metadata["dc.title"][0]["value"] for r in load_records(p)] == ["A", "B"]
    p.write_text("[1]")
    with pytest.raises(UsageError):
        load_records(p)


def test_match_vocabulary():
    entries = [
        {"value": "en_US", "display": "English (US)"},
        {"value": "pl", "display": "Polish"},
    ]
    assert match_vocabulary("pl", entries) == "pl"
    assert match_vocabulary("PL", entries) == "pl"
    assert match_vocabulary("en", entries) == "en_US"
    assert match_vocabulary("Polish", entries) == "pl"
    assert match_vocabulary("de", entries) is None


def test_import_deposit(fake, client, workdir):
    summary, messages, log = run(client, workdir, [record()])
    assert summary.counts == {"deposited": 1}, messages
    (item,) = [i for i in fake.items.values() if i.get("_in_workflow")]
    md = item["metadata"]
    assert [v["value"] for v in md["dc.contributor.author"]] == [
        "Kowalski, Jan",
        "Nowak, Anna",
    ]
    assert md["dc.identifier.doi"][0]["value"] == "10.1234/abc"
    assert md["dc.description.abstract"][0]["language"] == "en"
    assert not fake.ws  # left the workspace
    # one PATCH for all form fields, then the licence
    patches = [c for c in fake.calls if c[0] == "PATCH"]
    assert len(patches) == 2
    entries = [
        json.loads(line) for line in (workdir / "log.jsonl").read_text().splitlines()
    ]
    assert [e["status"] for e in entries] == ["created", "deposited"]
    assert entries[-1]["sha256"] and entries[-1]["item"] == item["uuid"]
    assert entries[-1]["workflow_item"]


def test_rerun_skips_done(fake, client, workdir):
    run(client, workdir, [record()])
    n_ws = fake.next_ws
    summary, messages, _ = run(
        client,
        workdir,
        [record(), record(id="r2", file="other.pdf")],
        log=ImportLog(workdir / "log.jsonl"),
    )
    assert summary.counts == {"skipped": 1, "deposited": 1}
    assert fake.next_ws == n_ws + 1


def test_workspace_mode(fake, client, workdir):
    summary, messages, _ = run(client, workdir, [record()], deposit=False)
    assert summary.counts == {"workspace": 1}
    (ws,) = fake.ws.values()
    # Accepted (here: accept_license=True): granted in the workspace item too.
    assert ws["sections"]["license"]["granted"] is True
    assert len(ws["sections"]["upload"]["files"]) == 1
    assert any("/workspaceitems/100/edit" in m for _, m in messages)


def test_no_workflow_archives(fake, client, workdir):
    fake.workflow = False
    summary, _, _ = run(client, workdir, [record()])
    assert summary.counts == {"archived": 1}


def test_dry_run_writes_nothing(fake, client, workdir):
    summary, messages, _ = run(
        client, workdir, [record()], dry_run=True, log=ImportLog(None)
    )
    assert summary.counts == {"valid": 1}, messages
    writes = [c for c in fake.calls if c[0] != "GET" and c[1] != "/authn/login"]
    assert writes == []
    assert not (workdir / "log.jsonl").exists()


def test_validation_errors(fake, client, workdir):
    recs = [
        record(id="a", file="missing.pdf"),
        record(
            id="b", **{"dc.rights.uri": "https://creativecommons.org/licenses/by/4.0/"}
        ),
        record(id="c", **{"dc.date.issued": "May 2024"}),
        record(id="d", **{"dc.language.iso": "xx"}),
        record(id="e", collection="123456789/0"),
        record(id="f", **{"dc.title": ["One", "Two"]}),
        {k: v for k, v in record(id="g").items() if k != "dc.title"},
    ]
    summary, messages, _ = run(client, workdir, recs, dry_run=True, log=ImportLog(None))
    assert summary.counts == {"invalid": 7}
    errors = "\n".join(m for lv, m in messages if lv == "error")
    assert "file not found" in errors
    assert "not in the submission form of traditional: dc.rights.uri" in errors
    assert "'May 2024' is not a date" in errors
    assert "'xx' is not one of the allowed values" in errors
    assert "collection 123456789/0 not found" in errors
    assert "dc.title takes one value" in errors
    assert "required field missing: Title" in errors


def test_type_bind_warning_and_vocab_mapping(fake, client, workdir):
    summary, messages, _ = run(
        client,
        workdir,
        [
            record(
                **{
                    "dc.identifier.citation": "X",
                    "dc.language.iso": "de",
                    "dc.type": "article",
                }
            )
        ],
        dry_run=True,
        log=ImportLog(None),
    )
    assert summary.counts == {"valid": 1}
    warns = [m for lv, m in messages if lv == "warn"]
    assert any("only for dc.type Book chapter" in w for w in warns)
    assert any("'de' stored as 'de_DE'" in w for w in warns)
    assert any("'article' stored as 'Article'" in w for w in warns)


def test_force_metadata(fake, client, workdir):
    rec = record(
        **{
            "dc.rights.uri": "https://creativecommons.org/licenses/by/4.0/",
            "dc.rights": "CC BY 4.0",
        }
    )
    summary, messages, _ = run(client, workdir, [rec], force_metadata=True)
    assert summary.counts == {"deposited": 1}, messages
    (item,) = [i for i in fake.items.values() if i.get("_in_workflow")]
    assert item["metadata"]["dc.rights.uri"][0]["value"].startswith(
        "https://creativecommons"
    )
    assert item["metadata"]["dc.rights"] == [{"value": "CC BY 4.0"}]


def test_not_submit_authorized(fake, client, workdir):
    fake.submit_authorized = {"b5b49df1-2e55-482c-b4d8-93762f538b1e"}
    summary, messages, _ = run(
        client, workdir, [record()], dry_run=True, log=ImportLog(None)
    )
    assert summary.counts == {"invalid": 1}
    assert any("may not submit" in m for _, m in messages)


def test_failure_then_resume_in_same_workspace_item(fake, client, workdir):
    fake.fail_upload = 1
    summary, messages, _ = run(client, workdir, [record()])
    assert summary.counts == {"failed": 1}
    assert any("disk full" in m for _, m in messages)
    assert list(fake.ws) == [100]
    summary, messages, _ = run(
        client, workdir, [record()], log=ImportLog(workdir / "log.jsonl")
    )
    assert summary.counts == {"deposited": 1}, messages
    assert fake.next_ws == 101  # no second workspace item
    assert any("continuing in workspace item 100" in m for _, m in messages)


def test_resume_after_upload_does_not_upload_twice(fake, client, workdir):
    # First run uploaded, then deposit failed; the second run must not upload again.
    run(client, workdir, [record()], deposit=False)
    log = ImportLog(workdir / "log.jsonl")
    key = next(iter(log.state))
    log.write({**log.state[key], "status": "failed"})
    summary, messages, _ = run(
        client, workdir, [record()], log=ImportLog(workdir / "log.jsonl")
    )
    assert summary.counts == {"deposited": 1}, messages
    assert any("already uploaded" in m for _, m in messages)
    uploads = [c for c in fake.calls if c == ("POST", "/submission/workspaceitems/100")]
    assert len(uploads) == 1


def test_default_collection(fake, client, workdir):
    rec = record()
    del rec["collection"]
    summary, _, _ = run(client, workdir, [rec], default_collection=COLL)
    assert summary.counts == {"deposited": 1}


def test_collection_by_name_or_path(fake, client, workdir):
    recs = [
        record(id="a", collection="Rozdziały"),
        record(id="b", file="other.pdf", collection="Publikacje pracowników/Artykuły"),
    ]
    summary, _, log = run(client, workdir, recs)
    assert summary.counts == {"deposited": 2}
    done = [e for e in log.state.values() if e["status"] == "deposited"]
    assert {e["id"]: e["collection"] for e in done} == {"a": COLL2, "b": COLL}
    # The community tree was read once for both records.
    assert fake.calls.count(("GET", "/core/communities/search/top")) == 1


def test_unknown_collection_name_is_a_record_error(fake, client, workdir):
    summary, messages, _ = run(client, workdir, [record(collection="Artykuy")])
    assert summary.counts == {"invalid": 1}
    assert any("no collection named 'Artykuy'" in m for _, m in messages)


# --- file entries with a name and a description -----------------------------


def test_file_entries_parse(tmp_path):
    p = tmp_path / "r.json"
    p.write_text(
        json.dumps(
            [
                {
                    "dc.title": "A",
                    "files": [
                        " paper.pdf ",
                        {
                            "path": "other.pdf",
                            "name": " Supplement.pdf ",
                            "description": " Data ",
                        },
                        {"path": "third.pdf"},
                    ],
                },
                {"dc.title": "B", "file": {"path": "x.pdf", "name": "y.pdf"}},
            ]
        )
    )
    a, b = load_records(p)
    assert [(f.path, f.name, f.description) for f in a.files] == [
        ("paper.pdf", None, None),
        ("other.pdf", "Supplement.pdf", "Data"),
        ("third.pdf", None, None),
    ]
    assert [(f.path, f.name) for f in b.files] == [("x.pdf", "y.pdf")]


@pytest.mark.parametrize(
    "entry, message",
    [
        ({"path": "a.pdf", "title": "x"}, "unknown file key(s): title"),
        ({"name": "a.pdf"}, "object with 'path'"),
        ({"path": "  "}, "object with 'path'"),
        ("", "object with 'path'"),
        (3, "object with 'path'"),
        ({"path": "a.pdf", "name": ""}, "file 'name' must be a non-empty text"),
        ({"path": "a.pdf", "description": " "}, "'description' must be a non-empty"),
        ({"path": "a.pdf", "description": 5}, "'description' must be a non-empty"),
        ({"path": "a.pdf", "name": "dir/a.pdf"}, "must not contain a slash"),
        ({"path": "a.pdf", "name": "dir\\a.pdf"}, "must not contain a slash"),
    ],
)
def test_bad_file_entries(tmp_path, entry, message):
    p = tmp_path / "r.json"
    p.write_text(json.dumps([{"dc.title": "A", "files": [entry]}]))
    with pytest.raises(UsageError, match="record #1") as exc:
        load_records(p)
    assert message in str(exc.value)


def test_name_and_description_uploaded(fake, client, workdir):
    (workdir / "pdf" / "data.bin").write_bytes(b"col1,col2\n")
    rec = record(
        file=None,
        files=[
            {"path": "paper.pdf", "name": "Kowalski 2024.pdf", "description": "Text"},
            {"path": "data.bin", "name": "data.csv", "description": "Raw data"},
        ],
    )
    del rec["file"]
    summary, messages, log = run(client, workdir, [rec], deposit=False)
    assert summary.counts == {"workspace": 1}, messages
    (ws,) = fake.ws.values()
    upload = ws["sections"]["upload"]
    names = [f["metadata"]["dc.title"][0]["value"] for f in upload["files"]]
    assert names == ["Kowalski 2024.pdf", "data.csv"]
    # The mimetype comes from the name in DSpace, not from the local file.
    assert [f["mimetype"] for f in upload["files"]] == ["application/pdf", "text/csv"]
    assert [f["metadata"]["dc.description"] for f in upload["files"]] == [
        [{"value": "Text"}],
        [{"value": "Raw data"}],
    ]
    assert upload["primary"] == upload["files"][0]["uuid"]
    assert fake.upload_patches == [
        {
            "op": "add",
            "path": "/sections/upload/files/0/metadata/dc.description",
            "value": [{"value": "Text"}],
        },
        {
            "op": "add",
            "path": "/sections/upload/files/1/metadata/dc.description",
            "value": [{"value": "Raw data"}],
        },
        {
            "op": "add",
            "path": "/sections/upload/primary",
            "value": upload["files"][0]["uuid"],
        },
    ]
    (entry,) = log.state.values()
    assert entry["files"] == ["Kowalski 2024.pdf", "data.csv"]
    assert any("uploading Kowalski 2024.pdf" in m for _, m in messages)


def test_rerun_does_not_patch_files_again(fake, client, workdir):
    rec = record(
        file=[
            {"path": "paper.pdf", "description": "Text"},
            {"path": "other.pdf"},
        ]
    )
    run(client, workdir, [rec], deposit=False)
    n = len(fake.upload_patches)
    log = ImportLog(workdir / "log.jsonl")
    key = next(iter(log.state))
    log.write({**log.state[key], "status": "failed"})
    summary, messages, _ = run(
        client, workdir, [rec], log=ImportLog(workdir / "log.jsonl")
    )
    assert summary.counts == {"deposited": 1}, messages
    # Description and primary file already in place: nothing more to send.
    assert len(fake.upload_patches) == n


def test_single_file_no_primary_op(fake, client, workdir):
    summary, messages, _ = run(
        client,
        workdir,
        [record(file={"path": "paper.pdf", "description": "Full text"})],
    )
    assert summary.counts == {"deposited": 1}, messages
    assert [op["path"] for op in fake.upload_patches] == [
        "/sections/upload/files/0/metadata/dc.description"
    ]


def test_plain_paths_send_no_upload_patch(fake, client, workdir):
    summary, messages, _ = run(
        client, workdir, [record(file=["paper.pdf"])], deposit=False
    )
    assert summary.counts == {"workspace": 1}, messages
    (ws,) = fake.ws.values()
    (f,) = ws["sections"]["upload"]["files"]
    assert f["metadata"]["dc.title"] == [{"value": "paper.pdf"}]
    assert f["mimetype"] == "application/pdf"
    assert fake.upload_patches == []


def test_duplicate_file_names_are_an_error(fake, client, workdir):
    rec = record(
        file=["paper.pdf", {"path": "other.pdf", "name": "paper.pdf"}],
    )
    summary, messages, _ = run(
        client, workdir, [rec], dry_run=True, log=ImportLog(None)
    )
    assert summary.counts == {"invalid": 1}
    assert any(
        lv == "error" and "two files with the same name: paper.pdf" in m
        for lv, m in messages
    )


def test_dry_run_lists_names(fake, client, workdir):
    rec = record(file=[{"path": "paper.pdf", "name": "Article.pdf"}, "other.pdf"])
    summary, messages, _ = run(
        client, workdir, [rec], dry_run=True, log=ImportLog(None)
    )
    assert summary.counts == {"valid": 1}, messages
    (ok,) = [m for lv, m in messages if lv == "ok"]
    assert "Article.pdf (" in ok and "other.pdf (" in ok
    assert "paper.pdf" not in ok


def test_same_content_under_two_names(fake, client, workdir):
    rec = record(
        file=[
            {"path": "paper.pdf", "name": "a.pdf", "description": "First"},
            {"path": "paper.pdf", "name": "b.pdf", "description": "Second"},
        ]
    )
    summary, messages, _ = run(client, workdir, [rec], deposit=False)
    assert summary.counts == {"workspace": 1}, messages
    (ws,) = fake.ws.values()
    files = ws["sections"]["upload"]["files"]
    assert [
        (f["metadata"]["dc.title"][0]["value"], f["metadata"]["dc.description"])
        for f in files
    ] == [("a.pdf", [{"value": "First"}]), ("b.pdf", [{"value": "Second"}])]
