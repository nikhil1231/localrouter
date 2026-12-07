// The static demo previews routing policies in the browser with a JavaScript port of the router.
// These cases were produced by the real Python router (scripts/demo_fixtures.py); the port must
// agree with every one of them.
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { preview } from "../demo/router.mjs";

const fixture = (name) =>
  JSON.parse(readFileSync(new URL(`../demo/fixtures/${name}`, import.meta.url)));
const snapshot = fixture("usage-7.json");
const cases = fixture("preview-cases.json");

test("the demo's router port matches the real router on every recorded case", () => {
  assert.ok(cases.length >= 10);
  for (const expected of cases) {
    const actual = preview(
      snapshot.accounts,
      expected.provider,
      expected.policy,
      expected.now,
      snapshot.quota_max_age,
    );
    const label = `${expected.provider} ${JSON.stringify(expected.policy)}`;
    for (const name of ["normal", "priority"])
      assert.deepEqual(actual[name], expected[name], `${label}: ${name}`);
    assert.deepEqual(
      actual.accounts.map(({ id, status, detail, normal, priority, score, complete }) => ({
        id, status, detail, normal, priority, score, complete,
      })),
      expected.accounts.map(({ id, status, detail, normal, priority, score, complete }) => ({
        id, status, detail, normal, priority, score, complete,
      })),
      label,
    );
  }
});
