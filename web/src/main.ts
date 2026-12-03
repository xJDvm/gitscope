/** Page controller: repository and ref selectors, the commit graph and the commit panel. */

import {
  ApiError,
  ApiFormatError,
  DEFAULT_CHURN_TOP,
  DEFAULT_GRAPH_LIMIT,
  fetchChurn,
  fetchCommit,
  fetchGraph,
  fetchRefs,
  fetchRepos,
  type CommitDetail,
  type RefList,
} from "./api";
import { element } from "./dom";
import { renderHeatMap } from "./heatmap";
import { CommitGraph } from "./graph";
import {
  commitBody,
  commitSubject,
  formatCommitDate,
  formatRelativeTime,
  shortOid,
  shortRefName,
} from "./format";
import { formatRoute, parseRoute, type Route } from "./route";

/** The views the page switches between. */
type Tab = "graph" | "churn";

/** The elements the viewer drives. */
interface PageElements {
  readonly repoSelect: HTMLSelectElement;
  readonly refSelect: HTMLSelectElement;
  readonly status: HTMLElement;
  readonly app: HTMLElement;
  readonly graph: HTMLElement;
  readonly detail: HTMLElement;
  readonly churn: HTMLElement;
  readonly tabs: ReadonlyMap<Tab, HTMLButtonElement>;
}

/** An entry of a selector. */
interface Choice {
  readonly value: string;
  readonly label: string;
}

/** The ref selector of one repository. */
interface RefChoices {
  readonly repo: string;
  readonly choices: readonly Choice[];
}

/** The repository, ref and commit the graph currently shows. */
interface Shown {
  readonly repo: string;
  readonly ref: string;
}

/** The commit the detail panel currently shows. */
interface ShownDetail {
  readonly repo: string;
  readonly oid: string;
}

/** Drives the page from a route; each call to `show` supersedes the ones before it. */
class Viewer {
  readonly #repoSelect: HTMLSelectElement;
  readonly #refSelect: HTMLSelectElement;
  readonly #status: HTMLElement;
  readonly #app: HTMLElement;
  readonly #detail: HTMLElement;
  readonly #churn: HTMLElement;
  readonly #tabs: ReadonlyMap<Tab, HTMLButtonElement>;
  readonly #graph: CommitGraph;
  #repoNames: readonly string[] | null = null;
  #refs: RefChoices | null = null;
  #shown: Shown | null = null;
  #shownDetail: ShownDetail | null = null;
  #shownChurn: Shown | null = null;
  #tab: Tab = "graph";
  #navigation = 0;
  #churnNavigation = 0;

