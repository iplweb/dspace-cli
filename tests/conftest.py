import pytest
import respx
from fake_dspace import FakeDSpace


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
