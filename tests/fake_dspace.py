"""A small in-memory DSpace REST API for respx: enough of DSpace 10 for the tests.

It checks what the real one checks for the client: the XSRF token in the
header and the cookie on every modifying request, the bearer token, the shape
of the submission PATCH operations.
"""

from __future__ import annotations

import base64
import json
import re
import time
import uuid as uuidlib
from typing import Any
from urllib.parse import parse_qs

import httpx

HOST = "https://repo.test"
REST = f"{HOST}/server/api"
EMAIL = "jan@example.org"
PASSWORD = "s3cret"

COLL = "c197ca47-2191-4559-a18e-d2ad0e732be1"
COLL2 = "b5b49df1-2e55-482c-b4d8-93762f538b1e"
COMM = "8806e242-66a6-4476-81b9-f8fa25b75dc6"
SITE = "5f1c0d7e-3b39-4f5e-9b8e-2a4c6d8e0f11"


def make_jwt(exp: float) -> str:
    def enc(obj: Any) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    claims = {"eid": "u1", "exp": int(exp), "n": uuidlib.uuid4().hex}
    return f"{enc({'alg': 'HS256'})}.{enc(claims)}.sig"


def field(
    name,
    label,
    *,
    required=False,
    repeatable=False,
    input_type="onebox",
    metadata=None,
    vocab=None,
    closed=False,
    type_bind=None,
):
    names = metadata or [name]
    return {
        "input": {"type": input_type, "regex": None},
        "label": label,
        "mandatory": required,
        "repeatable": repeatable,
        "typeBind": type_bind or [],
        "selectableMetadata": [
            {
                "metadata": n,
                "label": None,
                "closed": closed,
                "controlledVocabulary": vocab,
            }
            for n in names
        ],
    }


FORMS = {
    "traditionalpageone": {
        "id": "traditionalpageone",
        "rows": [
            {
                "fields": [
                    field(
                        "dc.contributor.author",
                        "Author",
                        repeatable=True,
                        input_type="name",
                    )
                ]
            },
            {"fields": [field("dc.title", "Title", required=True)]},
            {
                "fields": [
                    field(
                        "dc.date.issued",
                        "Date of issue",
                        required=True,
                        input_type="date",
                    )
                ]
            },
            {"fields": [field("dc.publisher", "Publisher")]},
            {
                "fields": [
                    field(
                        "dc.identifier",
                        "Identifiers",
                        repeatable=True,
                        input_type="qualdrop_value",
                        metadata=[
                            "dc.identifier.isbn",
                            "dc.identifier.doi",
                            "dc.identifier.uri",
                        ],
                    )
                ]
            },
            {"fields": [field("dc.relation.ispartof", "Journal")]},
            {
                "fields": [
                    field(
                        "dc.type",
                        "Type",
                        input_type="dropdown",
                        vocab="common_types",
                        closed=True,
                    )
                ]
            },
            {
                "fields": [
                    field(
                        "dc.language.iso",
                        "Language",
                        input_type="dropdown",
                        vocab="common_iso_languages",
                        closed=True,
                    )
                ]
            },
            {
                "fields": [
                    field(
                        "dc.identifier.citation", "Citation", type_bind=["Book chapter"]
                    )
                ]
            },
        ],
    },
    "traditionalpagetwo": {
        "id": "traditionalpagetwo",
        "rows": [
            {
                "fields": [
                    field("dc.subject", "Keywords", repeatable=True, input_type="tag")
                ]
            },
            {
                "fields": [
                    field("dc.description.abstract", "Abstract", input_type="textarea")
                ]
            },
        ],
    },
}

DEFAULT_LICENSE = "NOTICE: by submitting you grant the repository a licence."

VOCABS = {
    "common_iso_languages": [("English", "en"), ("Polish", "pl"), ("German", "de_DE")],
    "common_types": [("Article", "Article"), ("Book chapter", "Book chapter")],
}

SECTIONS = [
    {"id": "collection", "sectionType": "collection", "mandatory": False},
    {"id": "traditionalpageone", "sectionType": "submission-form", "mandatory": True},
    {"id": "traditionalpagetwo", "sectionType": "submission-form", "mandatory": True},
    {"id": "upload", "sectionType": "upload", "mandatory": True},
    {"id": "license", "sectionType": "license", "mandatory": True},
]


