import { describe, expect, it } from "vitest";

import type { ChurnFile } from "../src/api";
import { HEAT_LEVELS, heatLevel, rankFiles, weekColumns } from "../src/heatmap";
import { oidOf } from "./fixtures";

/** Deterministic pseudo-random numbers in [0, 1), from a 32-bit linear congruential generator. */
function generator(seed: number): () => number {
  let state = seed >>> 0;
  return () => {
    state = (Math.imul(state, 1664525) + 1013904223) >>> 0;
    return state / 0x1_0000_0000;
  };
}

function file(path: string, weeks: Record<string, number>): ChurnFile {
  const changes = Object.values(weeks).reduce((sum, count) => sum + count, 0);
  return { path, changes, last_oid: oidOf(1), weeks };
}

/** Returns a shuffled copy of `items`, using `next` as the random source. */
function shuffled<T>(items: readonly T[], next: () => number): T[] {
  const copy = [...items];
  for (let index = copy.length - 1; index > 0; index--) {
    const other = Math.floor(next() * (index + 1));
    [copy[index], copy[other]] = [copy[other] as T, copy[index] as T];
  }
  return copy;
}

describe("heatLevel", () => {
  it("maps no change to the base colour", () => {
    for (const max of [1, 2, 7, 2000]) {
      expect(heatLevel(0, max)).toBe(0);
    }
  });

  it("maps the busiest cell to the top colour", () => {
    for (const max of [1, 2, 7, 13, 2000]) {
      expect(heatLevel(max, max)).toBe(HEAT_LEVELS - 1);
    }
  });

  it("shows a single change with a colour above the base", () => {
    expect(heatLevel(1, 2000)).toBe(1);
    expect(heatLevel(1, 1)).toBe(HEAT_LEVELS - 1);
  });

  it("spaces the levels evenly over the scale", () => {
    expect([1, 2, 3, 4, 5, 6, 7, 8].map((value) => heatLevel(value, 8))).toEqual([1, 1, 2, 2, 3, 3, 4, 4]);
  });

  it("never leaves the ramp and never decreases as the value grows", () => {
    const next = generator(3);
    for (let round = 0; round < 50; round++) {
      const max = 1 + Math.floor(next() * 2000);
      let previous = 0;
      for (let value = 0; value <= max; value += Math.max(1, Math.floor(max / 40))) {
        const level = heatLevel(value, max);
        expect(level).toBeGreaterThanOrEqual(0);
        expect(level).toBeLessThanOrEqual(HEAT_LEVELS - 1);
        expect(level).toBeGreaterThanOrEqual(previous);
        previous = level;
      }
      expect(heatLevel(max, max)).toBe(HEAT_LEVELS - 1);
    }
  });

  it.each([
    ["a negative value", -1, 5],
    ["a fractional value", 1.5, 5],
    ["a NaN value", Number.NaN, 5],
    ["a value above the maximum", 6, 5],
    ["a zero maximum", 0, 0],
    ["a negative maximum", 0, -3],
    ["a fractional maximum", 1, 2.5],
  ])("rejects %s", (_name, value, max) => {
    expect(() => heatLevel(value, max)).toThrow(RangeError);
  });
});

describe("rankFiles", () => {
  const files = [
    file("docs/b.md", { "2024-W01": 1 }),
    file("src/z.ts", { "2024-W01": 4 }),
    file("src/a.ts", { "2024-W02": 4 }),
    file("README.md", { "2024-W02": 2, "2024-W03": 1 }),
  ];

  it("orders the most changed files first and breaks ties by path", () => {
    expect(rankFiles(files, 10).map((entry) => entry.path)).toEqual([
      "src/a.ts",
      "src/z.ts",
      "README.md",
      "docs/b.md",
    ]);
  });

  it("keeps only the first top files", () => {
    expect(rankFiles(files, 2).map((entry) => entry.path)).toEqual(["src/a.ts", "src/z.ts"]);
    expect(rankFiles(files, 1).map((entry) => entry.path)).toEqual(["src/a.ts"]);
  });

  it("compares paths by code point, so uppercase sorts before lowercase", () => {
    const mixed = [file("b", { "2024-W01": 1 }), file("B", { "2024-W01": 1 }), file("a", { "2024-W01": 1 })];
    expect(rankFiles(mixed, 3).map((entry) => entry.path)).toEqual(["B", "a", "b"]);
  });

  it("gives the same order whatever the input order", () => {
    const expected = rankFiles(files, 10);
    const next = generator(17);
    for (let round = 0; round < 25; round++) {
      expect(rankFiles(shuffled(files, next), 10)).toEqual(expected);
    }
  });

  it("does not modify its input", () => {
    const before = files.map((entry) => entry.path);
    rankFiles(files, 2);
    expect(files.map((entry) => entry.path)).toEqual(before);
  });

  it("returns nothing for no files", () => {
    expect(rankFiles([], 5)).toEqual([]);
  });

  it.each([0, -1, 1.5, Number.NaN])("rejects a top of %s", (top) => {
    expect(() => rankFiles(files, top)).toThrow(RangeError);
  });
});

describe("weekColumns", () => {
  it("lists the weeks of all files once, oldest first", () => {
    const files = [
      file("a", { "2024-W10": 1, "2023-W52": 2 }),
      file("b", { "2024-W02": 1, "2024-W10": 3 }),
    ];
    expect(weekColumns(files)).toEqual(["2023-W52", "2024-W02", "2024-W10"]);
  });

  it("is empty when no file has a change", () => {
    expect(weekColumns([])).toEqual([]);
  });
});
