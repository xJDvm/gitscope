# gitscope

A local viewer for git history that reads the object store directly, without the `git` binary or a git library, and draws the commit graph and a file churn heat map.

![Commit graph with a selected commit](docs/graph.png)

![Churn heat map](docs/heatmap.png)

## Why it is interesting

Git stores history in a few binary formats: zlib-compressed loose objects, packfiles whose entries can be deltas against other entries (by offset or by object id), `.idx` v2 indexes, and plain-text refs. Most tools read these through libgit2 or by shelling out to `git`. gitscope parses them itself, which means the hard parts are visible in the code: bounded decompression, delta-chain resolution without recursion, cycle detection, and offset and size checks on untrusted input. Correctness is checked against `git` itself rather than against hand-written expectations.

## Architecture

```mermaid
flowchart LR
    subgraph Repository on disk
        L[loose objects]
        P[packs and .idx v2]
        R[refs, packed-refs, HEAD]
    end
    subgraph backend - Python, FastAPI
        RD[readers: objects, pack, idx, delta, refs]
        RP[Repository: object store + LRU cache]
        H[history: walk, churn]
        LY[layout: lane assignment]
        API[api: bounded JSON routes]
        RD --> RP --> H --> LY --> API
        H --> API
    end
    subgraph web - Vite, TypeScript, no framework
        UI[graph.ts, heatmap.ts, main.ts]
    end
    L --> RD
    P --> RD
    R --> RD
    API -- "/api (Vite dev proxy)" --> UI
```

- `backend/src/gitscope/` contains the readers, the history walk, the lane layout and the API. The API serves only repositories named in the server configuration; clients never send paths.
- `web/` is a small strict-TypeScript client. The graph is SVG, virtualised to the visible rows. All API text is inserted with `textContent`.
- `backend/src/gitscope/demo.py` builds a deterministic demo repository with the `git` CLI. It is used for development and tests only. The reader never imports `subprocess`; a test enforces this.

The full design, including invariants and limits, is in [docs/DESIGN.md](docs/DESIGN.md).

## Quick start

