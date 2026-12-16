// Value Entry Monitor + Context-Mode live card — config + logic
// best = most attractive (deepest value), better = mid, now = buy-now ceiling.
// Color: price <= best -> GREEN; <= better -> YELLOW; <= now -> RED; else GRAY.
const TICKERS = [
  { sym:"XOM",   name:"ExxonMobil",                 best:135,  better:150,  now:163  },
  { sym:"CVX",   name:"Chevron",                    best:150,  better:165,  now:178  },
  { sym:"COP",   name:"ConocoPhillips",             best:90,   better:100,  now:112  },
  { sym:"OXY",   name:"Occidental Petroleum",       best:42,   better:50,   now:58   },
  { sym:"DVN",   name:"Devon Energy",               best:32,   better:40,   now:48   },
  { sym:"FANG",  name:"Diamondback Energy",         best:155,  better:170,  now:190  },
  { sym:"APA",   name:"APA Corporation",            best:22,   better:28,   now:34   },
  { sym:"EOG",   name:"EOG Resources",              best:115,  better:130,  now:145  },
  { sym:"MTDR",  name:"Matador Resources",          best:38,   better:46,   now:55   },
  { sym:"PR",    name:"Permian Resources",          best:12,   better:15,   now:19   },
  { sym:"AR",    name:"Antero Resources",           best:28,   better:34,   now:42   },
  { sym:"RRC",   name:"Range Resources",            best:28,   better:35,   now:42   },
  { sym:"CNQ",   name:"Canadian Natural Resources", best:40,   better:48,   now:56   },
  { sym:"SU",    name:"Suncor Energy",              best:35,   better:42,   now:50   },
  { sym:"CVE",   name:"Cenovus Energy",             best:16,   better:20,   now:25   },
  { sym:"IMO",   name:"Imperial Oil",               best:65,   better:75,   now:88   },
  { sym:"PBR",   name:"Petrobras",                  best:14,   better:17,   now:21   },
  { sym:"BP",    name:"BP p.l.c.",                  best:32,   better:38,   now:45   },
  { sym:"SHEL",  name:"Shell plc",                  best:62,   better:72,   now:82   },
  { sym:"TTE",   name:"TotalEnergies",              best:55,   better:65,   now:75   },
  { sym:"EQNR",  name:"Equinor",                    best:24,   better:29,   now:35   },
  { sym:"EC",    name:"Ecopetrol",                  best:12,   better:15,   now:19   },
  { sym:"PBR-A", name:"Petrobras (ADR-A)",          best:14,   better:17,   now:21   },
  { sym:"GEL",   name:"Genesis Energy",             best:14,   better:18,   now:23   },
  { sym:"VET",   name:"Vermilion Energy",           best:14,   better:18,   now:23   },
  { sym:"MZLLF", name:"Menara Bhd (F-shares)",      best:0.80, better:1.10, now:1.50 },
  { sym:"MRTZF", name:"MRT Resource (F-shares)",    best:0.50, better:0.70, now:0.95 },
];

// ── helpers ──────────────────────────────────────────────────────────────────
function priceClass(price, t) {
  if (price <= t.best)   return "green";
  if (price <= t.better) return "yellow";
  if (price <= t.now)    return "red";
  return "gray";
}

function fmtPrice(p) {
  return "$" + p.toFixed(2);
}

function fmtNum(n) {
  return new Intl.NumberFormat("en-US").format(n);
}

function fmtBytes(n) {
  if (n >= 1e6) return (n / 1e6).toFixed(1) + " MB";
  if (n >= 1e3) return (n / 1e3).toFixed(1) + " KB";
  return fmtNum(n) + " B";
}

function fmtPct(n) {
  return (n * 100).toFixed(1) + "%";
}

function render() {
  const grid = document.getElementById("grid");
  grid.innerHTML = "";

  TICKERS.forEach(t => {
    const card = document.createElement("div");
    card.className = "card";
    card.id = "card-" + t.sym;

    const priceEl = document.createElement("div");
    priceEl.className = "price gray";
    priceEl.id = "price-" + t.sym;
    priceEl.textContent = "—";

    const symEl = document.createElement("div");
    symEl.className = "sym";
    symEl.textContent = t.sym;

    const nameEl = document.createElement("div");
    nameEl.className = "name";
    nameEl.textContent = t.name;

    const badges = document.createElement("div");
    badges.className = "badges";
    badges.innerHTML =
      `<span class="badge b-best">best ${fmtPrice(t.best)}</span>` +
      `<span class="badge b-better">better ${fmtPrice(t.better)}</span>` +
      `<span class="badge b-now">now ${fmtPrice(t.now)}</span>`;

    card.appendChild(priceEl);
    card.appendChild(symEl);
    card.appendChild(nameEl);
    card.appendChild(badges);
    grid.appendChild(card);
  });
}

function applyPrice(sym, price) {
  const t = TICKERS.find(x => x.sym === sym);
  if (!t) return;

  const el = document.getElementById("price-" + sym);
  const card = document.getElementById("card-" + sym);
  if (!el || !card) return;

  el.textContent = fmtPrice(price);
  el.className = "price " + priceClass(price, t);
  card.className = "card " + priceClass(price, t);
}

