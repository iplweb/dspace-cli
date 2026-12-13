"""DSpace REST client: authentication (XSRF + JWT), token renewal, requests.

DSpace 7-10 protect every modifying request (POST, PUT, PATCH, DELETE, also
the login itself) with an XSRF token: the server sends it in the
``DSPACE-XSRF-TOKEN`` response header (and sets the ``DSPACE-XSRF-COOKIE``
cookie); the client returns it in the ``X-XSRF-TOKEN`` header *and* the
cookie. The token changes, e.g. after a login, so the latest one seen in any
response is kept. When DSpace rejects it anyway (403 mentioning CSRF), the
request is repeated once with the token that 403 response carried.

Login: ``POST /api/authn/login`` with form fields ``user`` and ``password``;
the JWT comes back in the ``Authorization: Bearer …`` response header. It
expires after 30 minutes by default (``jwt.login.token.expiration``); a valid
token is exchanged for a fresh one by ``POST /api/authn/login`` with the token
itself and no credentials (what dspace-angular does).
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import time
from collections.abc import Callable, Iterator
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from . import __version__
from .errors import AccessDenied, AuthRequired, DSpaceError, NotFound, UsageError

XSRF_HEADER = "DSPACE-XSRF-TOKEN"
XSRF_COOKIE = "DSPACE-XSRF-COOKIE"
USER_AGENT = f"dspace-cli/{__version__} (+https://github.com/iplweb/dspace-cli)"
# Renew the token when less than this many seconds of it are left.
RENEW_BEFORE = 10 * 60
# Treat a token as expired this many seconds before its "exp".
EXPIRY_MARGIN = 30

UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE
)
HANDLE_RE = re.compile(r"^\d[\w.]*/[\w.-]+$")


def jwt_expiry(token: str) -> float | None:
    """The "exp" claim of a JWT (not verified: DSpace has just issued it)."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except (IndexError, ValueError, binascii.Error):
        return None
    exp = claims.get("exp") if isinstance(claims, dict) else None
    return float(exp) if isinstance(exp, int | float) else None


def parse_object_id(value: str) -> tuple[str, str]:
    """("uuid", uuid) or ("handle", handle) from a UUID, handle or URL."""
    value = value.strip()
    if UUID_RE.fullmatch(value):
        return "uuid", value.lower()
    for prefix in ("hdl:", "info:hdl/"):
        if value.startswith(prefix):
            value = value[len(prefix) :]
    if value.startswith(("http://", "https://")):
        path = urlparse(value).path
        m = re.search(r"/handle/(\d[\w.]*/[\w.-]+)", path)
        if m:
            return "handle", m.group(1)
        if urlparse(value).netloc.endswith("handle.net"):
            return "handle", path.strip("/")
        uuids = UUID_RE.findall(path)
        if uuids:
            return "uuid", uuids[-1].lower()
        raise UsageError(f"cannot find a handle or UUID in {value!r}")
    if HANDLE_RE.match(value):
        return "handle", value
    raise UsageError(f"{value!r} is not a UUID, a handle (e.g. 123456789/42) or a URL")


def discover_rest(url: str, transport: httpx.BaseTransport | None = None) -> str:
    """REST API root ("…/server/api") of a repository given by any of its URLs."""
    url = url.strip().rstrip("/")
    if not url.startswith(("http://", "https://")):
        raise UsageError(f"{url!r} is not an http(s) URL")
    candidates = (
        [url]
        if url.endswith("/api")
        else [url + "/api"]
        if url.endswith("/server")
        else [url + "/server/api", url + "/api"]
    )
    tried = []
    with httpx.Client(
        transport=transport,
        timeout=30,
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    ) as http:
        for cand in candidates:
            try:
                resp = http.get(cand)
            except httpx.HTTPError as exc:
                tried.append(f"{cand}: {exc}")
                continue
            info = _json(resp)
            if resp.status_code == 200 and isinstance(info, dict):
                if "dspaceVersion" in info or "dspaceServer" in info:
                    return cand
            tried.append(f"{cand}: HTTP {resp.status_code}, not a DSpace REST root")
    raise DSpaceError(
        "no DSpace REST API found: " + "; ".join(tried),
        hint="give the repository URL (https://repo.example.org) or its REST root "
        "(https://repo.example.org/server/api)",
    )


def _json(resp: httpx.Response) -> Any:
    if not resp.content:
        return None
    try:
        return resp.json()
    except ValueError:
        return None


