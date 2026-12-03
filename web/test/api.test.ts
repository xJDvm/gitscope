import { describe, expect, it, vi, afterEach } from "vitest";

import {
  ApiError,
  ApiFormatError,
  fetchChurn,
  fetchCommit,
  fetchGraph,
  fetchRefs,
  fetchRepos,
  parseChurnMap,
  parseCommitDetail,
  parseGraphView,
  parseRefList,
  parseRepoList,
} from "../src/api";
import {
  churnFixture,
  commitFixture,
  graphFixture,
  oidOf,
  refListFixture,
  removeAt,
  repoListFixture,
  replaceAt,
} from "./fixtures";

type Parser = (value: unknown) => unknown;

/** Reports whether the parser accepted the value, or rejected it with an ApiFormatError. */
function outcome(parse: Parser, value: unknown): "accepted" | "rejected" {
  try {
    parse(value);
    return "accepted";
  } catch (error) {
    if (error instanceof ApiFormatError) {
      return "rejected";
    }
    throw error;
  }
}

function expectRejected(parse: Parser, value: unknown): void {
  expect(outcome(parse, value)).toBe("rejected");
}

/** Deterministic pseudo-random numbers in [0, 1), from a 32-bit linear congruential generator. */
function generator(seed: number): () => number {
  let state = seed >>> 0;
  return () => {
    state = (Math.imul(state, 1664525) + 1013904223) >>> 0;
    return state / 0x1_0000_0000;
  };
}

const KEYS = [
  "repos", "name", "commits", "files", "path", "changes", "last_oid", "weeks", "head", "ref", "lanes", "nodes", "edges", "row", "lane", "color",
  "summary", "oid", "message", "author", "time", "refs", "from_row", "from_lane",
  "to_row", "to_lane", "tree", "parents", "paths", "paths_truncated", "timestamp",
  "tz", "email", "committer", "branches", "tags", "peeled", "head_target",
];
const SCALARS: readonly unknown[] = [
  null, true, false, 0, -1, 1.5, 2 ** 60, "", "x", "refs/heads/x", oidOf(1),
  "A".repeat(41), "é", "\u0000", "😀".repeat(201),
];

/** A random JSON-like value, nested at most `depth` levels deep. */
function randomValue(next: () => number, depth: number): unknown {
  const pick = next();
  if (depth === 0 || pick < 0.5) {
    return SCALARS[Math.floor(next() * SCALARS.length)];
  }
  if (pick < 0.7) {
    return Array.from({ length: Math.floor(next() * 4) }, () => randomValue(next, depth - 1));
  }
  const fields: Record<string, unknown> = {};
  for (let i = Math.floor(next() * 5); i > 0; i--) {
    fields[KEYS[Math.floor(next() * KEYS.length)] ?? "row"] = randomValue(next, depth - 1);
  }
  return fields;
}

/** Paths to every scalar inside `value`. */
function leafPaths(value: unknown, prefix: (string | number)[] = []): (string | number)[][] {
  if (typeof value !== "object" || value === null) {
    return [prefix];
  }
  return Object.entries(value).flatMap(([key, child]) =>
    leafPaths(child, [...prefix, Array.isArray(value) ? Number(key) : key]),
  );
}

const FUZZ_ROUNDS = 300;

describe("parseRepoList", () => {
  it("accepts a well-formed list", () => {
    expect(parseRepoList(repoListFixture())).toEqual(repoListFixture());
  });

  it("rejects malformed lists", () => {
    const fixture = repoListFixture();
    const cases: unknown[] = [
      null,
      [],
      "repos",
      removeAt(fixture, ["repos"]),
      replaceAt(fixture, ["repos"], {}),
      replaceAt(fixture, ["repos", 0, "head"], "A".repeat(40)),
      replaceAt(fixture, ["repos", 0, "head"], 5),
      replaceAt(fixture, ["repos", 0, "name"], "x".repeat(257)),
      replaceAt(fixture, ["repos", 1, "name"], "demo"),
      replaceAt(
        fixture,
        ["repos"],
        Array.from({ length: 1025 }, (_, i) => ({ name: `r${i}`, head: null })),
      ),
    ];
    for (const value of cases) {
      expectRejected(parseRepoList, value);
    }
  });
});

describe("parseRefList", () => {
  it("accepts a well-formed list", () => {
    expect(parseRefList(refListFixture())).toEqual(refListFixture());
  });

  it("rejects malformed lists", () => {
    const fixture = refListFixture();
    const cases: unknown[] = [
      undefined,
      removeAt(fixture, ["tags"]),
      replaceAt(fixture, ["branches", 0, "name"], "refs/tags/main"),
      replaceAt(fixture, ["branches", 0, "name"], "main"),
      replaceAt(fixture, ["branches", 0, "oid"], "not-an-oid"),
      replaceAt(fixture, ["tags", 0, "name"], "refs/heads/v1.0"),
      replaceAt(fixture, ["tags", 0, "peeled"], oidOf(1).slice(1)),
      replaceAt(fixture, ["head_target"], 5),
      replaceAt(fixture, ["head_target"], "x".repeat(1025)),
      replaceAt(fixture, ["head"], "HEAD"),
    ];
    for (const value of cases) {
      expectRejected(parseRefList, value);
    }
  });
});

