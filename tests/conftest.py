import pytest
import respx
from click.testing import CliRunner
from fake_dspace import EMAIL, PASSWORD, FakeDSpace

from dspace_cli.cli import cli

PW_CMD = 'printf "%s\\n" "$DSPACE_CLI_TEST_PW"'


def invoke(runner, *args, **kw):
    return runner.invoke(cli, list(args), catch_exceptions=False, **kw)


@pytest.fixture(autouse=True)
def config_dir(tmp_path, monkeypatch):
    d = tmp_path / "config"
    monkeypatch.setenv("DSPACE_CLI_CONFIG_DIR", str(d))
    monkeypatch.delenv("DSPACE_CLI_PROFILE", raising=False)
    return d


@pytest.fixture
def fake():
    dspace = FakeDSpace()
    with respx.mock(assert_all_called=False) as router:
        dspace.install(router)
        yield dspace


@pytest.fixture(autouse=True)
def password_env(monkeypatch):
    monkeypatch.setenv("DSPACE_CLI_TEST_PW", PASSWORD)


@pytest.fixture
def runner():
    return CliRunner()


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
