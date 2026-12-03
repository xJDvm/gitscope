import { describe, expect, it } from "vitest";

import { ROW_HEIGHT, visibleRows } from "../src/graph";

describe("visibleRows", () => {
  it("covers the viewport at the top of the list, plus the overscan below it", () => {
    expect(visibleRows(0, 100, 1000, 10, 2)).toEqual({ first: 0, last: 12 });
  });

  it("widens the window by the overscan on both sides", () => {
    // Rows 5 to 14 are visible at scrollTop 50 with a 100 px viewport and 10 px rows.
    expect(visibleRows(50, 100, 1000, 10, 2)).toEqual({ first: 3, last: 17 });
  });

  it("starts a partly scrolled row inside the window", () => {
    // scrollTop 55 is inside row 5; the viewport ends inside row 14.
    expect(visibleRows(55, 100, 1000, 10, 0)).toEqual({ first: 5, last: 16 });
  });

  it("clamps the window to the list at the end", () => {
    expect(visibleRows(9_900, 500, 1000, 10, 2)).toEqual({ first: 988, last: 1000 });
  });

  it("returns an empty window for an empty list", () => {
    expect(visibleRows(0, 500, 0)).toEqual({ first: 0, last: 0 });
    expect(visibleRows(100, 500, 0)).toEqual({ first: 0, last: 0 });
  });

  it("returns an empty window for a viewport of zero height", () => {
    expect(visibleRows(0, 0, 10, 10, 0)).toEqual({ first: 0, last: 0 });
  });

  it("never returns a window that starts after it ends, even past the end of the list", () => {
    const range = visibleRows(1_000_000, 100, 5, 10, 0);
    expect(range).toEqual({ first: 5, last: 5 });
    expect(range.first).toBeLessThanOrEqual(range.last);
  });

  it("uses the default row height and overscan", () => {
    const range = visibleRows(ROW_HEIGHT * 100, ROW_HEIGHT * 10, 1000);
    expect(range.first).toBeLessThan(100);
    expect(range.last).toBeGreaterThan(110);
    expect(range.first).toBe(100 - 8);
    expect(range.last).toBe(110 + 8);
  });

  it("keeps every row that intersects the viewport, for any scroll position", () => {
    for (let scrollTop = 0; scrollTop <= 2000; scrollTop += 37) {
      const viewport = 230;
      const range = visibleRows(scrollTop, viewport, 500, ROW_HEIGHT, 0);
      const firstRowInView = Math.floor(scrollTop / ROW_HEIGHT);
      const lastRowInView = Math.ceil((scrollTop + viewport) / ROW_HEIGHT) - 1;
      expect(range.first).toBeLessThanOrEqual(firstRowInView);
      expect(range.last).toBeGreaterThan(lastRowInView);
      expect(range.last - range.first).toBeLessThanOrEqual(
        Math.ceil(viewport / ROW_HEIGHT) + 1,
      );
    }
  });

  it("rejects negative or non-finite geometry", () => {
    expect(() => visibleRows(-1, 100, 10)).toThrow(RangeError);
    expect(() => visibleRows(Number.NaN, 100, 10)).toThrow(RangeError);
    expect(() => visibleRows(0, -1, 10)).toThrow(RangeError);
    expect(() => visibleRows(0, Number.POSITIVE_INFINITY, 10)).toThrow(RangeError);
    expect(() => visibleRows(0, 100, 10, 0)).toThrow(RangeError);
    expect(() => visibleRows(0, 100, 10, Number.NaN)).toThrow(RangeError);
  });

  it("rejects counts that are not non-negative integers", () => {
    expect(() => visibleRows(0, 100, -1)).toThrow(RangeError);
    expect(() => visibleRows(0, 100, 1.5)).toThrow(RangeError);
    expect(() => visibleRows(0, 100, 10, 10, -1)).toThrow(RangeError);
    expect(() => visibleRows(0, 100, 10, 10, 0.5)).toThrow(RangeError);
  });
});