describe("parseGraphView", () => {
  it("accepts a well-formed graph, including a stub edge", () => {
    expect(parseGraphView(graphFixture())).toEqual(graphFixture());
  });

  it("rejects non-object roots and missing fields", () => {
    for (const value of [null, [], 1, "graph"]) {
      expectRejected(parseGraphView, value);
    }
    expectRejected(parseGraphView, removeAt(graphFixture(), ["edges"]));
    expectRejected(parseGraphView, removeAt(graphFixture(), ["nodes", 0, "summary"]));
  });

  it("rejects node rows, lanes and colours that disagree with their positions", () => {
    const fixture = graphFixture();
    const cases: unknown[] = [
      replaceAt(fixture, ["nodes", 1, "row"], 5),
      replaceAt(fixture, ["nodes", 0, "lane"], 2),
      replaceAt(fixture, ["nodes", 2, "color"], 3),
      replaceAt(fixture, ["lanes"], -1),
      replaceAt(fixture, ["lanes"], 1.5),
    ];
    for (const value of cases) {
      expectRejected(parseGraphView, value);
    }
  });

  it("rejects edges whose endpoints do not match the nodes they join", () => {
    const fixture = graphFixture();
    const cases: unknown[] = [
      replaceAt(fixture, ["edges", 0, "to_row"], 0),
      replaceAt(fixture, ["edges", 0, "from_row"], 99),
      replaceAt(fixture, ["edges", 0, "from_lane"], 1),
      replaceAt(fixture, ["edges", 0, "color"], 2),
      replaceAt(fixture, ["edges", 1, "to_lane"], 0),
      replaceAt(fixture, ["edges", 4, "to_lane"], 1),
      replaceAt(fixture, ["edges", 4, "to_row"], 5),
      replaceAt(fixture, ["edges", 4, "to_row"], 3),
      replaceAt(fixture, ["edges", 0, "to_lane"], 2),
    ];
    for (const value of cases) {
      expectRejected(parseGraphView, value);
    }
  });

  it("rejects summaries that are malformed or too long", () => {
    const fixture = graphFixture();
    const cases: unknown[] = [
      replaceAt(fixture, ["nodes", 0, "summary", "message"], "x".repeat(201)),
      replaceAt(fixture, ["nodes", 0, "summary", "message"], "😀".repeat(201)),
      replaceAt(fixture, ["nodes", 0, "summary", "time"], 1.5),
      replaceAt(fixture, ["nodes", 0, "summary", "time"], 2 ** 60),
      replaceAt(fixture, ["nodes", 0, "summary", "oid"], "ABC"),
      replaceAt(fixture, ["nodes", 0, "summary", "refs"], [1]),
    ];
    for (const value of cases) {
      expectRejected(parseGraphView, value);
    }
  });

  it("accepts a summary of exactly 200 code points, even when they are not single units", () => {
    const fixture = replaceAt(graphFixture(), ["nodes", 0, "summary", "message"], "😀".repeat(200));
    expect(outcome(parseGraphView, fixture)).toBe("accepted");
  });

  it("rejects graphs over the node and edge limits", () => {
    const fixture = graphFixture();
    const node = { row: 0, lane: 0, color: 0, summary: {} };
    expectRejected(parseGraphView, replaceAt(fixture, ["nodes"], Array(2001).fill(node)));
    expectRejected(parseGraphView, replaceAt(fixture, ["edges"], Array(20_001).fill(null)));
  });
});

describe("parseCommitDetail", () => {
  it("accepts a well-formed commit", () => {
    expect(parseCommitDetail(commitFixture())).toEqual(commitFixture());
  });

  it("rejects malformed commits", () => {
    const fixture = commitFixture();
    const cases: unknown[] = [
      replaceAt(fixture, ["oid"], "A".repeat(40)),
      replaceAt(fixture, ["tree"], "abc"),
      replaceAt(fixture, ["parents"], [oidOf(3), "zz"]),
      replaceAt(fixture, ["parents"], Array(65).fill(oidOf(3))),
      replaceAt(fixture, ["author", "timestamp"], 1.5),
      replaceAt(fixture, ["author", "tz"], "+".repeat(17)),
      replaceAt(fixture, ["committer", "email"], 7),
      removeAt(fixture, ["author", "name"]),
      replaceAt(fixture, ["message"], "x".repeat(1_048_577)),
      replaceAt(fixture, ["paths"], Array(501).fill("a")),
      replaceAt(fixture, ["paths"], [7]),
      replaceAt(fixture, ["paths_truncated"], "no"),
      replaceAt(fixture, ["paths_truncated"], true),
    ];
    for (const value of cases) {
      expectRejected(parseCommitDetail, value);
    }
  });

  it("accepts a truncated list only when it holds the full 500 paths", () => {
    const full = replaceAt(commitFixture(), ["paths"], Array(500).fill("a"));
    expect(outcome(parseCommitDetail, replaceAt(full, ["paths_truncated"], true))).toBe("accepted");
  });
});