Requirements: Python 3.11+, [uv](https://docs.astral.sh/uv/), Node.js 22+, and the `git` CLI (used only to build the demo repository).

```bash
cd backend && uv sync && cd ..
npm install --legacy-peer-deps   # first time only; see the note below
npm ci
cd backend && uv run python -m gitscope --demo && cd ..   # builds backend/data/demo.git once
npm run dev
```

Then open http://127.0.0.1:5173. The API runs on http://127.0.0.1:8767.

Note on `--legacy-peer-deps`: with npm 10, the first install can fail while resolving peer dependencies of `vitest`. The flag works around it. After the lock file is in place, `npm ci` is enough.

To view your own repository instead of the demo, start the backend with `GITSCOPE_REPOS`:

```bash
cd backend
GITSCOPE_REPOS="core=/path/to/your/repo" uv run python -m gitscope
```

Each entry is `name=path`. The path may point to a work tree (`path/.git` is used) or to a bare repository.

## Usage

The API is read-only and JSON-only. Examples against the demo repository:

```bash
curl -s http://127.0.0.1:8767/api/repos
curl -s http://127.0.0.1:8767/api/repos/demo/refs
curl -s "http://127.0.0.1:8767/api/repos/demo/graph?ref=HEAD&limit=50"
curl -s "http://127.0.0.1:8767/api/repos/demo/churn?ref=HEAD&limit=300&top=20"
curl -s "http://127.0.0.1:8767/api/repos/demo/commits/REPLACE_WITH_40_HEX_OID"
```

| Route | Returns |
|---|---|
| `GET /healthz` | `{"ok": true}` |
| `GET /api/repos` | configured repositories and the commit HEAD resolves to |
| `GET /api/repos/{name}/refs` | branches, tags (with peeled commit) and HEAD |
| `GET /api/repos/{name}/graph?ref=&limit=` | lane layout: nodes with a short summary, edges, lane count |
| `GET /api/repos/{name}/commits/{oid}` | full commit and its changed paths |
| `GET /api/repos/{name}/churn?ref=&limit=&top=` | per-file change counts and weekly buckets |

Limits, enforced by the server:

| Parameter or limit | Value |
|---|---|
| `limit` (graph, churn) | 1 to 2000, default 300 |
| `top` (churn) | 1 to 100, default 50 |
| Changed paths per commit | at most 500; the response sets `paths_truncated` |
| Commit subject in the graph | at most 200 characters |
| `ref` query length | at most 1024 characters |
| Object size, delta depth, commits per walk, tree entries, packs | see `backend/src/gitscope/limits.py` |

Malformed repository data returns a generic `500` with `{"detail": "internal error"}`; the details go to the server log only.

## Supported and unsupported

Supported:

- Loose objects (zlib), with the object id recomputed from the content.
- Packfiles, versions 2 and 3, with `OFS_DELTA` and `REF_DELTA` entries, including bases in other packs or loose.
- Pack index v2 (`.idx`).
- Refs: loose refs, `packed-refs`, and symbolic `HEAD` (followed up to five levels).
- Commit, tree and annotated tag objects.
- Work trees (`path/.git`) and bare repositories.

Not supported (reported as errors or ignored):

- SHA-256 object format.
- `commit-graph` and `multi-pack-index` files. Walks read the objects directly.
- `.git` files (gitdir pointers, as used by worktrees and submodules).
- Authentication, remote access, and writing to a repository.
- Object alternates (`objects/info/alternates`).
- Reflogs.
- Pack index version 1.

## Design decisions and trade-offs

- **No `git` binary or library on the read path.** This keeps the parser under test and makes the format handling explicit, at the cost of supporting only the subset of formats listed above.
- **Every malformed-input condition raises one error type.** Other exceptions (`IndexError`, `zlib.error`, `RecursionError`, and so on) are wrapped, so the API never leaks internal errors.
- **Bounded everything.** Decompression stops at a size limit, delta chains have a depth limit, walks have a commit limit, and pack listing stops early. The limits are conservative for a local tool and can be changed in `limits.py`.
- **Iterative delta resolution.** Chains are walked with a loop and applied in reverse, so deep chains cannot exhaust the Python stack.
- **Each request opens the repository again.** No reader state is shared between threads. Object reads within a request go through an LRU cache bounded by bytes. The cost is re-reading the pack indexes on every request; a cache that lives across requests is a later-stage item.
- **No front-end framework.** The viewer is vanilla TypeScript with Vite, so there is no framework runtime to ship or audit.
- **Non-UTF-8 names are kept distinct.** Tree and tag names use `surrogateescape`, so two different byte names never merge; the API escapes them when it writes JSON.

## Testing and verification

The implementation is checked against `git` and against itself:

- **Differential tests against `git`.** Random small histories (branches, merges, binary and empty files, nested directories) are built with the `git` CLI. They are checked three ways: loose objects, after `git gc`, and after `git repack -adf --depth=50`. Every object must read back with the same type and bytes, and refs, parents and changed paths must match `git show-ref`, `git rev-list --parents` and `git diff-tree`.
- **Property tests (hypothesis).** Delta round trips, varint round trips, lane-layout invariants on random DAGs, and topological order.
- **Fuzzing.** Bit flips, truncation and insertions in real packs, indexes, loose objects and delta streams. The only allowed outcomes are a `GitFormatError` or a correct result. Hand-written cases cover delta cycles, chains longer than the limit, forward `OFS_DELTA` offsets, zlib bombs, unsorted index tables and symlinked refs that escape the git directory.
- **API tests.** Each route, each validation error, unknown repositories and path traversal attempts in `name` and `ref`.
- **Web tests.** Vitest for formatting, response validation and the heat map scale.
- **End-to-end tests (Playwright).** Graph rendering, commit details, ref switching, heat map cells, and no horizontal scroll at 360 px.

Commands:

```bash
cd backend && uv run pytest        # Python tests; the differential tests need the git CLI
npm test                           # web unit tests
npm run typecheck
npm run lint
npm run e2e                        # starts the backend and Vite itself
```

To regenerate the screenshots in `docs/`:

```bash
SCREENSHOTS=1 npm run e2e -- e2e/capture.spec.ts
```

## Limitations

- **Local use only.** The server binds to `127.0.0.1` by default. Do not expose it on a network.
- **No authentication.** Anyone who can reach the port can read the configured repositories.
- **No SHA-256 repositories.** They are rejected with an error.
- **No `commit-graph` or `multi-pack-index` support.** Walks read commit objects directly; these git files are not used.
- **Read-only, and limited history view.** No blame, no tree diffs with line counts, and the heat map counts file changes only.
- **Bounded views.** A graph or churn request covers at most 2000 commits, and a commit lists at most 500 changed paths. Larger histories are truncated, not paged.
- **Not measured for performance.** The project has no benchmark results; the limits above are safety caps, not performance claims.

## License

MIT License. Copyright (c) 2026 Juan Diego Valdés M. See [LICENSE](LICENSE).
