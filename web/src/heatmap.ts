/**
 * Churn heat map: the most changed files as rows, ISO weeks as columns, and
 * each cell shaded by how many changes the file had that week.
 *
 * Shades are CSS tokens (`--heat-0` to `--heat-4`) chosen by {@link heatLevel}.
 * Every cell carries an accessible label, and a tooltip shows the same text on
 * hover or focus. File paths and weeks reach the DOM only through `textContent`
 * and attributes.
 */

import type { ChurnFile, ChurnMap } from "./api";
import { element } from "./dom";

/** Shades in the colour ramp: level 0 is the base colour, the top level is the cap. */
export const HEAT_LEVELS = 5;

/**
 * Shade of a cell that holds `value` changes when the busiest cell holds `max`.
 *
 * No change gives level 0, `max` gives the top level, and the levels in between
 * are spaced evenly. A non-zero value is rounded up, so a single change still
 * shows a colour.
 *
 * @throws {RangeError} if `value` is not a non-negative integer, `max` is not a
 *   positive integer, or `value` exceeds `max`.
 */
export function heatLevel(value: number, max: number): number {
  if (!Number.isSafeInteger(value) || value < 0) {
    throw new RangeError("value must be a non-negative integer");
  }
  if (!Number.isSafeInteger(max) || max < 1) {
    throw new RangeError("max must be a positive integer");
  }
  if (value > max) {
    throw new RangeError("value cannot exceed max");
  }
  return Math.ceil((value * (HEAT_LEVELS - 1)) / max);
}

/**
 * The most changed files, at most `top`, ordered by change count (highest
 * first), then by path. The input is not modified.
 *
 * @throws {RangeError} if `top` is not a positive integer.
 */
export function rankFiles(files: readonly ChurnFile[], top: number): ChurnFile[] {
  if (!Number.isSafeInteger(top) || top < 1) {
    throw new RangeError("top must be a positive integer");
  }
  return [...files]
    .sort((a, b) => b.changes - a.changes || comparePaths(a.path, b.path))
    .slice(0, top);
}

/** The weeks that hold a change in any of `files`, oldest first. */
export function weekColumns(files: readonly ChurnFile[]): string[] {
  const weeks = new Set<string>();
  for (const file of files) {
    for (const week of Object.keys(file.weeks)) {
      weeks.add(week);
    }
  }
  return [...weeks].sort(comparePaths);
}

/**
 * Replaces the content of `container` with the heat map of the `top` most
 * changed files of `map`.
 *
 * @throws {RangeError} if `top` is not a positive integer.
 */
export function renderHeatMap(container: HTMLElement, map: ChurnMap, top: number): void {
  const files = rankFiles(map.files, top);
  if (files.length === 0) {
    container.replaceChildren(element("p", "No file changes in the walked commits."));
    return;
  }
  const weeks = weekColumns(files);
  const busiest = files.reduce(
    (most, file) => Object.values(file.weeks).reduce((top, count) => Math.max(top, count), most),
    1,
  );

  const tips = new Map<HTMLTableCellElement, string>();
  const table = element("table");
  table.className = "heat-table";
  const head = element("tr");
  head.append(element("th", "File"), element("th", "Changes"));
  for (const week of weeks) {
    const header = element("th", week);
    header.scope = "col";
    head.append(header);
  }
  const thead = element("thead");
  thead.append(head);

  const body = element("tbody");
  for (const file of files) {
    const row = element("tr");
    const name = element("th", file.path);
    name.scope = "row";
    name.className = "heat-path";
    row.append(name, element("td", String(file.changes)));
    for (const week of weeks) {
      const count = file.weeks[week] ?? 0;
      const cell = element("td");
      cell.className = `heat heat-${heatLevel(count, busiest)}`;
      cell.tabIndex = 0;
      const tip = `${file.path}, ${week}: ${count} ${count === 1 ? "change" : "changes"}`;
      cell.setAttribute("aria-label", tip);
      tips.set(cell, tip);
      row.append(cell);
    }
    body.append(row);
  }
  table.append(thead, body);

  const tooltip = element("div");
  tooltip.className = "heat-tooltip";
  tooltip.setAttribute("role", "tooltip");
  tooltip.hidden = true;

  const scroller = element("div");
  scroller.className = "heat-scroll";
  scroller.tabIndex = 0;
  scroller.setAttribute("aria-label", "Churn heat map");
  scroller.append(table, tooltip);
  container.replaceChildren(scroller);

  const show = (target: EventTarget | null): void => {
    const cell = target instanceof HTMLTableCellElement ? target : null;
    const tip = cell === null ? undefined : tips.get(cell);
    if (cell === null || tip === undefined) {
      return;
    }
    tooltip.textContent = tip;
    tooltip.style.left = `${cell.offsetLeft + cell.offsetWidth / 2}px`;
    tooltip.style.top = `${cell.offsetTop}px`;
    tooltip.hidden = false;
  };
  const hide = (): void => {
    tooltip.hidden = true;
  };
  table.addEventListener("pointerover", (event) => {
    show(event.target);
  });
  table.addEventListener("pointerleave", hide);
  table.addEventListener("focusin", (event) => {
    show(event.target);
  });
  table.addEventListener("focusout", hide);
}

/** Orders strings by code point, so that the order does not depend on the locale. */
function comparePaths(a: string, b: string): number {
  if (a === b) {
    return 0;
  }
  return a < b ? -1 : 1;
}
