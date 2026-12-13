import time

import httpx
import pytest
import respx
from fake_dspace import COLL, EMAIL, PASSWORD, REST, make_jwt

from dspace_cli.client import DSpaceClient, discover_rest, jwt_expiry, parse_object_id
from dspace_cli.errors import AuthRequired, DSpaceError, NotFound, UsageError


def test_parse_object_id():
    u = "c197ca47-2191-4559-a18e-d2ad0e732be1"
    assert parse_object_id(u.upper()) == ("uuid", u)
    assert parse_object_id("123456789/7") == ("handle", "123456789/7")
    assert parse_object_id("hdl:123456789/7") == ("handle", "123456789/7")
    assert parse_object_id("https://repo.test/handle/123456789/7") == (
        "handle",
        "123456789/7",
    )
    assert parse_object_id("https://hdl.handle.net/20.500.1/7") == (
        "handle",
        "20.500.1/7",
    )
    assert parse_object_id(f"https://repo.test/entities/publication/{u}") == ("uuid", u)
    with pytest.raises(UsageError):
        parse_object_id("hello")


def test_jwt_expiry():
    assert jwt_expiry(make_jwt(1234567890)) == 1234567890
    assert jwt_expiry("garbage") is None


def test_discover_rest(fake):
    assert discover_rest("https://repo.test/") == REST
    assert discover_rest("https://repo.test/server") == REST
    assert discover_rest(REST) == REST


def test_discover_rest_not_dspace():
    with respx.mock() as router:
        router.get(url__startswith="https://nope.test").respond(404, text="no")
        with pytest.raises(DSpaceError, match="no DSpace REST API"):
            discover_rest("https://nope.test")


def test_login_xsrf_dance(fake):
    saved = []
    with DSpaceClient(REST, on_token=lambda t, e: saved.append((t, e))) as c:
        token = c.login(EMAIL, PASSWORD)
        assert token in fake.tokens
        assert saved and saved[0][0] == token and saved[0][1] > time.time()
        assert c.status()["authenticated"] is True
    # the XSRF token came from GET authn/status before the POST
    assert fake.calls[:2] == [("GET", "/authn/status"), ("POST", "/authn/login")]


def test_login_wrong_password(fake):
    with DSpaceClient(REST) as c, pytest.raises(AuthRequired, match="refused"):
        c.login(EMAIL, "wrong")


def test_csrf_retry(fake):
    with DSpaceClient(REST) as c:
        c.login(EMAIL, PASSWORD)
        c._xsrf = "stale"
        ws = c.post_json(
            "submission/workspaceitems", {}, params={"owningCollection": COLL}
        )
        assert ws["id"] == 100
    methods = [m for m, p in fake.calls if p == "/submission/workspaceitems"]
    assert methods == ["POST", "POST"]  # 403 (CSRF) then the retry


def test_renew_when_close_to_expiry(fake):
    fake.token_ttl = 300  # less than RENEW_BEFORE
    with DSpaceClient(REST) as c:
        c.login(EMAIL, PASSWORD)
        c.get("core/collections/search/findSubmitAuthorized")
    assert fake.renewals == 1


def test_expired_without_relogin(fake):
    token = make_jwt(time.time() - 10)
    with DSpaceClient(REST, token) as c, pytest.raises(AuthRequired, match="expired"):
        c.get("core/collections/search/findSubmitAuthorized")


def test_expired_with_relogin(fake):
    token = make_jwt(time.time() - 10)

    def relogin(client):
        return client.login(EMAIL, PASSWORD)

    with DSpaceClient(REST, token, relogin=relogin) as c:
        data = c.get("core/collections/search/findSubmitAuthorized")
        assert data["page"]["totalElements"] == 2
    assert fake.logins == 1


def test_401_triggers_relogin_once(fake):
    # A token DSpace no longer knows (e.g. after a server restart / logout).
    token = make_jwt(time.time() + 3600)

    def relogin(client):
        return client.login(EMAIL, PASSWORD)

    with DSpaceClient(REST, token, relogin=relogin) as c:
        c.get("core/collections/search/findSubmitAuthorized")
    assert fake.logins == 1


def test_resolve(fake):
    with DSpaceClient(REST) as c:
        assert c.resolve("123456789/7") == COLL
        assert c.resolve(COLL) == COLL
        with pytest.raises(NotFound, match="handle 123456789/0 not found"):
            c.resolve("123456789/0")


def test_refuses_foreign_links(fake):
    with DSpaceClient(REST) as c, pytest.raises(DSpaceError, match="outside"):
        c.get("https://evil.test/server/api/core/items")


def test_network_error_is_clean():
    with respx.mock() as router:
        router.get(url__startswith=REST).mock(side_effect=httpx.ConnectError("refused"))
        with DSpaceClient(REST) as c, pytest.raises(DSpaceError, match="refused"):
            c.get("core/items")