function setStatus(msg) {
  const el = document.getElementById("status");
  if (el) el.textContent = msg;
}

function fmtTime(iso) {
  try { return new Date(iso).toLocaleTimeString(); }
  catch { return iso || "—"; }
}

function setSourceBadge(source) {
  const el = document.getElementById("source-badge");
  if (!el) return;
  el.textContent = source || "unknown";
  el.className = "source-badge " + (source === "live" ? "src-live" : "src-fallback");
}

// ── Live price fetching via Yahoo Finance ────────────────────────────────────
async function fetchYahoo(sym) {
  const url = `https://query1.finance.yahoo.com/v8/finance/chart/${encodeURIComponent(sym)}?interval=1d&range=1d`;
  const res = await fetch(url, { cache: "no-store" });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const data = await res.json();
  const meta = data?.chart?.result?.[0]?.meta;
  const price = meta?.regularMarketPrice;
  if (typeof price !== "number" || !isFinite(price)) throw new Error("no price in response");
  return price;
}

async function fetchLive() {
  setStatus("Fetching live prices…");
  let ok = 0;

  await Promise.allSettled(
    TICKERS.map(async t => {
      try {
        const price = await fetchYahoo(t.sym);
        applyPrice(t.sym, price);
        ok++;
      } catch {
        // leave card gray on failure
      }
    })
  );

  const ts = new Date().toLocaleTimeString();
  if (ok === TICKERS.length) {
    setStatus(`Live · ${ok}/${TICKERS.length} · ${ts}`);
    setSourceBadge("live");
  } else if (ok > 0) {
    setStatus(`Partial · ${ok}/${TICKERS.length} live · ${ts}`);
    setSourceBadge("partial");
  } else {
    setStatus(`Live unavailable · showing config · ${ts}`);
    setSourceBadge("fallback");
  }
}

// ── Context-Mode Compression live card ───────────────────────────────────────
// Polls GET /api/context-mode/stats (alongside the dashboard's /api/strata/metrics
// poll) and renders compression ratio, bytes saved, and intercepted tool-call
// count into the #cm-card badge in index.html.
const CM_POLL_INTERVAL_MS = 5000;

function cmSet(id, text) {
  const el = document.getElementById(id);
  if (el) el.textContent = text;
}

function cmSetOffline() {
  cmSet("cm-status", "offline");
  cmSet("cm-ratio", "—");
  cmSet("cm-saved", "—");
  cmSet("cm-calls", "—");
}

function renderContextModeStats(data) {
  const s = data && data.savings ? data.savings : {};
  const ratio = typeof s.ratio === "number" ? s.ratio : 0;
  const saved = typeof s.bytes_saved === "number" ? s.bytes_saved : 0;
  const calls = typeof s.intercepted_calls === "number" ? s.intercepted_calls : 0;

  cmSet("cm-status", data && data.enabled ? "active" : "idle");
  cmSet("cm-ratio", fmtPct(ratio));
  cmSet("cm-saved", fmtBytes(saved));
  cmSet("cm-calls", fmtNum(calls));
  cmSet("cm-tokens", fmtNum(typeof s.tokens_saved === "number" ? s.tokens_saved : 0));
  cmSet("cm-updated", fmtTime(new Date().toISOString()));
}

async function fetchContextModeStats() {
  const card = document.getElementById("cm-card");
  if (!card) return; // card not present on this page
  try {
    const res = await fetch("/api/context-mode/stats", { cache: "no-store" });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    renderContextModeStats(data);
  } catch {
    cmSetOffline();
  }
}

// Strata metrics are polled alongside the context-mode card on the proxy
// dashboard; render them here too when the dashboard elements exist.
async function fetchStrataMetrics() {
  const el = document.getElementById("strata-metrics");
  if (!el) return;
  try {
    const res = await fetch("/api/strata/metrics", { cache: "no-store" });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    el.textContent = data && data.ok !== false
      ? JSON.stringify(data.metrics || data)
      : "unavailable";
  } catch {
    el.textContent = "unavailable";
  }
}

