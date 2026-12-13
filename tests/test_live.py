"""Against a real DSpace on localhost; skipped unless configured (see README).

    DSPACE_CLI_LIVE_URL=http://localhost:8080/server/api \
    DSPACE_CLI_LIVE_EMAIL=admin@example.org DSPACE_CLI_LIVE_PASSWORD=… \
    DSPACE_CLI_LIVE_COLLECTION=123456789/2 [DSPACE_CLI_LIVE_WRITE=1] \
    uv run pytest tests/test_live.py
"""

import json
import os
from urllib.parse import urlparse

import pytest

from dspace_cli.client import DSpaceClient, discover_rest
from dspace_cli.importer import Importer, ImportLog
from dspace_cli.records import load_records

URL = os.environ.get("DSPACE_CLI_LIVE_URL")
EMAIL = os.environ.get("DSPACE_CLI_LIVE_EMAIL")
PASSWORD = os.environ.get("DSPACE_CLI_LIVE_PASSWORD")
COLLECTION = os.environ.get("DSPACE_CLI_LIVE_COLLECTION")

pytestmark = pytest.mark.skipif(
    not (URL and EMAIL and PASSWORD and COLLECTION),
    reason="DSPACE_CLI_LIVE_* not set",
)


@pytest.fixture(scope="module")
def client():
    host = urlparse(URL).hostname
    if host not in ("localhost", "127.0.0.1", "::1"):
        pytest.fail(f"live tests run against localhost only, not {host}")
    c = DSpaceClient(discover_rest(URL))
    c.login(EMAIL, PASSWORD)
    yield c
    c.close()


def _records(tmp_path):
    (tmp_path / "test.pdf").write_bytes(b"%PDF-1.4\n% dspace-cli live test\n%%EOF\n")
    path = tmp_path / "records.json"
    path.write_text(
        json.dumps(
            [
                {
                    "dc.title": "dspace-cli live test",
                    "dc.contributor.author": ["Test, Dspace-Cli"],
                    "dc.date.issued": "2026",
                    "file": "test.pdf",
                    "collection": COLLECTION,
                }
            ]
        )
    )
    return load_records(path)


def test_status(client):
    assert client.status()["authenticated"] is True


def test_dry_run(client, tmp_path):
    messages = []
    imp = Importer(
        client,
        files_dir=tmp_path,
        dry_run=True,
        report=lambda lv, m: messages.append((lv, m)),
    )
    summary = imp.run(_records(tmp_path))
    assert summary.counts.get("valid") == 1, messages


@pytest.mark.skipif(
    os.environ.get("DSPACE_CLI_LIVE_WRITE") != "1",
    reason="DSPACE_CLI_LIVE_WRITE=1 not set",
)
def test_workspace_import(client, tmp_path):
    messages = []
    imp = Importer(
        client,
        files_dir=tmp_path,
        deposit=False,
        log=ImportLog(tmp_path / "log.jsonl"),
        report=lambda lv, m: messages.append((lv, m)),
    )
    summary = imp.run(_records(tmp_path))
    assert summary.counts.get("workspace") == 1, messages
