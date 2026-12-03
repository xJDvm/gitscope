"""Tests of the HTTP API: routes, validation, error mapping and response headers."""

import logging
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Final

import pytest
from fastapi.testclient import TestClient
from gitcli import git_executable, run_git
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from gitscope import api
from gitscope.api import create_app
from gitscope.demo import build_demo
from gitscope.errors import GitFormatError
from gitscope.limits import Limits
from gitscope.objects import is_oid
from gitscope.repo import Repository

pytestmark = pytest.mark.skipif(git_executable() is None, reason="git is not installed")

ZERO_OID: Final = "0" * 40
WEEK_PATTERN: Final = re.compile(r"[0-9]{4}-W[0-9]{2}")
NO_STORE: Final = "no-store"
NOSNIFF: Final = "nosniff"


def _git(repo: Path, home: Path, *args: str) -> str:
    """Run git in ``repo`` and return its standard output without the trailing newline."""
    return run_git(repo, args, home=home).decode("utf-8").rstrip("\n")


def _client(repos: dict[str, Path]) -> TestClient:
    """Return a client for an application that serves ``repos``."""
    return TestClient(create_app(repos, Limits()))


@pytest.fixture(scope="module")
def home(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A directory used as ``HOME`` by the git queries of this module."""
    return tmp_path_factory.mktemp("home")


@pytest.fixture(scope="module")
def demo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The demo repository with the default seed and commit count."""
    dest = tmp_path_factory.mktemp("demo") / "demo.git"
    build_demo(dest)
    return dest


@pytest.fixture(scope="module")
def client(demo: Path) -> Iterator[TestClient]:
    """A client for an application serving only the demo repository."""
    yield _client({"demo": demo})


@pytest.fixture
def work(tmp_path: Path, home: Path) -> Path:
    """An empty work tree with a ``main`` branch, for tests that need their own history."""
    path = tmp_path / "work"
    path.mkdir()
    run_git(path, ["init", "-q", "-b", "main"], home=home)
    return path


def _commit_all(work: Path, home: Path, message: str) -> str:
    """Stage every file of ``work``, commit it with ``message`` and return the commit id."""
    run_git(work, ["add", "-A"], home=home)
    run_git(work, ["commit", "-q", "--allow-empty", "-m", message], home=home)
    return _git(work, home, "rev-parse", "HEAD")


def test_healthz_reports_ok(client: TestClient) -> None:
    """The health route answers with ``ok`` set."""
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"ok": True}


def test_repos_lists_the_configured_name_and_head(
    client: TestClient, demo: Path, home: Path
) -> None:
    """Only configured names are listed, with the commit HEAD resolves to."""
    response = client.get("/api/repos")
    assert response.status_code == 200
    assert response.json() == {
        "repos": [{"name": "demo", "head": _git(demo, home, "rev-parse", "HEAD")}]
    }


def test_refs_match_git_for_each_ref(client: TestClient, demo: Path, home: Path) -> None:
    """Branches equal ``git for-each-ref refs/heads``, and tags carry their peeled commit."""
    body = client.get("/api/repos/demo/refs").json()
    listed = {(branch["name"], branch["oid"]) for branch in body["branches"]}
    expected = {
        tuple(line.split(" "))
        for line in _git(
            demo, home, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads"
        ).splitlines()
    }
    assert listed == expected
    assert body["head"] == _git(demo, home, "rev-parse", "HEAD")
    assert body["head_target"] == "refs/heads/main"


def test_tags_are_peeled_to_their_commit(client: TestClient, demo: Path, home: Path) -> None:
    """An annotated tag reports its tag object and the commit it names."""
    body = client.get("/api/repos/demo/refs").json()
    (tag,) = [entry for entry in body["tags"] if entry["name"] == "refs/tags/v1.0"]
    assert tag["oid"] == _git(demo, home, "rev-parse", "refs/tags/v1.0")
    assert tag["peeled"] == _git(demo, home, "rev-parse", "refs/tags/v1.0^{commit}")
    assert tag["oid"] != tag["peeled"]


