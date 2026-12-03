# gitscope — design

## 1. Problem

Git stores history in a small set of binary formats: zlib-compressed loose
objects, packfiles whose entries can be deltas against other entries (by
offset or by object id), a `.idx` v2 index, and plain-text refs. Most tools
read them through `libgit2` or by shelling out to `git`. gitscope reads them
**from first principles** — no `git` binary, no git library — and turns the
history into two views: a commit DAG drawn with lanes and a file churn heat map.

What it shows a senior reviewer:

- Correct parsing of real binary formats, verified **differentially against
  `git` itself** (same object bytes, same hashes, same parents, same refs) on
  randomly generated repositories, both loose and repacked with deep deltas.
- Defensive parsing of untrusted input: bounded decompression, bounded delta
  chains, cycle detection, offset and size checks, a single typed error.
- A small, bounded HTTP API and a visual UI with e2e tests and screenshots.

## 2. Scope

**Night 1 (MVP):** loose objects, packfiles with `OFS_DELTA`/`REF_DELTA`,
`.idx` v2, refs (loose, `packed-refs`, symbolic `HEAD`), commit/tree/tag
parsing, history walk, lane layout, per-file churn, FastAPI with limits, Vite
UI (DAG + commit panel + heat map), deterministic demo repository, differential
tests against `git`, fuzzing, e2e, screenshots, CI.

**Later nights:** blame, tree diffs with line counts, heat map by author/date,
`.idx` cache across requests, multi-pack-index and commit-graph files, SHA-256
repositories, Docker.

Out of scope: writing objects, network protocols, worktrees, submodules,
SHA-256 object format (rejected with a clear error).

## 3. Architecture

```
backend/            Python 3.11, FastAPI, package src/gitscope
  src/gitscope/
    errors.py       GitFormatError(message, *, oid=None, offset=None)
    limits.py       Limits dataclass (all caps below, overridable in tests)
    fsio.py         non-blocking, type-checked file reads shared by the readers
    zlibio.py       bounded inflate
    objects.py      object header, commit/tree/tag parsing, oid helpers
    delta.py        delta varints + apply_delta
    idx.py          .idx v2 reader
    pack.py         packfile entry reader + delta resolution
    refs.py         refs reader
    repo.py         Repository: object store (loose + packs) + LRU cache
    history.py      commit walk, topo order, churn
    layout.py       lane layout for the DAG
    api.py          FastAPI app factory
    demo.py         deterministic demo repo builder (uses the git CLI; dev/test only)
    __main__.py     uvicorn entry point
  tests/            pytest + hypothesis
web/                Vite + strict TypeScript, no framework (same setup as tilecraft)
e2e/                Playwright specs
```

### 3.1 Errors and limits

Every malformed-input condition raises `GitFormatError`. Nothing else may
escape the reader for any byte input (`IndexError`, `zlib.error`,
`UnicodeDecodeError`, `RecursionError`, `struct.error` are wrapped). Missing
objects raise `ObjectNotFound(GitFormatError)`.

`Limits` (defaults): `max_object_size = 64 MiB`, `max_delta_depth = 64`,
`max_commits = 5000` per walk, `max_tree_entries = 100_000`,
`max_ref_count = 10_000`, `max_packs = 64`, `max_pack_bytes = 4 GiB`,
`max_total_pack_bytes = 8 GiB` (sum over all packs of one store, checked from
file sizes before any pack is hashed, so opening a store never reads more than
this budget), `max_total_index_bytes = 8 GiB` (sum over all `.idx` files of one
store, checked from file sizes before any index is read, because the index
bytes stay in memory while the store is open), `cache_bytes = 32 MiB`.

Every file the readers open (loose objects, `.idx`, `.pack`, refs, `HEAD`,
`packed-refs`) goes through `fsio.open_regular`: the open uses `O_NONBLOCK`, so
a FIFO cannot block it, and the regular-file check is made with `fstat` on that
same descriptor. Sizes are taken the same way (`fsio.regular_size`).

### 3.2 Bounded inflate (`zlibio.py`)

`inflate(data: bytes, *, expected: int | None, max_size: int) -> tuple[bytes, int]`
returns `(output, consumed_input_bytes)` using `zlib.decompressobj()` with
`max_length` so the output never exceeds `max_size + 1` bytes (zip-bomb
guard). Raises if the stream is truncated, if output exceeds `max_size`, or if
`expected` is given and the length differs. `consumed` comes from
`len(data) - len(d.unused_data)` and is what lets the pack reader skip entries.

### 3.3 Objects (`objects.py`)

- `Oid = str` (40 lowercase hex); `is_oid(s)`, `oid_of(type, body) -> Oid`
  (`sha1(b"<type> <len>\0" + body)`).