// ── init ──────────────────────────────────────────────────────────────────────
function initApp() {
  if (document.getElementById("grid")) {
    render();
    fetchLive();
    setInterval(fetchLive, 5 * 60 * 1000);
  }
  if (document.getElementById("cm-card")) {
    fetchContextModeStats();
    setInterval(fetchContextModeStats, CM_POLL_INTERVAL_MS);
  }
  if (document.getElementById("strata-metrics")) {
    fetchStrataMetrics();
    setInterval(fetchStrataMetrics, CM_POLL_INTERVAL_MS);
  }
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", initApp);
} else {
  initApp();
}
function ccOpsEsc(value) {
  return String(value == null ? "" : value).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
}
function ccOpsFetch(path, options) {
  return fetch(path, Object.assign({cache:"no-store"}, options || {})).then(r => r.json()).catch(() => ({ok:false}));
}
function ccOpsToggle() {
  const d = document.getElementById("ccOpsDrawer");
  if (d) d.classList.toggle("open");
  ccOpsLoad();
}
function ccOpsResolve(id, decision) {
  ccOpsFetch("/api/approvals/" + encodeURIComponent(id) + "/resolve", {
    method: "POST", headers: {"Content-Type":"application/json"},
    body: JSON.stringify({decision: decision, note: "resolved from dashboard"})
  }).then(ccOpsLoad);
}
function ccOpsDeleteWatch(id) { ccOpsFetch("/api/watches/" + encodeURIComponent(id), {method:"DELETE"}).then(ccOpsLoad); }
function ccOpsDeletePref(id) { ccOpsFetch("/api/preferences/" + encodeURIComponent(id), {method:"DELETE"}).then(ccOpsLoad); }
function ccOpsAddWatch() {
  const name = document.getElementById("ccOpsWatchName")?.value || "";
  const watchType = document.getElementById("ccOpsWatchType")?.value || "url_diff";
  const target = document.getElementById("ccOpsWatchTarget")?.value || "";
  const interval = Number(document.getElementById("ccOpsWatchInterval")?.value || 300);
  if (!name.trim() || !target.trim()) { alert("name and target are required"); return; }
  ccOpsFetch("/api/watches", {
    method: "POST", headers: {"Content-Type":"application/json"},
    body: JSON.stringify({name:name.trim(), watch_type:watchType, target:target.trim(), interval_sec:interval})
  }).then(() => {
    document.getElementById("ccOpsWatchName").value = "";
    document.getElementById("ccOpsWatchTarget").value = "";
    ccOpsLoad();
  });
}
function ccOpsRenderApprovals(data) {
  const el = document.getElementById("ccOpsApprovals");
  if (!el) return 0;
  const tools = (data.tool_approvals || []).filter(a => a.status === "pending");
  const exps = (data.approvals || []).filter(a => a.status === "pending");
  let html = "";
  tools.forEach(a => {
    html += `<div class="cc-ops-row"><b>${ccOpsEsc(a.tool_name)}</b> — ${ccOpsEsc(a.risk_reason || "high-risk action")}<div class="cc-ops-actions"><button onclick="ccOpsResolve(${Number(a.id)},'approve')">Approve</button><button onclick="ccOpsResolve(${Number(a.id)},'reject')">Reject</button></div></div>`;
  });
  exps.forEach(a => { html += `<div class="cc-ops-row">Experiment: ${ccOpsEsc(a.experiment_id || a.id)} <a href="/experiments">review →</a></div>`; });
  el.innerHTML = html || '<div class="cc-ops-empty">No pending approvals</div>';
  return tools.length + exps.length;
}
function ccOpsRenderAlerts(data) {
  const el = document.getElementById("ccOpsAlerts");
  if (!el) return 0;
  const alerts = data.alerts || [];
  el.innerHTML = alerts.slice(0, 25).map(a => `<div class="cc-ops-row"><b>${ccOpsEsc(a.title)}</b> <span style="color:#f59e0b">${ccOpsEsc(a.priority || "normal")}</span><br>${ccOpsEsc(a.body || "")}</div>`).join("") || '<div class="cc-ops-empty">No alerts yet</div>';
  return Number(data.unread || 0);
}
function ccOpsRenderWatches(data) {
  const el = document.getElementById("ccOpsWatches");
  if (!el) return;
  const watches = data.watches || [];
  el.innerHTML = watches.map(w => `<div class="cc-ops-row"><b>${ccOpsEsc(w.name)}</b> <span style="color:#475569">${ccOpsEsc(w.watch_type)}</span><br>${ccOpsEsc(w.target)}<div class="cc-ops-actions"><button onclick="ccOpsDeleteWatch(${Number(w.id)})">Delete</button></div></div>`).join("") || '<div class="cc-ops-empty">No watches configured</div>';
}
function ccOpsRenderPrefs(data) {
  const el = document.getElementById("ccOpsPrefs");
  if (!el) return;
  const prefs = data.preferences || [];
  el.innerHTML = prefs.map(p => `<div class="cc-ops-row">${ccOpsEsc(p.rule_text)}<div class="cc-ops-actions"><button onclick="ccOpsDeletePref(${Number(p.id)})">Delete</button></div></div>`).join("") || '<div class="cc-ops-empty">No learned preferences yet</div>';
}
function ccOpsLoad() {
  Promise.all([
    ccOpsFetch("/api/approvals?status=all&limit=50"),
    ccOpsFetch("/api/alerts?limit=25"),
    ccOpsFetch("/api/watches"),
    ccOpsFetch("/api/preferences")
  ]).then(results => {
    const approvals = ccOpsRenderApprovals(results[0] || {});
    const unread = ccOpsRenderAlerts(results[1] || {});
    ccOpsRenderWatches(results[2] || {});
    ccOpsRenderPrefs(results[3] || {});
    const count = document.getElementById("ccOpsCount");
    if (count) count.textContent = String(approvals + unread);
  });
}
if (document.getElementById("ccOpsFab")) { ccOpsLoad(); setInterval(ccOpsLoad, 5000); }
