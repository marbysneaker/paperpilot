// PaperPilot dashboard (issue #17): read-only. Sign in with Cognito (code flow + PKCE),
// then GET /api/dashboard. The page has no control that changes anything.
// All data is written with textContent, never innerHTML.

const $ = (id) => document.getElementById(id);
const store = { // access token per tab; refresh token kept so the phone stays signed in
  get access() { return sessionStorage.getItem("pp_access"); },
  set access(v) { v ? sessionStorage.setItem("pp_access", v) : sessionStorage.removeItem("pp_access"); },
  get expires() { return Number(sessionStorage.getItem("pp_expires") || 0); },
  set expires(v) { sessionStorage.setItem("pp_expires", String(v)); },
  get refresh() { return localStorage.getItem("pp_refresh"); },
  set refresh(v) { v ? localStorage.setItem("pp_refresh", v) : localStorage.removeItem("pp_refresh"); },
};
let cfg;

function el(tag, text, cls) {
  const e = document.createElement(tag);
  if (text !== undefined && text !== null) e.textContent = String(text);
  if (cls) e.className = cls;
  return e;
}

function b64url(bytes) {
  return btoa(String.fromCharCode(...new Uint8Array(bytes))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

async function signIn() {
  const verifier = b64url(crypto.getRandomValues(new Uint8Array(32)));
  const state = b64url(crypto.getRandomValues(new Uint8Array(16)));
  sessionStorage.setItem("pp_verifier", verifier);
  sessionStorage.setItem("pp_state", state);
  const challenge = b64url(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier)));
  const q = new URLSearchParams({ response_type: "code", client_id: cfg.clientId, redirect_uri: cfg.redirectUri,
    scope: "openid email", state, code_challenge: challenge, code_challenge_method: "S256" });
  location.assign(`${cfg.authUrl}/oauth2/authorize?${q}`);
}

