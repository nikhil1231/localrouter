import test from "node:test";
import assert from "node:assert/strict";
import {
  totals,
  filterRows,
  groupRows,
  timeline,
  csv,
} from "../src/localrouter/web/data.mjs";

const rows = [
  {
    period: 86400,
    project: "my-agent",
    model: "sonnet",
    account: "a",
    requests: 2,
    input: 5,
    cache_read: 20,
    cache_write: 10,
    output: 3,
    prompt_tokens: 35,
    total_tokens: 38,
    duration_ms: 1000,
  },
  {
    period: 172800,
    project: "my-agent",
    model: "opus",
    account: "b",
    requests: 1,
    errors: 1,
    input: 7,
    cache_read: 8,
    cache_write: 0,
    output: 5,
    prompt_tokens: 15,
    total_tokens: 20,
    duration_ms: 2000,
  },
  {
    period: 172800,
    project: "lookout",
    model: "sonnet",
    account: "a",
    requests: 3,
    errors: 0,
    input: 2,
    cache_read: 0,
    cache_write: 0,
    output: 8,
    prompt_tokens: 2,
    total_tokens: 10,
    duration_ms: 3000,
  },
];
test("token and request totals count each bucket once, including errors and cache", () => {
  const total = totals(rows);
  assert.equal(total.requests, 6);
  assert.equal(total.errors, 1);
  assert.equal(total.prompt_tokens, 52);
  assert.equal(total.total_tokens, 68);
  assert.equal(
    total.total_tokens,
    total.input + total.cache_read + total.cache_write + total.output,
  );
  assert.equal(
    groupRows(rows, ["project"]).find((row) => row.project === "my-agent")
      .total_tokens,
    58,
  );
});
test("project, model, account and search filters compose without changing source data", () => {
  assert.equal(filterRows(rows, { project: "my-agent" }).length, 2);
  assert.equal(
    filterRows(rows, { project: "my-agent", account: "a", model: "sonnet" })
      .length,
    1,
  );
  assert.equal(filterRows(rows, { search: "OPUS" })[0].account, "b");
  assert.equal(filterRows(rows, { project: "missing" }).length, 0);
  assert.equal(rows.length, 3);
});
test("timeline zero-fills gaps without changing recorded totals", () => {
  const points = timeline(rows, 0, 86400 * 3, "day");
  assert.equal(points.length, 4);
  assert.equal(points[0].requests, 0);
  assert.equal(points[3].requests, 0);
  assert.equal(totals(points).total_tokens, 68);
  assert.equal(timeline(rows, -100000000, 86400 * 3, "day", true).length, 3);
  assert.equal(timeline([], -100000000, 86400 * 3, "day", true).length, 1);
});
test("export preserves exact values and neutralises spreadsheet formulas", () => {
  const text = csv([{ ...rows[0], project: '=malicious, "formula"' }]);
  assert.ok(text.includes('"\'=malicious, ""formula"""'));
  assert.ok(text.includes("1970-01-02T00:00:00.000Z"));
  assert.ok(text.endsWith(',"1000","35","38"'));
});