def test_graph_default_ref_is_head(client: TestClient, demo: Path, home: Path) -> None:
    """Without ``ref`` the graph starts at HEAD and holds every commit of a short history."""
    body = client.get("/api/repos/demo/graph").json()
    total = int(_git(demo, home, "rev-list", "--count", "HEAD"))
    assert body["ref"] == "HEAD"
    assert len(body["nodes"]) == total
    assert {node["summary"]["oid"] for node in body["nodes"]} == set(
        _git(demo, home, "rev-list", "HEAD").splitlines()
    )
    assert [node["row"] for node in body["nodes"]] == list(range(total))
    head = body["nodes"][0]
    assert head["summary"]["oid"] == _git(demo, home, "rev-parse", "HEAD")
    assert head["summary"]["refs"] == ["HEAD", "refs/heads/main"]


def test_graph_edges_point_downwards(client: TestClient) -> None:
    """Every edge ends below the row it starts from and in a lane that exists."""
    body = client.get("/api/repos/demo/graph", params={"limit": 50}).json()
    assert body["edges"]
    for edge in body["edges"]:
        assert edge["to_row"] > edge["from_row"]
        assert 0 <= edge["from_lane"] < body["lanes"]
        assert 0 <= edge["to_lane"] < body["lanes"]


def test_graph_truncated_history_has_stub_edges(client: TestClient) -> None:
    """Parents outside the first ``limit`` commits are drawn to the bottom row."""
    body = client.get("/api/repos/demo/graph", params={"limit": 10}).json()
    assert len(body["nodes"]) == 10
    assert any(edge["to_row"] == 10 for edge in body["edges"])


def test_graph_from_a_tag_starts_at_its_commit(client: TestClient, demo: Path, home: Path) -> None:
    """A tag ref starts the graph at the commit it names, and the node lists the tag."""
    body = client.get("/api/repos/demo/graph", params={"ref": "refs/tags/v1.0"}).json()
    commit = _git(demo, home, "rev-parse", "refs/tags/v1.0^{commit}")
    assert body["ref"] == "refs/tags/v1.0"
    assert body["nodes"][0]["summary"]["oid"] == commit
    assert "refs/tags/v1.0" in body["nodes"][0]["summary"]["refs"]


def test_graph_from_a_commit_id(client: TestClient, demo: Path, home: Path) -> None:
    """A full commit id is an accepted ref and starts the graph at that commit."""
    commit = _git(demo, home, "rev-parse", "HEAD~5")
    body = client.get("/api/repos/demo/graph", params={"ref": commit, "limit": 3}).json()
    assert body["ref"] == commit
    assert body["nodes"][0]["summary"]["oid"] == commit
    assert len(body["nodes"]) == 3


@pytest.mark.parametrize(
    "ref",
    [
        "",
        "missing",
        "../../etc/passwd",
        "refs/heads/../main",
        "refs/heads/main/../../x",
        "HEAD~1",
        "refs/heads/nope",
        ZERO_OID,
        "ABCDEF" * 6 + "ABCD",
    ],
)
def test_graph_unknown_or_traversing_ref_is_404(client: TestClient, ref: str) -> None:
    """A ref that is not a key of the repository's refs, or names a path, is not found."""
    assert client.get("/api/repos/demo/graph", params={"ref": ref}).status_code == 404


def test_graph_tree_and_blob_ids_are_not_refs(client: TestClient, demo: Path, home: Path) -> None:
    """A tree or blob id cannot start a graph, so it is reported as an unknown ref."""
    first_path = _git(demo, home, "ls-tree", "-r", "--name-only", "HEAD").splitlines()[0]
    tree = _git(demo, home, "rev-parse", "HEAD^{tree}")
    blob = _git(demo, home, "rev-parse", f"HEAD:{first_path}")
    for oid in (tree, blob):
        assert client.get("/api/repos/demo/graph", params={"ref": oid}).status_code == 404