def page(key: str, objs: list[Any]) -> dict[str, Any]:
    return {
        "_embedded": {key: objs},
        "page": {
            "number": 0,
            "size": 100,
            "totalElements": len(objs),
            "totalPages": 1 if objs else 0,
        },
    }


class FakeDSpace:
    def __init__(self, workflow: bool = True, token_ttl: float = 1800):
        self.workflow = workflow
        self.token_ttl = token_ttl
        self.xsrf_n = 0
        self.xsrf = None
        self.tokens: set[str] = set()
        self.ws: dict[int, dict[str, Any]] = {}
        self.items: dict[str, dict[str, Any]] = {}
        self.next_ws = 100
        self.calls: list[tuple[str, str]] = []
        self.logins = 0
        self.renewals = 0
        self.fail_upload = 0
        self.submit_authorized = {COLL, COLL2}
        # Collection uuid -> its own licence text (others: DEFAULT_LICENSE).
        self.licenses: dict[str, str] = {}
        self.default_license = DEFAULT_LICENSE
        # Collections whose submission has no licence step.
        self.no_license_step: set[str] = set()
        # The Site object: field -> [{"value", "language"}], and the fields of
        # the metadata registry (dspace-iplweb's dspace.cms.* included).
        self.site_metadata: dict[str, list[dict[str, Any]]] = {}
        self.registry = {
            "dc.title",
            "dc.rights",
            "dspace.cms.news",
            "dspace.cms.footer",
            "dspace.cms.footer-bottom",
            "dspace.cms.home-header",
            "dspace.cms.home-news",
            "dspace.cms.privacy-statement",
            "dspace.cms.deposit-license",
            "dspace.cms.robots",
        }
        self.site_admin = True
        self.site_patches: list[list[dict[str, Any]]] = []
        # PATCH operations on workspace items' upload sections.
        self.upload_patches: list[dict[str, Any]] = []

    # --- plumbing -----------------------------------------------------------

    def _new_xsrf(self) -> str:
        self.xsrf_n += 1
        self.xsrf = f"xsrf-{self.xsrf_n}"
        return self.xsrf

    def _resp(
        self, status: int, body: Any = None, headers=None, xsrf=False
    ) -> httpx.Response:
        headers = dict(headers or {})
        if xsrf:
            headers["DSPACE-XSRF-TOKEN"] = self._new_xsrf()
        if body is None:
            return httpx.Response(status, headers=headers)
        return httpx.Response(status, json=body, headers=headers)

    def _bearer(self, request: httpx.Request) -> str | None:
        auth = request.headers.get("Authorization", "")
        return auth.removeprefix("Bearer ") if auth.startswith("Bearer ") else None

    def _authed(self, request: httpx.Request) -> bool:
        tok = self._bearer(request)
        if not tok or tok not in self.tokens:
            return False
        payload = tok.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))["exp"] > time.time()

    def _csrf_ok(self, request: httpx.Request) -> bool:
        header = request.headers.get("X-XSRF-TOKEN")
        cookie = request.headers.get("Cookie", "")
        m = re.search(r"DSPACE-XSRF-COOKIE=([^;]+)", cookie)
        return bool(header) and m is not None and m.group(1) == header == self.xsrf

    def install(self, router) -> None:
        router.route(host="repo.test").mock(side_effect=self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/server/api").rstrip("/") or "/"
        method = request.method
        self.calls.append((method, path))
        q = {k: v for k, v in request.url.params.multi_items()}
        if method != "GET":
            if not self._csrf_ok(request):
                return self._resp(403, {"message": "Invalid CSRF token"}, xsrf=True)
        if path == "/":
            return self._resp(
                200,
                {
                    "dspaceVersion": "DSpace 10.1",
                    "dspaceUI": HOST,
                    "dspaceServer": f"{HOST}/server",
                },
            )
        if path == "/authn/status":
            ok = self._authed(request)
            body = {
                "authenticated": ok,
                "authenticationMethod": "password" if ok else None,
            }
            if ok:
                body["_embedded"] = {
                    "eperson": {"uuid": "u1", "email": EMAIL, "name": "Jan Kowalski"}
                }
            # Like DSpace: a new XSRF token for a request without the cookie.
            return self._resp(200, body, xsrf="Cookie" not in request.headers)
        if path == "/authn/login":
            form = parse_qs(request.content.decode())
            if form:
                if form.get("user") != [EMAIL] or form.get("password") != [PASSWORD]:
                    return self._resp(401, {"message": "Authentication failed"})
                self.logins += 1
            else:
                if not self._authed(request):
                    return self._resp(401, {"message": "Authentication failed"})
                self.renewals += 1
            tok = make_jwt(time.time() + self.token_ttl)
            self.tokens.add(tok)
            return self._resp(200, None, {"Authorization": f"Bearer {tok}"}, xsrf=True)
        if path == "/authn/logout":
            self.tokens.discard(self._bearer(request) or "")
            return self._resp(204)
        if path == "/pid/find":
            target = {
                "123456789/7": f"{REST}/core/collections/{COLL}",
                "123456789/8": f"{REST}/core/collections/{COLL2}",
                "123456789/42": f"{REST}/core/items/i-42",
            }.get(q.get("id"))
            if not target:
                return self._resp(404, {"message": "not found"})
            if target.endswith("i-42"):
                target = f"{REST}/core/items/{self._item42()}"
            return self._resp(302, None, {"Location": target})
        if path == "/core/communities/search/top":
            return self._resp(
                200,
                page(
                    "communities",
                    [
                        {
                            "uuid": COMM,
                            "name": "Publikacje pracowników",
                            "handle": "123456789/6",
                            "type": "community",
                        }
                    ],
                ),
            )
        if path == f"/core/communities/{COMM}/subcommunities":
            return self._resp(200, page("subcommunities", []))
        if path == f"/core/communities/{COMM}/collections":
            return self._resp(
                200, page("collections", [self._coll(COLL), self._coll(COLL2)])
            )
        if path == "/core/sites":
            return self._resp(200, page("sites", [self._site()]))
        if path == f"/core/sites/{SITE}":
            if method == "PATCH":
                if not self._authed(request):
                    return self._resp(401, {"message": "Authentication is required"})
                if not self.site_admin:
                    return self._resp(403, {"message": "Access is denied"})
                return self._patch_site(json.loads(request.content))
            return self._resp(200, self._site(q.get("projection")))
        if path == "/core/metadatafields/search/byFieldName":
            name = q.get("exactName")
            found = [{"id": 1, "element": name}] if name in self.registry else []
            return self._resp(200, page("metadatafields", found))
        m = re.fullmatch(r"/core/collections/([0-9a-f-]{36})/license", path)
        if m:
            if m.group(1) not in (COLL, COLL2):
                return self._resp(404, {"message": "not found"})
            own = self.licenses.get(m.group(1))
            text = own if own is not None else self.default_license
            return self._resp(200, {"custom": own is not None, "text": text})
        m = re.fullmatch(r"/core/collections/([0-9a-f-]{36})", path)
        if m:
            if m.group(1) not in (COLL, COLL2):
                return self._resp(404, {"message": "not found"})
            return self._resp(200, self._coll(m.group(1)))
        if path == "/core/collections/search/findSubmitAuthorized":
            if not self._authed(request):
                return self._resp(401, {"message": "login"})
            return self._resp(
                200,
                page(
                    "collections",
                    [self._coll(c) for c in sorted(self.submit_authorized)],
                ),
            )
        if path.startswith("/config/") and not self._authed(request):
            return self._resp(401, {"message": "Authentication is required"})
        if path == "/config/submissiondefinitions/search/findByCollection":
            sections = [
                {
                    **s,
                    "_links": {
                        "config": {"href": f"{REST}/config/submissionforms/{s['id']}"}
                    },
                }
                for s in SECTIONS
                if not (
                    s["sectionType"] == "license"
                    and q.get("uuid") in self.no_license_step
                )
            ]
            return self._resp(
                200,
                {
                    "id": "traditional",
                    "name": "traditional",
                    "_embedded": {"sections": page("sections", sections)},
                },
            )
        m = re.fullmatch(r"/config/submissionforms/(\w+)", path)
        if m:
            return self._resp(200, FORMS[m.group(1)])
        m = re.fullmatch(r"/submission/vocabularies/(\w+)/entries", path)
        if m:
            entries = [{"display": d, "value": v} for d, v in VOCABS[m.group(1)]]
            return self._resp(200, page("entries", entries))
        m = re.match(r"/core/items/([0-9a-f-]{36})", path)
        public = (
            method == "GET"
            and m is not None
            and (m.group(1) not in self.items or self.items[m.group(1)]["inArchive"])
        )
        if (
            path.startswith(("/submission", "/workflow", "/core/items"))
            and not public
            and not (self._authed(request))
        ):
            return self._resp(401, {"message": "Authentication is required"})
        if path == "/submission/workspaceitems" and method == "POST":
            return self._create_ws(q)
        m = re.fullmatch(r"/submission/workspaceitems/(\d+)", path)
        if m:
            ws = self.ws.get(int(m.group(1)))
            if ws is None:
                return self._resp(404, {"message": "not found"})
            if method == "GET":
                return self._resp(200, self._ws_json(ws))
            if method == "PATCH":
                return self._patch_ws(ws, json.loads(request.content))
            if method == "POST":
                return self._upload(ws, request)
        if path == "/workflow/workflowitems" and method == "POST":
            return self._deposit(request)
        m = re.fullmatch(r"/core/items/([0-9a-f-]{36})(/bundles)?", path)
        if m:
            item = self.items.get(m.group(1))
            if item is None:
                return self._resp(404, {"message": "not found"})
            if m.group(2):
                return self._resp(200, page("bundles", item.get("bundles", [])))
            if method == "PATCH":
                return self._patch_item(item, json.loads(request.content))
            return self._resp(200, {k: v for k, v in item.items() if k != "bundles"})
        if path == "/discover/search/objects":
            objs = [
                {
                    "_embedded": {
                        "indexableObject": {
                            k: v for k, v in it.items() if k != "bundles"
                        }
                    }
                }
                for it in self.items.values()
                if it["inArchive"]
            ]
            return self._resp(
                200,
                {
                    "_embedded": {
                        "searchResult": {
                            "_embedded": {"objects": objs},
                            "page": {
                                "totalElements": len(objs),
                                "totalPages": 1,
                                "number": 0,
                            },
                        }
                    }
                },
            )
        return self._resp(500, {"message": f"fake DSpace: no route {method} {path}"})

    # --- objects ------------------------------------------------------------

    def _site(self, projection: str | None = None) -> dict[str, Any]:
        md = {
            k: [
                {**v, "place": i, "authority": None, "confidence": -1}
                for i, v in enumerate(vals)
                # Without allLanguages DSpace leaves out values in other languages
                if projection == "allLanguages" or v.get("language") in (None, "en")
            ]
            for k, vals in self.site_metadata.items()
            if vals
        }
        return {"uuid": SITE, "name": "Repo", "type": "site", "metadata": md}

    def _patch_site(self, ops: list[dict[str, Any]]) -> httpx.Response:
        """DSpaceObjectMetadata{Add,Remove,Replace}Operation, on a copy."""
        self.site_patches.append(ops)
        md = {k: list(v) for k, v in self.site_metadata.items()}
        for op in ops:
            parts = op["path"].split("/")  # "", "metadata", field[, index]
            name = parts[2]
            index = parts[3] if len(parts) > 3 else None
            if name not in self.registry:
                return self._resp(422, {"message": f"Unknown field {name}"})
            vals = md.setdefault(name, [])
            if op["op"] == "add":
                v = op["value"]
                value = {"value": v["value"], "language": v.get("language")}
                # DSpace: "-" appends; anything else inserts at the front.
                if index == "-":
                    vals.append(value)
                else:
                    vals.insert(0, value)
            elif op["op"] == "remove":
                if index is None:
                    vals.clear()
                elif not (0 <= int(index) < len(vals)):
                    return self._resp(422, {"message": "no value at that index"})
                else:
                    del vals[int(index)]
            elif op["op"] == "replace":
                v = op["value"]
                if index is None:
                    # A whole field: DSpace 10 keeps a single value.
                    first = v[0] if isinstance(v, list) else v
                    vals[:] = [{"value": first["value"], "language": None}]
                elif not (0 <= int(index) < len(vals)):
                    return self._resp(422, {"message": "no value at that index"})
                else:
                    vals[int(index)] = {
                        "value": v["value"],
                        "language": v.get("language"),
                    }
            else:
                return self._resp(422, {"message": f"op {op['op']}"})
        self.site_metadata = md
        return self._resp(200, self._site("allLanguages"))

    def news_values(self) -> list[dict[str, Any]]:
        return [json.loads(v["value"]) for v in self.site_metadata["dspace.cms.news"]]

    def _coll(self, uuid: str) -> dict[str, Any]:
        name, handle = (
            ("Artykuły", "123456789/7")
            if uuid == COLL
            else ("Rozdziały", "123456789/8")
        )
        return {
            "uuid": uuid,
            "id": uuid,
            "name": name,
            "handle": handle,
            "type": "collection",
        }

    def _item42(self) -> str:
        for u, it in self.items.items():
            if it.get("handle") == "123456789/42":
                return u
        u = str(uuidlib.uuid4())
        self.items[u] = {
            "uuid": u,
            "id": u,
            "handle": "123456789/42",
            "name": "Fire safety",
            "inArchive": True,
            "withdrawn": False,
            "discoverable": True,
            "type": "item",
            "metadata": {
                "dc.title": [{"value": "Fire safety", "language": None, "place": 0}],
                "dc.contributor.author": [{"value": "Kowalski, Jan", "place": 0}],
                "dc.date.issued": [{"value": "2024", "place": 0}],
            },
            "bundles": [
                {
                    "name": "ORIGINAL",
                    "_embedded": {
                        "bitstreams": page(
                            "bitstreams",
                            [
                                {
                                    "uuid": "b1",
                                    "name": "paper.pdf",
                                    "sizeBytes": 1234,
                                    "checkSum": {"value": "abc"},
                                    "_links": {
                                        "content": {
                                            "href": f"{REST}/core/bitstreams/b1/content"
                                        }
                                    },
                                }
                            ],
                        )
                    },
                }
            ],
        }
        return u

    def _create_ws(self, q: dict[str, str]) -> httpx.Response:
        coll = q.get("owningCollection")
        if coll not in self.submit_authorized:
            return self._resp(422, {"message": "bad collection"})
        ws_id = self.next_ws
        self.next_ws += 1
        item_uuid = str(uuidlib.uuid4())
        self.items[item_uuid] = {
            "uuid": item_uuid,
            "id": item_uuid,
            "inArchive": False,
            "handle": None,
            "metadata": {},
            "type": "item",
            "name": None,
        }
        self.ws[ws_id] = {
            "id": ws_id,
            "collection": coll,
            "item": item_uuid,
            "sections": {
                "traditionalpageone": {},
                "traditionalpagetwo": {},
                "upload": {"files": []},
                "license": {"granted": False},
            },
        }
        if coll in self.no_license_step:
            del self.ws[ws_id]["sections"]["license"]
        return self._resp(201, self._ws_json(self.ws[ws_id]))

    def _errors(self, ws: dict[str, Any]) -> list[dict[str, Any]]:
        errors = []
        s = ws["sections"]
        for sec in ("traditionalpageone",):
            for f in ("dc.title", "dc.date.issued"):
                if not s[sec].get(f):
                    errors.append(
                        {
                            "message": "error.validation.required",
                            "paths": [f"/sections/{sec}/{f}"],
                        }
                    )
        if not s["upload"]["files"]:
            errors.append(
                {
                    "message": "error.validation.filerequired",
                    "paths": ["/sections/upload"],
                }
            )
        if "license" in s and not s["license"]["granted"]:
            errors.append(
                {
                    "message": "error.validation.license.notgranted",
                    "paths": ["/sections/license"],
                }
            )
        return errors

    def _ws_json(self, ws: dict[str, Any]) -> dict[str, Any]:
        item = self.items[ws["item"]]
        return {
            "id": ws["id"],
            "type": "workspaceitem",
            "sections": {**ws["sections"], "collection": ws["collection"]},
            "errors": self._errors(ws),
            "_embedded": {
                "item": {k: v for k, v in item.items() if k != "bundles"},
                "collection": self._coll(ws["collection"]),
            },
            "_links": {
                "self": {"href": f"{REST}/submission/workspaceitems/{ws['id']}"}
            },
        }

    def _patch_ws(
        self, ws: dict[str, Any], ops: list[dict[str, Any]]
    ) -> httpx.Response:
        for op in ops:
            parts = op["path"].strip("/").split("/")
            if parts[:1] != ["sections"]:
                return self._resp(422, {"message": f"bad path {op['path']}"})
            sec = parts[1]
            if sec == "license" and parts[2:] == ["granted"]:
                ws["sections"]["license"]["granted"] = op["value"] in (True, "true")
                continue
            if sec == "upload":
                err = self._patch_upload(ws["sections"]["upload"], op, parts[2:])
                if err:
                    return self._resp(422, {"message": err})
                continue
            fname = parts[2]
            section = ws["sections"].get(sec)
            known = {
                sm["metadata"]
                for r in FORMS.get(sec, {}).get("rows", [])
                for f in r["fields"]
                for sm in f["selectableMetadata"]
            }
            if section is None or fname not in known:
                return self._resp(422, {"message": f"Unprocessable: {op['path']}"})
            if op["op"] == "remove":
                if not section.get(fname):
                    return self._resp(422, {"message": "nothing to remove"})
                section.pop(fname)
            elif op["op"] == "add":
                if section.get(fname):
                    return self._resp(422, {"message": "add to a field with values"})
                assert isinstance(op["value"], list)
                section[fname] = [{**v, "place": i} for i, v in enumerate(op["value"])]
                self.items[ws["item"]]["metadata"][fname] = section[fname]
        return self._resp(200, self._ws_json(ws))

    def _patch_upload(
        self, upload: dict[str, Any], op: dict[str, Any], rest: list[str]
    ) -> str | None:
        """The upload section: a file's dc.description, the primary bitstream."""
        self.upload_patches.append(op)
        if op["op"] != "add":
            return f"unsupported op {op['op']} on {op['path']}"
        if rest == ["primary"]:
            if op["value"] not in {f["uuid"] for f in upload["files"]}:
                return f"no uploaded file {op['value']}"
            upload["primary"] = op["value"]
            return None
        if (
            len(rest) == 4
            and rest[0] == "files"
            and rest[1].isdigit()
            and rest[2] == "metadata"
            and int(rest[1]) < len(upload["files"])
        ):
            assert isinstance(op["value"], list)
            upload["files"][int(rest[1])]["metadata"][rest[3]] = op["value"]
            return None
        return f"Unprocessable: {op['path']}"

    def _upload(self, ws: dict[str, Any], request: httpx.Request) -> httpx.Response:
        if self.fail_upload:
            self.fail_upload -= 1
            return self._resp(500, {"message": "disk full"})
        body = request.content
        assert b'name="file"' in body
        m = re.search(rb'filename="([^"]+)"', body)
        ctype = re.search(rb"Content-Type: ([^\r\n]+)", body)
        content = body.split(b"\r\n\r\n", 1)[1].rsplit(b"\r\n--", 1)[0]
        import hashlib

        ws["sections"]["upload"]["files"].append(
            {
                "uuid": str(uuidlib.uuid4()),
                "metadata": {"dc.title": [{"value": m.group(1).decode()}]},
                "sizeBytes": len(content),
                "mimetype": ctype.group(1).decode() if ctype else None,
                "checkSum": {
                    "checkSumAlgorithm": "MD5",
                    "value": hashlib.md5(content).hexdigest(),
                },
            }
        )
        return self._resp(201, self._ws_json(ws))

    def _deposit(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["Content-Type"] == "text/uri-list"
        href = request.content.decode().strip()
        ws_id = int(href.rsplit("/", 1)[-1])
        ws = self.ws.get(ws_id)
        if ws is None:
            return self._resp(422, {"message": "no workspace item"})
        if self._errors(ws):
            return self._resp(422, {"message": "validation errors"})
        del self.ws[ws_id]
        item = self.items[ws["item"]]
        if not self.workflow:
            item["inArchive"] = True
            item["handle"] = f"123456789/{ws_id}"
            return self._resp(201, None)
        item["_in_workflow"] = True
        return self._resp(201, {"id": ws_id + 1000, "type": "workflowitem"})

    def _patch_item(
        self, item: dict[str, Any], ops: list[dict[str, Any]]
    ) -> httpx.Response:
        md = item["metadata"]
        for op in ops:
            parts = op["path"].strip("/").split("/")
            fname = parts[1]
            if op["op"] == "remove":
                md.pop(fname, None)
            elif op["op"] == "add":
                assert parts[2:] == ["-"] and isinstance(op["value"], dict)
                md.setdefault(fname, []).append(op["value"])
        return self._resp(200, item)