function firstChurnFile(): unknown {
  return (churnFixture() as { files: unknown[] }).files[0];
}

describe("parseChurnMap", () => {
  it("accepts a valid churn response", () => {
    expect(parseChurnMap(churnFixture())).toEqual(churnFixture());
  });

  it("accepts an empty walk", () => {
    expect(parseChurnMap({ ref: "HEAD", commits: 0, files: [] })).toEqual({
      ref: "HEAD",
      commits: 0,
      files: [],
    });
  });

  it("accepts the largest counts the server can send", () => {
    const top = Array.from({ length: 100 }, (_, index) => ({
      path: `f${index}`,
      changes: 2000,
      last_oid: oidOf(index + 1),
      weeks: { "2024-W01": 1000, "2024-W53": 1000 },
    }));
    expect(parseChurnMap({ ref: "HEAD", commits: 2000, files: top }).files).toHaveLength(100);
  });

  it.each<[string, (value: unknown) => unknown]>([
    [
      "a file changed more often than there are commits",
      (v) =>
        replaceAt(
          replaceAt(v, ["files", 0, "changes"], 4),
          ["files", 0, "weeks"],
          { "2023-W46": 3, "2023-W47": 1 },
        ),
    ],
    ["weeks that do not add up to changes", (v) => replaceAt(v, ["files", 0, "weeks", "2023-W46"], 2)],
    ["a week key that is not an ISO week", (v) => replaceAt(v, ["files", 0, "weeks", "2023-W54"], 1)],
    ["a week key with the wrong shape", (v) => replaceAt(v, ["files", 0, "weeks", "2023-05"], 1)],
    ["a prototype key among the weeks", (v) => replaceAt(v, ["files", 0, "weeks"], JSON.parse('{"__proto__": 2}'))],
    ["a week count of zero", (v) => replaceAt(v, ["files", 0, "weeks", "2023-W46"], 0)],
    ["a fractional week count", (v) => replaceAt(v, ["files", 0, "weeks", "2023-W46"], 0.5)],
    ["zero changes for a file", (v) => replaceAt(v, ["files", 0, "changes"], 0)],
    ["a last commit id that is not an object id", (v) => replaceAt(v, ["files", 0, "last_oid"], "HEAD")],
    ["a path that is not a string", (v) => replaceAt(v, ["files", 0, "path"], 7)],
    ["a missing weeks map", (v) => removeAt(v, ["files", 0, "weeks"])],
    ["more files than the top limit", (v) => replaceAt(v, ["files"], Array.from({ length: 101 }, () => firstChurnFile()))],
    ["more commits than the walk limit", (v) => replaceAt(v, ["commits"], 2001)],
    ["a missing commit count", (v) => removeAt(v, ["commits"])],
    ["an array in place of the response", () => []],
  ])("rejects %s", (_name, mutate) => {
    expectRejected(parseChurnMap, mutate(churnFixture()));
  });
});

describe("malformed input fuzzing", () => {
  const parsers: readonly (readonly [string, Parser, () => unknown])[] = [
    ["repo list", parseRepoList, repoListFixture],
    ["ref list", parseRefList, refListFixture],
    ["graph", parseGraphView, graphFixture],
    ["commit", parseCommitDetail, commitFixture],
    ["churn", parseChurnMap, churnFixture],
  ];

  it.each(parsers)("rejects random values for %s with ApiFormatError only", (_name, parse) => {
    const next = generator(7);
    for (let round = 0; round < FUZZ_ROUNDS; round++) {
      outcome(parse, randomValue(next, 4));
    }
  });

  it.each(parsers)("mutates single scalars of a valid %s without other errors", (_name, parse, make) => {
    const next = generator(11);
    const fixture = make();
    const paths = leafPaths(fixture);
    for (let round = 0; round < FUZZ_ROUNDS; round++) {
      const path = paths[Math.floor(next() * paths.length)] ?? [];
      outcome(parse, replaceAt(fixture, path, randomValue(next, 2)));
    }
  });
});