@pytest.mark.parametrize(("limit", "status"), [(0, 422), (1, 200), (2000, 200), (2001, 422)])
def test_graph_limit_bounds(client: TestClient, limit: int, status: int) -> None:
    """``limit`` accepts 1 to 2000 and rejects anything outside that range."""
    assert client.get("/api/repos/demo/graph", params={"limit": limit}).status_code == status


def test_graph_overlong_ref_is_rejected(client: TestClient) -> None:
    """A ref longer than the query limit is a validation error."""
    response = client.get("/api/repos/demo/graph", params={"ref": "r" * 1025})
    assert response.status_code == 422


def test_commit_detail_matches_git(client: TestClient, demo: Path, home: Path) -> None:
    """A commit reports its tree, parents, signatures and the paths it changed."""
    head = _git(demo, home, "rev-parse", "HEAD")
    body = client.get(f"/api/repos/demo/commits/{head}").json()
    assert body["oid"] == head
    assert body["tree"] == _git(demo, home, "rev-parse", "HEAD^{tree}")
    parents = _git(demo, home, "rev-list", "--parents", "-n", "1", "HEAD").split()
    assert body["parents"] == parents[1:]
    assert body["author"]["name"] == _git(demo, home, "log", "-1", "--format=%an", "HEAD")
    assert body["author"]["email"] == _git(demo, home, "log", "-1", "--format=%ae", "HEAD")
    assert body["paths"] == sorted(
        _git(demo, home, "diff", "--name-only", "--no-renames", "HEAD^", "HEAD").splitlines()
    )
    assert body["paths_truncated"] is False


def test_root_commit_lists_every_file(client: TestClient, demo: Path, home: Path) -> None:
    """The root commit has no parent, so its paths are every file of its tree."""
    root = _git(demo, home, "rev-list", "--max-parents=0", "HEAD")
    body = client.get(f"/api/repos/demo/commits/{root}").json()
    assert body["parents"] == []
    assert body["paths"] == sorted(
        _git(demo, home, "ls-tree", "-r", "--name-only", root).splitlines()
    )


def test_commit_paths_are_capped_at_500(work: Path, home: Path) -> None:
    """A commit that changes more than 500 files lists 500 of them and says so."""
    for index in range(501):
        (work / f"file{index:03d}.txt").write_text("x\n", encoding="utf-8")
    commit = _commit_all(work, home, "many files")
    body = _client({"big": work}).get(f"/api/repos/big/commits/{commit}").json()
    assert len(body["paths"]) == 500
    assert body["paths_truncated"] is True
    assert body["paths"] == sorted(body["paths"])


def test_commit_message_is_returned_in_full(work: Path, home: Path) -> None:
    """The commit route does not shorten the message, unlike the graph summary."""
    (work / "a.txt").write_text("a\n", encoding="utf-8")
    message = "m" * 300
    commit = _commit_all(work, home, message)
    body = _client({"w": work}).get(f"/api/repos/w/commits/{commit}").json()
    assert body["message"].strip() == message
    assert body["paths"] == ["a.txt"]


def test_long_subject_is_cut_to_200_characters(work: Path, home: Path) -> None:
    """A graph node shows at most 200 characters of the first line of the message."""
    (work / "a.txt").write_text("a\n", encoding="utf-8")
    _commit_all(work, home, "s" * 300 + "\n\nbody text")
    body = _client({"w": work}).get("/api/repos/w/graph").json()
    assert body["nodes"][0]["summary"]["message"] == "s" * 200


def test_summary_shows_only_the_first_line(work: Path, home: Path) -> None:
    """A multi-line message is summarised by its subject line."""
    (work / "a.txt").write_text("a\n", encoding="utf-8")
    _commit_all(work, home, "subject line\n\nlonger body")
    body = _client({"w": work}).get("/api/repos/w/graph").json()
    assert body["nodes"][0]["summary"]["message"] == "subject line"


