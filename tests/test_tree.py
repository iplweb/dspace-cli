"""Collections by name or path (dspace_cli.tree) against a mocked tree."""

import unicodedata

import httpx
import pytest
import respx
from fake_dspace import page

from dspace_cli.client import DSpaceClient
from dspace_cli.errors import NotFound, UsageError
from dspace_cli.tree import CONTAINER, Resolver, is_id, join_path, split_path

REST = "https://tree.test/server/api"


def uid(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


# (uuid, name, handle, children) — communities have a list of children,
# collections None.
TREE = [
    (
        uid(1),
        "Publikacje pracowników",
        "1/1",
        [
            (uid(10), "Artykuły", "1/10", None),
            (uid(14), "recenzje", "1/14", None),
            (
                uid(2),
                "Wydział Chemii",
                "1/2",
                [
                    (uid(11), "Artykuły", "1/11", None),
                    (uid(12), "Raporty 2024/25", "1/12", None),
                ],
            ),
        ],
    ),
    (
        uid(3),
        "Dane",
        "1/3",
        [
            (uid(13), "Zbiory danych", "1/13", None),
            (uid(15), "Recenzje", "1/15", None),
            (uid(16), "Księgi", "1/16", None),
            (uid(4), "2024", "1/4", [(uid(17), "Raporty", "1/17", None)]),
        ],
    ),
]


def obj(node, kind):
    uuid, name, handle, _ = node
    return {"uuid": uuid, "name": name, "handle": handle, "type": kind}


class FakeTree:
    def __init__(self):
        self.calls: list[str] = []
        self.communities = {}

        def index(nodes):
            for n in nodes:
                if n[3] is not None:
                    self.communities[n[0]] = n
                    index(n[3])

        index(TREE)

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/server/api")
        self.calls.append(path)
        if path == "/core/communities/search/top":
            return httpx.Response(
                200, json=page("communities", [obj(n, "community") for n in TREE])
            )
        parts = path.split("/")
        if len(parts) == 5 and parts[2] == "communities":
            children = self.communities[parts[3]][3]
            if parts[4] == "collections":
                objs = [obj(c, "collection") for c in children if c[3] is None]
            else:
                objs = [obj(c, "community") for c in children if c[3] is not None]
            return httpx.Response(200, json=page(parts[4], objs))
        if path == "/pid/find":
            handle = request.url.params.get("id")
            if handle == "1/10":
                return httpx.Response(
                    302, headers={"Location": f"{REST}/core/collections/{uid(10)}"}
                )
            return httpx.Response(404, json={"message": "not found"})
        return httpx.Response(500, json={"message": f"no route {path}"})


@pytest.fixture
def tree():
    fake = FakeTree()
    with respx.mock(assert_all_called=False) as router:
        router.route(host="tree.test").mock(side_effect=fake.handle)
        yield fake


@pytest.fixture
def resolver(tree):
    with DSpaceClient(REST) as client:
        yield Resolver(client)


def test_split_and_join_path():
    assert split_path("A/B/C") == ["A", "B", "C"]
    assert split_path(" /A / B/ ") == ["A", "B"]
    assert split_path(r"Raporty 2024\/25") == ["Raporty 2024/25"]
    assert split_path(r"a\\/b") == ["a\\", "b"]
    assert split_path(r"a\b") == [r"a\b"]
    for names in (["Raporty 2024/25"], ["a\\", "b"], ["x\\/y", "z"]):
        assert split_path(join_path(names)) == names
    with pytest.raises(UsageError, match="empty name"):
        split_path("A//B")
    with pytest.raises(UsageError):
        split_path(" / ")


def test_is_id():
    assert is_id(uid(1)) and is_id("123456789/7") and is_id("hdl:1/2")
    assert is_id("https://repo.test/handle/1/2")
    assert not is_id("Artykuły") and not is_id("Publikacje pracowników/Artykuły")


def test_path_suffix_from_any_level(resolver):
    assert resolver.resolve("Publikacje pracowników/Artykuły") == uid(10)
    assert resolver.resolve("Wydział Chemii/Artykuły") == uid(11)
    assert resolver.resolve("Publikacje pracowników/Wydział Chemii/Artykuły") == uid(11)
    assert resolver.resolve("/Publikacje pracowników/Artykuły/") == uid(10)
    assert resolver.resolve("Zbiory danych") == uid(13)


def test_ambiguous_name_lists_paths_and_handles(resolver):
    with pytest.raises(UsageError) as exc:
        resolver.resolve("Artykuły")
    msg = str(exc.value)
    assert "matches 2 collections" in msg
    assert "Publikacje pracowników/Artykuły  (1/10" in msg
    assert "Publikacje pracowników/Wydział Chemii/Artykuły  (1/11" in msg
    assert "handle" in exc.value.hint


def test_exact_case_first_then_case_insensitive(resolver):
    assert resolver.resolve("Recenzje") == uid(15)
    assert resolver.resolve("recenzje") == uid(14)
    with pytest.raises(UsageError, match="matches 2"):
        resolver.resolve("RECENZJE")
    assert resolver.resolve("  wydział   chemii / ARTYKUŁY ") == uid(11)
    with pytest.raises(UsageError, match="matches 2"):
        resolver.resolve("artykuły")


def test_unicode_normalization(resolver):
    nfd = unicodedata.normalize("NFD", "Księgi")
    assert nfd != "Księgi"
    assert resolver.resolve(nfd) == uid(16)
    assert resolver.resolve(nfd.upper()) == uid(16)


def test_escaped_slash_in_name(resolver):
    assert resolver.resolve(r"Raporty 2024\/25") == uid(12)
    with pytest.raises(NotFound) as exc:
        resolver.resolve("Raporty 2024/25")
    # The candidate is shown escaped, ready to be pasted back.
    assert r"Wydział Chemii/Raporty 2024\/25  (1/12" in str(exc.value)


def test_not_found_names_close_matches(resolver):
    with pytest.raises(NotFound) as exc:
        resolver.resolve("Artykuy")
    msg = str(exc.value)
    assert "no collection named 'Artykuy'" in msg and "similar names" in msg
    assert "(1/10" in msg and "(1/11" in msg
    assert exc.value.exit_code == 4
    with pytest.raises(NotFound) as exc:
        resolver.resolve("Nic takiego")
    assert "similar" not in str(exc.value)


def test_uuid_and_handle_take_precedence(resolver, tree):
    assert resolver.resolve(uid(11)) == uid(11)
    assert resolver.resolve("1/10") == uid(10)
    assert resolver.resolve("hdl:1/10") == uid(10)
    # No name lookup was needed for these.
    assert "/core/communities/search/top" not in tree.calls


def test_handle_like_path_falls_back_to_names(resolver, tree):
    assert resolver.resolve("2024/Raporty") == uid(17)
    assert tree.calls[0] == "/pid/find"
    with pytest.raises(NotFound, match="no handle 9/9 and no collection"):
        resolver.resolve("9/9")
    # hdl: is a handle, never a name.
    with pytest.raises(NotFound, match="handle 2024/Raporty not found"):
        resolver.resolve("hdl:2024/Raporty")


def test_communities_only_when_asked(resolver):
    assert resolver.resolve("Wydział Chemii", CONTAINER) == uid(2)
    assert resolver.resolve("Wydział Chemii/Artykuły", CONTAINER) == uid(11)
    with pytest.raises(NotFound, match="no collection named"):
        resolver.resolve("Wydział Chemii")


def test_tree_read_once_per_run(resolver, tree):
    resolver.resolve("Zbiory danych")
    n = len(tree.calls)
    assert n == 1 + 2 * 4  # top, then collections + subcommunities of each
    resolver.resolve("Wydział Chemii/Artykuły")
    with pytest.raises(UsageError):
        resolver.resolve("Artykuły")
    assert len(tree.calls) == n
