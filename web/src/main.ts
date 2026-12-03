/** Page controller: repository and ref selectors, the commit graph and the commit panel. */

import {
  ApiError,
  ApiFormatError,
  DEFAULT_GRAPH_LIMIT,
  fetchCommit,
  fetchGraph,
  fetchRefs,
  fetchRepos,
  type CommitDetail,
  type RefList,
} from "./api";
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
  readonly #detail: HTMLElement;
  readonly #graph: CommitGraph;
  #repoNames: readonly string[] | null = null;
  #refs: RefChoices | null = null;
  #shown: Shown | null = null;
  #shownDetail: ShownDetail | null = null;
  #navigation = 0;

  constructor(
    repoSelect: HTMLSelectElement,
    refSelect: HTMLSelectElement,
    status: HTMLElement,
    detail: HTMLElement,
    graphContainer: HTMLElement,
  ) {
    this.#repoSelect = repoSelect;
    this.#refSelect = refSelect;
    this.#status = status;
    this.#detail = detail;
    this.#graph = new CommitGraph(graphContainer, (oid) => {
      const shown = this.#shown;
      if (shown !== null) {
        void this.show({ repo: shown.repo, ref: shown.ref, oid });
      }
    });
    repoSelect.addEventListener("change", () => {
      void this.show({ repo: repoSelect.value, ref: null, oid: null });
    });
    refSelect.addEventListener("change", () => {
      void this.show({ repo: repoSelect.value, ref: refSelect.value, oid: null });
    });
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

function element<K extends keyof HTMLElementTagNameMap>(tag: K, text?: string): HTMLElementTagNameMap[K] {
  const node = document.createElement(tag);
  if (text !== undefined) {
    node.textContent = text;
  }
  return node;
}

function byId<T extends HTMLElement>(id: string, kind: { new (): T }): T {
  const node = document.getElementById(id);
  if (!(node instanceof kind)) {
    throw new Error(`page is missing #${id}`);
  }
  return node;
}

function start(): void {
  const viewer = new Viewer(
    byId("repo-select", HTMLSelectElement),
    byId("ref-select", HTMLSelectElement),
    byId("status", HTMLElement),
    byId("detail", HTMLElement),
    byId("graph", HTMLElement),
  );
  window.addEventListener("hashchange", () => {
    void viewer.show(parseRoute(location.hash));
  });
  void viewer.show(parseRoute(location.hash));
  byId("app", HTMLElement).dataset["ready"] = "true";
}

start();
