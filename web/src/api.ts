/**
 * Typed client for the gitscope API.
 *
 * Every response is checked at runtime against the shape the server documents,
 * with the same bounds the server applies. A body that does not match raises
 * {@link ApiFormatError}; it is never handed on as a typed value.
 */

/** Colours in the graph palette: the server colours a lane by its index modulo this. */
const LANE_COLORS = 8;
/** Largest `limit` the graph endpoint accepts, which is also the largest graph. */
const MAX_GRAPH_LIMIT = 2000;
/** Commits requested when the caller gives no limit. */
export const DEFAULT_GRAPH_LIMIT = 300;
/** Largest response body accepted, in characters. */
const MAX_RESPONSE_CHARS = 16 * 1024 * 1024;
const MAX_REPOS = 1024;
const MAX_REPO_NAME_CHARS = 256;
const MAX_REFS = 10_000;
/** Longest ref name in characters; a ref name is at most 1024 bytes, and UTF-16 is never longer than UTF-8. */
const MAX_REF_CHARS = 1024;
const MAX_EDGES = 20_000;
const MAX_PARENTS = 64;
const MAX_PATHS = 500;
const MAX_PATH_CHARS = 16_384;
const MAX_SUMMARY_CHARS = 200;
const MAX_MESSAGE_CHARS = 1_048_576;
const MAX_NAME_CHARS = 4096;
const MAX_TZ_CHARS = 16;
const BRANCH_PREFIX = "refs/heads/";
const TAG_PREFIX = "refs/tags/";
const OID_PATTERN = /^[0-9a-f]{40}$/;

/** A configured repository. */
export interface RepoInfo {
  readonly name: string;
  readonly head: string | null;
}

/** The configured repositories, in configuration order. */
export interface RepoList {
  readonly repos: readonly RepoInfo[];
}

/** A branch and the commit or object it points to. */
export interface BranchInfo {
  readonly name: string;
  readonly oid: string;
}

/** A tag, with the commit it names. */
export interface TagInfo {
  readonly name: string;
  readonly oid: string;
  readonly peeled: string;
}

/** The refs of one repository. */
export interface RefList {
  readonly head: string | null;
  readonly head_target: string | null;
  readonly branches: readonly BranchInfo[];
  readonly tags: readonly TagInfo[];
}

/** What a graph node shows about its commit. */
export interface CommitSummary {
  readonly oid: string;
  readonly message: string;
  readonly author: string;
  readonly time: number;
  readonly refs: readonly string[];
}

/** A commit placed in the graph; `row` is its position in the list. */
export interface GraphNode {
  readonly row: number;
  readonly lane: number;
  readonly color: number;
  readonly summary: CommitSummary;
}

/** A line from a child down to one of its parents, or to the bottom when `to_row` is the node count. */
export interface GraphEdge {
  readonly from_row: number;
  readonly from_lane: number;
  readonly to_row: number;
  readonly to_lane: number;
  readonly color: number;
}

/** The commit graph reached from one ref, newest first. */
export interface GraphView {
  readonly ref: string;
  readonly lanes: number;
  readonly nodes: readonly GraphNode[];
  readonly edges: readonly GraphEdge[];
}

/** Author or committer of a commit. */
export interface SignatureInfo {
  readonly name: string;
  readonly email: string;
  readonly timestamp: number;
  readonly tz: string;
}

/** A full commit and the paths it changes against its first parent. */
export interface CommitDetail {
  readonly oid: string;
  readonly tree: string;
  readonly parents: readonly string[];
  readonly author: SignatureInfo;
  readonly committer: SignatureInfo;
  readonly message: string;
  readonly paths: readonly string[];
  readonly paths_truncated: boolean;
}

/** The server answered with an error status. */
export class ApiError extends Error {
  /** HTTP status code of the answer. */
  readonly status: number;

  constructor(status: number) {
    super(`request failed with HTTP ${status}`);
    this.name = "ApiError";
    this.status = status;
  }
}

/** A response, or its body, does not have the documented shape or exceeds its bounds. */
export class ApiFormatError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "ApiFormatError";
  }
}

/** Reports whether `value` is a full lowercase hex object id (40 characters). */
export function isOid(value: string): boolean {
  return OID_PATTERN.test(value);
}

/**
 * Fetches the configured repositories.
 *
 * @throws {ApiError} on an error status; {@link ApiFormatError} on a malformed body.
 */
export async function fetchRepos(signal?: AbortSignal): Promise<RepoList> {
  return parseRepoList(await getJson("/api/repos", signal));
}

/**
 * Fetches the branches and tags of a repository.
 *
 * @throws {ApiError} on an error status; {@link ApiFormatError} on a malformed body.
 */
