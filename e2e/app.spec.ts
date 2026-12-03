import { expect, test, type ConsoleMessage, type Page } from "@playwright/test";

/**
 * End-to-end checks of the viewer against the demo repository that
 * `python -m gitscope --demo` serves. Expected values come from the API, so the
 * tests hold for any demo seed.
 */

/** Pixel height of one graph row; mirrors `ROW_HEIGHT` in `web/src/graph.ts`. */
const ROW_HEIGHT = 28;
/** Commits requested by the viewer; mirrors `DEFAULT_GRAPH_LIMIT`. */
const GRAPH_LIMIT = 300;
/** Files requested by the viewer; mirrors `DEFAULT_CHURN_TOP`. */
const CHURN_TOP = 50;
/** Width of the narrowest supported phone layout, in CSS pixels. */
const NARROW_WIDTH = 360;
/** Branch with a short topic history, used to switch refs. */
const TOPIC_REF = "refs/heads/topic-18";

/** A graph node as served by `GET /api/repos/{name}/graph`. */
interface GraphResponse {
  readonly nodes: readonly {
    readonly row: number;
    readonly summary: { readonly oid: string; readonly message: string };
  }[];
}

/** The commit detail served by `GET /api/repos/{name}/commits/{oid}`. */
interface CommitResponse {
  readonly paths: readonly string[];
}

/** The heat map data served by `GET /api/repos/{name}/churn`. */
interface ChurnResponse {
  readonly files: readonly unknown[];
}

/** Favicon requests are made by the browser on its own and are not application errors. */
const FAVICON_URL = /\/favicon\.ico$/;

/** Collects console errors and uncaught page exceptions. */
function trackErrors(page: Page): string[] {
  const errors: string[] = [];
  page.on("console", (message: ConsoleMessage) => {
    if (message.type() === "error" && !FAVICON_URL.test(message.location().url)) {
      errors.push(message.text());
    }
  });
  page.on("pageerror", (error: Error) => {
    errors.push(error.message);
  });
  return errors;
}

/** Fetches a JSON document from the API through the viewer's origin. */
async function fetchJson<T>(page: Page, path: string): Promise<T> {
  const response = await page.request.get(path);
  expect(response.ok(), `GET ${path}`).toBe(true);
  return (await response.json()) as T;
}

/** Opens the viewer at `hash` and waits until the first graph rows are drawn. */
async function openViewer(page: Page, hash = "#/demo/HEAD"): Promise<void> {
  await page.goto(`/${hash}`);
  await expect(page.locator("#app")).toHaveAttribute("data-ready", "true");
  await expect(page.locator('#graph [data-row="0"]')).toBeAttached();
}

/** Reads the height the graph SVG was given, which is the number of rows times the row height. */
async function graphHeight(page: Page): Promise<number> {
  const value = await page.locator("#graph svg").getAttribute("height");
  return Number(value);
}

/** Fails the test if the page is wider than the viewport. */
async function expectNoHorizontalScroll(page: Page, width: number): Promise<void> {
  const scrollWidth = await page.evaluate(() => document.documentElement.scrollWidth);
  expect(scrollWidth).toBeLessThanOrEqual(width);
}

test.describe("commit graph", () => {
  test("draws one row per commit and reaches the last one", async ({ page }) => {
    const errors = trackErrors(page);
    const graph = await fetchJson<GraphResponse>(
      page,
      `/api/repos/demo/graph?ref=HEAD&limit=${GRAPH_LIMIT}`,
    );
    const count = graph.nodes.length;
    expect(count).toBeGreaterThan(1);

    await openViewer(page);
    expect(await graphHeight(page)).toBe(count * ROW_HEIGHT);

    // The graph is virtualised: the last row is drawn once the list is scrolled to its end.
    await page.locator(".graph-scroll").evaluate((scroller) => {
      scroller.scrollTop = scroller.scrollHeight;
    });
    await expect(page.locator(`#graph [data-row="${count - 1}"]`)).toBeAttached();
    expect(errors).toEqual([]);
  });

  test("clicking a commit shows its message and changed files", async ({ page }) => {
    const graph = await fetchJson<GraphResponse>(
      page,
      `/api/repos/demo/graph?ref=HEAD&limit=${GRAPH_LIMIT}`,
    );
    const node = graph.nodes[1];
    expect(node).toBeDefined();
    if (node === undefined) {
      return;
    }
    const { oid, message } = node.summary;
    const commit = await fetchJson<CommitResponse>(page, `/api/repos/demo/commits/${oid}`);
    expect(commit.paths.length).toBeGreaterThan(0);

    await openViewer(page);
    await page.locator('#graph [data-row="1"]').click();

    const detail = page.locator("#detail");
    await expect(detail.locator("h2")).toHaveText(message.split("\n", 1)[0] ?? "");
    await expect(detail.locator("code").first()).toHaveText(oid);
    await expect(detail.locator("li")).toHaveText([...commit.paths]);
    await expect(page).toHaveURL(new RegExp(`#/demo/HEAD/${oid}$`));
  });

  test("switching the ref redraws the graph for that ref", async ({ page }) => {
    await openViewer(page);
    await expect(page.locator('#graph [data-row="0"] .label')).toContainText("[main]");

    const topic = await fetchJson<GraphResponse>(
      page,
      `/api/repos/demo/graph?ref=${encodeURIComponent(TOPIC_REF)}&limit=${GRAPH_LIMIT}`,
    );
    await page.locator("#ref-select").selectOption(TOPIC_REF);

    await expect(page).toHaveURL(/#\/demo\/refs%2Fheads%2Ftopic-18$/);
    await expect(page.locator('#graph [data-row="0"] .label')).toContainText("[topic-18]");
    await expect.poll(() => graphHeight(page)).toBe(topic.nodes.length * ROW_HEIGHT);
  });
});

test.describe("churn heat map", () => {
  test("shows one row per changed file with shaded cells", async ({ page }) => {
    const errors = trackErrors(page);
    const churn = await fetchJson<ChurnResponse>(
      page,
      `/api/repos/demo/churn?ref=HEAD&limit=${GRAPH_LIMIT}&top=${CHURN_TOP}`,
    );
    expect(churn.files.length).toBeGreaterThan(0);

    await openViewer(page);
    await page.locator("#tab-churn").click();

    const table = page.locator("#churn .heat-table");
    await expect(table).toBeVisible();
    await expect(table.locator("tbody tr")).toHaveCount(
      Math.min(churn.files.length, CHURN_TOP),
    );
    // The busiest cell of the shown files always takes the top shade.
    expect(await table.locator("td.heat-4").count()).toBeGreaterThan(0);
    expect(errors).toEqual([]);
  });
});

test.describe("narrow viewport", () => {
  test.use({ viewport: { width: NARROW_WIDTH, height: 740 } });

  test("has no horizontal page scroll at 360 px", async ({ page }) => {
    await openViewer(page);
    await expectNoHorizontalScroll(page, NARROW_WIDTH);

    await page.locator('#graph [data-row="1"]').click();
    await expect(page.locator("#detail h2")).toBeVisible();
    await expectNoHorizontalScroll(page, NARROW_WIDTH);

    await page.locator("#tab-churn").click();
    await expect(page.locator("#churn .heat-table")).toBeVisible();
    await expectNoHorizontalScroll(page, NARROW_WIDTH);
  });
});
