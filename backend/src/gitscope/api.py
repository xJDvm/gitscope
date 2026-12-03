"""HTTP API over the configured repositories: ``create_app(repos, limits)``.

Clients name a repository by its configured key and never send paths. Every
request opens its repository afresh, so no reader state is shared between
threads. Malformed repository data is reported as a generic 500; the detail is
written to the server log only. Responses are never cached and never sniffed.
"""

import logging
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Annotated, Final

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi import Path as PathParam
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from gitscope.errors import GitFormatError, ObjectNotFound
from gitscope.history import changed_paths, churn, walk
from gitscope.layout import layout
from gitscope.limits import Limits
from gitscope.objects import Commit, Oid, Signature, is_oid, parse_commit
from gitscope.refs import Refs
from gitscope.repo import Repository

logger = logging.getLogger(__name__)

SUMMARY_CHARS: Final = 200
"""Longest commit subject shown in a graph node, in characters."""
DEFAULT_LIMIT: Final = 300
"""Commits walked when a request gives no ``limit``."""
MAX_LIMIT: Final = 2000
"""Largest accepted ``limit``."""
DEFAULT_TOP: Final = 50
"""Files returned by the churn map when a request gives no ``top``."""
MAX_TOP: Final = 100
"""Largest accepted ``top``."""
MAX_CHANGED_PATHS: Final = 500
"""Changed paths returned for one commit; the rest are reported as truncated."""
MAX_REF_LENGTH: Final = 1024
"""Longest accepted ``ref`` query, in characters; a ref name is at most 1024 bytes."""
_OID_PATTERN: Final = r"^[0-9a-f]{40}$"
_HEAD: Final = "HEAD"
_BRANCH_PREFIX: Final = "refs/heads/"
_TAG_PREFIX: Final = "refs/tags/"
_COMMIT_KINDS: Final = frozenset({"commit", "tag"})

RefQuery = Annotated[str | None, Query(max_length=MAX_REF_LENGTH)]
LimitQuery = Annotated[int, Query(ge=1, le=MAX_LIMIT)]
TopQuery = Annotated[int, Query(ge=1, le=MAX_TOP)]
OidPath = Annotated[str, PathParam(pattern=_OID_PATTERN)]


class Health(BaseModel):
    """Liveness answer of ``/healthz``."""

    ok: bool


class RepoInfo(BaseModel):
    """One configured repository.

    Attributes:
        name: Configured key of the repository.
        head: Commit id that HEAD resolves to, or ``None`` for an unborn branch.
    """

    name: str
    head: str | None


class RepoList(BaseModel):
    """The configured repositories, in configuration order."""

    repos: list[RepoInfo]


class BranchInfo(BaseModel):
    """A branch and the object it points to."""

    name: str
    oid: str


class TagInfo(BaseModel):
    """A tag, with the commit it names once annotated tags are followed.

    Attributes:
        name: Full ref name, such as ``refs/tags/v1.0``.
        oid: Object the tag ref points to.
        peeled: Commit the tag names; equal to ``oid`` for a lightweight tag.
    """

    name: str
    oid: str
    peeled: str


class RefList(BaseModel):
    """The refs of one repository."""

    head: str | None
    head_target: str | None
    branches: list[BranchInfo]
    tags: list[TagInfo]


class CommitSummary(BaseModel):
    """What a graph node shows about its commit.

    Attributes:
        oid: Id of the commit.
        message: First line of the message, at most 200 characters.
        author: Author name.
        time: Author date as a Unix timestamp.
        refs: Full names of the refs that point to the commit; ``HEAD`` for the
            commit HEAD resolves to.
    """

    oid: str
    message: str
    author: str
    time: int
    refs: list[str]


class GraphNode(BaseModel):
    """A commit placed in the graph."""

    row: int
    lane: int
    color: int
    summary: CommitSummary


class GraphEdge(BaseModel):
    """A line from a child down to one of its parents, or to the bottom."""

    from_row: int
    from_lane: int
    to_row: int
    to_lane: int
    color: int


class GraphView(BaseModel):
    """The commit graph reached from one ref."""

    ref: str
    lanes: int
    nodes: list[GraphNode]
    edges: list[GraphEdge]


class SignatureInfo(BaseModel):
    """Author or committer of a commit."""

    name: str
    email: str
    timestamp: int
    tz: str