  constructor(elements: PageElements) {
    this.#repoSelect = elements.repoSelect;
    this.#refSelect = elements.refSelect;
    this.#status = elements.status;
    this.#app = elements.app;
    this.#detail = elements.detail;
    this.#churn = elements.churn;
    this.#tabs = elements.tabs;
    this.#graph = new CommitGraph(elements.graph, (oid) => {
      const shown = this.#shown;
      if (shown !== null) {
        void this.show({ repo: shown.repo, ref: shown.ref, oid });
      }
    });
    this.#repoSelect.addEventListener("change", () => {
      void this.show({ repo: this.#repoSelect.value, ref: null, oid: null });
    });
    this.#refSelect.addEventListener("change", () => {
      void this.show({ repo: this.#repoSelect.value, ref: this.#refSelect.value, oid: null });
    });
    for (const [tab, button] of this.#tabs) {
      button.addEventListener("click", () => {
        this.selectTab(tab);
      });
    }
  }

  /** Switches the visible view without reloading the page. */
  selectTab(tab: Tab): void {
    this.#tab = tab;
    this.#app.dataset["tab"] = tab;
    for (const [name, button] of this.#tabs) {
      button.setAttribute("aria-selected", String(name === tab));
    }
    void this.#loadChurn();
  }

  /** Brings the page in line with `route`, reporting failures on the status line. */
  async show(route: Route): Promise<void> {
    const token = ++this.#navigation;
    try {
      await this.#load(route, token);
    } catch (error) {
      if (token === this.#navigation) {
        this.#setStatus(describeError(error), true);
      }
    }
  }

  async #load(route: Route, token: number): Promise<void> {
    let names = this.#repoNames;
    if (names === null) {
      names = (await fetchRepos()).repos.map((repo) => repo.name);
      if (token !== this.#navigation) {
        return;
      }
      this.#repoNames = names;
      fill(
        this.#repoSelect,
        names.map((name) => ({ value: name, label: name })),
      );
    }
    const repo = chooseOption(route.repo, names);
    if (repo === null) {
      this.#setStatus("No repositories are configured.", false);
      return;
    }
    this.#repoSelect.value = repo;

    let refs = this.#refs;
    if (refs === null || refs.repo !== repo) {
      const list = await fetchRefs(repo);
      if (token !== this.#navigation) {
        return;
      }
      refs = { repo, choices: refChoices(list) };
      this.#refs = refs;
      fill(this.#refSelect, refs.choices);
    }
    const ref = chooseOption(
      route.ref,
      refs.choices.map((choice) => choice.value),
    ) ?? "HEAD";
    this.#refSelect.value = ref;

    const shown = this.#shown;
    if (shown === null || shown.repo !== repo || shown.ref !== ref) {
      this.#graph.clear();
      this.#setStatus("Loading commits…", false);
      const view = await fetchGraph(repo, ref, DEFAULT_GRAPH_LIMIT);
      if (token !== this.#navigation) {
        return;
      }
      this.#shown = { repo, ref };
      this.#graph.show(view, route.oid);
    }
    this.#setStatus("", false);

    const oid = route.oid !== null && this.#graph.hasCommit(route.oid) ? route.oid : null;
    this.#graph.select(oid);
    if (oid === null) {
      this.#shownDetail = null;
      this.#setDetailMessage("Select a commit to see its details.");
    } else if (this.#shownDetail === null || this.#shownDetail.repo !== repo || this.#shownDetail.oid !== oid) {
      await this.#loadDetail(repo, oid, token);
    }
    writeRoute({ repo, ref, oid });
    await this.#loadChurn();
  }

  /** Fills the churn view for the shown repository and ref, unless it is already filled or hidden. */
  async #loadChurn(): Promise<void> {
    const shown = this.#shown;
    if (this.#tab !== "churn" || shown === null) {
      return;
    }
    const current = this.#shownChurn;
    if (current !== null && current.repo === shown.repo && current.ref === shown.ref) {
      return;
    }
    const token = ++this.#churnNavigation;
    this.#churn.replaceChildren(element("p", "Loading churn…"));
    try {
      const map = await fetchChurn(shown.repo, shown.ref, DEFAULT_GRAPH_LIMIT, DEFAULT_CHURN_TOP);
      if (token !== this.#churnNavigation) {
        return;
      }
      this.#shownChurn = shown;
      renderHeatMap(this.#churn, map, DEFAULT_CHURN_TOP);
    } catch (error) {
      if (token === this.#churnNavigation) {
        this.#shownChurn = null;
        this.#churn.replaceChildren(element("p", describeError(error)));
      }
    }
  }

  async #loadDetail(repo: string, oid: string, token: number): Promise<void> {
    this.#setDetailMessage("Loading commit…");
    const commit = await fetchCommit(repo, oid);
    if (token !== this.#navigation) {
      return;
    }
    this.#shownDetail = { repo, oid };
    this.#renderCommit(commit);
  }

  #renderCommit(commit: CommitDetail): void {
    const now = Math.floor(Date.now() / 1000);
    const facts = element("dl");
    addFact(facts, "Commit", commit.oid, true);
    addFact(facts, "Tree", commit.tree, true);
    addFact(
      facts,
      "Parents",
      commit.parents.length === 0
        ? "none"
        : commit.parents.map((parent) => shortOid(parent)).join(", "),
      true,
    );
    addFact(facts, "Author", `${commit.author.name} <${commit.author.email}>`);
    addFact(
      facts,
      "Date",
      `${formatCommitDate(commit.author.timestamp, commit.author.tz)} (${formatRelativeTime(commit.author.timestamp, now)})`,
    );
    if (
      commit.committer.name !== commit.author.name ||
      commit.committer.email !== commit.author.email ||
      commit.committer.timestamp !== commit.author.timestamp
    ) {
      addFact(
        facts,
        "Committer",
        `${commit.committer.name} <${commit.committer.email}>`,
      );
    }

    const children: Node[] = [element("h2", commitSubject(commit.message)), facts];
    const body = commitBody(commit.message);
    if (body !== "") {
      const message = element("pre", body);
      message.className = "message";
      children.push(message);
    }
    children.push(element("h3", `Changed files (${commit.paths.length}${commit.paths_truncated ? "+" : ""})`));
    if (commit.paths.length === 0) {
      children.push(element("p", "No files changed."));
    } else {
      const list = element("ul");
      for (const path of commit.paths) {
        list.append(element("li", path));
      }
      children.push(list);
    }
    if (commit.paths_truncated) {
      children.push(element("p", `Only the first ${commit.paths.length} changed files are listed.`));
    }
    this.#detail.replaceChildren(...children);
  }

  #setDetailMessage(text: string): void {
    this.#detail.replaceChildren(element("p", text));
  }

  #setStatus(text: string, failed: boolean): void {
    this.#status.textContent = text;
    this.#status.dataset["state"] = failed ? "error" : "idle";
  }
}

