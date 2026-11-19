import test from "node:test";
import assert from "node:assert/strict";
import {
  totals,
  filterRows,
  groupRows,
  timeline,
  csv,
  providerOf,
  ledgerColumns,
  ledgerRows,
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

const providers = new Map([["a", "claude"], ["b", "claude"], ["c", "codex"]]);
const mixed = [
  ...rows,
  { ...rows[0], project: "my-agent", model: "codex/gpt", account: "c" },
];
test("provider comes from the account, then the account id, then the model", () => {
  assert.equal(providerOf({ account: "a" }, providers), "claude");
  assert.equal(providerOf({ account: "claude-b" }), "claude");
  assert.equal(providerOf({ account: "x", model: "anthropic/sonnet" }), "claude");
  assert.equal(providerOf({ account: "x", model: "agy/gemini" }), "agy");
  assert.equal(providerOf({ account: "x", model: "mystery" }), "unknown");
});
test("provider is only its own column when no model or subscription is grouped", () => {
  assert.deepEqual(ledgerColumns(["project", "provider"]).columns, ["project", "provider"]);
  assert.deepEqual(ledgerColumns(["provider", "model"]).columns, ["model"]);
  assert.equal(ledgerColumns(["account"]).providerImplied, true);
  assert.deepEqual(ledgerColumns(["account", "project", "model"]).columns, ["project", "model", "account"]);
  assert.deepEqual(ledgerColumns([]).columns, []);
});
test("merging subscriptions, per project or overall, never changes the totals", () => {
  const all = totals(mixed).total_tokens;
  const byProvider = ledgerRows(mixed, ["provider"], providers);
  assert.equal(byProvider.length, 2);
  assert.equal(byProvider.find((r) => r.provider === "claude").total_tokens, 68);
  const perProject = ledgerRows(mixed, ["project", "provider"], providers);
  assert.equal(perProject.length, 3);
  assert.ok(perProject.some((r) => r.project === "my-agent" && r.provider === "claude" && r.total_tokens === 58));
  assert.equal(ledgerRows(mixed, ["project", "model", "account"], providers).length, 4);
  const everything = ledgerRows(mixed, [], providers);
  assert.equal(everything.length, 1);
  for (const view of [byProvider, perProject, everything])
    assert.equal(totals(view).total_tokens, all);
});
