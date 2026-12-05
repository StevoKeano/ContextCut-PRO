// Value Entry Monitor — config + logic
// best = most attractive (deepest value), better = mid, now = buy-now ceiling.
// Color: price <= best -> GREEN; <= better -> YELLOW; <= now -> RED; else GRAY.
const TICKERS = [
  { sym:"XOM",   name:"ExxonMobil",                 best:135,  better:150,  now:163  },
  { sym:"HD",    name:"Home Depot",                 best:290,  better:320,  now:357  },
  { sym:"VZ",    name:"Verizon",                    best:41,   better:44,   now:48   },
  { sym:"MO",    name:"Altria",                     best:62,   better:70,   now:77   },
  { sym:"PFE",   name:"Pfizer",                     best:24,   better:26,   now:29   },
  { sym:"KMI",   name:"Kinder Morgan",              best:27,   better:31,   now:34   },
  { sym:"WMB",   name:"Williams Cos.",              best:58,   better:66,   now:72   },
  { sym:"TSLA",  name:"Tesla",                      best:340,  better:385,  now:425  },
  { sym:"VWEAX", name:"Vanguard Wellington (NAV)",  best:4.55, better:4.80, now:5.30 },
];

const state = {}; // sym -> {price, chg, hi52, lo52, source}

function classify(t, price){
  if (price <= t.best)   return {cls:"green",  label:"Best entry",  badge:"b-green"};
  if (price <= t.better) return {cls:"yellow", label:"Better entry",badge:"b-yellow"};
  if (price <= t.now)    return {cls:"red",    label:"Buy now",     badge:"b-red"};
  return {cls:"over", label:"Above buy-now", badge:"b-over"};
}

function render(){
  const grid = document.getElementById("grid");
  grid.innerHTML = "";
  for (const t of TICKERS){
    const s = state[t.sym] || {};
    const price = s.price;
    const c = price != null ? classify(t, price) : {cls:"over",label:"No price",badge:"b-over"};
    const card = document.createElement("div");
    card.className = "card " + c.cls;
    // position bar: where price sits between best (left) and now*1.15 (right)
    let pct = 0;
    if (price != null){
      const lo = t.best, hi = t.now * 1.15;
      pct = Math.max(0, Math.min(100, ((price - lo) / (hi - lo)) * 100));
    }
    let chg = "";
    if (s.chg != null){
      const up = s.chg >= 0;
      chg = ` <span class="chg ${up?'up':'down'}">${up?"▲":"▼"} ${Math.abs(s.chg).toFixed(2)}%</span>`;
    }
    const w52 = (s.hi52 != null) ? `52w $${s.lo52} – $${s.hi52} · ` : "";
    card.innerHTML = `
      <div class="ticker">${t.sym}
        <span class="badge ${c.badge}">${c.label}</span></div>
      <div class="co">${t.name}</div>
      <div class="price">${price != null ? "$"+price.toFixed(2) : "—"}${chg}</div>
      <div class="zones">
        <div class="zone z-best">BEST<b>$${t.best}</b></div>
        <div class="zone z-better">BETTER<b>$${t.better}</b></div>
        <div class="zone z-now">NOW<b>$${t.now}</b></div>
      </div>
      <div class="bar"><i class="${c.cls}" style="width:${pct}%;background:var(--${c.cls==='over'?'over':c.cls})"></i></div>
      <div class="row">
        <input type="number" step="0.01" placeholder="price" id="in-${t.sym}">
        <button onclick="setPrice('${t.sym}')">Set</button>
      </div>
      <div class="status">${w52}${s.source || "manual / live"}</div>`;
    grid.appendChild(card);
  }
}

function setPrice(sym){
  const v = parseFloat(document.getElementById("in-"+sym).value);
  if (!isNaN(v)){ state[sym] = {price:v, source:"manual entry"}; render(); }
}

// Live price fetch: direct Yahoo first, then public CORS-proxy fallbacks
// (Yahoo sends no Access-Control-Allow-Origin, so a browser fetch is blocked without one).
const QUOTE_URL = sym => "https://query2.finance.yahoo.com/v8/finance/chart/" +
                          encodeURIComponent(sym) + "?range=1d&interval=1d";
const CHANNELS = [
  { label:"live · Yahoo",     make:u=>u,                                    wrapped:false },
  { label:"live · proxy",     make:u=>"https://api.allorigins.win/raw?url="+encodeURIComponent(u), wrapped:false },
  { label:"live · proxy(get)",make:u=>"https://api.allorigins.win/get?url="+encodeURIComponent(u), wrapped:true  },
];

async function fetchJson(url, wrapped){
  const ctl = new AbortController();
  const timer = setTimeout(()=>ctl.abort(), 9000);
  try{
    const r = await fetch(url, {signal:ctl.signal});
    if (!r.ok) throw new Error("HTTP "+r.status);
    const j = await r.json();
    return wrapped ? JSON.parse(j.contents) : j;
  } finally { clearTimeout(timer); }
}

async function fetchQuote(sym){
  const direct = QUOTE_URL(sym);
  let lastErr = new Error("no price");
  for (const ch of CHANNELS){
    try{
      const j = await fetchJson(ch.make(direct), ch.wrapped);
      const m = j && j.chart && j.chart.result && j.chart.result[0] && j.chart.result[0].meta;
      if (m && m.regularMarketPrice) return {meta:m, label:ch.label};
      lastErr = new Error("no price in payload");
    }catch(e){ lastErr = e; }
  }
  throw lastErr;
}

const sleep = ms => new Promise(r=>setTimeout(r,ms));

async function fetchLive(){
  let ok = 0;
  for (const t of TICKERS){
    try{
      const {meta:m, label} = await fetchQuote(t.sym);
      state[t.sym] = {
        price: m.regularMarketPrice,
        chg:   m.regularMarketChangePercent ?? null,
        hi52:  m.fiftyTwoWeekHigh ?? null,
        lo52:  m.fiftyTwoWeekLow  ?? null,
        source:label,
      };
      ok++;
      await sleep(300); // be gentle with the API/proxy
    }catch(e){ /* keep last good price / manual fallback */ }
  }
  const st = document.getElementById("status");
  st.textContent = ok ? `Live prices updated (${ok}/${TICKERS.length}) · ${new Date().toLocaleTimeString()}`
                      : "Live feed blocked (CORS/network). Use the price boxes to set values manually.";
  render();
}

render();
fetchLive();
setInterval(fetchLive, 60000);
