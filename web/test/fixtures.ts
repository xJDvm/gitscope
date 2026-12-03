/** Valid API responses, and helpers to derive broken variants from them. */

/** A full object id whose last digits are `n`. */
export function oidOf(n: number): string {
  return n.toString(16).padStart(40, "0");
}

export function repoListFixture(): unknown {
  return {
    repos: [
      { name: "demo", head: oidOf(1) },
      { name: "empty", head: null },
    ],
  };
}

export function refListFixture(): unknown {
  return {
    head: oidOf(1),
    head_target: "refs/heads/main",
    branches: [{ name: "refs/heads/main", oid: oidOf(1) }],
    tags: [{ name: "refs/tags/v1.0", oid: oidOf(9), peeled: oidOf(1) }],
  };
}

function summary(n: number, message: string, refs: string[] = []): unknown {
  return { oid: oidOf(n), message, author: "Ada", time: 1_700_000_000 - n, refs };
}

/**
 * A four-commit graph with two lanes and a stub edge. Row 0 merges lane 0 and
 * lane 1 down to row 3, and row 3 has a parent that is not in the list.
 */
export function graphFixture(): unknown {
  return {
    ref: "HEAD",
    lanes: 2,
    nodes: [
      { row: 0, lane: 0, color: 0, summary: summary(10, "merge", ["HEAD", "refs/heads/main"]) },
      { row: 1, lane: 0, color: 0, summary: summary(11, "left") },
      { row: 2, lane: 1, color: 1, summary: summary(12, "right") },
      { row: 3, lane: 0, color: 0, summary: summary(13, "base") },
    ],
    edges: [
      { from_row: 0, from_lane: 0, to_row: 1, to_lane: 0, color: 0 },
      { from_row: 0, from_lane: 0, to_row: 2, to_lane: 1, color: 1 },
      { from_row: 1, from_lane: 0, to_row: 3, to_lane: 0, color: 0 },
      { from_row: 2, from_lane: 1, to_row: 3, to_lane: 0, color: 0 },
      { from_row: 3, from_lane: 0, to_row: 4, to_lane: 0, color: 0 },
    ],
  };
}

export function commitFixture(): unknown {
  const signature = {
    name: "Ada",
    email: "ada@example.org",
    timestamp: 1_700_000_000,
    tz: "+0100",
  };
  return {
    oid: oidOf(1),
    tree: oidOf(2),
    parents: [oidOf(3)],
    author: signature,
    committer: signature,
    message: "Subject line\n\nBody text",
    paths: ["src/a.ts"],
    paths_truncated: false,
  };
}

/** A churn response for three commits: `src/a.ts` changed in two weeks, `README.md` in one. */
export function churnFixture(): unknown {
  return {
    ref: "HEAD",
    commits: 3,
    files: [
      { path: "src/a.ts", changes: 2, last_oid: oidOf(1), weeks: { "2023-W46": 1, "2023-W47": 1 } },
      { path: "README.md", changes: 1, last_oid: oidOf(2), weeks: { "2023-W47": 1 } },
    ],
  };
}

/** Container types used to walk into fixtures. */
type Container = Record<string | number, unknown>;

/** Returns a copy of `root` with the value at `path` replaced by `value`. */
export function replaceAt(root: unknown, path: readonly (string | number)[], value: unknown): unknown {
  const copy = structuredClone(root);
  const parent = walk(copy, path);
  const last = path[path.length - 1];
  if (last === undefined) {
    return value;
  }
  parent[last] = value;
  return copy;
}

/** Returns a copy of `root` without the key at `path`. */
export function removeAt(root: unknown, path: readonly (string | number)[]): unknown {
  const copy = structuredClone(root);
  const parent = walk(copy, path);
  const last = path[path.length - 1];
  if (last !== undefined) {
    Reflect.deleteProperty(parent, last);
  }
  return copy;
}

function walk(root: unknown, path: readonly (string | number)[]): Container {
  let node = root as Container;
  for (const key of path.slice(0, -1)) {
    node = node[key] as Container;
  }
  return node;
}
