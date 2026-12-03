/**
 * Hash routes of the viewer, `#/<repo>/<ref>/<oid>`.
 *
 * Each segment is percent-encoded, so a ref such as `refs/heads/main` is one
 * segment. The segments are nested: a ref needs a repository and an id needs a
 * ref, so a segment after a missing one is dropped. A hash that cannot be read
 * gives the empty route.
 */

import { isOid } from "./api";

/** The repository, ref and commit named by the hash; `null` where not chosen. */
export interface Route {
  readonly repo: string | null;
  readonly ref: string | null;
  readonly oid: string | null;
}

/** Longest hash accepted, in characters. */
const MAX_HASH_CHARS = 4096;
const MAX_SEGMENTS = 3;
const EMPTY: Route = { repo: null, ref: null, oid: null };

/** Reads a location hash. Unknown, malformed or oversized input gives the empty route. */
export function parseRoute(hash: string): Route {
  if (hash.length > MAX_HASH_CHARS) {
    return EMPTY;
  }
  const path = hash.startsWith("#") ? hash.slice(1) : hash;
  if (!path.startsWith("/")) {
    return EMPTY;
  }
  const segments = path.slice(1).split("/");
  if (segments.length > MAX_SEGMENTS) {
    return EMPTY;
  }
  let decoded: string[];
  try {
    decoded = segments.map((segment) => decodeURIComponent(segment));
  } catch {
    return EMPTY;
  }
  const [repo, ref, oid] = decoded;
  if (repo === undefined || repo === "") {
    return EMPTY;
  }
  if (ref === undefined || ref === "") {
    return { repo, ref: null, oid: null };
  }
  return { repo, ref, oid: oid !== undefined && isOid(oid) ? oid : null };
}

/** Writes a route as a location hash, starting with `#/`. */
export function formatRoute(route: Route): string {
  const parts: string[] = [];
  for (const part of [route.repo, route.ref, route.oid]) {
    if (part === null) {
      break;
    }
    parts.push(encodeURIComponent(part));
  }
  return `#/${parts.join("/")}`;
}
