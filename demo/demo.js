// Static demo: answers the dashboard's API calls from recorded fixtures, so the real dashboard
// code runs unmodified on a static host. Fixtures come from the real backend
// (scripts/demo_fixtures.py) and are shifted to the visitor's clock. Routing previews run a port
// of the real router (router.mjs).
(() => {
  const realFetch = window.fetch.bind(window);
  const cache = {};
  const load = (name) =>
    (cache[name] ??= realFetch(`fixtures/${name}`).then((r) => {
      if (!r.ok) throw new Error(`Missing demo fixture ${name}`);
      return r.json();
    }));
  const json = (body, status = 200) =>
    new Response(JSON.stringify(body), {
      status,
      headers: { "Content-Type": "application/json" },
    });
  const shiftAccounts = (accounts, delta) =>
    accounts.map((a) => ({
      ...a,
      quota: (a.quota || []).map((q) => ({
        ...q,
        observed: q.observed + delta,
        resets: q.resets + delta,
      })),
      state: a.state && {
        cooldown: a.state.cooldown ? a.state.cooldown + delta : 0,
        last_used: a.state.last_used ? a.state.last_used + delta : 0,
      },
    }));
  async function usage(days) {
    const data = await load(`usage-${days}.json`);
    const now = Date.now() / 1000;
    const delta = now - data.generated_at;
    const bucket = data.granularity === "hour" ? 3600 : 86400;
    const aligned = Math.round(delta / bucket) * bucket;
    return {
      ...data,
      generated_at: Math.floor(now),
      since: data.since + aligned,
      rows: data.rows.map((row) => ({ ...row, period: row.period + aligned })),
      accounts: shiftAccounts(data.accounts, delta),
    };
  }
  const savedPolicy = () => {
    try {
      return JSON.parse(sessionStorage.getItem("demo-routing-policy"));
    } catch {
      return null;
    }
  };
  async function routing(method, body) {
    const recorded = await load("routing.json");
    if (method === "PUT") {
      sessionStorage.setItem("demo-routing-policy", JSON.stringify(body));
      return { policy: body };
    }
    return { ...recorded, policy: savedPolicy() || recorded.policy };
  }
  async function preview(body) {
    const [{ preview }, snapshot, recorded] = await Promise.all([
      import("./router.mjs"),
      usage("7"),
      load("routing.json"),
    ]);
    const policy = body.policy || savedPolicy() || recorded.policy;
    return preview(
      snapshot.accounts,
      body.provider,
      policy,
      Date.now() / 1000,
      snapshot.quota_max_age,
    );
  }
  window.fetch = async (input, init = {}) => {
    const url = new URL(typeof input === "string" ? input : input.url, location.href);
    const method = (init.method || "GET").toUpperCase();
    const route = url.pathname.replace(/^.*\/api\//, "/api/");
    try {
      if (route === "/api/usage") return json(await usage(url.searchParams.get("days") || "7"));
      if (route === "/api/update") return json({ enabled: false });
      if (route === "/api/routing/preview")
        return json(await preview(JSON.parse(init.body || "{}")));
      if (route === "/api/routing")
        return json(await routing(method, init.body ? JSON.parse(init.body) : undefined));
    } catch (error) {
      return json({ error: String(error.message || error) }, 503);
    }
    return realFetch(input, init);
  };
  document.addEventListener("DOMContentLoaded", () => {
    const banner = document.createElement("div");
    banner.className = "demo-banner";
    banner.setAttribute("role", "note");
    banner.innerHTML =
      '<strong>Live demo</strong><span>Synthetic data, recorded from the real backend. Changes stay in this tab.</span><a href="https://github.com/nikhil1231/localrouter">Source on GitHub →</a>';
    document.body.prepend(banner);
  });
})();
