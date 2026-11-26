const $ = (id) => document.getElementById(id);
const escape = (value) =>
  String(value ?? "").replace(
    /[&<>"']/g,
    (c) =>
      ({
        "&": "&amp;",
        "<": "&lt;",
        ">": "&gt;",
        '"': "&quot;",
        "'": "&#39;",
      })[c],
  );
let defaults,
  saved,
  sequence = 0,
  debounce,
  saving = false;
function reasonLabel(reason) {
  if (!reason) return "See account eligibility below";
  const reserve = reason.endsWith("_priority_reserve");
  const base = reserve ? reason.slice(0, -"_priority_reserve".length) : reason;
  const label =
    {
      lowest_observed_usage: "Lowest usage in the most constrained window",
      lowest_five_hour_usage: "Lowest five-hour usage",
      lowest_weekly_usage: "Lowest weekly usage",
      lowest_custom_usage: "Lowest weighted usage",
      least_recently_used: "Least recently used subscription",
      least_recently_used_quota_unknown:
        "Least recently used because quota readings are incomplete",
    }[base] || base;
  return label + (reserve ? " · using priority reserve" : "");
}
try {
  document.documentElement.dataset.theme =
    localStorage.getItem("localrouter-theme") || "light";
} catch {}
$("theme").addEventListener("click", () => {
  const theme =
    document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = theme;
  try {
    localStorage.setItem("localrouter-theme", theme);
  } catch {}
});
function policy() {
  return {
    reserve_enabled: $("reserve-enabled").checked,
    five_hour_reserve: Number($("five-hour-reserve").value),
    seven_day_reserve: Number($("seven-day-reserve").value),
    mode: $("routing-mode").value,
    five_hour_weight: Number($("routing-weight").value) / 100,
    unknown_quota: $("unknown-quota").value,
  };
}
function fill(value) {
  $("reserve-enabled").checked = value.reserve_enabled;
  $("five-hour-reserve").value = value.five_hour_reserve;
  $("seven-day-reserve").value = value.seven_day_reserve;
  $("routing-mode").value = value.mode;
  $("routing-weight").value = value.five_hour_weight * 100;
  $("unknown-quota").value = value.unknown_quota;
  controls();
}
function controls() {
  const p = policy();
  $("reserve-controls").hidden = !p.reserve_enabled;
  $("five-hour-value").value = `${p.five_hour_reserve}%`;
  $("seven-day-value").value = `${p.seven_day_reserve}%`;
  $("weight-controls").hidden = p.mode !== "custom";
  $("weight-value").value =
    `${Math.round(p.five_hour_weight * 100)}% five-hour`;
  document
    .querySelectorAll('.routing-form input[type="range"]')
    .forEach((range) => {
      range.style.setProperty("--range-fill", `${range.value}%`);
      range.setAttribute(
        "aria-valuetext",
        range.id === "routing-weight"
          ? `${range.value}% five-hour, ${100 - Number(range.value)}% weekly`
          : `${range.value}% reserved for priority requests`,
      );
    });
  $("reserve-summary").textContent = p.reserve_enabled
    ? `Normal requests stop when either window reaches its threshold: ${100 - p.five_hour_reserve}% five-hour or ${100 - p.seven_day_reserve}% weekly used.`
    : "Reserve protection is off. Both priorities may use all remaining allowance.";
  const dirty = JSON.stringify(p) !== JSON.stringify(saved);
  $("routing-save").disabled = saving || !dirty;
  $("routing-status").textContent = dirty
    ? "Unsaved changes"
    : "Settings are up to date";
}
function error(message) {
  $("routing-error").hidden = !message;
  $("routing-error").textContent = message;
}
async function api(path, method = "GET", body) {
  const response = await fetch(path, {
    method,
    headers: {
      "Content-Type": "application/json",
      "X-LocalRouter-Dashboard": "routing",
    },
    ...(body === undefined ? {} : { body: JSON.stringify(body) }),
  });
  if (!response.ok) {
    throw new Error(
      response.status === 403
        ? "Your sign-in may have expired. Reload to sign in again."
        : "Could not reach routing settings. Your changes have not been saved. Try again.",
    );
  }
  return response.json();
}
async function preview() {
  if (!saved || !$("preview-provider").value) return;
  const current = ++sequence;
  $("preview-status").textContent = "Updating preview…";
  try {
    const result = await api("/api/routing/preview", "POST", {
      provider: $("preview-provider").value,
      policy: policy(),
    });
    if (current !== sequence) return;
    $("preview-status").textContent =
      `Current observations · ${new Date().toLocaleTimeString()} · Preview has no conversation affinity`;
    $("routing-decisions").innerHTML = ["normal", "priority"]
      .map((name) => {
        const choice = result[name];
        return `<article class="routing-choice"><strong>${name === "normal" ? "Normal request" : "Priority request"}</strong><p>${escape(choice.account || "No eligible subscription (503)")}</p><small>${escape(reasonLabel(choice.reason))}</small><p>Order: ${escape(choice.ranking.join(" → ") || "None")}</p></article>`;
      })
      .join("");
    $("routing-accounts").innerHTML =
      result.accounts
        .map((a) => {
          const quota = (window) => {
            const q = a.quota.find((q) => q.window === window);
            return q
              ? `${q.used.toFixed(1)}%${q.fresh ? "" : " (stale)"} · resets ${new Date(q.resets * 1000).toLocaleString()}`
              : "Unknown";
          };
          return `<tr><td>${escape(a.id)}</td><td>${escape(quota("five_hour"))}</td><td>${escape(quota("seven_day"))}</td><td>${a.normal ? "Allowed" : "Blocked"}</td><td>${a.priority ? "Allowed" : "Blocked"}</td><td>${a.score === null ? "—" : a.score.toFixed(1)}</td><td>${escape(a.detail)}${!a.normal && a.status === "unknown" ? " (normal requests blocked by policy)" : ""}</td></tr>`;
        })
        .join("") ||
      '<tr><td colspan="7">No accounts configured for this provider.</td></tr>';
  } catch (e) {
    if (current !== sequence) return;
    $("preview-status").textContent =
      "Preview unavailable. Refresh to try again.";
    $("routing-decisions").replaceChildren();
    $("routing-accounts").replaceChildren();
  }
}
$("routing-fields").addEventListener("input", () => {
  controls();
  ++sequence;
  $("preview-status").textContent = "Settings changed · updating preview…";
  clearTimeout(debounce);
  debounce = setTimeout(preview, 150);
});
$("preview-provider").addEventListener("change", preview);
$("preview-refresh").addEventListener("click", async () => {
  if (!saved) await load();
  else await preview();
});
$("routing-reset").addEventListener("click", () => {
  fill(defaults);
  preview();
});
$("routing-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (saving) return;
  saving = true;
  const value = policy();
  $("routing-fields").disabled = true;
  $("routing-status").textContent = "Saving…";
  error("");
  try {
    const result = await api("/api/routing", "PUT", value);
    saved = result.policy;
    fill(saved);
    $("routing-status").textContent =
      "Saved. New account selections use these settings.";
    preview();
  } catch (e) {
    error(e.message);
  } finally {
    saving = false;
    $("routing-fields").disabled = false;
    $("routing-save").disabled =
      JSON.stringify(policy()) === JSON.stringify(saved);
  }
});
async function load() {
  try {
    const result = await api("/api/routing");
    defaults = result.defaults;
    saved = result.policy;
    fill(saved);
    $("routing-fields").disabled = false;
    $("preview-provider").innerHTML = result.providers
      .map((p) => `<option value="${escape(p)}">${escape(p)}</option>`)
      .join("");
    $("preview-provider").disabled = !result.providers.length;
    $("preview-refresh").disabled = false;
    error("");
    if (result.providers.length) await preview();
    else $("preview-status").textContent = "No providers configured.";
  } catch (e) {
    error(e.message);
    $("routing-status").textContent = "Settings unavailable";
    $("preview-refresh").disabled = false;
  }
}
const timer = setInterval(() => {
  if (document.visibilityState === "visible") preview();
}, 60000);
addEventListener("pagehide", () => {
  clearInterval(timer);
  clearTimeout(debounce);
});
load();
