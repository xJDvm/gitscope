# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] - 2026-12-02

### Added

- **Object reader:** reads loose objects (zlib) and packfiles directly from the
  object store, without the `git` binary or a git library. Object ids are
  recomputed from the content.
- **Packfiles and indexes:** packfile versions 2 and 3 with `OFS_DELTA` and
  `REF_DELTA` entries, delta resolution without recursion, and `.idx` v2
  indexes. Bounded decompression and delta chains; malformed input raises a
  single typed error.
- **Refs:** loose refs, `packed-refs`, and symbolic `HEAD`, with tags peeled to
  their commits.
- **Commit, tree and tag parsing**, plus a history walk with topological order
  and per-file churn counts.
- **Commit graph:** lane layout for the DAG, computed on the backend.
- **API:** read-only JSON routes for repositories, refs, graph, commit details
  and churn. Repositories are served only from the server configuration, and
  `limit`, `top`, `ref`, changed-path and subject lengths are capped.
- **Web viewer:** TypeScript and Vite client with an SVG commit graph (virtualised
  to the visible rows), a commit details panel, and a churn heat map. The layout
  is responsive down to 360 px.
- **Demo repository:** deterministic demo built with the `git` CLI, for
  development and tests.
- **Tests:** differential tests against `git` (loose, packed and deeply
  deltified repositories), property tests, fuzzing of the binary readers, API
  and web unit tests, and Playwright end-to-end tests.
- **Documentation:** README with architecture, usage, design decisions, and
  screenshots; design notes in `docs/DESIGN.md`.

[0.1.0]: https://github.com/xJDvm/gitscope/releases/tag/v0.1.0
