import assert from "node:assert/strict";
import { test } from "node:test";

process.env.TZ = "Asia/Tokyo"; // ahead of UTC: toISOString() gave yesterday here
const { localDateStr, etOffsetMinutes } = await import("../../lib/localDate.ts");

test("local midnight keeps its own calendar day east of UTC", () => {
  const d = new Date(2026, 11, 21);
  assert.equal(d.toISOString().slice(0, 10), "2026-12-20"); // the old behaviour
  assert.equal(localDateStr(d), "2026-12-21");
});

test("New York offset follows New York's summer time, not the user's", () => {
  assert.equal(etOffsetMinutes(new Date("2026-07-01T12:00:00Z")), 240);
  assert.equal(etOffsetMinutes(new Date("2026-12-01T12:00:00Z")), 300);
  assert.equal(etOffsetMinutes(new Date("2026-07-01T02:00:00Z")), 240); // previous day in New York
});