describe("fetch helpers", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  /** Replaces `fetch` with one that answers `body` and records the URLs it was asked for. */
  function stubFetch(body: string, init: ResponseInit = { status: 200 }): string[] {
    const urls: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string) => {
        urls.push(url);
        return Promise.resolve(new Response(body, init));
      }),
    );
    return urls;
  }

  it("returns validated repositories", async () => {
    stubFetch(JSON.stringify(repoListFixture()));
    await expect(fetchRepos()).resolves.toEqual(repoListFixture());
  });

  it("reports error statuses as ApiError", async () => {
    stubFetch("{}", { status: 404 });
    const failure: unknown = await fetchRepos().catch((error: unknown) => error);
    expect(failure).toBeInstanceOf(ApiError);
    expect(failure).toHaveProperty("status", 404);
  });

  it("rejects bodies that are not JSON", async () => {
    stubFetch("<html>");
    await expect(fetchRepos()).rejects.toBeInstanceOf(ApiFormatError);
  });

  it("rejects bodies declared larger than the limit before reading them", async () => {
    const headers = { "content-length": String(16 * 1024 * 1024 + 1) };
    stubFetch("{}", { status: 200, headers });
    await expect(fetchRepos()).rejects.toBeInstanceOf(ApiFormatError);
  });

  it("rejects bodies over the limit even without a declared length", async () => {
    stubFetch(`"${"x".repeat(16 * 1024 * 1024)}"`);
    await expect(fetchRepos()).rejects.toBeInstanceOf(ApiFormatError);
  });

  it("encodes the repository name and the ref into the URL", async () => {
    const urls = stubFetch(JSON.stringify(refListFixture()));
    await fetchRefs("a/b");
    expect(urls).toEqual(["/api/repos/a%2Fb/refs"]);
  });

  it("sends the ref and limit as query parameters", async () => {
    const urls = stubFetch(JSON.stringify(graphFixture()));
    await fetchGraph("demo", "refs/heads/main", 300);
    expect(urls).toEqual(["/api/repos/demo/graph?ref=refs%2Fheads%2Fmain&limit=300"]);
  });

  it.each([0, -1, 2001, 1.5, Number.NaN])("refuses a limit of %s without a request", async (limit) => {
    const urls = stubFetch("{}");
    await expect(fetchGraph("demo", "HEAD", limit)).rejects.toBeInstanceOf(RangeError);
    expect(urls).toEqual([]);
  });

  it("refuses a ref longer than 1024 characters without a request", async () => {
    const urls = stubFetch("{}");
    await expect(fetchGraph("demo", "x".repeat(1025))).rejects.toBeInstanceOf(RangeError);
    expect(urls).toEqual([]);
  });

  it("refuses a commit id that is not a full object id without a request", async () => {
    const urls = stubFetch("{}");
    await expect(fetchCommit("demo", "abc")).rejects.toBeInstanceOf(RangeError);
    expect(urls).toEqual([]);
  });

  it("returns the requested commit", async () => {
    stubFetch(JSON.stringify(commitFixture()));
    await expect(fetchCommit("demo", oidOf(1))).resolves.toEqual(commitFixture());
  });

  it("rejects a response that names another commit", async () => {
    stubFetch(JSON.stringify(commitFixture()));
    await expect(fetchCommit("demo", oidOf(2))).rejects.toBeInstanceOf(ApiFormatError);
  });

  it("sends the ref, limit and top as query parameters", async () => {
    const urls = stubFetch(JSON.stringify(churnFixture()));
    await expect(fetchChurn("demo", "refs/heads/main", 300, 20)).resolves.toEqual(churnFixture());
    expect(urls).toEqual(["/api/repos/demo/churn?ref=refs%2Fheads%2Fmain&limit=300&top=20"]);
  });

  it("uses the default limit and top when the caller gives none", async () => {
    const urls = stubFetch(JSON.stringify(churnFixture()));
    await fetchChurn("demo", "HEAD");
    expect(urls).toEqual(["/api/repos/demo/churn?ref=HEAD&limit=300&top=50"]);
  });

  it.each([0, 101, 1.5, Number.NaN])("refuses a top of %s without a request", async (top) => {
    const urls = stubFetch("{}");
    await expect(fetchChurn("demo", "HEAD", 300, top)).rejects.toBeInstanceOf(RangeError);
    expect(urls).toEqual([]);
  });

  it.each([0, 2001])("refuses a limit of %s for churn without a request", async (limit) => {
    const urls = stubFetch("{}");
    await expect(fetchChurn("demo", "HEAD", limit)).rejects.toBeInstanceOf(RangeError);
    expect(urls).toEqual([]);
  });

  it("rejects a churn body that does not match its counts", async () => {
    stubFetch(JSON.stringify(replaceAt(churnFixture(), ["commits"], 0)));
    await expect(fetchChurn("demo", "HEAD")).rejects.toBeInstanceOf(ApiFormatError);
  });
});
