export const counters = [
  "requests",
  "errors",
  "input",
  "cache_read",
  "cache_write",
  "output",
  "duration_ms",
  "prompt_tokens",
  "total_tokens",
];
export function totals(rows) {
  return rows.reduce(
    (sum, row) => {
      for (const key of counters) sum[key] += Number(row[key] || 0);
      return sum;
    },
    Object.fromEntries(counters.map((key) => [key, 0])),
  );
}
export function filterRows(rows, filters) {
  const needle = (filters.search || "").toLocaleLowerCase();
  return rows.filter(
    (row) =>
      ["project", "model", "account"].every(
        (key) => !filters[key] || row[key] === filters[key],
      ) &&
      (!needle ||
        ["project", "model", "account"].some((key) =>
          String(row[key] || "")
            .toLocaleLowerCase()
            .includes(needle),
        )),
  );
}
export function groupRows(rows, keys) {
  const groups = new Map();
  for (const row of rows) {
    const id = JSON.stringify(keys.map((key) => row[key]));
    if (!groups.has(id))
      groups.set(id, {
        ...Object.fromEntries(keys.map((key) => [key, row[key]])),
        ...totals([]),
      });
    const target = groups.get(id);
    for (const key of counters) target[key] += Number(row[key] || 0);
  }
  return [...groups.values()];
}
export const ledgerDimensions = ["project", "provider", "model", "account"];
const providerIds = ["claude", "codex", "agy"];
// A row's provider: from the configured account if known, else from the account id or model prefix.
export function providerOf(row, byAccount = new Map()) {
  if (byAccount.has(row.account)) return byAccount.get(row.account);
  const fromAccount = String(row.account || "").split("-")[0];
  if (providerIds.includes(fromAccount)) return fromAccount;
  const prefix = String(row.model || "").split("/")[0];
  if (prefix === "anthropic") return "claude";
  return providerIds.includes(prefix) ? prefix : "unknown";
}
// The ledger's columns for a chosen "group by" set. Every model and every subscription belongs to
// exactly one provider, so Provider adds nothing beside either and is only its own column when
// neither is grouped. No columns at all is one row for everything.
export function ledgerColumns(selected) {
  const on = new Set(selected);
  const providerImplied = on.has("model") || on.has("account");
  return {
    providerImplied,
    columns: ledgerDimensions.filter((dim) =>
      dim === "provider" ? on.has(dim) && !providerImplied : on.has(dim),
    ),
  };
}
export function ledgerRows(rows, selected, byAccount) {
  const { columns } = ledgerColumns(selected);
  return groupRows(
    rows.map((row) => ({ ...row, provider: providerOf(row, byAccount) })),
    columns,
  );
}
export function timeline(rows, since, now, granularity, all = false) {
  const step = granularity === "hour" ? 3600 : 86400;
  const first =
    all && rows.length
      ? rows.reduce((first, row) => Math.min(first, row.period), Infinity)
      : since;
  // An empty all-time view needs one honest, empty bucket, not a century of zeroes.
  const start =
    all && !rows.length
      ? Math.floor(now / step) * step
      : Math.floor(first / step) * step;
  const periods = new Map(
    groupRows(rows, ["period"]).map((row) => [row.period, row]),
  );
  const output = [];
  for (let period = start; period <= now; period += step)
    output.push({ period, ...totals([]), ...(periods.get(period) || {}) });
  return output;
}
export function csv(rows) {
  const columns = ["period_utc", "project", "model", "account", ...counters];
  const quote = (raw) => {
    let text = String(raw ?? "");
    if (/^[=+@\-\t\r\n]/.test(text)) text = "'" + text;
    return '"' + text.replaceAll('"', '""') + '"';
  };
  return [
    columns.join(","),
    ...rows.map((row) =>
      [
        new Date(row.period * 1000).toISOString(),
        row.project,
        row.model,
        row.account,
        ...counters.map((key) => row[key] || 0),
      ]
        .map(quote)
        .join(","),
    ),
  ].join("\r\n");
}
