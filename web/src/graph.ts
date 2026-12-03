/**
 * Virtualised SVG view of a commit graph.
 *
 * Only the rows inside the viewport, plus a few above and below, are in the DOM,
 * and only the edges that touch them. The rows form a listbox: a click, or the
 * Up, Down, Home and End keys, selects a commit and reports it to `onSelect`.
 */

import type { GraphEdge, GraphNode, GraphView } from "./api";
import { commitSubject, formatRelativeTime, shortRefName } from "./format";

/** Height of one commit row, in CSS pixels. */
export const ROW_HEIGHT = 28;
/** Horizontal distance between two lanes, in CSS pixels. */
const LANE_WIDTH = 16;
const GRAPH_PADDING = 12;
const NODE_RADIUS = 4;
/** Width of the text column beside the graph; longer text is clipped. */
const TEXT_WIDTH = 720;
const TEXT_GAP = 8;
/** Rows drawn above and below the viewport, so quick scrolling shows no gap. */
const OVERSCAN_ROWS = 8;
const SVG_NS = "http://www.w3.org/2000/svg";

/** Rows to draw: `first` is inclusive and `last` exclusive. */
export interface RowRange {
  readonly first: number;
  readonly last: number;
}

/**
 * Returns the rows to draw for a viewport: the rows it intersects, widened by
 * `overscan` rows on each side and clamped to the list.
 *
 * @throws {RangeError} if a scroll position or size is negative or not finite,
 *   or a count is not a non-negative integer, or the row height is not positive.
 */
export function visibleRows(
  scrollTop: number,
  viewportHeight: number,
  rowCount: number,
  rowHeight: number = ROW_HEIGHT,
  overscan: number = OVERSCAN_ROWS,
): RowRange {
  if (!(scrollTop >= 0 && Number.isFinite(scrollTop))) {
    throw new RangeError("scrollTop must be finite and non-negative");
  }
  if (!(viewportHeight >= 0 && Number.isFinite(viewportHeight))) {
    throw new RangeError("viewportHeight must be finite and non-negative");
  }
  if (!Number.isSafeInteger(rowCount) || rowCount < 0) {
    throw new RangeError("rowCount must be a non-negative integer");
  }
  if (!(rowHeight > 0 && Number.isFinite(rowHeight))) {
    throw new RangeError("rowHeight must be finite and positive");
  }
  if (!Number.isSafeInteger(overscan) || overscan < 0) {
    throw new RangeError("overscan must be a non-negative integer");
  }
  const first = clamp(Math.floor(scrollTop / rowHeight) - overscan, 0, rowCount);
  const bottom = Math.ceil((scrollTop + viewportHeight) / rowHeight) + overscan;
  return { first, last: clamp(bottom, first, rowCount) };
}

/** A graph drawn into a scrollable container, with commit selection. */
export class CommitGraph {
  readonly #scroller: HTMLDivElement;
  readonly #svg: SVGSVGElement;
  readonly #edges: SVGGElement;
  readonly #rows: SVGGElement;
  readonly #onSelect: (oid: string) => void;
  #view: GraphView | null = null;
  #rowOf = new Map<string, number>();
  #selected: number | null = null;