def test_commit_route_rejects_malformed_ids(client: TestClient) -> None:
    """An object id that is not 40 lowercase hexadecimal digits is a validation error."""
    for oid in ["ABC", "g" * 40, "a" * 39, "a" * 41, "A" * 40, "a" * 39 + "%0A"]:
        assert client.get(f"/api/repos/demo/commits/{oid}").status_code == 422


def test_commit_route_unknown_or_non_commit_is_404(
    client: TestClient, demo: Path, home: Path
) -> None:
    """A well-formed id that is absent, or names a tree, is not found."""
    tree = _git(demo, home, "rev-parse", "HEAD^{tree}")
    assert client.get(f"/api/repos/demo/commits/{ZERO_OID}").status_code == 404
    assert client.get(f"/api/repos/demo/commits/{tree}").status_code == 404


def test_churn_lists_sorted_files_with_consistent_weeks(client: TestClient) -> None:
    """Files are ranked by changes, and each file's weeks add up to its change count."""
    body = client.get("/api/repos/demo/churn").json()
    assert body["ref"] == "HEAD"
    assert body["commits"] == 120
    assert 1 <= len(body["files"]) <= 50
    changes = [file["changes"] for file in body["files"]]
    assert changes == sorted(changes, reverse=True)
    for file in body["files"]:
        assert file["changes"] == sum(file["weeks"].values())
        assert all(WEEK_PATTERN.fullmatch(week) for week in file["weeks"])
        assert is_oid(file["last_oid"])


def test_churn_top_and_limit_shape_the_result(client: TestClient) -> None:
    """``top`` caps the number of files and ``limit`` caps the walked commits."""
    body = client.get("/api/repos/demo/churn", params={"top": 3, "limit": 10}).json()
    assert body["commits"] == 10
    assert len(body["files"]) <= 3


@pytest.mark.parametrize(("top", "status"), [(0, 422), (1, 200), (100, 200), (101, 422)])
def test_churn_top_bounds(client: TestClient, top: int, status: int) -> None:
    """``top`` accepts 1 to 100 and rejects anything outside that range."""
    assert client.get("/api/repos/demo/churn", params={"top": top}).status_code == status


def test_churn_unknown_ref_is_404(client: TestClient) -> None:
    """The churn map takes its ref from the same rules as the graph."""
    assert client.get("/api/repos/demo/churn", params={"ref": "nope"}).status_code == 404


def test_churn_non_utf8_path_is_escaped_not_lost(work: Path, home: Path) -> None:
    """A name that is not UTF-8 is returned with its bytes escaped, as valid JSON."""
    blob = _git_text(work, home, ["hash-object", "-w", "--stdin"], b"x\n")
    tree = _git_text(work, home, ["mktree"], b"100644 blob " + blob.encode() + b"\t\xff.txt\n")
    commit = _git_text(work, home, ["commit-tree", tree, "-m", "raw name"])
    run_git(work, ["update-ref", "refs/heads/main", commit], home=home)
    client = _client({"raw": work})
    churn_body = client.get("/api/repos/raw/churn").json()
    assert [file["path"] for file in churn_body["files"]] == ["\\udcff.txt"]
    commit_body = client.get(f"/api/repos/raw/commits/{commit}").json()
    assert commit_body["paths"] == ["\\udcff.txt"]


def _git_text(work: Path, home: Path, args: list[str], stdin: bytes | None = None) -> str:
    """Run git in ``work`` with optional ``stdin`` and return its output without the newline."""
    return run_git(work, args, home=home, stdin=stdin).decode("utf-8").rstrip("\n")


def test_unknown_repository_is_404_on_every_route(client: TestClient) -> None:
    """A name that is not configured is not found, whatever the route."""
    oid = ZERO_OID
    for url in (
        "/api/repos/nope/refs",
        "/api/repos/nope/graph",
        f"/api/repos/nope/commits/{oid}",
        "/api/repos/nope/churn",
    ):
        response = client.get(url)
        assert response.status_code == 404
        assert response.json() == {"detail": "unknown repository"}