/** Lists the ref selector entries of a repository: HEAD, then branches, then tags. */
function refChoices(refs: RefList): Choice[] {
  return [
    { value: "HEAD", label: "HEAD" },
    ...refs.branches.map((branch) => ({ value: branch.name, label: shortRefName(branch.name) })),
    ...refs.tags.map((tag) => ({ value: tag.name, label: shortRefName(tag.name) })),
  ];
}

/** Returns `wanted` if it is among `options`, otherwise the first option, or `null` if there are none. */
function chooseOption(wanted: string | null, options: readonly string[]): string | null {
  if (wanted !== null && options.includes(wanted)) {
    return wanted;
  }
  return options[0] ?? null;
}

function describeError(error: unknown): string {
  if (error instanceof ApiError && error.status === 404) {
    return "Not found: the repository, ref or commit does not exist.";
  }
  if (error instanceof ApiFormatError) {
    return "The server sent a response this page does not understand.";
  }
  if (error instanceof ApiError) {
    return `The server returned an error (HTTP ${error.status}).`;
  }
  return "Could not load data from the API.";
}

function writeRoute(route: Route): void {
  history.replaceState(null, "", formatRoute(route));
}

function fill(select: HTMLSelectElement, choices: readonly Choice[]): void {
  select.replaceChildren(...choices.map((choice) => new Option(choice.label, choice.value)));
}

/** Appends a term and its value to a definition list; ids are shown in monospace. */
function addFact(list: HTMLElement, term: string, value: string, monospace = false): void {
  const dd = element("dd", monospace ? undefined : value);
  if (monospace) {
    dd.append(element("code", value));
  }
  list.append(element("dt", term), dd);
}

function byId<T extends HTMLElement>(id: string, kind: { new (): T }): T {
  const node = document.getElementById(id);
  if (!(node instanceof kind)) {
    throw new Error(`page is missing #${id}`);
  }
  return node;
}

function start(): void {
  const app = byId("app", HTMLElement);
  const viewer = new Viewer({
    repoSelect: byId("repo-select", HTMLSelectElement),
    refSelect: byId("ref-select", HTMLSelectElement),
    status: byId("status", HTMLElement),
    app,
    graph: byId("graph", HTMLElement),
    detail: byId("detail", HTMLElement),
    churn: byId("churn", HTMLElement),
    tabs: new Map<Tab, HTMLButtonElement>([
      ["graph", byId("tab-graph", HTMLButtonElement)],
      ["churn", byId("tab-churn", HTMLButtonElement)],
    ]),
  });
  window.addEventListener("hashchange", () => {
    void viewer.show(parseRoute(location.hash));
  });
  void viewer.show(parseRoute(location.hash));
  app.dataset["ready"] = "true";
}

start();
