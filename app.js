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
  const d = (data && typeof data === "object") ? data : {};
  const s = (d.savings && typeof d.savings === "object") ? d.savings : d;
  const saved = (typeof s.bytes_saved === "number") ? s.bytes_saved
    : ((typeof s.raw_bytes_total === "number" && typeof s.sent_bytes_total === "number") ? (s.raw_bytes_total - s.sent_bytes_total) : 0);
  const raw = (typeof s.raw_bytes_total === "number") ? s.raw_bytes_total
    : ((typeof s.bytes_saved === "number" && typeof s.sent_bytes_total === "number") ? (s.bytes_saved + s.sent_bytes_total) : 0);
  const ratio = (typeof s.compression_ratio === "number") ? s.compression_ratio
    : (typeof s.ratio === "number" ? s.ratio : ((raw > 0 && saved > 0) ? (raw / Math.max(raw - saved, 1)) : 0));
  const calls = (typeof s.tool_calls_intercepted === "number") ? s.tool_calls_intercepted
    : (typeof s.intercepted_calls === "number" ? s.intercepted_calls : 0);
  const tokensSaved = (typeof s.tokens_saved === "number") ? s.tokens_saved : 0;

  cmSet("cm-status", (calls > 0 || saved > 0 || d.enabled) ? "active" : "idle");
  cmSet("cm-ratio", (ratio && Number.isFinite(ratio)) ? (ratio.toFixed(2) + "x") : fmtPct(0));
  cmSet("cm-saved", fmtBytes(saved));
  cmSet("cm-calls", fmtNum(calls));
  cmSet("cm-tokens", fmtNum(tokensSaved));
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

// ── JEPA Multimodal status card ──────────────────────────────────────────────
// Polls GET /api/jepa/stats and renders front-door dedup/index health.
function jepaSet(id, text) {
  const el = document.getElementById(id);
  if (el) el.textContent = text;
}

function jepaSetBadge(state) {
  const el = document.getElementById("jepaStatusBadge");
  if (!el) return;
  const s = String(state || "OFFLINE").toUpperCase();
  el.textContent = s;
  const styles = {
    ONLINE:   { color: "#34d399", bg: "rgba(52,211,153,0.14)",  border: "rgba(52,211,153,0.35)" },
    DEGRADED: { color: "#fbbf24", bg: "rgba(251,191,36,0.14)",  border: "rgba(251,191,36,0.35)" },
    DISABLED: { color: "#94a3b8", bg: "rgba(148,163,184,0.14)", border: "rgba(148,163,184,0.35)" },
    OFFLINE:  { color: "#f87171", bg: "rgba(248,113,113,0.12)", border: "rgba(248,113,113,0.35)" },
  };
  const st = styles[s] || styles.OFFLINE;
  el.style.color = st.color;
  el.style.background = st.bg;
  el.style.borderColor = st.border;
}

function jepaNum(v) {
  return (typeof v === "number" && Number.isFinite(v)) ? fmtNum(v) : "—";
}

function jepaLatencyMs(data) {
  const cand = [data?.avg_latency_ms, data?.avg_embed_latency_ms, data?.embed_latency_ms, data?.avg_embed_ms];
  for (const v of cand) {
    if (typeof v === "number" && Number.isFinite(v)) return `${v.toFixed(1)} ms`;
  }
  return "n/a";
}

function jepaModelInfo(data) {
  const model = data?.model || data?.lazy_vlm_model || data?.embed_model || "";
  const dim = (typeof data?.vector_dim === "number" && data.vector_dim > 0) ? `${data.vector_dim}d` : "";
  const endpoint = data?.embed_url || "";
  let host = "";
  try { host = endpoint ? new URL(endpoint).host : ""; } catch (_) { host = ""; }
  const parts = [model, dim].filter(Boolean);
  const left = parts.length ? parts.join(" · ") : "JEPA sidecar";
  return host ? `${left} (${host})` : left;
}

