/** Text helpers for the viewer: short ids, commit messages, dates and ref names. */

import { isOid } from "./api";

const MINUTE = 60;
const HOUR = 60 * MINUTE;
const DAY = 24 * HOUR;
const MONTH = 30 * DAY;
const YEAR = 365 * DAY;
/** Relative-time units, largest first. */
const UNITS: readonly (readonly [number, string])[] = [
  [YEAR, "year"],
  [MONTH, "month"],
  [DAY, "day"],
  [HOUR, "hour"],
  [MINUTE, "minute"],
];
const MIN_SHORT_OID = 4;
const MAX_SHORT_OID = 40;
const TIMEZONE_PATTERN = /^([+-])(\d{2})(\d{2})$/;
const BRANCH_PREFIX = "refs/heads/";
const TAG_PREFIX = "refs/tags/";
const NO_MESSAGE = "(no message)";

/**
 * Shortens an object id to its first `length` characters.
 *
 * @throws {RangeError} if `oid` is not a full object id, or `length` is outside 4 to 40.
 */
export function shortOid(oid: string, length = 7): string {
  if (!isOid(oid)) {
    throw new RangeError("expected 40 lowercase hex characters");
  }
  if (!Number.isInteger(length) || length < MIN_SHORT_OID || length > MAX_SHORT_OID) {
    throw new RangeError(`length must be an integer from ${MIN_SHORT_OID} to ${MAX_SHORT_OID}`);
  }
  return oid.slice(0, length);
}

/** Returns the first line of a commit message, trimmed, or a placeholder when it is empty. */
export function commitSubject(message: string): string {
  const subject = (message.split("\n", 1)[0] ?? "").trim();
  return subject === "" ? NO_MESSAGE : subject;
}

/** Returns the lines after the subject, without the blank lines that separate them. */
export function commitBody(message: string): string {
  const newline = message.indexOf("\n");
  if (newline === -1) {
    return "";
  }
  return message
    .slice(newline + 1)
    .replace(/^(?:[ \t]*\r?\n)+/, "")
    .trimEnd();
}

/**
 * Names a ref for display, as `git log` does: `refs/heads/x` becomes `x`,
 * `refs/tags/x` becomes `tag: x`, and any other name is returned unchanged.
 */
export function shortRefName(ref: string): string {
  if (ref.startsWith(BRANCH_PREFIX)) {
    return ref.slice(BRANCH_PREFIX.length);
  }
  if (ref.startsWith(TAG_PREFIX)) {
    return `tag: ${ref.slice(TAG_PREFIX.length)}`;
  }
  return ref;
}

/**
 * Formats a commit time in the author's own offset, as `YYYY-MM-DD HH:MM +ZZZZ`.
 * A `tz` that is not `+HHMM` or `-HHMM` is shown as given, at offset zero.
 *
 * @throws {RangeError} if `timestamp` is not a safe integer or out of the date range.
 */
export function formatCommitDate(timestamp: number, tz: string): string {
  assertTimestamp(timestamp);
  const local = new Date((timestamp + utcOffsetMinutes(tz) * MINUTE) * 1000);
  if (Number.isNaN(local.getTime())) {
    throw new RangeError("timestamp is out of the date range");
  }
  const date = `${local.getUTCFullYear()}-${pad(local.getUTCMonth() + 1)}-${pad(local.getUTCDate())}`;
  return `${date} ${pad(local.getUTCHours())}:${pad(local.getUTCMinutes())} ${tz}`;
}

/**
 * Describes how long before `now` a commit was made, in English, such as
 * `3 hours ago`. Times less than a minute old, and times in the future, read `just now`.
 *
 * @throws {RangeError} if either argument is not a safe integer.
 */
export function formatRelativeTime(timestamp: number, now: number): string {
  assertTimestamp(timestamp);
  assertTimestamp(now);
  const elapsed = now - timestamp;
  const unit = UNITS.find(([seconds]) => elapsed >= seconds);
  if (unit === undefined) {
    return "just now";
  }
  const [seconds, name] = unit;
  const count = Math.floor(elapsed / seconds);
  return `${count} ${name}${count === 1 ? "" : "s"} ago`;
}

function assertTimestamp(value: number): void {
  if (!Number.isSafeInteger(value)) {
    throw new RangeError("timestamp must be a safe integer");
  }
}

function utcOffsetMinutes(tz: string): number {
  const match = TIMEZONE_PATTERN.exec(tz);
  if (match === null) {
    return 0;
  }
  const [, sign, hours, minutes] = match;
  const total = Number(hours) * 60 + Number(minutes);
  return sign === "-" ? -total : total;
}

function pad(value: number): string {
  return String(value).padStart(2, "0");
}