- Loose object: inflate, parse `"<type> <size>\0"`, check type in
  `{commit, tree, blob, tag}`, size matches body, **recompute the SHA-1 and
  compare to the file name** (invariant O1).
- `parse_commit(body) -> Commit(oid, tree, parents: tuple[Oid,...], author,
  committer, message)`; `Signature(name, email, timestamp: int, tz: str)`.
  Headers until the first blank line; unknown headers (`gpgsig`, `mergetag`,
  `encoding`) skipped, including continuation lines starting with a space.
  Message decoded UTF-8 with `errors="replace"` (display text).
- `parse_tree(body) -> list[TreeEntry(mode, name, oid)]`: `"<mode> <name>\0"
  + 20 raw bytes`; mode in the known set (`100644`, `100755`, `120000`,
  `40000`, `160000`); names must not be empty, `.`, `..` or contain `/`.
- `parse_tag(body) -> Tag(object, type, tag, tagger | None, message)`.
- **Text and names.** Names that identify something are decoded UTF-8 with
  `errors="surrogateescape"`: tree entry names, tag names, and the name and
  email of every signature. Git names are bytes, and two distinct non-UTF-8
  names (`b"a\xff"`, `b"a\xfe"`) must stay distinct, otherwise `replace`
  would merge them into `"a�"`, make `changed_paths` report a false duplicate
  and make paths ambiguous. `surrogateescape` maps each invalid byte to
  U+DC80..U+DCFF, is injective, and is reversible:
  `name.encode("utf-8", "surrogateescape") == original_bytes`. Consequences:
  - Such `str` values may contain lone surrogates. Strict UTF-8 encoding of
    them raises, so the presentation layer (API, JSON, UI) must encode paths
    and names with `encode("utf-8", "surrogateescape")` when it needs bytes,
    and must not assume that `str(path).encode("utf-8")` succeeds.
  - Error messages quote names with `repr` or decode them with `replace`, so
    `GitFormatError` text stays encodable.
  - Commit and tag messages, which are display text and not identifiers, keep
    `replace`. Object and tag type names are matched against a fixed set of
    ASCII words, so `replace` cannot merge two distinct values there. Modes
    are ASCII-checked against the known set.

### 3.4 Deltas (`delta.py`)

`apply_delta(base: bytes, delta: bytes, *, max_size) -> bytes`: two size
varints (base size must equal `len(base)`, result size ≤ `max_size`), then
instructions: copy (`0x80` bit, offset/size bytes selected by bits 0–3/4–6,
size 0 means `0x10000`) and insert (1–127 literal bytes). Opcode `0x00` is an
error. Every copy range must lie inside `base`; final length must equal the
declared result size. Test-only helper `tests/deltagen.py: make_delta(base,
target)` emits a valid delta (greedy copies + inserts) for property tests.

### 3.5 Index (`idx.py`)

`.idx` v2 only: magic `\377tOc`, version 2, 256-entry fanout (must be
non-decreasing), sorted SHA table (must be strictly increasing), CRC table,
4-byte offsets with MSB → 8-byte large-offset table, trailer (pack checksum +
idx SHA-1, verified). API: `PackIndex.lookup(oid) -> int | None` (binary search
within the fanout bucket), `offsets() -> Iterator[tuple[Oid, int]]`, `__len__`.
Version 1 → `GitFormatError("unsupported idx version")`.

### 3.6 Packs (`pack.py`)

