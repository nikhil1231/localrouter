import {
  totals,
  filterRows,
  groupRows,
  timeline,
  csv,
  ledgerDimensions,
  ledgerColumns,
  ledgerRows,
} from "./data.mjs";

const $ = (id) => document.getElementById(id);
const full = (value) => new Intl.NumberFormat("en-GB").format(value);
const short = (value) =>
  new Intl.NumberFormat("en-GB", {
    notation: "compact",
    maximumFractionDigits: 1,
  }).format(value);
const percent = (value) =>
  new Intl.NumberFormat("en-GB", {
    style: "percent",
    maximumFractionDigits: 1,
  }).format(value);
const duration = (ms) =>
  ms >= 60000
    ? `${(ms / 60000).toFixed(1)}m`
    : `${(ms / 1000).toFixed(ms >= 10000 ? 1 : 2)}s`;
const date = (time, options = {}) =>
  new Intl.DateTimeFormat("en-GB", {
    timeZone: "UTC",
    day: "numeric",
    month: "short",
    ...options,
  }).format(new Date(time * 1000));
const zone = Intl.DateTimeFormat().resolvedOptions().timeZone.split("/").pop().replace(/_/g, " ");
const localTime = (time) =>
  new Intl.DateTimeFormat("en-GB", {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  }).format(new Date(time * 1000));
