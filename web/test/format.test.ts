import { describe, expect, it } from "vitest";

import {
  commitBody,
  commitSubject,
  formatCommitDate,
  formatRelativeTime,
  shortOid,
  shortRefName,
} from "../src/format";
import { oidOf } from "./fixtures";

const MINUTE = 60;
const HOUR = 3600;
const DAY = 86_400;
const MONTH = 30 * DAY;
const YEAR = 365 * DAY;
/** 2023-11-14 22:13:20 UTC. */
const EPOCH = 1_700_000_000;

describe("shortOid", () => {
  it("keeps the first seven characters by default", () => {
    expect(shortOid(oidOf(0xabcdef))).toBe("0000000");
    expect(shortOid("abcdef0".padEnd(40, "1"))).toBe("abcdef0");
  });

  it("takes the requested length", () => {
    const oid = "0123456789abcdef".repeat(3).slice(0, 40);
    expect(shortOid(oid, 4)).toBe("0123");
    expect(shortOid(oid, 40)).toBe(oid);
  });

  it("rejects anything that is not a full lowercase object id", () => {
    expect(() => shortOid("abc")).toThrow(RangeError);
    expect(() => shortOid("A".repeat(40))).toThrow(RangeError);
    expect(() => shortOid(`${"a".repeat(39)}g`)).toThrow(RangeError);
  });

  it("rejects lengths outside 4 to 40", () => {
    const oid = oidOf(1);
    for (const length of [3, 41, 4.5, Number.NaN]) {
      expect(() => shortOid(oid, length)).toThrow(RangeError);
    }
  });
});

describe("commitSubject and commitBody", () => {
  it("takes the first line as the subject", () => {
    expect(commitSubject("Fix the parser\n\nDetails here")).toBe("Fix the parser");
  });

  it("drops a carriage return and surrounding spaces from the subject", () => {
    expect(commitSubject("  Windows line\r\nnext")).toBe("Windows line");
  });

  it("uses a placeholder for an empty or blank subject", () => {
    expect(commitSubject("")).toBe("(no message)");
    expect(commitSubject("   \n\nbody")).toBe("(no message)");
  });

  it("returns the lines after the subject without the blank lines before them", () => {
    expect(commitBody("Subject\n\n\nFirst\nSecond\n\n")).toBe("First\nSecond");
    expect(commitBody("Subject\r\n\r\nCRLF body\r\n")).toBe("CRLF body");
  });

  it("returns nothing for a subject without a body", () => {
    expect(commitBody("Subject")).toBe("");
    expect(commitBody("Subject\n")).toBe("");
    expect(commitBody("Subject\n\n   \n")).toBe("");
  });
});

describe("shortRefName", () => {
  it("shows branches by their name and tags with a prefix", () => {
    expect(shortRefName("refs/heads/feature/x")).toBe("feature/x");
    expect(shortRefName("refs/tags/v1.0")).toBe("tag: v1.0");
  });

  it("returns other names unchanged", () => {
    expect(shortRefName("HEAD")).toBe("HEAD");
    expect(shortRefName("refs/remotes/origin/main")).toBe("refs/remotes/origin/main");
  });
});

describe("formatCommitDate", () => {
  it("formats the UTC wall clock for a +0000 offset", () => {
    expect(formatCommitDate(EPOCH, "+0000")).toBe("2023-11-14 22:13 +0000");
  });

  it("applies the author's offset to the wall clock", () => {
    expect(formatCommitDate(EPOCH, "+0100")).toBe("2023-11-14 23:13 +0100");
    expect(formatCommitDate(EPOCH, "-0530")).toBe("2023-11-14 16:43 -0530");
  });

  it("rolls the date over across midnight and the year end", () => {
    expect(formatCommitDate(0, "+0130")).toBe("1970-01-01 01:30 +0130");
    expect(formatCommitDate(1_704_067_199, "+0000")).toBe("2023-12-31 23:59 +0000");
    expect(formatCommitDate(1_704_067_199, "+0001")).toBe("2024-01-01 00:00 +0001");
  });

  it("shows a timestamp before the epoch", () => {
    expect(formatCommitDate(-1, "+0000")).toBe("1969-12-31 23:59 +0000");
  });

  it("shows an unusual zone as given, at offset zero", () => {
    expect(formatCommitDate(EPOCH, "UTC")).toBe("2023-11-14 22:13 UTC");
    expect(formatCommitDate(EPOCH, "+01")).toBe("2023-11-14 22:13 +01");
  });

  it("rejects timestamps that are not safe integers or are out of range", () => {
    expect(() => formatCommitDate(1.5, "+0000")).toThrow(RangeError);
    expect(() => formatCommitDate(Number.MAX_SAFE_INTEGER, "+0000")).toThrow(RangeError);
  });
});

describe("formatRelativeTime", () => {
  const now = 1_000_000_000;

  it("reads a minute or less, and future times, as just now", () => {
    expect(formatRelativeTime(now, now)).toBe("just now");
    expect(formatRelativeTime(now - (MINUTE - 1), now)).toBe("just now");
    expect(formatRelativeTime(now + HOUR, now)).toBe("just now");
  });

  it("uses singular and plural units", () => {
    expect(formatRelativeTime(now - MINUTE, now)).toBe("1 minute ago");
    expect(formatRelativeTime(now - 5 * MINUTE, now)).toBe("5 minutes ago");
    expect(formatRelativeTime(now - HOUR, now)).toBe("1 hour ago");
    expect(formatRelativeTime(now - DAY, now)).toBe("1 day ago");
    expect(formatRelativeTime(now - 2 * DAY, now)).toBe("2 days ago");
  });

  it("switches to months and years at 30 and 365 days", () => {
    expect(formatRelativeTime(now - (MONTH - 1), now)).toBe("29 days ago");
    expect(formatRelativeTime(now - MONTH, now)).toBe("1 month ago");
    expect(formatRelativeTime(now - (YEAR - 1), now)).toBe("12 months ago");
    expect(formatRelativeTime(now - YEAR, now)).toBe("1 year ago");
    expect(formatRelativeTime(now - 3 * YEAR, now)).toBe("3 years ago");
  });

  it("rejects arguments that are not safe integers", () => {
    expect(() => formatRelativeTime(Number.NaN, now)).toThrow(RangeError);
    expect(() => formatRelativeTime(now, 1.5)).toThrow(RangeError);
  });
});