function renderJepaStats(data) {
  const d = (data && typeof data === "object") ? data : {};
  const enabled = d.enabled === true;
  const healthy = d.sidecar_healthy === true || d.jepa_sidecar_healthy === true;
  const hasError = d.ok === false || (typeof d.error === "string" && d.error);

  let state = "OFFLINE";
  if (hasError && !enabled) state = "OFFLINE";
  else if (!enabled) state = "DISABLED";
  else if (healthy) state = "ONLINE";
  else state = "DEGRADED";

  jepaSetBadge(state);
  jepaSet("jepaModelInfo", enabled || d.embed_url || d.model ? jepaModelInfo(d) : "Disabled");
  const indexed = (typeof d.indexed_latents === "number") ? d.indexed_latents
    : (typeof d.indexed_count === "number" ? d.indexed_count : null);
  const deduped = (typeof d.filtered_duplicates === "number") ? d.filtered_duplicates
    : (typeof d.deduped_count === "number" ? d.deduped_count : null);
  jepaSet("jepaIndexedCount", jepaNum(indexed));
  jepaSet("jepaDedupCount", jepaNum(deduped));
  jepaSet("jepaLatencyMs", jepaLatencyMs(d));
  jepaSet("jepa-updated", fmtTime(new Date().toISOString()));
}

function jepaSetOffline() {
  jepaSetBadge("OFFLINE");
  jepaSet("jepaModelInfo", "Stats unavailable");
  jepaSet("jepaIndexedCount", "—");
  jepaSet("jepaDedupCount", "—");
  jepaSet("jepaLatencyMs", "—");
  jepaSet("jepa-updated", fmtTime(new Date().toISOString()));
}

async function fetchJepaStats() {
  const card = document.getElementById("jepaStatusCard");
  if (!card) return;
  try {
    const res = await fetch("/api/jepa/stats", { cache: "no-store" });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    renderJepaStats(data);
  } catch {
    jepaSetOffline();
  }
}