const escape = (value) =>
  String(value ?? "").replace(
    /[&<>"']/g,
    (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        c
      ],
  );
const niceModel = (model) =>
  (model || "Unspecified")
    .replace(/^(anthropic|claude|codex|agy)\//, "")
    .replace(/^claude-/, "Claude ")
    .replaceAll("-", " ");
const niceAccount = (id) =>
  id?.startsWith("claude-")
    ? `Claude ${id.length <= 9 ? id.slice(7).toUpperCase() : id[7].toUpperCase() + id.slice(8)}`
    : id === "codex"
      ? "Codex"
      : id === "agy"
        ? "Antigravity"
        : id || "Not selected";
const niceProvider = (id) =>
  ({ claude: "Claude", codex: "Codex", agy: "Antigravity" })[id] || "Unspecified";
const palette = ["#e99880", "#76b2a5", "#b6c7ec", "#b9a3d6"];
const tokenTypes = [
  ["input", "Uncached input"],
  ["cache_read", "Cache read"],
  ["cache_write", "Cache write"],
  ["output", "Output"],
];
const params = new URLSearchParams(location.search);
const state = {
  days: ["1", "7", "30", "90", "365", "all"].includes(params.get("days"))
    ? params.get("days")
    : "7",
  group: "project",
  by: params.has("by")
    ? params.get("by").split(",").filter((dim) => ledgerDimensions.includes(dim))
    : ["project", "model", "account"],
  project: params.get("project") || "",
  model: params.get("model") || "",
  account: params.get("account") || "",
  search: "",
  sort: "total_tokens",
  direction: -1,
  snapshot: null,
  rows: [],
  loading: false,
  sequence: 0,
  charts: {},
  updated: 0,
};
const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)").matches;
try {
  document.documentElement.dataset.theme =
    localStorage.getItem("localrouter-theme") || "light";
} catch {}

function themeColour(name) {
  return getComputedStyle(document.documentElement)
    .getPropertyValue(name)
    .trim();
}
function baseOptions() {
  return {
    responsive: true,
    maintainAspectRatio: false,
    animation: reducedMotion ? false : { duration: 450 },
    interaction: { mode: "index", intersect: false },
    plugins: {
      legend: { display: false },
      tooltip: {
        backgroundColor: themeColour("--text"),
        titleColor: themeColour("--surface"),
        bodyColor: themeColour("--surface"),
        padding: 12,
        cornerRadius: 8,
        displayColors: true,
        callbacks: {
          label: (context) => ` ${context.dataset.label}: ${full(context.raw)}`,
        },
      },
    },
    scales: {
      x: {
        grid: { display: false },
        border: { display: false },
        ticks: {
          color: themeColour("--muted"),
          font: { size: 10 },
          maxTicksLimit: 7,
          maxRotation: 0,
        },
      },
      y: {
        beginAtZero: true,
        border: { display: false },
        grid: { color: themeColour("--grid"), drawTicks: false },
        ticks: {
          color: themeColour("--muted"),
          padding: 9,
          font: { size: 10 },
          maxTicksLimit: 5,
          callback: short,
        },
      },
    },
  };
}
function chart(name, config) {
  if (state.charts[name]) state.charts[name].destroy();
  state.charts[name] = new Chart($(name), config);
}
function spark(id, values) {
  const max = Math.max(1, ...values),
    count = Math.max(values.length - 1, 1);
  const points = values
    .map(
      (v, i) =>
        `${((i / count) * 116 + 2).toFixed(1)},${(27 - (v / max) * 23).toFixed(1)}`,
    )
    .join(" ");
  $(id).innerHTML = `<polyline points="${points}" fill="none"/>`;
}
function optionsFor(id, label, values, display = (v) => v) {
  const select = $(id);
  select.replaceChildren(
    new Option(label, ""),
    ...[...new Set(values.filter(Boolean))]
      .sort()
      .map((v) => new Option(display(v), v)),
  );
  if (![...select.options].some((option) => option.value === state[id]))
    state[id] = "";
  select.value = state[id];
}
function writeURL() {
  const query = new URLSearchParams({ days: state.days });
  for (const key of ["project", "model", "account"])
    if (state[key]) query.set(key, state[key]);
  if (state.by.join() !== "project,model,account") query.set("by", state.by.join());
  history.replaceState(
    null,
    "",
    `${location.pathname}?${query}${location.hash}`,
  );
}
function periods() {
  for (const button of document.querySelectorAll("[data-days]"))
    button.setAttribute("aria-pressed", button.dataset.days === state.days);
  for (const button of document.querySelectorAll("[data-group]"))
    button.setAttribute("aria-pressed", button.dataset.group === state.group);
}
function render() {
  const snapshot = state.snapshot;
  if (!snapshot) return;
  const rows = filterRows(snapshot.rows, state),
    sum = totals(rows);
  state.rows = rows;
  const series = timeline(
    rows,
    snapshot.since,
    snapshot.generated_at,
    snapshot.granularity,
    state.days === "all",
  );
  periods();
  writeURL();
  $("clear").hidden = !["project", "model", "account", "search"].some(
    (key) => state[key],
  );
  const spansYears =
    new Date(series[0].period * 1000).getUTCFullYear() !==
    new Date(snapshot.generated_at * 1000).getUTCFullYear();
  $("range-label").textContent =
    `${date(series[0].period, spansYears ? { year: "numeric" } : {})} – ${date(snapshot.generated_at, { year: "numeric" })}`;
  $("filter-count").textContent =
    `${new Set(rows.map((r) => r.project)).size} projects · ${new Set(rows.map((r) => r.model)).size} models`;
  $("total-tokens").textContent = short(sum.total_tokens);
  $("total-tokens").title = full(sum.total_tokens);
  $("token-detail").textContent =
    `${full(sum.prompt_tokens)} input · ${full(sum.output)} output`;
  $("requests").textContent = full(sum.requests);
  $("request-detail").textContent =
    `${new Set(rows.map((r) => r.project)).size} projects using LocalRouter`;
  $("cache-rate").textContent = sum.prompt_tokens
    ? percent(sum.cache_read / sum.prompt_tokens)
    : "—";
  $("cache-detail").textContent = sum.prompt_tokens
    ? `${short(sum.cache_read)} input tokens read from cache`
    : "No input tokens in this view";
  $("cache-mini").style.width =
    `${sum.prompt_tokens ? (sum.cache_read / sum.prompt_tokens) * 100 : 0}%`;
  $("input-output-ratio").textContent = sum.output
    ? `${new Intl.NumberFormat("en-GB", { maximumSignificantDigits: 3 }).format(sum.prompt_tokens / sum.output)}:1`
    : sum.prompt_tokens
      ? "∞:1"
      : "—";
  $("input-output-ratio").title =
    `${full(sum.prompt_tokens)} input tokens : ${full(sum.output)} output tokens`;
  $("ratio-detail").textContent =
    "Total input tokens per output token";
  $("avg-duration").textContent = sum.requests
    ? duration(sum.duration_ms / sum.requests)
    : "—";
  $("error-total").textContent = full(sum.errors);
  spark(
    "token-spark",
    series.map((r) => r.total_tokens),
  );
  spark(
    "request-spark",
    series.map((r) => r.requests),
  );
  renderCharts(series, sum);
  renderAccounts();
  renderLedger(rows, sum);
  $("export").disabled = !rows.length;
  $("retention-note").textContent =
    `UTC time buckets · Hourly detail: ${snapshot.hourly_days} days · Daily history: ${snapshot.retention_days ? `${snapshot.retention_days} days` : "no expiry"}. Allowances are account-wide observations.`;
}
function renderCharts(series, sum) {
  const hourly = state.snapshot.granularity === "hour";
  const labels = series.map((row) =>
    hourly
      ? date(row.period, {
          hour: "2-digit",
          minute: "2-digit",
          day: undefined,
          month: undefined,
        })
      : date(row.period),
  );
  $("bucket-label").textContent = hourly ? "Hourly" : "Daily";
  $("trend-caption").textContent =
    `${hourly ? "Hourly" : "Daily"} token totals · UTC`;
  $("trend-empty").hidden = sum.total_tokens > 0;
  const trendOptions = baseOptions();
  trendOptions.scales.x.stacked = true;
  trendOptions.scales.y.stacked = true;
  trendOptions.plugins.tooltip.callbacks.title = (items) =>
    date(
      series[items[0].dataIndex].period,
      hourly
        ? { year: "numeric", hour: "2-digit", minute: "2-digit" }
        : { year: "numeric" },
    );
  chart("trend", {
    type: "line",
    data: {
      labels,
      datasets: tokenTypes.map(([key, label], index) => ({
        label,
        data: series.map((row) => row[key]),
        backgroundColor: palette[index] + "91",
        borderColor: palette[index],
        borderWidth: 1.7,
        fill: true,
        tension: 0.26,
        pointRadius: series.length < 3 ? 3 : 0,
        pointHoverRadius: 4,
      })),
    },
    options: trendOptions,
  });
  const mixOptions = baseOptions();
  delete mixOptions.scales;
  mixOptions.cutout = "78%";
  mixOptions.interaction = { mode: "nearest", intersect: true };
  mixOptions.plugins.tooltip.callbacks.label = (item) =>
    ` ${item.label}: ${full(item.raw)} (${sum.total_tokens ? percent(item.raw / sum.total_tokens) : "0%"})`;
  chart("mix", {
    type: "doughnut",
    data: {
      labels: tokenTypes.map(([, name]) => name),
      datasets: [
        {
          data: tokenTypes.map(([key]) => sum[key]),
          backgroundColor: palette,
          borderWidth: 0,
          borderRadius: 3,
          spacing: 3,
          hoverOffset: 4,
        },
      ],
    },
    options: mixOptions,
  });
  $("mix-total").textContent = short(sum.total_tokens);
  $("mix-legend").innerHTML = tokenTypes
    .map(
      ([key, name], i) =>
        `<div class="mix-row"><span class="mix-label"><i class="legend-${["input", "read", "write", "output"][i]}"></i>${name}</span><span class="mix-value">${short(sum[key])}<small>${sum.total_tokens ? percent(sum[key] / sum.total_tokens) : "0%"}</small></span></div>`,
    )
    .join("");
  const groups = groupRows(state.rows, [state.group]).sort(
    (a, b) => b.total_tokens - a.total_tokens,
  );
  const top = groups.slice(0, 7);
  if (groups.length > 7)
    top.push({ ...totals(groups.slice(7)), [state.group]: "Other" });
  const display =
    state.group === "model"
      ? niceModel
      : state.group === "account"
        ? niceAccount
        : (v) => v || "Unspecified";
  $("breakdown-caption").textContent =
    groups.length > 7
      ? `Top 7 ${state.group}s and the rest`
      : `Token totals by ${state.group}`;
  $("breakdown-empty").hidden = sum.total_tokens > 0;
  const barOptions = baseOptions();
  barOptions.indexAxis = "y";
  barOptions.interaction = { mode: "nearest", intersect: true };
  barOptions.scales.x = {
    ...barOptions.scales.y,
    ticks: { ...barOptions.scales.y.ticks, maxTicksLimit: 4 },
  };
  barOptions.scales.y = {
    grid: { display: false },
    border: { display: false },
    ticks: {
      color: themeColour("--muted"),
      font: { size: 10 },
      callback(value) {
        const label = this.getLabelForValue(value);
        return label.length > 28 ? label.slice(0, 26) + "…" : label;
      },
    },
  };
  chart("breakdown", {
    type: "bar",
    data: {
      labels: top.map((row) => display(row[state.group])),
      datasets: [
        {
          label: "Tokens",
          data: top.map((row) => row.total_tokens),
          backgroundColor: top.map(
            (_, i) =>
              [
                "#e99880",
                "#76b2a5",
                "#9ab4e6",
                "#b9a3d6",
                "#e5bb83",
                "#80b9c2",
                "#a5b3a2",
                "#b9bdc7",
              ][i],
          ),
          borderRadius: 4,
          maxBarThickness: 18,
        },
      ],
    },
    options: barOptions,
  });
  const requestOptions = baseOptions();
  requestOptions.scales.y.ticks.precision = 0;
  chart("activity", {
    type: "line",
    data: {
      labels,
      datasets: [
        {
          label: "Requests",
          data: series.map((row) => row.requests),
          borderColor: themeColour("--blue"),
          backgroundColor: themeColour("--blue") + "13",
          fill: true,
          tension: 0.25,
          borderWidth: 2,
          pointRadius: series.length < 3 ? 3 : 0,
        },
        {
          label: "Errors",
          data: series.map((row) => row.errors),
          borderColor: themeColour("--red"),
          backgroundColor: themeColour("--red"),
          tension: 0.25,
          borderWidth: 1.5,
          borderDash: [3, 3],
          pointRadius: 0,
        },
      ],
    },
    options: requestOptions,
  });
}
function ago(time, now) {
  const minutes = Math.max(0, Math.floor((now - time) / 60));
  return minutes < 1
    ? "just now"
    : minutes < 60
      ? `${minutes}m ago`
      : minutes < 1440
        ? `${Math.floor(minutes / 60)}h ago`
        : `${Math.floor(minutes / 1440)}d ago`;
}
function resetIn(time, now) {
  const minutes = Math.max(1, Math.ceil((time - now) / 60));
  return minutes < 60
    ? `${minutes}m`
    : minutes < 1440
      ? `${Math.floor(minutes / 60)}h ${minutes % 60}m`
      : `${Math.floor(minutes / 1440)}d ${Math.floor((minutes % 1440) / 60)}h`;
}
function renderAccounts() {
  const now = Date.now() / 1000,
    accounts = state.snapshot.accounts;
  $("quota-count").textContent =
    `${accounts.filter((a) => a.enabled).length} enabled accounts`;
  $("accounts").innerHTML = accounts
    .map((account) => {
      const active = account.quota.filter((q) => q.resets > now),
        limited = active.some((q) => q.used >= 100),
        fresh =
          active.length &&
          active.every(
            (q) =>
              q.fresh &&
              q.observed > now - (state.snapshot.quota_max_age || 300),
          );
      const status = !account.enabled
        ? "Disabled"
        : limited
          ? "Limited"
          : account.state.cooldown > now
            ? "Cooling down"
            : fresh
              ? "Available"
              : active.length
                ? "Stale reading"
                : "No quota data";
      const last = Math.max(0, ...account.quota.map((q) => q.observed));
      const quotas = ["five_hour", "seven_day"]
        .map((window) => {
          const q = active.find((item) => item.window === window);
          if (!q) return "";
          return `<div class="quota-row ${q.used >= 100 ? "limited" : q.used >= 75 ? "warning" : ""} ${!q.fresh ? "stale" : ""}"><div class="quota-label"><span>${window === "five_hour" ? "5-hour" : "Weekly"}</span><strong>${Number(q.used.toFixed(1))}% used</strong></div><progress max="100" value="${Math.min(100, q.used)}" aria-label="${escape(niceAccount(account.id))} ${window === "five_hour" ? "five-hour" : "weekly"} allowance used"></progress><div class="quota-reset" title="${escape(date(q.resets, { year: "numeric", hour: "2-digit", minute: "2-digit" }))} UTC">Resets in ${resetIn(q.resets, now)}${!q.fresh ? " · stale observation" : ""}</div></div>`;
        })
        .join("");
      return `<article class="account-card ${state.account === account.id ? "selected" : ""}"><div class="account-title"><span class="provider-icon" data-provider="${escape(account.provider)}" aria-hidden="true">${account.provider === "claude" ? "✳" : account.provider === "codex" ? "C" : "A"}</span><div><div class="account-name">${escape(niceAccount(account.id))}</div><div class="account-provider">${account.provider === "claude" ? "Claude subscription" : escape(account.provider === "agy" ? "Antigravity" : account.provider)}</div></div><span class="status-tag" data-state="${limited ? "limited" : fresh && account.enabled ? "available" : "unknown"}">${status}</span></div>${quotas || '<div class="quota-unknown"><strong>Not reported</strong><span>No current quota observation.<br>Token usage is tracked below.</span></div>'}<div class="account-observed">${last ? `Last observed ${ago(last, now)}` : "Quota percentages are not available for this account."}</div></article>`;
    })
    .join("");
}
function ledgerGrouping() {
  const { columns, providerImplied } = ledgerColumns(state.by);
  const shown = columns.length ? columns : ["all"];
  for (const heading of document.querySelectorAll("th[data-dim]"))
    heading.hidden = !shown.includes(heading.dataset.dim);
  for (const button of document.querySelectorAll(".ledger-grouping [data-dim]")) {
    const dim = button.dataset.dim;
    const implied = dim === "provider" && providerImplied;
    button.setAttribute("aria-pressed", implied || state.by.includes(dim));
    button.disabled = implied;
    button.title = implied
      ? "Included: every model and subscription belongs to one provider"
      : "";
  }
  $("ledger-group-note").textContent = columns.length
    ? ""
    : "Everything merged into one row";
  if (!shown.includes(state.sort) && ledgerDimensions.includes(state.sort)) {
    state.sort = "total_tokens";
    state.direction = -1;
  }
  return shown;
}
function renderLedger(rows, sum) {
  const shown = ledgerGrouping();
  const byAccount = new Map(
    (state.snapshot?.accounts || []).map((a) => [a.id, a.provider]),
  );
  const grouped = ledgerRows(rows, state.by, byAccount);
  $("ledger-count").textContent = full(grouped.length);
  for (const button of document.querySelectorAll("[data-sort]")) {
    const heading = button.closest("th");
    heading.removeAttribute("aria-sort");
    if (button.dataset.sort === state.sort)
      heading.setAttribute(
        "aria-sort",
        state.direction === 1 ? "ascending" : "descending",
      );
  }
  const numbers = (row) =>
    `<td class="numeric">${full(row.requests)}</td><td class="numeric" title="${full(row.prompt_tokens)}">${short(row.prompt_tokens)}</td><td class="numeric" title="${full(row.input)}">${short(row.input)}</td><td class="numeric" title="${full(row.cache_read)}">${short(row.cache_read)}</td><td class="numeric" title="${full(row.cache_write)}">${short(row.cache_write)}</td><td class="numeric" title="${full(row.output)}">${short(row.output)}</td><td class="numeric table-total" title="${full(row.total_tokens)}">${short(row.total_tokens)}</td><td class="numeric">${row.requests ? duration(row.duration_ms / row.requests) : "—"}</td><td class="numeric ${row.errors ? "has-errors" : ""}">${full(row.errors)}</td>`;
  const cell = (dim, row) =>
    ({
      project: `<td title="${escape(row.project)}"><button class="table-project" data-project="${escape(row.project)}" title="Filter by ${escape(row.project)}">${escape(row.project)}</button></td>`,
      provider: `<td>${escape(niceProvider(row.provider))}</td>`,
      model: `<td class="model-name" title="${escape(row.model)}">${escape(niceModel(row.model))}</td>`,
      account: `<td><span class="account-pill"${row.account ? "" : ' title="Request failed before a subscription was selected; no subscription usage was recorded."'}>${escape(niceAccount(row.account))}</span></td>`,
      all: "<td>All usage</td>",
    })[dim];
  $("ledger-body").innerHTML = grouped.length
    ? grouped
        .map(
          (row) =>
            `<tr>${shown.map((dim) => cell(dim, row)).join("")}${numbers(row)}</tr>`,
        )
        .join("")
    : '<tr><td colspan="12" class="table-empty">No usage matches this view. Try a longer period or clear your filters.</td></tr>';
  $("ledger-foot").innerHTML = grouped.length
    ? `<tr><td colspan="${shown.length}">Total</td>${numbers(sum)}</tr>`
    : "";
}
async function load() {
  const sequence = ++state.sequence;
  state.loading = true;
  $("main").setAttribute("aria-busy", "true");
  $("refresh").disabled = true;
  try {
    const response = await fetch(
      `/api/usage?days=${encodeURIComponent(state.days)}`,
      { cache: "no-store", signal: AbortSignal.timeout(20000) },
    );
    if (!response.ok)
      throw new Error(
        response.status === 403
          ? "Your sign-in has expired. Reload this page to sign in again."
          : "Could not refresh usage statistics. Your last successful view is kept below.",
      );
    const snapshot = await response.json();
    if (sequence !== state.sequence) return;
    state.snapshot = snapshot;
    state.updated = snapshot.generated_at;
    for (const [key, label, display] of [
      ["project", "All projects", (v) => v],
      ["model", "All models", niceModel],
      ["account", "All accounts", niceAccount],
    ])
      optionsFor(
        key,
        label,
        key === "account"
          ? [
              ...snapshot.accounts.map((account) => account.id),
              ...snapshot.rows.map((row) => row.account),
            ]
          : snapshot.rows.map((row) => row[key]),
        display,
      );
    $("error").hidden = true;
    $("connection").innerHTML = "<i></i>Up to date";
    $("connection").dataset.state = "live";
    $("updated").textContent =
      `Updated ${localTime(snapshot.generated_at)} · ${zone}`;
    render();
    $("announcements").textContent =
      `Usage updated. ${full(totals(state.rows).requests)} requests in this view.`;
  } catch (error) {
    if (sequence !== state.sequence) return;
    $("error-text").textContent =
      error.message || "Could not load usage. Try again.";
    $("error").hidden = false;
    $("connection").innerHTML = "<i></i>Refresh failed";
    $("connection").dataset.state = "error";
    if (!state.snapshot)
      $("ledger-body").innerHTML =
        '<tr><td colspan="11" class="table-empty">Usage could not be loaded. Use Try again to reconnect.</td></tr>';
  } finally {
    if (sequence === state.sequence) {
      state.loading = false;
      $("main").setAttribute("aria-busy", "false");
      $("refresh").disabled = false;
    }
  }
}
document.querySelectorAll("[data-days]").forEach((button) =>
  button.addEventListener("click", () => {
    state.days = button.dataset.days;
    periods();
    load();
  }),
);
document.querySelectorAll("[data-group]").forEach((button) =>
  button.addEventListener("click", () => {
    state.group = button.dataset.group;
    render();
  }),
);
for (const key of ["project", "model", "account"])
  $(key).addEventListener("change", () => {
    state[key] = $(key).value;
    render();
  });
$("clear").addEventListener("click", () => {
  for (const key of ["project", "model", "account", "search"]) {
    state[key] = "";
    $(key).value = "";
  }
  render();
});
$("search").addEventListener("input", () => {
  state.search = $("search").value;
  render();
});
$("ledger-body").addEventListener("click", (event) => {
  const button = event.target.closest("[data-project]");
  if (button) {
    state.project = button.dataset.project;
    $("project").value = state.project;
    render();
  }
});
document.querySelectorAll(".ledger-grouping [data-dim]").forEach((button) =>
  button.addEventListener("click", () => {
    const dim = button.dataset.dim;
    state.by = ledgerDimensions.filter((d) =>
      d === dim ? !state.by.includes(d) : state.by.includes(d),
    );
    writeURL();
    render();
  }),
);
document.querySelectorAll("[data-sort]").forEach((button) =>
  button.addEventListener("click", () => {
    state.direction =
      state.sort === button.dataset.sort
        ? -state.direction
        : ["project", "model", "account"].includes(button.dataset.sort)
          ? 1
          : -1;
    state.sort = button.dataset.sort;
    renderLedger(state.rows, totals(state.rows));
  }),
);
$("theme").addEventListener("click", () => {
  const theme =
    document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = theme;
  try {
    localStorage.setItem("localrouter-theme", theme);
  } catch {}
  render();
});
for (const id of ["refresh", "retry"]) $(id).addEventListener("click", load);
$("export").addEventListener("click", () => {
  const blob = new Blob(["\uFEFF", csv(state.rows)], {
    type: "text/csv;charset=utf-8;",
  });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = `localrouter-usage-${state.days}-${new Date().toISOString().slice(0, 10)}.csv`;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
});
document.querySelectorAll(".nav-item").forEach((link) =>
  link.addEventListener("click", () => {
    document
      .querySelectorAll(".nav-item")
      .forEach((item) => item.classList.toggle("active", item === link));
  }),
);
const refreshTimer = setInterval(() => {
  if (document.visibilityState === "visible" && !state.loading) load();
}, 60000);
addEventListener("pagehide", () => clearInterval(refreshTimer));
document.addEventListener("visibilitychange", () => {
  if (
    document.visibilityState === "visible" &&
    !state.loading &&
    Date.now() / 1000 - state.updated > 60
  )
    load();
});
// The Update button: asks the host to deploy the latest main (see bin/localrouter-update in the
// infra repo). The dashboard restarts as part of that, so polling shrugs off failed requests.
const update = { timer: null, asked: false, seen: null, down: false };
function updateView(st) {
  const button = $("update"), note = $("update-status");
  const busy = st.state === "queued" || st.state === "running" || update.down;
  button.disabled = busy;
  button.querySelector("svg").classList.toggle("spin", busy);
  let text = "";
  if (update.down) text = "Restarting…";
  else if (st.state === "queued") text = "Update queued…";
  else if (st.state === "running")
    text = `Updating${st.to ? " to " + st.to.slice(0, 7) : ""}…`;
  else if (st.finished_at && st.now - st.finished_at < 600) {
    if (st.state === "done") text = `Updated to ${st.to.slice(0, 7)}`;
    else if (st.state === "current") text = "Already up to date";
    else if (st.state === "failed") text = st.message || "Update failed";
  }
  note.hidden = !text;
  note.textContent = text;
  note.dataset.state = st.state;
  note.title = st.subject || (st.log || []).slice(-8).join("\n");
}
async function pollUpdate() {
  let st;
  try {
    const response = await fetch("/api/update", { cache: "no-store" });
    if (!response.ok) throw new Error(String(response.status));
    st = await response.json();
    update.down = false;
  } catch {
    update.down = true; // the dashboard is being recreated: keep trying
    updateView({ state: "running" });
    update.timer = setTimeout(pollUpdate, 3000);
    return;
  }
  if (!st.enabled) return;
  $("update").hidden = false;
  updateView(st);
  if (st.state === "queued" || st.state === "running") {
    update.asked = true; // also when the page was opened mid-update
    update.timer = setTimeout(pollUpdate, 3000);
  } else if (update.asked && st.state === "done" && st.finished_at !== update.seen) {
    update.asked = false;
    setTimeout(() => location.reload(), 1500); // the new version's page and scripts
  } else {
    update.asked = false;
    update.seen = st.finished_at;
  }
}
$("update").addEventListener("click", async () => {
  if (
    !confirm(
      "Update LocalRouter?\n\nThis pulls the latest main from GitHub, rebuilds, and restarts the router. Requests in flight are cut off for a few seconds. A failed health check rolls back automatically.",
    )
  )
    return;
  $("update").disabled = true;
  try {
    const response = await fetch("/api/update", {
      method: "POST",
      headers: { "X-LocalRouter-Dashboard": "update" },
    });
    if (response.status !== 202 && response.status !== 409)
      throw new Error(String(response.status));
    update.asked = true;
    clearTimeout(update.timer);
    pollUpdate();
  } catch {
    $("update").disabled = false;
    updateView({ state: "failed", message: "Could not start the update.", now: 1, finished_at: 1 });
  }
});
pollUpdate();
periods();
load();