async function token(body) {
  const r = await fetch(`${cfg.authUrl}/oauth2/token`, { method: "POST",
    headers: { "content-type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({ client_id: cfg.clientId, ...body }) });
  if (!r.ok) throw new Error(`sign-in failed (${r.status})`);
  const t = await r.json();
  store.access = t.access_token;
  store.expires = Date.now() + (t.expires_in - 60) * 1000;
  if (t.refresh_token) store.refresh = t.refresh_token;
}

async function ensureToken() {
  const p = new URLSearchParams(location.search);
  if (p.get("code")) {
    const ok = p.get("state") === sessionStorage.getItem("pp_state");
    history.replaceState(null, "", location.pathname);
    if (!ok) throw new Error("sign-in state did not match; try again");
    await token({ grant_type: "authorization_code", code: p.get("code"), redirect_uri: cfg.redirectUri,
      code_verifier: sessionStorage.getItem("pp_verifier") });
  }
  if (store.access && Date.now() < store.expires) return true;
  if (store.refresh) {
    try { await token({ grant_type: "refresh_token", refresh_token: store.refresh }); return true; }
    catch { store.refresh = null; }
  }
  return false;
}

function signOut() {
  store.access = null; store.refresh = null;
  const q = new URLSearchParams({ client_id: cfg.clientId, logout_uri: cfg.redirectUri });
  location.assign(`${cfg.authUrl}/logout?${q}`);
}

const money = (v) => (v === null || v === undefined ? "–" : `${v >= 0 ? "+" : "−"}$${Math.abs(v).toFixed(2)}`);
const when = (iso) => (iso ? new Date(iso).toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }) : "");
const unavailable = (box, s) => { box.replaceChildren(el("p", `Unavailable (${s.error || "no data"}). This is not zero.`, "bad")); };

function row(left, right, rightCls) {
  const r = el("div", undefined, "row");
  const l = el("div", undefined, "left");
  for (const [text, cls] of left) l.append(el("div", text, cls));
  r.append(l, el("div", right, `right ${rightCls || ""}`));
  return r;
}

function renderSwitches(s) {
  const box = $("switches");
  if (s.status !== "ok") return unavailable(box, s);
  box.replaceChildren(...["daily", "intraday"].map((k) => {
    const sw = s.switches[k];
    if (sw.status !== "ok") return row([[`${k} switch`], [`Unavailable (${sw.error}). Not verified.`, "small bad"]], "?");
    return row([[`${k[0].toUpperCase() + k.slice(1)} bot`], [`${sw.name} · changed ${when(sw.last_modified)}`, "small muted"]],
      sw.blocks_orders ? `${sw.value} · blocking orders` : "off · orders allowed", sw.blocks_orders ? "good" : "warn");
  }));
}

function renderAlarms(s) {
  const box = $("alarms");
  if (s.status !== "ok") return unavailable(box, s);
  if (!s.alarms.length) return box.replaceChildren(el("p", "No PaperPilot alarms found.", "warn"));
  box.replaceChildren(el("p", `${s.firing} of ${s.alarms.length} firing`, s.firing ? "bad" : "good"),
    ...s.alarms.map((a) => row([[a.name.replace(/[A-F0-9]{8}-\w+$/, "")], [a.description || "", "small muted"]],
      `${a.state}${a.since ? " · " + when(a.since) : ""}`, a.state === "ALARM" ? "bad" : a.state === "OK" ? "good" : "warn")));
}

// Whether the scanner's pick met the strict rules or was the looser fallback pick (on in paper
// since Dec 29, 2026). Nothing is shown when the session didn't record it.
function pickLabel(pickType) {
  return pickType === "fallback" ? "fallback pick" : pickType === "strict" ? "strict pick" : null;
}

function renderIntraday(s) {
  const box = $("intraday");
  if (s.status !== "ok") return unavailable(box, s);
  box.replaceChildren(...s.sessions.map((d) => {
    if (!d.recorded) return row([[d.session], ["No scan recorded", "small muted"]], "–", "muted");
    const lines = [[d.session]];
    const tag = pickLabel(d.pick_type);
    if (d.symbol) lines.push([`${d.symbol}${tag ? " · " + tag : ""} · range ${d.or_low}–${d.or_high} · rel. volume ${d.rel_volume ?? "–"}`,
      d.pick_type === "fallback" ? "small warn" : "small"]);
    if (d.avg_entry) lines.push([`${d.filled_qty} sh · ${d.avg_entry} → ${d.exit_price ?? "open"}${d.exit_reason ? " · " + d.exit_reason : ""}`, "small muted"]);
    const skipped = Object.entries(d.skipped || {});
    if (skipped.length) lines.push([`Skipped: ${skipped.map(([k, v]) => `${k} (${v})`).join(", ")}`, "small muted"]);
    const right = d.pnl_before_fees !== null ? `${d.outcome} · ${money(d.pnl_before_fees)}` : (d.outcome || d.phase);
    return row(lines, right, d.pnl_before_fees > 0 ? "good" : d.pnl_before_fees < 0 ? "bad" : "");
  }));
}

function renderDaily(s) {
  const box = $("daily");
  if (s.status !== "ok") return unavailable(box, s);
  if (!s.runs.length) return box.replaceChildren(el("p", "No runs recorded in this window.", "muted"));
  const bad = new Set(["stale", "refused", "order_error", "kill_switch_unreadable", "unknown"]);
  box.replaceChildren(...s.runs.map((r) => {
    const lines = [[when(r.started)]];
    if (r.signal_date) lines.push([`Signal ${r.signal_date}: SPY ${r.spy_close} vs 200-day ${r.sma200} → ${r.target}`, "small"]);
    if (r.reason) lines.push([r.reason, "small muted"]);
    return row(lines, r.result, bad.has(r.result) ? "bad" : r.result === "blocked" ? "warn" : "good");
  }));
}

function renderToday(d) {
  const chips = [];
  const daily = d.daily.status === "ok" ? d.daily.runs[0] : null;
  chips.push(daily ? `Daily bot: ${daily.result}` : "Daily bot: unavailable");
  const scan = d.intraday.status === "ok" ? d.intraday.sessions.find((s) => s.recorded) : null;
  const scanTag = scan && pickLabel(scan.pick_type);
  chips.push(scan ? `Scan ${scan.session}: ${scan.outcome || scan.phase}${scanTag ? " (" + scanTag + ")" : ""}` : "Scanner: no recent scan");
  if (d.kill_switches.status === "ok") {
    for (const k of ["daily", "intraday"]) {
      const sw = d.kill_switches.switches[k];
      chips.push(sw.status === "ok" ? `${k} switch ${sw.value}` : `${k} switch unverified`);
    }
  }
  chips.push(d.alarms.status === "ok" ? `${d.alarms.firing} alarm${d.alarms.firing === 1 ? "" : "s"} firing` : "Alarms unavailable");
  $("today-chips").replaceChildren(...chips.map((c) => el("span", c, "chip")));
}

async function load() {
  $("message").textContent = "Loading…";
  if (!(await ensureToken())) {
    $("signin").hidden = false; $("message").hidden = true; return;
  }
  $("refresh").hidden = false; $("signout").hidden = false;
  const r = await fetch(`${cfg.apiUrl}/api/dashboard`, { headers: { authorization: `Bearer ${store.access}` } });
  if (r.status === 401) { store.access = null; store.refresh = null; return load(); }
  if (!r.ok) throw new Error(`dashboard API returned ${r.status}`);
  const d = await r.json();
  renderToday(d); renderSwitches(d.kill_switches); renderAlarms(d.alarms);
  renderIntraday(d.intraday); renderDaily(d.daily);
  $("generated").textContent = `Read ${when(d.generated_at)}. Paper account only; P&L is before fees.`;
  $("message").hidden = true; $("content").hidden = false;
}

async function main() {
  cfg = await (await fetch("config.json", { cache: "no-store" })).json();
  $("signin-btn").onclick = () => signIn();
  $("signout").onclick = () => signOut();
  $("refresh").onclick = () => load().catch(fail);
  document.addEventListener("visibilitychange", () => { if (!document.hidden && store.access) load().catch(fail); });
  await load();
}

function fail(e) { $("message").hidden = false; $("message").className = "bad"; $("message").textContent = e.message; }
main().catch(fail);