export async function fetchRefs(repo: string, signal?: AbortSignal): Promise<RefList> {
  return parseRefList(await getJson(`${repoPath(repo)}/refs`, signal));
}

/**
 * Fetches the first `limit` commits reachable from `ref`, newest first.
 *
 * @throws {RangeError} if `limit` is outside 1 to 2000 or `ref` is too long.
 * @throws {ApiError} on an error status; {@link ApiFormatError} on a malformed body.
 */
export async function fetchGraph(
  repo: string,
  ref: string,
  limit: number = DEFAULT_GRAPH_LIMIT,
  signal?: AbortSignal,
): Promise<GraphView> {
  if (!Number.isSafeInteger(limit) || limit < 1 || limit > MAX_GRAPH_LIMIT) {
    throw new RangeError(`limit must be an integer from 1 to ${MAX_GRAPH_LIMIT}`);
  }
  if (ref.length > MAX_REF_CHARS) {
    throw new RangeError(`ref is longer than ${MAX_REF_CHARS} characters`);
  }
  const query = new URLSearchParams({ ref, limit: String(limit) });
  const body = await getJson(`${repoPath(repo)}/graph?${query.toString()}`, signal);
  return parseGraphView(body);
}

/**
 * Fetches one commit with the paths it changes.
 *
 * @throws {RangeError} if `oid` is not a full object id.
 * @throws {ApiError} on an error status; {@link ApiFormatError} on a malformed
 *   body or a body that names another commit.
 */
export async function fetchCommit(
  repo: string,
  oid: string,
  signal?: AbortSignal,
): Promise<CommitDetail> {
  if (!isOid(oid)) {
    throw new RangeError("commit id must be 40 lowercase hex characters");
  }
  const detail = parseCommitDetail(await getJson(`${repoPath(repo)}/commits/${oid}`, signal));
  if (detail.oid !== oid) {
    throw new ApiFormatError("response describes a different commit than requested");
  }
  return detail;
}

/** Validates a repository list response. */
export function parseRepoList(value: unknown): RepoList {
  const fields = object(value, ROOT);
  const repos = fieldOf(fields, "repos", ROOT, (list, where) =>
    array(list, where, MAX_REPOS, parseRepoInfo),
  );
  if (new Set(repos.map((repo) => repo.name)).size !== repos.length) {
    malformed(`${ROOT}.repos`, "repository names must be unique");
  }
  return { repos };
}

/** Validates a refs response. */
export function parseRefList(value: unknown): RefList {
  const fields = object(value, ROOT);
  return {
    head: fieldOf(fields, "head", ROOT, optionalOid),
    head_target: fieldOf(fields, "head_target", ROOT, optionalText(MAX_REF_CHARS)),
    branches: fieldOf(fields, "branches", ROOT, (list, where) =>
      array(list, where, MAX_REFS, parseBranch),
    ),
    tags: fieldOf(fields, "tags", ROOT, (list, where) => array(list, where, MAX_REFS, parseTag)),
  };
}

/**
 * Validates a graph response, including the layout invariants that tie nodes and
 * edges together: row numbers, lanes, colours and edge endpoints must agree.
 */
export function parseGraphView(value: unknown): GraphView {
  const fields = object(value, ROOT);
  const ref = fieldOf(fields, "ref", ROOT, refText);
  const lanes = fieldOf(fields, "lanes", ROOT, (v, where) => integer(v, where, 0, MAX_EDGES));
  const nodes = fieldOf(fields, "nodes", ROOT, (list, where) =>
    array(list, where, MAX_GRAPH_LIMIT, parseNode),
  );
  const edges = fieldOf(fields, "edges", ROOT, (list, where) =>
    array(list, where, MAX_EDGES, parseEdge),
  );
  checkNodes(nodes, lanes);
  checkEdges(nodes, edges, lanes);
  return { ref, lanes, nodes, edges };
}

/** Validates a commit response. */
export function parseCommitDetail(value: unknown): CommitDetail {
  const fields = object(value, ROOT);
  const paths = fieldOf(fields, "paths", ROOT, (list, where) =>
    array(list, where, MAX_PATHS, (v, w) => text(v, w, MAX_PATH_CHARS)),
  );
  const pathsTruncated = fieldOf(fields, "paths_truncated", ROOT, flag);
  if (pathsTruncated && paths.length !== MAX_PATHS) {
    malformed(`${ROOT}.paths`, `a truncated list must hold exactly ${MAX_PATHS} paths`);
  }
  return {
    oid: fieldOf(fields, "oid", ROOT, oid),
    tree: fieldOf(fields, "tree", ROOT, oid),
    parents: fieldOf(fields, "parents", ROOT, (list, where) =>
      array(list, where, MAX_PARENTS, oid),
    ),
    author: fieldOf(fields, "author", ROOT, parseSignature),
    committer: fieldOf(fields, "committer", ROOT, parseSignature),
    message: fieldOf(fields, "message", ROOT, (v, w) => text(v, w, MAX_MESSAGE_CHARS)),
    paths,
    paths_truncated: pathsTruncated,
  };
}

