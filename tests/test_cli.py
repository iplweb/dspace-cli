import json
import stat
import time

import pytest
from click.testing import CliRunner
from fake_dspace import EMAIL, PASSWORD, REST, make_jwt

from dspace_cli.cli import cli
from dspace_cli.config import StoredToken

PW_CMD = 'printf "%s\\n" "$DSPACE_CLI_TEST_PW"'


@pytest.fixture(autouse=True)
def password_env(monkeypatch):
    monkeypatch.setenv("DSPACE_CLI_TEST_PW", PASSWORD)


@pytest.fixture
def runner():
    return CliRunner()


def invoke(runner, *args, **kw):
    return runner.invoke(cli, list(args), catch_exceptions=False, **kw)


@pytest.fixture
def configured(fake, runner):
    r = invoke(runner, "config", "repo", "https://repo.test", "--profile", "t")
    assert r.exit_code == 0, r.output
    return fake


@pytest.fixture
def logged_in(configured, runner):
    r = invoke(runner, "auth", "login", "--email", EMAIL, "--password-command", PW_CMD)
    assert r.exit_code == 0, r.output
    return configured


def test_no_args_shows_help(runner):
    r = invoke(runner)
    assert r.exit_code == 0 and "config" in r.output and "import" in r.output


def test_no_profile(runner):
    r = invoke(runner, "collections")
    assert r.exit_code == 2
    assert "no repository configured" in r.output


def test_config_repo_and_list(configured, runner, config_dir):
    r = invoke(runner, "config", "list", "--json")
    rows = json.loads(r.output)
    assert rows[0]["profile"] == "t" and rows[0]["rest"] == REST and rows[0]["default"]
    assert stat.S_IMODE((config_dir / "config.toml").stat().st_mode) == 0o600
    r = invoke(runner, "config", "use", "nope")
    assert r.exit_code == 2


def test_login_stores_token_not_password(logged_in, runner, config_dir):
    token_file = config_dir / "tokens" / "t.json"
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(token_file.parent.stat().st_mode) == 0o700
    for f in config_dir.rglob("*"):
        if f.is_file():
            assert PASSWORD not in f.read_text()
    r = invoke(runner, "auth", "status", "--json")
    data = json.loads(r.output)
    assert r.exit_code == 0 and data["logged_in"] and data["email"] == EMAIL


def test_login_without_tty_or_command(configured, runner):
    r = invoke(runner, "auth", "login", "--email", EMAIL)
    assert r.exit_code == 3
    assert "--password-command" in r.output


def test_login_failing_password_command(configured, runner):
    r = invoke(
        runner, "auth", "login", "--email", EMAIL, "--password-command", "exit 7"
    )
    assert r.exit_code == 3 and "exit 7" in r.output


def test_status_not_logged_in(configured, runner):
    r = invoke(runner, "auth", "status")
    assert r.exit_code == 3 and "not logged in" in r.output


def test_expired_token_relogin_with_password_command(logged_in, runner):
    tok = StoredToken.load("t")
    tok.token, tok.expires = make_jwt(time.time() - 5), time.time() - 5
    tok.save("t")
    logins = logged_in.logins
    r = invoke(runner, "collections", "--submittable", "--json")
    assert r.exit_code == 0, r.output
    assert logged_in.logins == logins + 1
    assert StoredToken.load("t").expires > time.time()


def test_expired_token_without_password_command(logged_in, runner):
    invoke(
        runner,
        "auth",
        "login",
        "--forget-password-command",
        "--password-command",
        PW_CMD,
    )  # still logs in
    from dspace_cli.config import Config

    cfg = Config.load()
    cfg.profiles["t"].password_command = None
    cfg.save()
    tok = StoredToken.load("t")
    tok.token, tok.expires = make_jwt(time.time() - 5), time.time() - 5
    tok.save("t")
    r = invoke(runner, "collections", "--submittable")
    assert r.exit_code == 3
    assert "expired" in r.output and "dspace-cli auth login" in r.output


def test_logout(logged_in, runner):
    r = invoke(runner, "auth", "logout")
    assert r.exit_code == 0
    assert StoredToken.load("t") is None
    assert not logged_in.tokens


def test_collections_tree_and_json(configured, runner):
    r = invoke(runner, "collections")
    assert r.exit_code == 0
    assert "Publikacje pracowników" in r.output and "123456789/7" in r.output
    data = json.loads(invoke(runner, "collections", "--json").output)
    assert [c["handle"] for c in data[0]["collections"]] == [
        "123456789/7",
        "123456789/8",
    ]


def test_item_show_and_search(configured, runner):
    r = invoke(runner, "item", "show", "123456789/42")
    assert r.exit_code == 0, r.output
    assert "Fire safety" in r.output and "paper.pdf" in r.output
    data = json.loads(invoke(runner, "items", "show", "123456789/42", "--json").output)
    assert data["metadata"]["dc.contributor.author"][0]["value"] == "Kowalski, Jan"
    assert data["bundles"][0]["bitstreams"][0]["name"] == "paper.pdf"
    found = json.loads(invoke(runner, "items", "search", "fire", "--json").output)
    assert found["total"] == 1 and found["items"][0]["handle"] == "123456789/42"
    r = invoke(runner, "item", "show", "123456789/7")
    assert r.exit_code == 4


def test_import_cli(logged_in, runner, tmp_path):
    (tmp_path / "paper.pdf").write_bytes(b"%PDF-1.7")
    recs = [
        {
            "dc.title": "A",
            "dc.date.issued": "2024",
            "file": "paper.pdf",
            "collection": "123456789/7",
        },
        {
            "dc.title": "B",
            "dc.date.issued": "2024",
            "file": "missing.pdf",
            "collection": "123456789/7",
        },
    ]
    path = tmp_path / "records.json"
    path.write_text(json.dumps(recs))
    r = invoke(runner, "import", str(path), "--dry-run")
    assert r.exit_code == 1
    assert "valid: 1" in r.output and "invalid: 1" in r.output
    assert not (tmp_path / "records.import-log.jsonl").exists()
    r = invoke(runner, "import", str(path), "--files-dir", str(tmp_path), "--workspace")
    assert r.exit_code == 1
    assert "workspace: 1" in r.output
    log = tmp_path / "records.import-log.jsonl"
    assert log.exists()
    recs.pop()
    path.write_text(json.dumps(recs))
    r = invoke(runner, "import", str(path))
    assert r.exit_code == 0 and "skipped: 1" in r.output