`Pack(pack_path, idx)`: header `PACK`, version 2 or 3, object count must equal
the idx count, trailing SHA-1 verified on open (invariant P2). Entry header:
3-bit type + varint size. Types 1–4 are full objects; 6 = `OFS_DELTA`
(git's "offset encoding": each continuation adds 1 before shifting), 7 =
`REF_DELTA` (20-byte base oid, resolved through the repository so the base may
live in another pack or be loose). Types 0 and 5 are errors. The base offset
must be `> 0` and `< entry offset`.

Delta resolution is **iterative**: walk the chain collecting deltas until a
full object, then apply in reverse. A visited set of offsets/oids detects
cycles; chain length > `max_delta_depth` is an error (invariant P1).
`read_at(offset) -> (type, body)`; `read(oid)`.

### 3.7 Refs (`refs.py`)

`read_refs(git_dir) -> Refs(head: Oid | None, head_target: str | None,
refs: dict[str, Oid], peeled: dict[str, Oid])`. Loose refs under `refs/`
override `packed-refs`. Symbolic refs (`ref: refs/heads/x`) followed up to
5 levels. Ref names validated with git's rules (no `..`, no component starting
with `.`, no control chars, no `~^:?*[\`, not ending in `.lock`); invalid names
are skipped. The walk never follows symlinks out of `git_dir` (resolve and
check `is_relative_to`).

### 3.8 Repository (`repo.py`)

`Repository.open(path)`: accepts a work tree (`path/.git`) or a bare repo;
`.git` *files* (gitdir pointers) are rejected in the MVP. Loads all
`objects/pack/*.idx` (≤ `max_packs`) lazily. `read(oid) -> RawObject(type,
body)` tries packs then loose; `commit(oid)`, `tree(oid)`, `tag(oid)` parse;
`peel(oid)` follows tags to a commit (≤ 10 levels). LRU cache keyed by oid,
bounded by bytes. `iter_all_oids()` for the differential tests.

Pack listing: `objects/pack` is resolved inside the git directory, then scanned
lazily. The scan stops after `max_packs + 1` `.idx` entries, so a directory with
too many packs is refused without listing all of it. Other entries (`.pack`,
`.rev`, `.keep`, ...) do not count: a store with 64 packs legitimately holds
more than 64 files, so a cap on all entries would refuse valid repositories.

Memory of `iter_all_oids()` (decision): the ids already yielded are kept in a
set, so an object stored in several places (two packs, or packed and loose) is
yielded once. The set grows with the number of objects in the store, about one
string per object, and is not capped by `Limits`. Exact deduplication across
packs needs such a set; a streaming alternative would have to accept duplicate
ids. The method serves the differential tests and is not on the request path.

### 3.9 History (`history.py`)

- `walk(repo, tips, limit) -> list[Commit]` in **topological order, newest
  first**: Kahn's algorithm on the reachable subgraph (bounded by `limit`
  commits discovered via a max-heap on committer time), ties broken by
  committer time then oid. Invariant H1: every commit appears before all of
  its parents that are in the result. Invariant H2: the set equals
  `git rev-list --max-count=N` set when N ≥ total commits.
- `churn(repo, commits, top=50) -> Churn(files: list[FileChurn(path,
  changes, last_oid, weeks: dict[str,int])])`: for each commit, compare its
  tree with its first parent's (or the empty tree), recursing only into
  subtrees whose oids differ; a path counts once per commit (added, removed or
  changed). Weeks keyed `YYYY-Www` (ISO week, UTC). Invariant H3: path change
  set equals `git diff-tree -r --name-only --no-renames <parent> <commit>`.

### 3.10 Lane layout (`layout.py`)

`layout(commits) -> Graph(nodes: list[Node(oid, row, lane, color)],
edges: list[Edge(from_row, from_lane, to_row, to_lane, color)], lanes: int)`
in the order of `walk`. Algorithm (like `git log --graph`): keep an array of
active lanes holding the oid each lane expects next; a commit takes the
leftmost lane expecting it (or a new/free one), extra lanes that expected it
are closed, its first parent continues in its lane, other parents take free
lanes. Parents outside the walked set get a stub edge to the bottom.
Invariants (property tests on random DAGs): L1 one node per row; L2 every
edge goes downward (`to_row > from_row`); L3 every in-set parent link has an
edge; L4 `lanes ≤ number of commits`; L5 deterministic.

### 3.11 API (`api.py`)

`create_app(repos: dict[str, Path], limits: Limits) -> FastAPI`. Repositories
come only from the server's configuration (`GITSCOPE_REPOS` =
`name=path,name=path`; default: the demo repo at `data/demo.git`, built on
first start by `python -m gitscope --demo`). **Clients never send paths.**

| Route | Result |
|---|---|
| `GET /healthz` | `{"ok": true}` |
| `GET /api/repos` | names + HEAD |
| `GET /api/repos/{name}/refs` | branches, tags (peeled), HEAD |
| `GET /api/repos/{name}/graph?ref=&limit=` | layout (nodes with summary: oid, short message ≤ 200 chars, author, time, refs) |
| `GET /api/repos/{name}/commits/{oid}` | full commit + changed paths (≤ 500) |
| `GET /api/repos/{name}/churn?ref=&limit=&top=` | heat map data |

Validation: `name` must be a configured key (404), `oid` matches
`^[0-9a-f]{40}$` (422), `ref` must be an existing ref name or a full oid (404),
`limit` 1–2000 (default 300), `top` 1–100. `GitFormatError` → 500 with a
generic message (details logged, never echoed). Responses carry
`Cache-Control: no-store`, `X-Content-Type-Options: nosniff`. Server binds
`127.0.0.1:8767` by default (`GITSCOPE_HOST`, `GITSCOPE_PORT`). No CORS (Vite
proxies `/api`).

### 3.12 Demo repo (`demo.py`)

`build_demo(dest, seed=7, commits=120)`: uses the `git` CLI with a fixed
environment (`GIT_AUTHOR_DATE`, `GIT_COMMITTER_DATE`, names/emails
`demo@example.com`, `GIT_CONFIG_NOSYSTEM=1`, `HOME` set to a temp dir) to
create branches, merges and file edits pseudo-randomly from the seed, a tag,
then `git gc --aggressive` so deltas exist plus a few new loose commits after
gc. Same seed → same HEAD oid (test). The **reader** never imports `subprocess`
(test enforces it with an AST scan of `src/gitscope` excluding `demo.py`).

### 3.13 Web (`web/`)

Vanilla strict TypeScript + Vite, dev proxy `/api` → `127.0.0.1:8767`.
Modules: `api.ts` (typed fetch + runtime validation of responses), `graph.ts`
(SVG rendering of nodes/edges with lane colors, row height 28 px, virtualised
to visible rows), `heatmap.ts` (files × weeks grid, color ramp, tooltips),
`format.ts` (relative time, short oid), `main.ts` (repo/ref selectors, commit
detail panel, hash routing `#/<repo>/<ref>/<oid>`). Layout works at 360 px
(no horizontal page scroll; graph scrolls inside its own container). All text
from the API is inserted with `textContent`, never `innerHTML`.

## 4. Testing

- **Unit:** each module with known vectors (e.g. empty tree oid
  `4b825dc642cb6eb9a060e54bf8d69288fbee4904`, empty blob oid
  `e69de29bb2d1d6434b8b29ae775ad8c2e48c5391` — verify against `git hash-object`
  in the test rather than trusting this doc).
- **Property (hypothesis, `max_examples ≤ 100`):** `apply_delta(base,
  make_delta(base, target)) == target`; OFS varint encode/decode round trip;
  lane-layout invariants L1–L5 on random DAGs; topo order H1.
- **Differential vs `git` (tests/test_differential.py, skipped if `git` is
  missing):** hypothesis-generated small histories (≤ 15 commits, branches,
  merges, binary and empty files, nested dirs) built with the git CLI, checked
  in three states — loose only, after `git gc`, after `git repack -adf
  --depth=50 --window=250`: every oid from `git cat-file --batch-all-objects
  --batch-check` reads back with the same type and bytes (`git cat-file
  <type> <oid>`); `read_refs` equals `git show-ref --head` + `git symbolic-ref
  HEAD`; `walk` set and parents equal `git rev-list --parents --all`; churn
  paths equal `git diff-tree`. `max_examples` ≤ 15, deadline disabled.
- **Fuzz/robustness:** mutate bytes of real `.pack`, `.idx`, loose objects and
  delta streams (bit flips, truncation, random insertions) → only
  `GitFormatError` or a correct result, never another exception, never more
  than `max_object_size` allocated. Handcrafted: delta cycle via two
  `REF_DELTA`s, chain of 65 deltas, `OFS_DELTA` pointing forward, zlib bomb,
  idx with unsorted SHA table, symlinked ref escaping `git_dir`.
- **API:** httpx `TestClient` on a demo repo: each route, each validation
  error, unknown repo, path traversal attempts in `name`/`ref`.
- **Web:** vitest for `format.ts`, response validation, heat map scale.
- **e2e (Playwright):** graph renders N rows, clicking a commit shows its
  message and changed files, switching ref updates the graph, heat map shows
  cells, no horizontal scroll at 360 px; `SCREENSHOTS=1` writes
  `docs/graph.png` and `docs/heatmap.png`.

## 5. Security notes

Untrusted input is the repository on disk: everything is size-bounded, chains
bounded, cycles detected, recursion avoided (iterative walks and delta
resolution). The API exposes only configured repositories and never accepts
filesystem paths; ref names and oids are validated; errors are generic. The
server binds to localhost; there is no authentication (documented in README).
`demo.py` is the only module that runs `git`, with a fixed argument list (no
shell, no user input).

Dependencies: runtime `fastapi`, `uvicorn` (pinned, as in tilecraft); dev
`pytest`, `hypothesis`, `httpx`, `ruff`, `mypy`, `pip-audit`. Web: dev-only
`vite`, `typescript`, `vitest`, `eslint`, `@playwright/test`. No runtime JS
dependencies.

## 6. Commit plan

1. docs: add design document
2. chore: scaffold backend, web and tooling
3. feat(core): add errors, limits and bounded inflate
4. feat(core): read loose objects and parse commits, trees and tags
5. feat(core): apply git deltas
6. feat(core): read pack index v2
7. feat(core): read packfiles and resolve delta chains
8. feat(core): read refs and open repositories
9. test(core): verify object store against git differentially
10. test(core): fuzz pack, index and delta parsing
11. feat(history): walk commits in topological order and compute churn
12. feat(layout): assign lanes for the commit graph
13. feat(demo): build a deterministic demo repository
14. feat(api): serve repos, refs, graph, commits and churn with limits
15. feat(web): render the commit graph and commit details
16. feat(web): add the churn heat map and responsive layout
17. test(e2e): cover the graph and heat map with Playwright
18. docs: write README with screenshots
19. ci: add GitHub Actions workflow and changelog