/** Label of the root value in error messages. */
const ROOT = "response";

/** A parser for one value; `where` names the value in error messages. */
type Parser<T> = (value: unknown, where: string) => T;
type Fields = Record<string, unknown>;

function malformed(where: string, reason: string): never {
  throw new ApiFormatError(`malformed API response at ${where}: ${reason}`);
}

function object(value: unknown, where: string): Fields {
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    malformed(where, "expected an object");
  }
  return value as Fields;
}

function fieldOf<T>(fields: Fields, key: string, where: string, parse: Parser<T>): T {
  const path = `${where}.${key}`;
  if (!Object.hasOwn(fields, key)) {
    malformed(path, "missing");
  }
  return parse(fields[key], path);
}

function array<T>(value: unknown, where: string, max: number, item: Parser<T>): T[] {
  if (!Array.isArray(value)) {
    malformed(where, "expected an array");
  }
  const items: readonly unknown[] = value;
  if (items.length > max) {
    malformed(where, `more than ${max} items`);
  }
  return items.map((entry, index) => item(entry, `${where}[${index}]`));
}

function text(value: unknown, where: string, max: number): string {
  if (typeof value !== "string") {
    malformed(where, "expected a string");
  }
  if (value.length > max) {
    malformed(where, `longer than ${max} characters`);
  }
  return value;
}

function optionalText(max: number): Parser<string | null> {
  return (value, where) => (value === null ? null : text(value, where, max));
}

function refText(value: unknown, where: string): string {
  return text(value, where, MAX_REF_CHARS);
}

function refNamed(prefix: string): Parser<string> {
  return (value, where) => {
    const name = refText(value, where);
    if (!name.startsWith(prefix)) {
      malformed(where, `expected a name starting with ${prefix}`);
    }
    return name;
  };
}

function integer(value: unknown, where: string, min: number, max: number): number {
  if (
    typeof value !== "number" ||
    !Number.isSafeInteger(value) ||
    value < min ||
    value > max
  ) {
    malformed(where, `expected an integer from ${min} to ${max}`);
  }
  return value;
}

function timestamp(value: unknown, where: string): number {
  return integer(value, where, Number.MIN_SAFE_INTEGER, Number.MAX_SAFE_INTEGER);
}

function flag(value: unknown, where: string): boolean {
  if (typeof value !== "boolean") {
    malformed(where, "expected a boolean");
  }
  return value;
}

function oid(value: unknown, where: string): string {
  if (typeof value !== "string" || !isOid(value)) {
    malformed(where, "expected 40 lowercase hex characters");
  }
  return value;
}

function optionalOid(value: unknown, where: string): string | null {
  return value === null ? null : oid(value, where);
}

function nameText(value: unknown, where: string): string {
  return text(value, where, MAX_NAME_CHARS);
}

function repoName(value: unknown, where: string): string {
  return text(value, where, MAX_REPO_NAME_CHARS);
}

function subject(value: unknown, where: string): string {
  const message = text(value, where, MAX_SUMMARY_CHARS * 4);
  if (Array.from(message).length > MAX_SUMMARY_CHARS) {
    malformed(where, `longer than ${MAX_SUMMARY_CHARS} characters`);
  }
  return message;
}

function parseRepoInfo(value: unknown, where: string): RepoInfo {
  const fields = object(value, where);
  return {
    name: fieldOf(fields, "name", where, repoName),
    head: fieldOf(fields, "head", where, optionalOid),
  };
}

function parseBranch(value: unknown, where: string): BranchInfo {
  const fields = object(value, where);
  return {
    name: fieldOf(fields, "name", where, refNamed(BRANCH_PREFIX)),
    oid: fieldOf(fields, "oid", where, oid),
  };
}

function parseTag(value: unknown, where: string): TagInfo {
  const fields = object(value, where);
  return {
    name: fieldOf(fields, "name", where, refNamed(TAG_PREFIX)),
    oid: fieldOf(fields, "oid", where, oid),
    peeled: fieldOf(fields, "peeled", where, oid),
  };
}

function parseSummary(value: unknown, where: string): CommitSummary {
  const fields = object(value, where);
  return {
    oid: fieldOf(fields, "oid", where, oid),
    message: fieldOf(fields, "message", where, subject),
    author: fieldOf(fields, "author", where, nameText),
    time: fieldOf(fields, "time", where, timestamp),
    refs: fieldOf(fields, "refs", where, (list, at) =>
      array(list, at, MAX_REFS, refText),
    ),
  };
}