async function refreshJepaStats() {
  return fetchJepaStats();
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
  if (document.getElementById("jepaStatusCard")) {
    fetchJepaStats();
    setInterval(fetchJepaStats, CM_POLL_INTERVAL_MS);
  }
  if (document.getElementById("strata-metrics")) {
    fetchStrataMetrics();
    setInterval(fetchStrataMetrics, CM_POLL_INTERVAL_MS);
  }
  if (document.getElementById("ccOpsFab")) {
    ccOpsInitPopovers();
    ccOpsLoad();
    if (!window.__ccOpsPoll) window.__ccOpsPoll = setInterval(ccOpsLoad, 5000);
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
  const noteEl = document.getElementById("ccOpsNote-" + id);
  const note = (noteEl && noteEl.value) ? noteEl.value : "resolved from dashboard";
  ccOpsFetch("/api/approvals/" + encodeURIComponent(id) + "/resolve", {
    method: "POST", headers: {"Content-Type":"application/json"},
    body: JSON.stringify({decision: decision, note: note})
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
    const n = document.getElementById("ccOpsWatchName"); if (n) n.value = "";
    const t = document.getElementById("ccOpsWatchTarget"); if (t) t.value = "";
    ccOpsLoad();
  });
}
function ccOpsAddPref() {
  const textEl = document.getElementById("ccOpsPrefText");
  const catEl = document.getElementById("ccOpsPrefCategory");
  const rule_text = (textEl && textEl.value || "").trim();
  const category = ((catEl && catEl.value) || "style").trim() || "style";
  if (!rule_text) { alert("rule_text is required"); return; }
  ccOpsFetch("/api/preferences", {
    method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({rule_text, category, confidence: 1.0})
  }).then(() => { if (textEl) textEl.value = ""; ccOpsLoad(); });
}
function ccOpsMarkAlertsRead() {
  ccOpsFetch("/api/alerts/read", {method:"POST", headers:{"Content-Type":"application/json"}, body:"{}"}).then(ccOpsLoad);
}
function ccOpsSaveRouterConfig() {
  const enabled = !!(document.getElementById("ccOpsRouterEnabled") && document.getElementById("ccOpsRouterEnabled").checked);
  const fast_model = ((document.getElementById("ccOpsRouterModel") || {}).value || "").trim();
  const fast_max_tokens = Number(((document.getElementById("ccOpsRouterMaxTok") || {}).value) || 1200);
  ccOpsFetch("/api/router/config", {
    method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({enabled, fast_model, fast_max_tokens})
  }).then(ccOpsLoad);
}

const _CC_OPS_POPOVERS = [
  {sel:"#ccOpsFab", text:"Operations drawer: review/resolve HITL tool and experiment approvals, inspect proactive alerts, manage watches, and tune behavioral preferences. Env: CONTEXTCUT_HITL_GATE_ENABLED, CONTEXTCUT_WATCHER_ENABLED, CONTEXTCUT_PREF_MEMORY_ENABLED, CONTEXTCUT_FAST_ROUTER_ENABLED. Header: X-ContextCut-Model-Lock: 1 bypasses fast routing."},
  {sel:"#ccOpsRouterTitle", text:"Fast / Deep Model Router: small/local prompts can route to FAST_MODEL with FAST_MAX_TOKENS cap; larger/risky prompts stay on the deep model. Env: CONTEXTCUT_FAST_ROUTER_ENABLED, CONTEXTCUT_FAST_MODEL, CONTEXTCUT_FAST_MAX_TOKENS. Header: X-ContextCut-Model-Lock: 1 forces the selected model."},
  {sel:"#ccOpsApprovalsTitle", text:"HITL Tool & Experiment Approvals: risky tool calls (shell/agent/SQL/privileged ops) are queued for approve/reject. Env: CONTEXTCUT_HITL_GATE_ENABLED. Resolve API normalizes approve->approved, reject->rejected."},
  {sel:"#ccOpsAlertsTitle", text:"Proactive Watcher alerts: daemon checks watches and stores alerts with priority/source/timestamp. Env: CONTEXTCUT_WATCHER_ENABLED, CONTEXTCUT_WATCHER_POLL_SEC. Use Mark All Read to clear unread state."},
  {sel:"#ccOpsWatchesTitle", text:"Watches: url_diff/rss/git_status/health_check targets polled by proactive_daemon. Env: CONTEXTCUT_WATCHER_ENABLED, CONTEXTCUT_WATCHER_POLL_SEC. Tracks interval_sec, last_checked_at, last_hash."},
  {sel:"#ccOpsPrefsTitle", text:"Behavioral Preference Memory: explicit/learned rules injected into context when enabled. Env: CONTEXTCUT_PREF_MEMORY_ENABLED. Manage rules (rule_text/category/confidence/hit_count/updated_at)."},
  {sel:"#jepaInfoTip", text:"JEPA multimodal front door: encodes visual frames into a shared latent space, collapses near-duplicate frames via cosine-similarity delta filtering (no VLM/Qdrant write), indexes novel latents for cross-modal recall in Qdrant, and decodes lazily only for high-similarity hits. Endpoint: /api/jepa/stats."}
];
var _ccOpsPopoverEl = null;
var _ccOpsPopoverBound = false;
function _ccOpsEnsurePopover() {
  if (_ccOpsPopoverEl && document.body.contains(_ccOpsPopoverEl)) return _ccOpsPopoverEl;
  _ccOpsPopoverEl = document.createElement("div");
  _ccOpsPopoverEl.id = "ccOpsPopover";
  _ccOpsPopoverEl.className = "cc-ops-popover";
  _ccOpsPopoverEl.setAttribute("role", "tooltip");
  document.body.appendChild(_ccOpsPopoverEl);
  return _ccOpsPopoverEl;
}
function _ccOpsHidePopover() {
  const p = _ccOpsEnsurePopover();
  p.classList.remove("open");
  p.textContent = "";
  const active = p._owner;
  if (active && active.getAttribute("aria-describedby") === p.id) active.removeAttribute("aria-describedby");
  p._owner = null;
}
function _ccOpsShowPopover(target, text) {
  const p = _ccOpsEnsurePopover();
  p.textContent = text;
  p.classList.add("open");
  p._owner = target;
  target.setAttribute("aria-describedby", p.id);
  const r = target.getBoundingClientRect();
  const pad = 8;
  let left = r.left;
  let top = r.bottom + pad;
  p.style.left = "0px"; p.style.top = "0px";
  const pr = p.getBoundingClientRect();
  if (left + pr.width > window.innerWidth - pad) left = Math.max(pad, window.innerWidth - pr.width - pad);
  if (top + pr.height > window.innerHeight - pad) top = Math.max(pad, r.top - pr.height - pad);
  if (left < pad) left = pad;
  p.style.left = left + "px";
  p.style.top = top + "px";
}
function ccOpsInitPopovers() {
  const pop = _ccOpsEnsurePopover();
  _CC_OPS_POPOVERS.forEach((def, idx) => {
    const el = document.querySelector(def.sel);
    if (!el || el.dataset.ccOpsPopoverBound === "1") return;
    el.dataset.ccOpsPopoverBound = "1";
    if (!el.hasAttribute("tabindex")) el.setAttribute("tabindex", "0");
    const show = () => _ccOpsShowPopover(el, def.text);
    const hide = () => { if (pop._owner === el) _ccOpsHidePopover(); };
    el.addEventListener("mouseenter", show);
    el.addEventListener("mouseleave", hide);
    el.addEventListener("focus", show);
    el.addEventListener("blur", hide);
  });
  // dynamic key controls/badges inside drawer
  const dynamic = [
    ["#ccOpsRouterEnabled", "Enable/disable fast router. Env: CONTEXTCUT_FAST_ROUTER_ENABLED."],
    ["#ccOpsRouterModel", "Fast model used for small/simple prompts. Env: CONTEXTCUT_FAST_MODEL."],
    ["#ccOpsRouterMaxTok", "Prompt-token ceiling for fast routing. Env: CONTEXTCUT_FAST_MAX_TOKENS."],
    ["#ccOpsRouterSaveBtn", "Save router config to env/runtime via POST /api/router/config."],
    ["#ccOpsAlertsReadBtn", "Mark all proactive alerts as read via POST /api/alerts/read."],
    ["#ccOpsWatchAddBtn", "Create a proactive watch (POST /api/watches). Env: CONTEXTCUT_WATCHER_ENABLED."],
    ["#ccOpsPrefAddBtn", "Add an explicit preference rule (POST /api/preferences). Env: CONTEXTCUT_PREF_MEMORY_ENABLED."]
  ];
  dynamic.forEach(([sel, text]) => {
    const el = document.querySelector(sel);
    if (!el || el.dataset.ccOpsPopoverBound === "1") return;
    el.dataset.ccOpsPopoverBound = "1";
    if (!el.hasAttribute("tabindex")) el.setAttribute("tabindex", "0");
    el.addEventListener("mouseenter", () => _ccOpsShowPopover(el, text));
    el.addEventListener("mouseleave", () => { if (pop._owner === el) _ccOpsHidePopover(); });
    el.addEventListener("focus", () => _ccOpsShowPopover(el, text));
    el.addEventListener("blur", () => { if (pop._owner === el) _ccOpsHidePopover(); });
  });
  document.querySelectorAll('[data-ccops-tip]').forEach(el => {
    if (el.dataset.ccOpsPopoverBound === "1") return;
    el.dataset.ccOpsPopoverBound = "1";
    if (!el.hasAttribute("tabindex")) el.setAttribute("tabindex", "0");
    const text = el.getAttribute('data-ccops-tip') || '';
    el.addEventListener("mouseenter", () => _ccOpsShowPopover(el, text));
    el.addEventListener("mouseleave", () => { if (pop._owner === el) _ccOpsHidePopover(); });
    el.addEventListener("focus", () => _ccOpsShowPopover(el, text));
    el.addEventListener("blur", () => { if (pop._owner === el) _ccOpsHidePopover(); });
  });
  if (!_ccOpsPopoverBound) {
    _ccOpsPopoverBound = true;
    document.addEventListener("keydown", (e) => { if (e.key === "Escape") _ccOpsHidePopover(); });
    window.addEventListener("resize", () => { if (_ccOpsPopoverEl && _ccOpsPopoverEl.classList.contains("open") && _ccOpsPopoverEl._owner) _ccOpsShowPopover(_ccOpsPopoverEl._owner, _ccOpsPopoverEl.textContent || ""); });
    document.addEventListener("scroll", () => { if (_ccOpsPopoverEl && _ccOpsPopoverEl.classList.contains("open")) _ccOpsHidePopover(); }, true);
  }
}

function ccOpsRenderRouter(data) {
  const el = document.getElementById("ccOpsRouter");
  if (!el) return;
  const enabled = !!data.enabled;
  const fastModel = ccOpsEsc(data.fast_model || "");
  const fastMax = Number(data.fast_max_tokens || 1200);
  const fast = Number(data.fast_routed || 0);
  const deep = Number(data.deep_routed || 0);
  const reason = ccOpsEsc(data.last_route_reason || "");
  el.innerHTML = `
    <div class="cc-ops-row">
      <label><input id="ccOpsRouterEnabled" data-ccops-tip="Toggle fast routing. Env: CONTEXTCUT_FAST_ROUTER_ENABLED." type="checkbox" ${enabled ? "checked" : ""}> Fast router enabled</label>
      <div class="cc-ops-kv"><span id="ccOpsRouterStats" data-ccops-tip="Router counters: fast_routed/deep_routed and last_route_reason from /api/router/stats.">fast_routed=${fast} · deep_routed=${deep} · last_route_reason=${reason || "(none)"}</span><br>Header: <code>X-ContextCut-Model-Lock: 1</code></div>
      <div class="cc-ops-add">
        <input id="ccOpsRouterModel" data-ccops-tip="Fast model name. Env: CONTEXTCUT_FAST_MODEL." placeholder="fast model (CONTEXTCUT_FAST_MODEL)" aria-label="Fast model" value="${fastModel}">
        <input id="ccOpsRouterMaxTok" data-ccops-tip="Fast-route prompt token cap. Env: CONTEXTCUT_FAST_MAX_TOKENS." type="number" min="1" max="32768" value="${fastMax}" aria-label="Fast max tokens">
        <button id="ccOpsRouterSaveBtn" data-ccops-tip="Persist router config via POST /api/router/config (updates env/runtime)." onclick="ccOpsSaveRouterConfig()">Save router config</button>
      </div>
    </div>`;
}

function ccOpsRenderApprovals(data) {
  const el = document.getElementById("ccOpsApprovals");
  if (!el) return 0;
  const tools = (data.tool_approvals || []).filter(a => a.status === "pending");
  const exps = (data.approvals || []).filter(a => a.status === "pending");
  let html = "";
  tools.forEach(a => {
    const args = String(a.args_json || "");
    const argsShort = args.length > 180 ? args.slice(0, 180) + "…" : args;
    const created = a.created_at ? new Date(Number(a.created_at) * 1000).toLocaleString() : "";
    html += `<div class="cc-ops-row">
      <b>${ccOpsEsc(a.tool_name || "tool")}</b> <span class="cc-ops-badge high" data-ccops-tip="HITL approval status. Pending items block risky tool/experiment actions until resolved."> ${ccOpsEsc(a.status || "pending")}</span>
      <div class="cc-ops-kv">session=${ccOpsEsc(a.session_id || "-")} · created=${ccOpsEsc(created || "-")}<br>reason=${ccOpsEsc(a.risk_reason || "high-risk action")}</div>
      <div class="cc-ops-kv">args: ${ccOpsEsc(argsShort || "(none)")}</div>
      <input id="ccOpsNote-${Number(a.id)}" class="cc-ops-note" data-ccops-tip="Optional note stored with approval resolution." placeholder="Optional approval note" aria-label="Approval note">
      <div class="cc-ops-actions"><button onclick="ccOpsResolve(${Number(a.id)},'approve')">Approve</button><button onclick="ccOpsResolve(${Number(a.id)},'reject')">Reject</button></div>
    </div>`;
  });
  exps.forEach(a => { html += `<div class="cc-ops-row"><b>Experiment</b>: ${ccOpsEsc(a.experiment_id || a.id)} <span class="cc-ops-badge normal">${ccOpsEsc(a.status || "pending")}</span> <a href="/experiments">review →</a></div>`; });
  el.innerHTML = html || '<div class="cc-ops-empty">No pending approvals</div>';
  return tools.length + exps.length;
}
function ccOpsRenderAlerts(data) {
  const el = document.getElementById("ccOpsAlerts");
  if (!el) return 0;
  const alerts = data.alerts || [];
  const head = `<div class="cc-ops-actions" style="margin-bottom:8px"><button id="ccOpsAlertsReadBtn" data-ccops-tip="Marks all proactive alerts read via POST /api/alerts/read." onclick="ccOpsMarkAlertsRead()">Mark All Read</button></div>`;
  const body = alerts.slice(0, 25).map(a => {
    const pr = String(a.priority || "normal").toLowerCase() === "high" ? "high" : "normal";
    const unread = !a.read;
    const ts = a.created_at ? new Date(Number(a.created_at) * 1000).toLocaleString() : (a.timestamp || "");
    return `<div class="cc-ops-row"><b>${ccOpsEsc(a.title || "alert")}</b> ${unread ? '<span class="cc-ops-badge unread" data-ccops-tip="Unread proactive alert.">unread</span>' : ''} <span class="cc-ops-badge ${pr}" data-ccops-tip="Alert priority (high/normal) from proactive watcher.">${ccOpsEsc(pr)}</span><div class="cc-ops-kv">source=${ccOpsEsc(a.source || a.watch_name || "-")} · ${ccOpsEsc(ts || "-")}</div>${ccOpsEsc(a.body || "")}</div>`;
  }).join("") || '<div class="cc-ops-empty">No alerts yet</div>';
  el.innerHTML = head + body;
  return Number(data.unread || 0);
}
function ccOpsRenderWatches(data) {
  const el = document.getElementById("ccOpsWatches");
  if (!el) return;
  const watches = data.watches || [];
  el.innerHTML = watches.map(w => {
    const lastChecked = w.last_checked_at ? new Date(Number(w.last_checked_at) * 1000).toLocaleString() : "-";
    const lastHash = String(w.last_hash || "");
    const hashShort = lastHash ? (lastHash.length > 16 ? lastHash.slice(0,16) + "…" : lastHash) : "-";
    return `<div class="cc-ops-row"><b>${ccOpsEsc(w.name)}</b> <span class="cc-ops-badge normal">${ccOpsEsc(w.watch_type)}</span><div class="cc-ops-kv">${ccOpsEsc(w.target)}<br>interval=${ccOpsEsc(String(w.interval_sec ?? "-"))}s · last_checked=${ccOpsEsc(lastChecked)} · last_hash=${ccOpsEsc(hashShort)}</div><div class="cc-ops-actions"><button onclick="ccOpsDeleteWatch(${Number(w.id)})">Delete</button></div></div>`;
  }).join("") || '<div class="cc-ops-empty">No watches configured</div>';
}
function ccOpsRenderPrefs(data) {
  const el = document.getElementById("ccOpsPrefs");
  if (!el) return;
  const prefs = data.preferences || [];
  el.innerHTML = prefs.map(p => {
    const updated = p.updated_at ? new Date(Number(p.updated_at) * 1000).toLocaleString() : "-";
    return `<div class="cc-ops-row">${ccOpsEsc(p.rule_text)}<div class="cc-ops-kv">category=${ccOpsEsc(p.category || "style")} · confidence=${ccOpsEsc(String(p.confidence ?? "-"))} · hits=${ccOpsEsc(String(p.hit_count ?? 0))} · updated=${ccOpsEsc(updated)}</div><div class="cc-ops-actions"><button onclick="ccOpsDeletePref(${Number(p.id)})">Delete</button></div></div>`;
  }).join("") || '<div class="cc-ops-empty">No learned preferences yet</div>';
}
function ccOpsLoad() {
  Promise.all([
    ccOpsFetch("/api/approvals?status=all&limit=50"),
    ccOpsFetch("/api/alerts?limit=25"),
    ccOpsFetch("/api/watches"),
    ccOpsFetch("/api/preferences"),
    ccOpsFetch("/api/router/stats")
  ]).then(results => {
    const approvals = ccOpsRenderApprovals(results[0] || {});
    const unread = ccOpsRenderAlerts(results[1] || {});
    ccOpsRenderWatches(results[2] || {});
    ccOpsRenderPrefs(results[3] || {});
    ccOpsRenderRouter(results[4] || {});
    const count = document.getElementById("ccOpsCount");
    if (count) count.textContent = String(approvals + unread);
    ccOpsInitPopovers();
  }).catch(() => { try { ccOpsInitPopovers(); } catch (_) {} });
}
/* ccOps bootstrapped in initApp() */