  /**
   * Creates the graph inside `container`.
   *
   * @param container Element that receives the scrollable graph.
   * @param onSelect Called with the id of a commit the user selects.
   */
  constructor(container: HTMLElement, onSelect: (oid: string) => void) {
    this.#onSelect = onSelect;
    this.#scroller = document.createElement("div");
    this.#scroller.className = "graph-scroll";
    this.#scroller.tabIndex = 0;
    this.#scroller.setAttribute("role", "listbox");
    this.#scroller.setAttribute("aria-label", "Commits");
    this.#edges = svgElement("g", { class: "edges" });
    this.#rows = svgElement("g", { class: "rows" });
    this.#svg = svgElement("svg", { class: "graph-svg" });
    this.#svg.append(this.#edges, this.#rows);
    this.#scroller.append(this.#svg);
    container.append(this.#scroller);

    this.#scroller.addEventListener("scroll", () => {
      this.#draw();
    });
    this.#scroller.addEventListener("keydown", (event) => {
      this.#onKey(event);
    });
    this.#rows.addEventListener("click", (event) => {
      this.#onClick(event);
    });
    new ResizeObserver(() => {
      this.#draw();
    }).observe(this.#scroller);
  }

  /** Draws `view` from the top and selects `selected` if the graph contains it. */
  show(view: GraphView, selected: string | null): void {
    this.#view = view;
    this.#rowOf = new Map(view.nodes.map((node) => [node.summary.oid, node.row]));
    const height = Math.max(1, view.nodes.length) * ROW_HEIGHT;
    const width = textStart(view.lanes) + TEXT_WIDTH;
    this.#svg.setAttribute("width", String(width));
    this.#svg.setAttribute("height", String(height));
    this.#scroller.scrollTop = 0;
    this.#apply(selected === null ? null : (this.#rowOf.get(selected) ?? null));
  }

  /** Removes the graph, for example while another one loads. */
  clear(): void {
    this.#view = null;
    this.#rowOf = new Map();
    this.#selected = null;
    this.#svg.setAttribute("width", "0");
    this.#svg.setAttribute("height", "0");
    this.#draw();
  }

  /** Reports whether the shown graph contains the commit `oid`. */
  hasCommit(oid: string): boolean {
    return this.#rowOf.has(oid);
  }

  /** Selects the commit `oid`, scrolling it into view; `null` clears the selection. */
  select(oid: string | null): void {
    this.#apply(oid === null ? null : (this.#rowOf.get(oid) ?? null));
  }

  #apply(row: number | null): void {
    this.#selected = row;
    if (row !== null) {
      this.#reveal(row);
    }
    this.#draw();
  }

  #reveal(row: number): void {
    const top = row * ROW_HEIGHT;
    const bottom = top + ROW_HEIGHT;
    const viewTop = this.#scroller.scrollTop;
    const viewBottom = viewTop + this.#scroller.clientHeight;
    if (top < viewTop) {
      this.#scroller.scrollTop = top;
    } else if (bottom > viewBottom) {
      this.#scroller.scrollTop = bottom - this.#scroller.clientHeight;
    }
  }

  #choose(row: number): void {
    const node = this.#view?.nodes[row];
    if (node === undefined) {
      return;
    }
    this.#apply(row);
    this.#onSelect(node.summary.oid);
  }

  #onClick(event: MouseEvent): void {
    if (!(event.target instanceof Element)) {
      return;
    }
    const group = event.target.closest("[data-row]");
    if (group !== null) {
      this.#choose(Number(group.getAttribute("data-row")));
    }
  }

  #onKey(event: KeyboardEvent): void {
    const count = this.#view?.nodes.length ?? 0;
    const current = this.#selected;
    let next: number;
    switch (event.key) {
      case "ArrowDown":
        next = current === null ? 0 : Math.min(current + 1, count - 1);
        break;
      case "ArrowUp":
        next = current === null ? 0 : Math.max(current - 1, 0);
        break;
      case "Home":
        next = 0;
        break;
      case "End":
        next = count - 1;
        break;
      default:
        return;
    }
    event.preventDefault();
    if (count > 0) {
      this.#choose(next);
    }
  }

  #draw(): void {
    this.#edges.replaceChildren();
    this.#rows.replaceChildren();
    const view = this.#view;
    if (view === null) {
      return;
    }
    const range = visibleRows(
      this.#scroller.scrollTop,
      this.#scroller.clientHeight,
      view.nodes.length,
    );
    for (const edge of view.edges) {
      if (edge.from_row < range.last && edge.to_row >= range.first) {
        this.#edges.append(edgeLine(edge));
      }
    }
    const now = Math.floor(Date.now() / 1000);
    for (const node of view.nodes.slice(range.first, range.last)) {
      this.#rows.append(
        rowGroup(node, view.lanes, node.row === this.#selected, now),
      );
    }
  }
}

/** X coordinate of the centre of `lane`. */
function laneX(lane: number): number {
  return GRAPH_PADDING + lane * LANE_WIDTH;
}

/** Y coordinate of the centre of `row`. */
function rowY(row: number): number {
  return row * ROW_HEIGHT + ROW_HEIGHT / 2;
}

/** X coordinate where the text column starts, right of the lanes. */
function textStart(lanes: number): number {
  return laneX(lanes) + TEXT_GAP;
}

function edgeLine(edge: GraphEdge): SVGLineElement {
  return svgElement("line", {
    class: `edge lane-${edge.color}`,
    x1: laneX(edge.from_lane),
    y1: rowY(edge.from_row),
    x2: laneX(edge.to_lane),
    y2: rowY(edge.to_row),
  });
}

function rowGroup(node: GraphNode, lanes: number, selected: boolean, now: number): SVGGElement {
  const { summary } = node;
  const group = svgElement("g", {
    class: selected ? "row selected" : "row",
    role: "option",
    "aria-selected": String(selected),
    "data-row": node.row,
  });
  const label = svgElement("text", {
    class: "label",
    x: textStart(lanes),
    y: rowY(node.row),
  });
  for (const ref of summary.refs) {
    const badge = svgElement("tspan", { class: "ref" });
    badge.textContent = `[${shortRefName(ref)}] `;
    label.append(badge);
  }
  const subject = svgElement("tspan");
  subject.textContent = commitSubject(summary.message);
  label.append(subject);

  const tooltip = svgElement("title");
  tooltip.textContent = `${summary.author}, ${formatRelativeTime(summary.time, now)}`;

  group.append(
    svgElement("rect", {
      class: "row-hit",
      x: 0,
      y: node.row * ROW_HEIGHT,
      width: "100%",
      height: ROW_HEIGHT,
    }),
    svgElement("circle", {
      class: `node lane-${node.color}`,
      cx: laneX(node.lane),
      cy: rowY(node.row),
      r: NODE_RADIUS,
    }),
    label,
    tooltip,
  );
  return group;
}

function svgElement<K extends keyof SVGElementTagNameMap>(
  tag: K,
  attributes: Readonly<Record<string, string | number>> = {},
): SVGElementTagNameMap[K] {
  const element = document.createElementNS(SVG_NS, tag);
  for (const [name, value] of Object.entries(attributes)) {
    element.setAttribute(name, String(value));
  }
  return element;
}

function clamp(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value));
}