@pytest.mark.parametrize(
    "url",
    [
        "/healthz",
        "/api/repos",
        "/api/repos/demo/refs",
        "/api/repos/demo/graph",
        "/api/repos/demo/churn",
        "/api/repos/nope/refs",
        "/api/repos/demo/graph?limit=0",
        f"/api/repos/demo/commits/{ZERO_OID}",
    ],
)
def test_every_response_is_not_cached_and_not_sniffed(client: TestClient, url: str) -> None:
    """Successes, validation errors and not-found answers all carry the two headers."""
    response = client.get(url)
    assert response.headers["Cache-Control"] == NO_STORE
    assert response.headers["X-Content-Type-Options"] == NOSNIFF


def test_malformed_repository_gives_generic_500(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A format error is answered with a fixed message; the detail stays in the log only."""

    def broken(*_args: object, **_kwargs: object) -> None:
        raise GitFormatError("secret detail under /srv/private")

    monkeypatch.setattr(api, "walk", broken)
    with caplog.at_level(logging.ERROR, logger="gitscope.api"):
        response = client.get("/api/repos/demo/graph")
    assert response.status_code == 500
    assert response.json() == {"detail": "internal error"}
    assert "secret" not in response.text
    assert response.headers["Cache-Control"] == NO_STORE
    assert "secret detail under /srv/private" in caplog.text


@pytest.mark.parametrize(
    ("target", "url"),
    [
        ("changed_paths", "/api/repos/demo/commits/{head}"),
        ("churn", "/api/repos/demo/churn"),
        ("layout", "/api/repos/demo/graph"),
        ("walk", "/api/repos/demo/graph"),
    ],
)
def test_format_error_on_any_route_is_generic_500(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    demo: Path,
    home: Path,
    target: str,
    url: str,
) -> None:
    """Every route maps a format error from the reader to the same generic 500."""

    def broken(*_args: object, **_kwargs: object) -> None:
        raise GitFormatError("detail that must not leave the server")

    monkeypatch.setattr(api, target, broken)
    head = _git(demo, home, "rev-parse", "HEAD")
    response = client.get(url.format(head=head))
    assert response.status_code == 500
    assert response.json() == {"detail": "internal error"}
    assert "must not leave" not in response.text


def test_refs_format_error_is_generic_500(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A format error while reading the refs is a generic 500 as well."""

    def broken(_self: Repository) -> None:
        raise GitFormatError("packed-refs holds a bad line")

    monkeypatch.setattr(Repository, "refs", broken)
    response = client.get("/api/repos/demo/refs")
    assert response.status_code == 500
    assert response.json() == {"detail": "internal error"}


def test_ref_pointing_at_a_tree_is_a_generic_500(work: Path, home: Path) -> None:
    """A tag ref that names a tree is corrupt data and is reported without details."""
    tree = _git_text(work, home, ["mktree"], b"")
    run_git(work, ["update-ref", "refs/tags/treeref", tree], home=home)
    client = _client({"broken": work})
    response = client.get("/api/repos/broken/graph", params={"ref": "refs/tags/treeref"})
    assert response.status_code == 500
    assert response.json() == {"detail": "internal error"}


@settings(max_examples=60, deadline=None)
@given(limit=st.integers(min_value=-5, max_value=2100))
def test_graph_limit_is_422_exactly_outside_one_to_2000(client: TestClient, limit: int) -> None:
    """Every integer ``limit`` is either served or rejected as a validation error, never a 500."""
    status = client.get("/api/repos/demo/graph", params={"limit": limit}).status_code
    assert status == (200 if 1 <= limit <= 2000 else 422)


@settings(max_examples=60, deadline=None)
@given(ref=st.text(max_size=64))
def test_arbitrary_ref_text_is_never_found_unless_it_is_a_ref(client: TestClient, ref: str) -> None:
    """Text that is not a ref name or an object id is answered with 404, never with content."""
    assume(ref not in {"HEAD", "refs/heads/main", "refs/tags/v1.0"})
    assume(not is_oid(ref))
    response = client.get("/api/repos/demo/graph", params={"ref": ref})
    assert response.status_code == 404
