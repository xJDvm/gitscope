import { fileURLToPath } from "node:url";
import { expect, test, type Page } from "@playwright/test";

/**
 * Screenshots for the README. They run only when `SCREENSHOTS=1` is set, so the
 * regular e2e suite never writes files:
 *
 *   SCREENSHOTS=1 npm run e2e -- e2e/capture.spec.ts
 *
 * Writes `docs/graph.png` (graph with a selected commit) and
 * `docs/heatmap.png` (churn heat map).
 */

const GRAPH_PNG = fileURLToPath(new URL("../docs/graph.png", import.meta.url));
const HEATMAP_PNG = fileURLToPath(new URL("../docs/heatmap.png", import.meta.url));

test.describe("screenshots", () => {
  test.skip(process.env["SCREENSHOTS"] !== "1", "set SCREENSHOTS=1 to write the README images");
  test.use({ viewport: { width: 1280, height: 800 }, deviceScaleFactor: 2 });

  /** Opens the viewer and waits until the graph is drawn. */
  async function openViewer(page: Page): Promise<void> {
    await page.goto("/#/demo/HEAD");
    await expect(page.locator("#app")).toHaveAttribute("data-ready", "true");
    await expect(page.locator('#graph [data-row="0"]')).toBeAttached();
  }

  test("writes the graph screenshot", async ({ page }) => {
    await openViewer(page);
    await page.locator('#graph [data-row="1"]').click();
    await expect(page.locator("#detail h2")).toBeVisible();
    await page.screenshot({ path: GRAPH_PNG });
  });

  test("writes the heat map screenshot", async ({ page }) => {
    await openViewer(page);
    await page.locator("#tab-churn").click();
    await expect(page.locator("#churn .heat-table")).toBeVisible();
    await page.screenshot({ path: HEATMAP_PNG });
  });
});
