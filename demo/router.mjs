// A line-for-line port of Router._evaluate / Router._choose (src/localrouter/routing.py), so the
// static demo's Routing page previews policies exactly as the server would. Kept honest by
// tests/test_demo_router.mjs, which replays previews the real router produced.

const WINDOWS = ["five_hour", "seven_day"];

const clock = (t) => new Date(t * 1000).toISOString().slice(0, 16).replace("T", " ") + " UTC";
const fixed0 = (n) => n.toFixed(0);
const g = (n) => String(Number(n));

export function evaluate(accounts, provider, policy, now, quotaMaxAge, recheckAfter = 900) {
  const rows = [];
  for (const account of accounts) {
    if (account.provider !== provider) continue;
    const state = account.state || { cooldown: 0, last_used: 0 };
    const observations = (account.quota || []).filter((q) => q.resets > now);
    const fresh = {};
    for (const q of observations) if (now - q.observed <= quotaMaxAge) fresh[q.window] = q.used;
    const complete = WINDOWS.every((w) => w in fresh);
    const reserved = observations.filter(
      (q) => policy.reserve_enabled && q.used >= 100 - policy[q.window + "_reserve"],
    );
    const exhausted = observations.filter((q) => q.used >= 100);
    let status = "available";
    let detail = "Available";
    let wait = null;
    if (!account.enabled) {
      status = "disabled";
      detail = "disabled in config";
    } else if (state.cooldown > now) {
      wait = state.cooldown - now;
      status = "cooldown";
      detail = `cooling down for ${fixed0(wait)}s after a failure`;
    } else if (exhausted.length) {
      wait = Math.max(...exhausted.map((q) => q.resets - now));
      const q = exhausted.reduce((a, b) => (b.resets > a.resets ? b : a));
      status = "exhausted";
      detail = `${q.window} quota at ${fixed0(q.used)}% until ${clock(q.resets)}`;
    } else if (reserved.length) {
      wait = Math.max(...reserved.map((q) => q.resets - now));
      status = "reserved";
      detail =
        "Remaining allowance reserved for priority requests: " +
        reserved.map((q) => `${q.window} at ${g(q.used)}% until ${clock(q.resets)}`).join("; ");
    } else if (!complete) {
      status = "unknown";
      detail = "Missing or stale quota observations";
    }
    const blockers = { exhausted, reserved }[status] || [];
    const stale =
      blockers.length > 0 && now - Math.max(...blockers.map((q) => q.observed)) > recheckAfter;
    let score = null;
    if (complete) {
      const short = fresh.five_hour;
      const weekly = fresh.seven_day;
      score = {
        balanced: Math.max(short, weekly),
        five_hour: short,
        weekly,
        custom: policy.five_hour_weight * short + (1 - policy.five_hour_weight) * weekly,
      }[policy.mode] ?? null;
    }
    const priority = ["available", "reserved", "unknown"].includes(status);
    const normal =
      priority && status !== "reserved" && (complete || policy.unknown_quota === "allow");
    rows.push({
      id: account.id,
      status,
      detail,
      retry_after: wait,
      normal_retry_after:
        status === "exhausted" || status === "reserved"
          ? Math.max(...[...exhausted, ...reserved].map((q) => q.resets - now))
          : wait,
      quota: observations.map((q) => ({ ...q, fresh: now - q.observed <= quotaMaxAge })),
      complete,
      normal,
      priority,
      score,
      stale_block: stale,
      last_used: state.last_used,
    });
  }
  return rows;
}

const compare = (a, b) => {
  for (let i = 0; i < a.length; i++) {
    if (a[i] < b[i]) return -1;
    if (a[i] > b[i]) return 1;
  }
  return 0;
};

export function choose(rows, policy, priority) {
  let candidates = rows.filter((r) => (priority ? r.priority : r.normal));
  if (priority && candidates.some((r) => r.status !== "reserved"))
    candidates = candidates.filter((r) => r.status !== "reserved");
  if (!candidates.length) return { ranking: [], reason: null };
  const complete = candidates.every((r) => r.complete);
  let key;
  let reason;
  if (policy.mode === "least_recently_used" || !complete) {
    key = (r) => [r.last_used, r.id];
    reason =
      policy.mode === "least_recently_used"
        ? "least_recently_used"
        : "least_recently_used_quota_unknown";
  } else {
    key = (r) => [r.score, r.last_used, r.id];
    reason = policy.mode === "balanced" ? "lowest_observed_usage" : `lowest_${policy.mode}_usage`;
  }
  candidates = [...candidates].sort((a, b) => compare(key(a), key(b)));
  if (candidates[0].status === "reserved") reason += "_priority_reserve";
  return { ranking: candidates, reason };
}

export function preview(accounts, provider, policy, now, quotaMaxAge) {
  const rows = evaluate(accounts, provider, policy, now, quotaMaxAge);
  const result = { policy, accounts: rows };
  for (const [priority, name] of [
    [false, "normal"],
    [true, "priority"],
  ]) {
    const { ranking, reason } = choose(rows, policy, priority);
    result[name] = {
      account: ranking.length ? ranking[0].id : null,
      reason,
      ranking: ranking.map((r) => r.id),
    };
  }
  return result;
}