function parseNode(value: unknown, where: string): GraphNode {
  const fields = object(value, where);
  return {
    row: fieldOf(fields, "row", where, (v, at) => integer(v, at, 0, MAX_GRAPH_LIMIT - 1)),
    lane: fieldOf(fields, "lane", where, (v, at) => integer(v, at, 0, MAX_EDGES - 1)),
    color: fieldOf(fields, "color", where, (v, at) => integer(v, at, 0, LANE_COLORS - 1)),
    summary: fieldOf(fields, "summary", where, parseSummary),
  };
}

function parseEdge(value: unknown, where: string): GraphEdge {
  const fields = object(value, where);
  return {
    from_row: fieldOf(fields, "from_row", where, (v, at) =>
      integer(v, at, 0, MAX_GRAPH_LIMIT - 1),
    ),
    from_lane: fieldOf(fields, "from_lane", where, (v, at) => integer(v, at, 0, MAX_EDGES - 1)),
    to_row: fieldOf(fields, "to_row", where, (v, at) => integer(v, at, 0, MAX_GRAPH_LIMIT)),
    to_lane: fieldOf(fields, "to_lane", where, (v, at) => integer(v, at, 0, MAX_EDGES - 1)),
    color: fieldOf(fields, "color", where, (v, at) => integer(v, at, 0, LANE_COLORS - 1)),
  };
}

function parseSignature(value: unknown, where: string): SignatureInfo {
  const fields = object(value, where);
  return {
    name: fieldOf(fields, "name", where, nameText),
    email: fieldOf(fields, "email", where, nameText),
    timestamp: fieldOf(fields, "timestamp", where, timestamp),
    tz: fieldOf(fields, "tz", where, (v, at) => text(v, at, MAX_TZ_CHARS)),
  };
}

/** Checks that node rows, lanes and colours are consistent with their positions. */
function checkNodes(nodes: readonly GraphNode[], lanes: number): void {
  nodes.forEach((node, index) => {
    const where = `${ROOT}.nodes[${index}]`;
    if (node.row !== index) {
      malformed(`${where}.row`, "must equal the node's position");
    }
    if (node.lane >= lanes) {
      malformed(`${where}.lane`, "must be below the lane count");
    }
    if (node.color !== node.lane % LANE_COLORS) {
      malformed(`${where}.color`, "must be the lane modulo 8");
    }
  });
}

/** Checks that every edge joins the lanes of the nodes it names, or runs to the bottom. */
function checkEdges(nodes: readonly GraphNode[], edges: readonly GraphEdge[], lanes: number): void {
  const count = nodes.length;
  edges.forEach((edge, index) => {
    const where = `${ROOT}.edges[${index}]`;
    const child = nodes[edge.from_row];
    if (child === undefined) {
      malformed(`${where}.from_row`, "must name a node");
    }
    if (edge.from_lane !== child.lane) {
      malformed(`${where}.from_lane`, "must equal the lane of its child");
    }
    if (edge.to_row <= edge.from_row || edge.to_row > count) {
      malformed(`${where}.to_row`, "must be below from_row and at most the node count");
    }
    if (edge.to_row === count) {
      if (edge.to_lane !== edge.from_lane) {
        malformed(`${where}.to_lane`, "a stub edge keeps the lane of its child");
      }
    } else if (edge.to_lane !== nodes[edge.to_row]?.lane) {
      malformed(`${where}.to_lane`, "must equal the lane of its parent");
    }
    if (edge.to_lane >= lanes) {
      malformed(`${where}.to_lane`, "must be below the lane count");
    }
    if (edge.color !== edge.to_lane % LANE_COLORS) {
      malformed(`${where}.color`, "must be the lane modulo 8");
    }
  });
}

async function getJson(url: string, signal?: AbortSignal): Promise<unknown> {
  const response = await fetch(url, {
    headers: { Accept: "application/json" },
    cache: "no-store",
    signal,
  });
  if (!response.ok) {
    throw new ApiError(response.status);
  }
  const declared = response.headers.get("content-length");
  if (declared !== null && Number(declared) > MAX_RESPONSE_CHARS) {
    throw new ApiFormatError("response body is too large");
  }
  const body = await response.text();
  if (body.length > MAX_RESPONSE_CHARS) {
    throw new ApiFormatError("response body is too large");
  }
  try {
    return JSON.parse(body) as unknown;
  } catch {
    throw new ApiFormatError("response body is not JSON");
  }
}

function repoPath(repo: string): string {
  return `/api/repos/${encodeURIComponent(repo)}`;
}