class CommitDetail(BaseModel):
    """A full commit and the paths it changes against its first parent.

    Attributes:
        paths: Changed paths, sorted, at most 500 of them.
        paths_truncated: Whether more paths changed than ``paths`` lists.
    """

    oid: str
    tree: str
    parents: list[str]
    author: SignatureInfo
    committer: SignatureInfo
    message: str
    paths: list[str]
    paths_truncated: bool


class ChurnFile(BaseModel):
    """How often one file changed in the walked commits."""

    path: str
    changes: int
    last_oid: str
    weeks: dict[str, int]


class ChurnMap(BaseModel):
    """Heat map data: the most changed files of the commits reached from one ref."""

    ref: str
    commits: int
    files: list[ChurnFile]


def create_app(repos: Mapping[str, Path], limits: Limits) -> FastAPI:
    """Build the API application over a fixed set of repositories.

    Args:
        repos: Configured repositories, by name. The paths are read at request
            time, so they must stay in place while the application runs.
        limits: Caps applied while reading the repositories.

    Returns:
        The FastAPI application. Its interactive documentation is disabled.
    """
    registry = dict(repos)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def _cache_and_sniff_headers(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.exception_handler(GitFormatError)
    def _format_error(request: Request, exc: GitFormatError) -> JSONResponse:
        logger.error("malformed repository data: %s", exc.message)
        return JSONResponse({"detail": "internal error"}, status_code=500)

    def _open(name: str) -> Repository:
        path = registry.get(name)
        if path is None:
            raise HTTPException(status_code=404, detail="unknown repository")
        return Repository.open(path, limits=limits)

    @app.get("/healthz")
    def healthz() -> Health:
        """Report that the server is up."""
        return Health(ok=True)

    @app.get("/api/repos")
    def list_repos() -> RepoList:
        """List the configured repositories with the commit HEAD resolves to."""
        infos = [RepoInfo(name=name, head=_open(name).refs().head) for name in registry]
        return RepoList(repos=infos)

    @app.get("/api/repos/{name}/refs")
    def list_refs(name: str) -> RefList:
        """List the branches and tags of a repository, with peeled tags and HEAD."""
        repo = _open(name)
        refs = repo.refs()
        branches = [
            BranchInfo(name=ref, oid=oid)
            for ref, oid in refs.refs.items()
            if ref.startswith(_BRANCH_PREFIX)
        ]
        tags = [
            TagInfo(name=ref, oid=oid, peeled=_peeled_oid(repo, refs, ref, oid))
            for ref, oid in refs.refs.items()
            if ref.startswith(_TAG_PREFIX)
        ]
        return RefList(
            head=refs.head,
            head_target=refs.head_target,
            branches=branches,
            tags=tags,
        )

    @app.get("/api/repos/{name}/graph")
    def graph(name: str, ref: RefQuery = None, limit: LimitQuery = DEFAULT_LIMIT) -> GraphView:
        """Lay out the first ``limit`` commits reachable from ``ref``, newest first."""
        repo = _open(name)
        refs = repo.refs()
        label, tip = _resolve_tip(repo, refs, ref)
        commits = walk(repo, [tip], limit)
        placed = layout(commits)
        labels = _ref_labels(repo, refs, {commit.oid for commit in commits})
        nodes = [
            GraphNode(
                row=node.row,
                lane=node.lane,
                color=node.color,
                summary=_summary(commit, labels.get(commit.oid, [])),
            )
            for node, commit in zip(placed.nodes, commits, strict=True)
        ]
        edges = [
            GraphEdge(
                from_row=edge.from_row,
                from_lane=edge.from_lane,
                to_row=edge.to_row,
                to_lane=edge.to_lane,
                color=edge.color,
            )
            for edge in placed.edges
        ]
        return GraphView(ref=label, lanes=placed.lanes, nodes=nodes, edges=edges)

    @app.get("/api/repos/{name}/commits/{oid}")
    def commit_detail(name: str, oid: OidPath) -> CommitDetail:
        """Return a commit in full, with the paths it changes against its first parent."""
        repo = _open(name)
        commit = _read_commit(repo, oid)
        paths = changed_paths(repo, commit)
        return CommitDetail(
            oid=commit.oid,
            tree=commit.tree,
            parents=list(commit.parents),
            author=_signature(commit.author),
            committer=_signature(commit.committer),
            message=commit.message,
            paths=[_text(path) for path in paths[:MAX_CHANGED_PATHS]],
            paths_truncated=len(paths) > MAX_CHANGED_PATHS,
        )

    @app.get("/api/repos/{name}/churn")
    def churn_map(
        name: str,
        ref: RefQuery = None,
        limit: LimitQuery = DEFAULT_LIMIT,
        top: TopQuery = DEFAULT_TOP,
    ) -> ChurnMap:
        """Count per-file changes over the first ``limit`` commits reachable from ``ref``."""
        repo = _open(name)
        refs = repo.refs()
        label, tip = _resolve_tip(repo, refs, ref)
        commits = walk(repo, [tip], limit)
        counted = churn(repo, commits, top)
        files = [
            ChurnFile(
                path=_text(file.path),
                changes=file.changes,
                last_oid=file.last_oid,
                weeks=file.weeks,
            )
            for file in counted.files
        ]
        return ChurnMap(ref=label, commits=len(commits), files=files)

    return app


def _not_found(detail: str) -> HTTPException:
    """Return the 404 error for a request that names something absent."""
    return HTTPException(status_code=404, detail=detail)


def _resolve_tip(repo: Repository, refs: Refs, ref: str | None) -> tuple[str, Oid]:
    """Return the label and the commit id that a ``ref`` query names.

    A missing ``ref`` or ``HEAD`` names HEAD. A full object id must name a commit
    or a tag. Any other value must be a key of the refs read from the repository,
    so a name that is not a valid ref, such as one with ``../``, is never found.

    Raises:
        HTTPException: 404 if the ref or object does not exist or is not a commit.
    """
    if ref is None or ref == _HEAD:
        if refs.head is None:
            raise _not_found("unknown ref")
        return _HEAD, repo.peel(refs.head)
    if is_oid(ref):
        try:
            kind = repo.read(ref).kind
        except ObjectNotFound as exc:
            raise _not_found("unknown ref") from exc
        if kind not in _COMMIT_KINDS:
            raise _not_found("unknown ref")
        return ref, repo.peel(ref)
    oid = refs.refs.get(ref)
    if oid is None:
        raise _not_found("unknown ref")
    return ref, _peeled_oid(repo, refs, ref, oid)


def _read_commit(repo: Repository, oid: Oid) -> Commit:
    """Return the commit with id ``oid``.

    Raises:
        HTTPException: 404 if the object does not exist or is not a commit.
    """
    try:
        raw = repo.read(oid)
    except ObjectNotFound as exc:
        raise _not_found("unknown commit") from exc
    if raw.kind != "commit":
        raise _not_found("unknown commit")
    return parse_commit(raw.body)


def _peeled_oid(repo: Repository, refs: Refs, name: str, oid: Oid) -> Oid:
    """Return the commit that the ref ``name`` pointing to ``oid`` names.

    The packed peel line is used when the ref has one; otherwise the object is
    read, which follows annotated tags.
    """
    if name in refs.peeled:
        return refs.peeled[name]
    return repo.peel(oid)


def _ref_labels(repo: Repository, refs: Refs, shown: set[Oid]) -> dict[Oid, list[str]]:
    """Map each shown commit to the sorted names of the refs that point to it."""
    labels: dict[Oid, list[str]] = {}
    if refs.head is not None and refs.head in shown:
        labels.setdefault(refs.head, []).append(_HEAD)
    for name, oid in refs.refs.items():
        target = oid if oid in shown else _peeled_oid(repo, refs, name, oid)
        if target in shown:
            labels.setdefault(target, []).append(name)
    return {oid: sorted(names) for oid, names in labels.items()}


def _summary(commit: Commit, refs: list[str]) -> CommitSummary:
    """Return the graph summary of ``commit``, with the names of its refs."""
    subject = commit.message.split("\n", 1)[0][:SUMMARY_CHARS]
    return CommitSummary(
        oid=commit.oid,
        message=subject,
        author=commit.author.name,
        time=commit.author.timestamp,
        refs=refs,
    )


def _signature(signature: Signature) -> SignatureInfo:
    """Convert a parsed signature to its response model, with its name made text-safe."""
    return SignatureInfo(
        name=signature.name,
        email=signature.email,
        timestamp=signature.timestamp,
        tz=signature.tz,
    )


def _text(path: str) -> str:
    """Return ``path`` as text that JSON can carry.

    Components that were not UTF-8 hold lone surrogates, which cannot be encoded
    as UTF-8. They are written as ``\\udcXX`` escapes instead.
    """
    return path.encode("utf-8", "backslashreplace").decode("utf-8")