class DSpaceClient:
    """Synchronous client of one DSpace REST API, for one user.

    ``token``: the JWT to send (None: anonymous). ``on_token(token, expires)``
    is called whenever a new token is obtained (login, renewal), to store it.
    ``relogin()`` returns a fresh token by logging in again (e.g. with a
    password command), or is None: an expired token then raises AuthRequired.
    """

    def __init__(
        self,
        rest_url: str,
        token: str | None = None,
        *,
        on_token: Callable[[str, float | None], None] | None = None,
        relogin: Callable[[DSpaceClient], str] | None = None,
        timeout: float = 60.0,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.rest = rest_url.rstrip("/")
        self.token = token
        self.expires = jwt_expiry(token) if token else None
        self.on_token = on_token
        self.relogin = relogin
        self.clock = clock
        self._xsrf: str | None = None
        # No cookie jar: the XSRF cookie is sent explicitly with its header, so
        # that the two always match.
        self.http = httpx.Client(
            transport=transport,
            timeout=timeout,
            follow_redirects=False,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=[])),
        )

    def close(self) -> None:
        self.http.close()

    def __enter__(self) -> DSpaceClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # --- URLs -----------------------------------------------------------------

    def url(self, path: str) -> str:
        if path.startswith(("http://", "https://")):
            # Links from DSpace responses: only ever send the token to this API.
            if not (path == self.rest or path.startswith(self.rest + "/")):
                raise DSpaceError(
                    f"refusing to follow a link outside {self.rest}: {path}"
                )
            return path
        return f"{self.rest}/{path.lstrip('/')}"

    @property
    def server_url(self) -> str:
        """The REST root without "/api" (as it appears in DSpace's links)."""
        return self.rest.removesuffix("/api")

    # --- Tokens ---------------------------------------------------------------

    def _set_token(self, token: str) -> None:
        self.token = token
        self.expires = jwt_expiry(token)
        if self.on_token:
            self.on_token(token, self.expires)

    def _remember_xsrf(self, resp: httpx.Response) -> None:
        xsrf = resp.headers.get(XSRF_HEADER)
        if xsrf:
            self._xsrf = xsrf

    def _xsrf_token(self) -> str:
        if not self._xsrf:
            resp = self.http.get(self.url("authn/status"), headers=self._auth_headers())
            self._remember_xsrf(resp)
            if not self._xsrf:
                raise DSpaceError(
                    f"DSpace did not send an XSRF token ({XSRF_HEADER})",
                    resp.status_code,
                )
        return self._xsrf  # type: ignore[return-value]

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    def _write_headers(self) -> dict[str, str]:
        xsrf = self._xsrf_token()
        return {"X-XSRF-TOKEN": xsrf, "Cookie": f"{XSRF_COOKIE}={xsrf}"}

    def _post_login(self, data: dict[str, str] | None) -> str:
        headers = self._write_headers()
        if data is None:
            headers.update(self._auth_headers())
        resp = self.http.post(self.url("authn/login"), headers=headers, data=data)
        self._remember_xsrf(resp)
        if resp.status_code == 403 and _is_csrf_error(resp):
            headers = self._write_headers()
            if data is None:
                headers.update(self._auth_headers())
            resp = self.http.post(self.url("authn/login"), headers=headers, data=data)
            self._remember_xsrf(resp)
        if resp.status_code == 401:
            raise AuthRequired(
                "DSpace refused the login"
                + (" (wrong e-mail or password?)" if data else " (session expired)")
            )
        if resp.status_code != 200:
            raise _error(resp, "login")
        auth = resp.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            raise DSpaceError("DSpace login returned no token", resp.status_code)
        return auth.removeprefix("Bearer ").strip()

    def login(self, email: str, password: str) -> str:
        """Password login. Stores and returns the new token."""
        self.token = None
        token = self._post_login({"user": email, "password": password})
        self._set_token(token)
        return token

    def renew(self) -> str:
        """Exchange the current (still valid) token for one with a fresh expiry."""
        if not self.token:
            raise AuthRequired("not logged in")
        token = self._post_login(None)
        self._set_token(token)
        return token

    def logout(self) -> None:
        if not self.token:
            return
        headers = {**self._write_headers(), **self._auth_headers()}
        resp = self.http.post(self.url("authn/logout"), headers=headers)
        self._remember_xsrf(resp)
        if resp.status_code not in (200, 204, 401):
            raise _error(resp, "logout")
        self.token = None
        self.expires = None

    def seconds_left(self) -> float | None:
        if not self.token or self.expires is None:
            return None
        return self.expires - self.clock()

    def _do_relogin(self, reason: str) -> None:
        if self.relogin is None:
            raise AuthRequired(
                reason, hint="dspace-cli auth login (or configure --password-command)"
            )
        self.token = None
        token = self.relogin(self)
        if token != self.token:
            self._set_token(token)

    def ensure_token(self) -> None:
        """Renew a token about to expire; log in again (if possible) when expired."""
        left = self.seconds_left()
        if left is None:
            return
        if left <= EXPIRY_MARGIN:
            self._do_relogin("the DSpace session has expired")
        elif left < RENEW_BEFORE:
            try:
                self.renew()
            except AuthRequired:
                self._do_relogin("the DSpace session has expired")

    # --- Requests ---------------------------------------------------------------

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Any = None,
        json_body: Any = None,
        content: bytes | str | None = None,
        content_type: str | None = None,
        files: dict[str, Any] | None = None,
        timeout: float | None = None,
        allow_redirect: bool = False,
    ) -> httpx.Response:
        self.ensure_token()
        write = method.upper() != "GET"
        if json_body is not None:
            content = json.dumps(json_body)
            content_type = content_type or "application/json"
        relogged = False
        csrf_retry = False
        while True:
            headers = self._auth_headers()
            if write:
                headers.update(self._write_headers())
            if content_type:
                headers["Content-Type"] = content_type
            kwargs: dict[str, Any] = {"params": params, "headers": headers}
            if content is not None:
                kwargs["content"] = content
            if files is not None:
                kwargs["files"] = files
            if timeout is not None:
                kwargs["timeout"] = timeout
            try:
                resp = self.http.request(method, self.url(path), **kwargs)
            except httpx.TimeoutException as exc:
                raise DSpaceError(
                    f"{method} {path}: DSpace did not answer in time"
                ) from exc
            except httpx.HTTPError as exc:
                raise DSpaceError(f"{method} {path}: {exc}") from exc
            self._remember_xsrf(resp)
            if (
                write
                and resp.status_code == 403
                and not csrf_retry
                and _is_csrf_error(resp)
            ):
                csrf_retry = True
                continue
            if resp.status_code == 401 and self.token and not relogged:
                relogged = True
                self._do_relogin("DSpace no longer accepts the stored session")
                continue
            if allow_redirect and resp.status_code in (301, 302, 303, 307, 308):
                return resp
            if resp.status_code >= 400:
                raise _error(resp, f"{method} {path}", logged_in=bool(self.token))
            return resp

    def get(self, path: str, params: Any = None) -> Any:
        return _json(self.request("GET", path, params=params))

    def post_json(self, path: str, body: Any = None, params: Any = None) -> Any:
        resp = self.request("POST", path, params=params, json_body=body or {})
        return _json(resp)

    def patch(self, path: str, ops: list[dict[str, Any]], params: Any = None) -> Any:
        resp = self.request(
            "PATCH",
            path,
            params=params,
            content=json.dumps(ops),
            content_type="application/json-patch+json",
        )
        return _json(resp)

    def post_uri_list(self, path: str, uris: list[str], params: Any = None) -> Any:
        resp = self.request(
            "POST",
            path,
            params=params,
            content="\n".join(uris),
            content_type="text/uri-list",
        )
        return _json(resp)

    def post_file(
        self, path: str, name: str, data: bytes, mimetype: str, params: Any = None
    ) -> Any:
        resp = self.request(
            "POST",
            path,
            params=params,
            files={"file": (name, data, mimetype)},
            timeout=max(600.0, len(data) / 100_000),
        )
        return _json(resp)

    # --- Helpers -------------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        """authn/status with the EPerson embedded."""
        return self.get("authn/status", {"embed": "eperson"}) or {}

    def resolve(self, value: str) -> str:
        """UUID of an object given as a UUID, handle or URL."""
        kind, ident = parse_object_id(value)
        if kind == "uuid":
            return ident
        try:
            resp = self.request(
                "GET", "pid/find", params={"id": ident}, allow_redirect=True
            )
        except NotFound:
            raise NotFound(f"handle {ident} not found", 404) from None
        location = resp.headers.get("Location", "")
        if not location and resp.status_code == 200:
            uuid = (_json(resp) or {}).get("uuid")
            if uuid:
                return uuid
        found = UUID_RE.findall(urlparse(location).path)
        if not found:
            raise NotFound(f"handle {ident} not found", 404)
        return found[-1].lower()

    def paginate(
        self, path: str, key: str, params: dict[str, Any] | None = None, size: int = 100
    ) -> Iterator[dict[str, Any]]:
        """All objects of a paged list (``_embedded[key]``), page by page."""
        page = 0
        while True:
            data = self.get(path, {**(params or {}), "page": page, "size": size}) or {}
            yield from (data.get("_embedded") or {}).get(key, [])
            info = data.get("page") or {}
            total_pages = info.get("totalPages")
            page += 1
            if total_pages is None or page >= total_pages:
                return

    def ui_link(self, href: str | None) -> str | None:
        return urljoin(self.server_url + "/", href) if href else None


def _is_csrf_error(resp: httpx.Response) -> bool:
    body = _json(resp)
    message = body.get("message", "") if isinstance(body, dict) else resp.text
    return "csrf" in str(message).lower()


def _error(resp: httpx.Response, what: str, logged_in: bool = True) -> DSpaceError:
    body = _json(resp)
    detail = ""
    if isinstance(body, dict):
        detail = str(body.get("message") or body.get("error") or "")
    status = resp.status_code
    if status == 401:
        if logged_in:
            return AuthRequired(f"{what}: DSpace does not accept the session")
        return AuthRequired(f"{what}: login required", hint="dspace-cli auth login")
    if status == 403:
        return AccessDenied(
            f"{what}: access denied by DSpace" + (f" ({detail})" if detail else ""),
            status,
            body=body,
        )
    if status == 404:
        return NotFound(f"{what}: not found", status, body=body)
    msg = f"{what}: HTTP {status}" + (f": {detail}" if detail else "")
    return DSpaceError(msg, status, body=body)
