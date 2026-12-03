import { describe, expect, it } from "vitest";

import { formatRoute, parseRoute, type Route } from "../src/route";
import { oidOf } from "./fixtures";

const EMPTY: Route = { repo: null, ref: null, oid: null };

describe("parseRoute", () => {
  it("reads all three segments", () => {
    const oid = oidOf(5);
    expect(parseRoute(`#/demo/HEAD/${oid}`)).toEqual({ repo: "demo", ref: "HEAD", oid });
  });

  it("reads a ref that contains slashes from one encoded segment", () => {
    expect(parseRoute("#/demo/refs%2Fheads%2Ffeature%2Fx")).toEqual({
      repo: "demo",
      ref: "refs/heads/feature/x",
      oid: null,
    });
  });

  it("accepts a hash without the leading hash sign", () => {
    expect(parseRoute("/demo/HEAD")).toEqual({ repo: "demo", ref: "HEAD", oid: null });
  });

  it("gives the empty route for an empty or bare hash", () => {
    for (const hash of ["", "#", "#/", "/", "demo/HEAD", "#demo"]) {
      expect(parseRoute(hash)).toEqual(EMPTY);
    }
  });

  it("drops a commit when there is no ref, and a ref when there is no repository", () => {
    expect(parseRoute(`#/demo//${oidOf(1)}`)).toEqual({ repo: "demo", ref: null, oid: null });
    expect(parseRoute(`#//HEAD/${oidOf(1)}`)).toEqual(EMPTY);
  });

  it("ignores a commit segment that is not a full object id", () => {
    expect(parseRoute("#/demo/HEAD/abc").oid).toBeNull();
    expect(parseRoute(`#/demo/HEAD/${"A".repeat(40)}`).oid).toBeNull();
  });

  it("gives the empty route for more segments than the format has", () => {
    expect(parseRoute(`#/demo/HEAD/${oidOf(1)}/extra`)).toEqual(EMPTY);
  });

  it("gives the empty route for malformed percent-encoding", () => {
    expect(parseRoute("#/demo/%E0%A4%A")).toEqual(EMPTY);
  });

  it("gives the empty route for a hash longer than 4096 characters", () => {
    expect(parseRoute(`#/${"a".repeat(4096)}`)).toEqual(EMPTY);
  });

  it("round-trips through formatRoute", () => {
    const routes: Route[] = [
      { repo: "demo", ref: null, oid: null },
      { repo: "my repo", ref: "refs/tags/v1.0", oid: null },
      { repo: "demo", ref: "refs/heads/a/b%c", oid: oidOf(42) },
      { repo: "demo", ref: "HEAD", oid: oidOf(7) },
    ];
    for (const route of routes) {
      expect(parseRoute(formatRoute(route))).toEqual(route);
    }
  });
});

describe("formatRoute", () => {
  it("writes the segments that are chosen and stops at the first missing one", () => {
    expect(formatRoute(EMPTY)).toBe("#/");
    expect(formatRoute({ repo: "demo", ref: null, oid: null })).toBe("#/demo");
    expect(formatRoute({ repo: "demo", ref: null, oid: oidOf(1) })).toBe("#/demo");
  });

  it("encodes each segment", () => {
    expect(formatRoute({ repo: "a/b", ref: "refs/heads/main", oid: null })).toBe(
      "#/a%2Fb/refs%2Fheads%2Fmain",
    );
  });
});
