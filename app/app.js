"use strict";

// ---------- data ----------
const KEY_STORE = "fc-key";
const FPL_TRANSFERS = "https://fantasy.premierleague.com/transfers";
const FPL_TEAM = "https://fantasy.premierleague.com/my-team";

function b64ToBytes(s) {
  s = s.replace(/-/g, "+").replace(/_/g, "/");
  while (s.length % 4) s += "=";
  return Uint8Array.from(atob(s), c => c.charCodeAt(0));
}

async function hmac(keyBytes, data) {
  const k = await crypto.subtle.importKey("raw", keyBytes, { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  return new Uint8Array(await crypto.subtle.sign("HMAC", k, data));
}

// advice.enc.json = {v:1, iv, ct, mac}: AES-256-CBC, then HMAC-SHA256 over iv+ct.
// Both keys come from the one secret on this phone.
async function decrypt(box, master) {
  const enc = await hmac(master, new TextEncoder().encode("enc"));
  const mac = await hmac(master, new TextEncoder().encode("mac"));
  const iv = b64ToBytes(box.iv), ct = b64ToBytes(box.ct);
  const both = new Uint8Array(iv.length + ct.length);
  both.set(iv); both.set(ct, iv.length);
  const want = await hmac(mac, both), got = b64ToBytes(box.mac);
  if (want.length !== got.length || want.some((b, i) => b !== got[i])) throw new Error("bad key");
  const k = await crypto.subtle.importKey("raw", enc, { name: "AES-CBC" }, false, ["decrypt"]);
  const plain = await crypto.subtle.decrypt({ name: "AES-CBC", iv }, k, ct);
  return JSON.parse(new TextDecoder().decode(plain));
}

function keyFromHash() {
  // the setup link carries the key after "#k=". The part after "#" is never sent to the
  // website, and it stays in the address so "Add to Home Screen" keeps it too.
  const m = location.hash.match(/k=([A-Za-z0-9_\-]{40,})/);
  if (m) localStorage.setItem(KEY_STORE, m[1]);
}

async function loadAdvice() {
  keyFromHash();
  const key = localStorage.getItem(KEY_STORE);
  const bust = "?t=" + Date.now();
  if (key) {
    const r = await fetch("data/advice.enc.json" + bust, { cache: "no-store" });
    if (r.ok) return decrypt(await r.json(), b64ToBytes(key));
  }
  const r = await fetch("data/advice.json" + bust, { cache: "no-store" });   // local testing only
  if (r.ok) return r.json();
  throw new Error(key ? "No advice yet. Try again in a few minutes." : "SETUP");
}

function showSetup() {
  $("#fpl").innerHTML = `<section class="card"><h2>Set up this phone</h2>
    <p>Open the setup link your dad sent you, or paste the code from it here.</p>
    <input id="code" class="code" placeholder="Setup code" autocomplete="off" autocapitalize="off" spellcheck="false">
    ${navigator.clipboard && navigator.clipboard.readText ? '<button class="btn secondary" id="paste">Paste</button>' : ""}
    <button class="btn" id="save">Save</button></section>`;
  const pb = $("#paste");
  if (pb) pb.addEventListener("click", () => navigator.clipboard.readText().then(t => { $("#code").value = t; }).catch(() => {}));
  $("#save").addEventListener("click", () => {
    const v = $("#code").value.trim().replace(/^.*k=/, "");
    if (v.length >= 40) { localStorage.setItem(KEY_STORE, v); start(); }
  });
}

function start() {
  loadAdvice().then(render).catch(err => {
    if (err.message === "SETUP") return showSetup();
    $("#fpl").innerHTML = `<div class="error">Couldn't load the advice: ${esc(err.message === "bad key"
      ? "the setup code doesn't match. Open the setup link again." : err.message)}</div>`;
  });
}
window.addEventListener("hashchange", start);

// ---------- helpers ----------
const $ = (sel, el = document) => el.querySelector(sel);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const money = x => "£" + Number(x).toFixed(1) + "m";
const pts = x => Number(x).toFixed(1);

function when(iso, opts) {
  return new Date(iso).toLocaleString("en-SG", Object.assign({
    weekday: "short", day: "numeric", month: "short", hour: "numeric", minute: "2-digit"
  }, opts || {}));
}

function countdown(iso) {
  const ms = new Date(iso) - Date.now();
  if (ms <= 0) return { text: "Deadline passed", past: true };
  const h = Math.floor(ms / 3.6e6), d = Math.floor(h / 24), mins = Math.floor(ms / 6e4) % 60;
  const text = d >= 1 ? `${d} day${d > 1 ? "s" : ""} ${h % 24} h left` : h >= 1 ? `${h} h ${mins} min left` : `${mins} min left`;
  return { text, past: false };
}

function ago(iso) {
  const min = Math.round((Date.now() - new Date(iso)) / 6e4);
  if (min < 2) return "just now";
  if (min < 60) return `${min} min ago`;
  const h = Math.round(min / 60);
  return h < 48 ? `${h} h ago` : `${Math.round(h / 24)} days ago`;
}

function short(why) {
  // first clause of the engine's reason, e.g. "Knee injury - 50% chance of playing"
  return esc(String(why || "").split(";")[0]);
}

// ---------- render ----------
let DATA = null, PLAN = 0;

function render(d) {
  DATA = d;
  const plans = d.plans && d.plans.length ? d.plans : [d];
  const choice = Math.min(Number(localStorage.getItem("fc-plan-" + d.gameweek) || 0), plans.length - 1);
  PLAN = choice;
  const v = Object.assign({}, d, plans[choice]);
  draw(v, plans);
}

function draw(d, plans) {
  const P = id => d.players[String(id)] || { name: "#" + id, club: "", pos: "", next: 0, horizon: 0, fixtures: "" };
  const w = d.week, gw = d.gameweek;
  const chipNow = w.chip === "wildcard" ? "Wildcard" : w.chip === "freehit" ? "Free Hit" : null;
  const cap = P(d.captain), vice = P(d.vice);
  const newIds = new Set(w.moves.map(m => m.into));
  const used = w.moves.length;

  let html = "";
  const standalone = navigator.standalone === true || matchMedia("(display-mode: standalone)").matches;
  if (/iPhone|iPad|iPod/.test(navigator.userAgent) && !standalone) {
    html += `<section class="card setup"><h2>Last step</h2>
      <p>Tap the <b>Share</b> button <span class="share">⬆︎</span>, then <b>Add to Home Screen</b>, then <b>Add</b>.
        After that, always open <b>Copilot</b> from the home screen.</p>
      <p class="small muted">If the home-screen app asks for a setup code, come back here, tap this button, then paste it there.</p>
      <button class="btn secondary" id="copycode">Copy setup code</button></section>`;
  }

  // hero
  const cd = countdown(d.deadline);
  html += `<section class="card hero">
    <h1>Gameweek ${gw}</h1>
    <div class="deadline">Deadline ${esc(when(d.deadline))}</div>
    <span class="countdown ${cd.past ? "past" : ""}" id="countdown">${cd.text}</span>
    <div class="stats">
      <div class="stat"><b>${d.team.free_transfers}</b><span>free transfers${d.team.ft_estimated ? "*" : ""}</span></div>
      <div class="stat"><b>${money(d.team.bank)}</b><span>in the bank</span></div>
      <div class="stat"><b>${d.team.points ?? "–"}</b><span>points so far</span></div>
    </div>
  </section>`;

  // this week
  html += `<section class="card"><h2>Your moves this week</h2>`;
  if (plans.length > 1) {
    html += `<p class="small muted">Close call: these plans score about the same. You choose.</p>
      <div class="seg" id="plans">${plans.map((p, k) => `<button data-k="${k}" aria-pressed="${k === PLAN}">
        <b>Plan ${k + 1}</b><span>${esc(p.label)}</span></button>`).join("")}</div>`;
  }
  if (chipNow) html += `<div class="banner chip">Play your ${chipNow} this week. ${w.chip === "wildcard"
      ? "Every change is free, and your saved free transfers stay saved."
      : "This team is for one week only. Your normal team comes back next week."}</div>`;
  if (d.team.pending) html += `<div class="banner warn">You've already made ${d.team.pending} transfer(s) this week. The advice includes them.</div>`;
  if (!w.moves.length) {
    html += `<p><b>No transfers this week.</b> Your team is in good shape, so save the free transfer for later.</p>`;
  }
  w.moves.forEach(m => {
    const o = P(m.out), i = P(m.into);
    html += `<div class="move">
      <div class="move-row">
        <div class="side out"><div class="tag">Sell</div><div class="name">${esc(o.name)}</div>
          <div class="meta">${esc(o.club)} · ${o.pos} · sells for ${money(m.sell)}</div></div>
        <div class="arrow">→</div>
        <div class="side in"><div class="tag">Buy</div><div class="name">${esc(i.name)}</div>
          <div class="meta">${esc(i.club)} · ${i.pos} · costs ${money(m.buy)}</div></div>
      </div>
      <details><summary>Why?</summary>
        <p class="why-out"><b>${esc(o.name)}:</b> ${esc(m.why_out)}</p>
        <p class="why-in"><b>${esc(i.name)}:</b> ${esc(m.why_in)}</p>
      </details>
    </div>`;
  });
  if (w.moves.length) {
    const cost = w.hits ? ` It costs a ${w.hits}-point hit.` : chipNow ? "" : ` It uses ${used} of your ${d.team.free_transfers} free transfers, so no points are taken off.`;
    html += `<p class="gain">About <b>+${pts(w.gain)} points</b> over the next ${d.horizon} gameweeks.${cost}</p>`;
  }

  // guided checklist
  const steps = [];
  if (chipNow) steps.push(`In Transfers, press <b>Play</b> on the ${chipNow} chip`);
  w.moves.forEach(m => steps.push(`Sell <b>${esc(P(m.out).name)}</b>, buy <b>${esc(P(m.into).name)}</b> (${esc(P(m.into).club)}, ${money(m.buy)})`));
  if (w.moves.length) steps.push(`Before you confirm, check it says <b>${w.hits ? w.hits + " points" : "0 points"}</b> cost`);
  steps.push(`In Pick Team, make <b>${esc(cap.name)}</b> captain and <b>${esc(vice.name)}</b> vice-captain`);
  if (w.triple_captain) steps.push(`Press <b>Play</b> on Triple Captain`);
  steps.push(`Bench order: ${d.bench.map(id => esc(P(id).name)).join(", ")}. Then <b>Save</b>`);
  const store = "fc-steps-" + gw + "-" + PLAN, done = JSON.parse(localStorage.getItem(store) || "[]");
  html += `<a class="btn" href="${w.moves.length || chipNow ? FPL_TRANSFERS : FPL_TEAM}" target="_blank" rel="noopener">Open Fantasy to do it</a>
    <ol class="steps" id="steps">${steps.map((s, k) => `<li class="${done.includes(k) ? "done" : ""}">
      <input type="checkbox" id="s${k}" data-k="${k}" ${done.includes(k) ? "checked" : ""}><label for="s${k}">${s}</label></li>`).join("")}</ol>
  </section>`;

  // captain + lineup
  html += `<section class="card"><h2>Captain and team</h2>
    <div class="captain">
      <div><span class="badge">${w.triple_captain ? "Triple captain" : "Captain"}</span><b>${esc(cap.name)}</b>
        <span class="small muted">${pts(cap.next)} pts expected${w.triple_captain ? ", ×3" : ", ×2"}</span></div>
      <div><span class="badge">Vice</span><b>${esc(vice.name)}</b><span class="small muted">${pts(vice.next)} pts expected</span></div>
    </div>
    <div class="pitch">`;
  ["GKP", "DEF", "MID", "FWD"].forEach(pos => {
    const row = d.xi.filter(id => P(id).pos === pos);
    html += `<div class="line">${row.map(id => player(P(id), id === d.captain ? (w.triple_captain ? "TC" : "C") : id === d.vice ? "V" : "", newIds.has(id))).join("")}</div>`;
  });
  html += `<div class="bench">${d.bench.map((id, k) => player(P(id), k === 0 ? "GK" : String(k), newIds.has(id))).join("")}</div>
    </div><p class="small muted">Numbers are expected points this gameweek. Green names are new this week.</p></section>`;

  // chip plan
  if (d.chips && d.chips.length) {
    html += `<section class="card"><h2>Chip plan</h2>
      <p class="small muted">Chips left: ${esc(d.team.chips_left.join(", "))}. One chip a week. They expire after gameweek ${d.chip_deadline_gw}.</p>
      <ul class="plan">${d.chips.map(c => `<li><div class="gw">GW${c.gw}</div><div><b>${esc(c.text)}</b>
        <div class="when">about +${pts(c.gain)} points · deadline ${esc(when(c.deadline))}</div></div></li>`).join("")}</ul>
      <p class="small muted">Later weeks are a plan, not a promise. It's checked again before every deadline.</p></section>`;
  }

  // other options
  if (d.alternatives && d.alternatives.length) {
    html += `<section class="card"><h2>Other good options</h2><ul class="plan">${d.alternatives.map(a =>
      `<li><div>${a.moves.length ? a.moves.map(m => `${esc(P(m.out).name)} → ${esc(P(m.into).name)}`).join(", ") : "Save your transfers"}
        <div class="when">about +${pts(a.gain)} points${a.hits ? `, after a ${a.hits}-point hit` : ""}</div></div></li>`).join("")}</ul></section>`;
  }

  // squad
  html += `<section class="card"><h2>Your squad after the moves</h2>
    <table class="squad"><tbody>${d.squad_after.map(id => {
      const p = P(id);
      return `<tr><td class="pos">${p.pos}</td>
        <td><b>${esc(p.name)}</b> <span class="muted small">${esc(p.club)}</span>
          <div class="fx">${esc(p.fixtures)}</div>
          ${p.news ? `<div class="flag">⚠ ${esc(p.news)}</div>` : ""}
          ${p.scout ? `<div class="scout">✎ ${esc(p.scout)}</div>` : ""}</td>
        <td class="num">${pts(p.next)}<div class="small muted">next</div></td>
        <td class="num">${pts(p.horizon)}<div class="small muted">${d.horizon} wks</div></td></tr>`;
    }).join("")}</tbody></table>
    <p class="small muted">Fixtures: CAPITALS = home, lower case = away.</p></section>`;

  $("#fpl").innerHTML = html;
  $("#updated").textContent = `Advice updated ${ago(d.generated)}${d.team.ft_estimated ? " · *free transfers counted from your history" : ""}.`;

  const cc = $("#copycode");
  if (cc) cc.addEventListener("click", () => {
    navigator.clipboard.writeText(localStorage.getItem(KEY_STORE) || "").then(() => { cc.textContent = "Copied"; });
  });
  document.querySelectorAll("#plans button").forEach(b => b.addEventListener("click", () => {
    localStorage.setItem("fc-plan-" + gw, b.dataset.k);
    render(DATA);
  }));
  $("#steps").addEventListener("change", e => {
    const k = Number(e.target.dataset.k), now = new Set(JSON.parse(localStorage.getItem(store) || "[]"));
    e.target.checked ? now.add(k) : now.delete(k);
    localStorage.setItem(store, JSON.stringify([...now]));
    e.target.closest("li").classList.toggle("done", e.target.checked);
  });
}

setInterval(() => {
  const el = $("#countdown");
  if (el && DATA) { const c = countdown(DATA.deadline); el.textContent = c.text; el.classList.toggle("past", c.past); }
}, 30000);

function player(p, mark, isNew) {
  return `<div class="p ${mark === "C" || mark === "TC" ? "cap" : ""} ${isNew ? "new" : ""}">
    <div class="shirt">${mark && mark.length <= 2 && isNaN(mark) ? mark : esc(p.club)}</div>
    <div class="nm">${esc(p.name)}</div><div class="xp">${pts(p.next)}</div></div>`;
}

// ---------- tabs + start ----------
document.querySelectorAll(".tabs button").forEach(b => b.addEventListener("click", () => {
  document.querySelectorAll(".tabs button").forEach(x => x.setAttribute("aria-selected", String(x === b)));
  document.querySelectorAll(".pane").forEach(p => { p.hidden = p.id !== b.dataset.tab; });
}));

start();

if ("serviceWorker" in navigator) navigator.serviceWorker.register("sw.js").catch(() => {});
