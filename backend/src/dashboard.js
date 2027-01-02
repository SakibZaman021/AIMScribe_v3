// AIMS LAB server dashboard script. Served from /api/v2/dashboard/static/.
// Vanilla JS, no packages. The admin key lives in memory for this tab only.
"use strict";

let ADMIN_KEY = "";
// Signed in with Google (portal.py): the session cookie is the credential,
// and every request carries X-AIMS-Portal so no other site can use it.
let PORTAL = null;          // {email, role} when signed in
const portalHeaders = () => (PORTAL ? { "X-AIMS-Portal": "1" } : { "X-Admin-Key": ADMIN_KEY });
let CLINICS = [];
let DOCTORS = [];     // 24 Nov 2026: {hospital_id, doctor_id}, for the Recordings doctor filter
let LAST = null;            // last /summary answer, for redraws without a fetch
let STATE = "";             // recordings table filter (the API's `state`)
let PC_FILTER = "all";      // PCs table filter
let UPDATED_AT = 0;
let FAILED = false;
let PAUSED = false;
let BUSY = false;

const AUTO_SECONDS = 30;    // auto-refresh interval
const STALE_SECONDS = 90;   // the "updated" pill turns amber after this

const $ = (id) => document.getElementById(id);
// 26 Nov 2026: the recording player's state (the player is at the end of this file).
let REC_LIST = [];
const PLAYER = { sid: null, part: null, row: null, dragging: false, seekTo: null };
// Local date, not UTC: in Dhaka toISOString() puts everything before 6 am on
// the previous day.
const ymd = (d) => {
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
};
const today = () => ymd(new Date());
const daysAgo = (n) => { const d = new Date(); d.setDate(d.getDate() - n); return ymd(d); };
const esc = (v) => String(v ?? "").replace(/[&<>"']/g,
  (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const num = (n) => Number(n || 0).toLocaleString();
const plural = (n, one, many) => `${num(n)} ${Number(n) === 1 ? one : (many || one + "s")}`;
const human = (code) => String(code || "").replace(/[_-]+/g, " ").trim();
const shortId = (s) => String(s || "").slice(-8);
const clinicName = (id) => {
  const c = CLINICS.find((x) => x.hospital_id === id);
  return (c && c.name) || id || "";
};
// 18 Nov: this collector's Telegram, for the warning at Start shift.
let myTelegram = {};
const tag = (tone, text, tip) =>
  `<span class="tag ${tone}"${tip ? ` title="${esc(tip)}"` : ""}>${esc(text)}</span>`;
// A data collector signed in to the portal (sees no lengths: 1 Dec 2026).
function isCollector() { return !!(typeof PORTAL !== "undefined" && PORTAL && PORTAL.role === "collector"); }
const empty = (title, line, ok) =>
  `<div class="empty${ok ? " ok" : ""}"><b>${esc(title)}</b>${esc(line || "")}</div>`;
const ago = (minutes) => {
  if (minutes == null) return "never";
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${Math.round(minutes)} min ago`;
  if (minutes < 48 * 60) return `${Math.round(minutes / 60)} h ago`;
  return `${Math.round(minutes / 1440)} d ago`;
};
const when = (iso) => {
  if (!iso) return "";
  const d = new Date(iso);
  return isNaN(d) ? String(iso) : d.toLocaleString([], { day: "numeric", month: "short",
    hour: "2-digit", minute: "2-digit" });
};
const minutesSince = (iso) => {
  const t = Date.parse(iso || "");
  return isNaN(t) ? null : (Date.now() - t) / 60000;
};
const td = (label, html, cls) =>
  `<td data-label="${esc(label)}"${cls ? ` class="${cls}"` : ""}>${html}</td>`;

/* ============================================================
   Admin key: asked once in an in-page form, kept in memory only.
   ============================================================ */
let keyWaiters = [];
function askKey(message) {
  const dlg = $("keyDialog");
  $("keyMsg").textContent = message || "Kept in this tab only. Not saved.";
  $("keyMsg").className = "keymsg" + (message ? " bad" : "");
  if (!dlg.open) {
    $("keyInput").value = "";
    if (typeof dlg.showModal === "function") dlg.showModal();
    else dlg.setAttribute("open", "");
  }
  $("keyInput").focus();
  return new Promise((resolve) => keyWaiters.push(resolve));
}
$("keyForm").addEventListener("submit", (e) => {
  e.preventDefault();
  const key = $("keyInput").value.trim();
  if (!key) { $("keyInput").focus(); return; }
  ADMIN_KEY = key;
  $("keyDialog").close ? $("keyDialog").close() : $("keyDialog").removeAttribute("open");
  const waiting = keyWaiters; keyWaiters = [];
  waiting.forEach((fn) => fn(key));
});
$("keyDialog").addEventListener("cancel", (e) => e.preventDefault());  // the page needs it

let MINE = false;   // 038: "Only my hospitals" - a researcher's own hospitals
async function api(path, params, retried) {
  if (!PORTAL && !ADMIN_KEY) await askKey();
  const query = new URLSearchParams(
    Object.entries({ ...(params || {}), ...(MINE ? { mine: "1" } : {}) })
      .filter(([, v]) => v !== "" && v != null));
  const response = await fetch(`/api/v2/dashboard${path}?${query}`,
    { headers: portalHeaders() });
  if (PORTAL && response.status === 401) {
    window.location.href = "/auth/login?next=/dashboard";   // the session ended
    throw new Error("Signed out.");
  }
  if (!PORTAL && (response.status === 401 || response.status === 403)) {
    ADMIN_KEY = "";
    if (!retried) {
      await askKey("Key not accepted. Try again.");
      return api(path, params, true);
    }
    throw new Error("Admin key not accepted.");
  }
  if (!response.ok) throw new Error(`Server error ${response.status} on ${path}`);
  return response.json();
}

/* ============================================================
   Tooltip: one element. Anything with data-tip shows it on hover
   or keyboard focus; "?" buttons also toggle it on tap.
   ============================================================ */
const tip = $("tip");
function placeTip(x, y) {
  const box = tip.getBoundingClientRect();
  let left = x + 14, top = y - box.height - 10;
  if (left + box.width > innerWidth - 8) left = Math.max(8, x - box.width - 14);
  if (top < 8) top = y + 18;
  tip.style.left = left + "px"; tip.style.top = top + "px";
}
function showTip(html, x, y) { tip.innerHTML = html; tip.classList.add("on"); placeTip(x, y); }
function showTipFor(el) {
  const r = el.getBoundingClientRect();
  showTip(esc(el.dataset.tip), r.left + r.width / 2, r.top);
}
const hideTip = () => tip.classList.remove("on");
document.addEventListener("mouseover", (e) => {
  const el = e.target.closest && e.target.closest("[data-tip]");
  if (el) showTip(esc(el.dataset.tip), e.clientX, e.clientY);
});
document.addEventListener("mousemove", (e) => {
  const el = e.target.closest && e.target.closest("[data-tip]");
  if (el) placeTip(e.clientX, e.clientY);
});
document.addEventListener("mouseout", (e) => {
  if (e.target.closest && e.target.closest("[data-tip]")) hideTip();
});
document.addEventListener("focusin", (e) => {
  if (e.target.dataset && e.target.dataset.tip) showTipFor(e.target);
});
document.addEventListener("focusout", hideTip);
document.addEventListener("click", (e) => {
  const q = e.target.closest && e.target.closest("button.q[data-tip]");
  if (q) showTipFor(q);
});
addEventListener("scroll", hideTip, { passive: true });
document.addEventListener("keydown", (e) => { if (e.key === "Escape") hideTip(); });

/* ============================================================
   Recordings per day. One series, no legend. Days with no
   recordings are drawn as zero so gaps are visible.
   ============================================================ */
function fillDays(rows, from, to) {
  const have = new Map(rows.map((r) => [r.date, r]));
  const start = new Date(from + "T00:00:00"), end = new Date(to + "T00:00:00");
  if (isNaN(start) || isNaN(end) || (end - start) / 864e5 > 120) return rows;
  const out = [];
  for (let d = new Date(start); d <= end; d.setDate(d.getDate() + 1)) {
    const k = ymd(d);
    out.push(have.get(k) || { date: k, recordings: 0, hours: 0 });
  }
  rows.filter((r) => r.date === "undated").forEach((r) => out.push(r));
  return out;
}

function barChart(host, rows) {
  if (!rows.length || rows.every((r) => !r.recordings)) {
    host.innerHTML = empty("No recordings in this range", "Pick a wider range or another clinic.");
    return;
  }
  const W = Math.max(300, host.clientWidth || 600), H = 300;
  const padL = 34, padR = 8, padT = 18, padB = 28;
  const plotW = W - padL - padR, plotH = H - padT - padB;
  const max = Math.max(1, ...rows.map((r) => Number(r.recordings) || 0));
  const step = plotW / rows.length;
  const bw = Math.max(3, Math.min(38, step - 6));
  const now = today();

  let g = "";
  for (let i = 0; i <= 4; i++) {
    const v = (max / 4) * i, y = padT + plotH - (v / max) * plotH;
    g += `<line class="gridline" x1="${padL}" x2="${W - padR}" y1="${y}" y2="${y}"/>`
       + `<text x="${padL - 6}" y="${y + 3.5}" text-anchor="end">${Math.round(v)}</text>`;
  }
  const every = Math.ceil(rows.length / Math.max(3, Math.floor(plotW / 60)));
  const showVals = step >= 26;
  let bars = "";
  rows.forEach((r, i) => {
    const v = Number(r.recordings) || 0;
    const h = v > 0 ? Math.max(2, (v / max) * plotH) : 0;
    const x = padL + i * step + (step - bw) / 2;
    const label = String(r.date || "").slice(5);
    bars += `<g class="col"><rect class="hit" x="${padL + i * step}" y="${padT}" width="${step}"`
      + ` height="${plotH}" data-i="${i}"/>`
      + `<rect class="bar${r.date === now ? " today" : ""}" x="${x}" y="${padT + plotH - h}"`
      + ` width="${bw}" height="${h}" rx="3" ry="3" pointer-events="none"/>`
      + (showVals && v ? `<text class="val" x="${x + bw / 2}" y="${padT + plotH - h - 4}"`
        + ` text-anchor="middle" pointer-events="none">${num(v)}</text>` : "")
      + `</g>`;
    if (i % every === 0 || i === rows.length - 1) {
      bars += `<text x="${padL + i * step + step / 2}" y="${H - 9}" text-anchor="middle">`
        + `${esc(r.date === now ? "today" : label)}</text>`;
    }
  });
  const total = rows.reduce((s, r) => s + (Number(r.recordings) || 0), 0);
  host.innerHTML = `<svg class="chart" viewBox="0 0 ${W} ${H}" height="${H}" role="img"`
    + ` aria-label="${esc(`Recordings per day, ${total} in total`)}">${g}`
    + `<line class="axis" x1="${padL}" x2="${W - padR}" y1="${padT + plotH}" y2="${padT + plotH}"/>`
    + bars + `</svg>`;
  host.querySelectorAll("rect.hit").forEach((hit) => {
    const r = rows[Number(hit.dataset.i)];
    hit.addEventListener("mousemove", (e) => showTip(
      `<b>${esc(r.date)}</b><br>${plural(r.recordings, "recording")} · ${num(r.hours)} h`,
      e.clientX, e.clientY));
    hit.addEventListener("mouseleave", hideTip);
  });
}

/* ============================================================
   Status tiles. Click one to filter the table below it.
   ============================================================ */
const STATE_LABELS = {
  "": "All",
  // 5 Dec 2026: one recording per visit (the longest), and recordings under 1.5 min.
  actual_patient: "Actual patients",
  short_conv: "Short conv",
  repeat: "Repeat recordings",
  pending: "Waiting for CMED",
  unconfirmed: "Not confirmed",
  confirmed: "Confirmed",
  quarantined: "Held",
  stopped_early: "Stopped early",
  unarchived: "Not archived",
  uncopied: "No cloud copy",
  on_jabra: "On the Jabra",
  not_jabra: "Not on the Jabra",
  no_sound: "No sound",
  sound_cut: "Sound cut",
  refused: "Refused",
  expired: "Expired",
  legacy: "Legacy",
};

function tile({ id, value, label, note, tone, tip: help, pressed }) {
  return `<button type="button" class="tile ${tone || "quiet"}" data-tile="${esc(id)}"`
    + ` aria-pressed="${pressed ? "true" : "false"}"${help ? ` data-tip="${esc(help)}"` : ""}>`
    + `<span class="t-value">${esc(value)}</span>`
    + `<span class="t-label">${esc(label)}</span>`
    + `<span class="t-note">${esc(note || "")}</span></button>`;
}

const tone0 = (n, bad) => (!n ? "good" : bad ? "bad" : "warn");

function activePcs(d) { return (d.recorders.rooms || []).filter((q) => !q.revoked); }

function drawTiles(d) {
  const v = d.volume, c = d.confirmation.totals || {}, i = d.integrity,
        p = d.copies, r = d.recorders;
  const total = v.total_recordings || 0;
  const confirmed = c.confirmed || 0;
  const rate = total ? Math.round((confirmed / total) * 100) : null;
  const pcs = activePcs(d);
  const offline = pcs.filter((q) => q.silent).length;
  const uncopied = p.recordings_without_a_cloud_copy || 0;
  const oldest = p.oldest_uncopied_hours;

  $("kpis").innerHTML = [
    tile({ id: "all", value: num(total), label: "Recordings", tone: "info",
           note: `${num(v.total_hours)} h of audio`,
           tip: "All recordings in the date range. Click to list them." }),
    // 5 Dec 2026: patients, not recordings - each visit once, by its longest recording.
    tile({ id: "actual_patient", value: num(v.actual_patients || 0), label: "Actual patients",
           note: "one recording per visit, the longest",
           tone: "info", pressed: STATE === "actual_patient",
           tip: "Each visit (same patient ID and visit ID) once, by its longest recording. The other recordings of that visit stay stored and listed; they are only not counted here." }),
    // 5 Dec 2026: every other recording of those visits - stored, listed, not counted as patients.
    tile({ id: "repeat", value: num(v.repeat_recordings || 0), label: "Repeat recordings",
           note: "same visit recorded again", tone: v.repeat_recordings ? "warn" : "good",
           pressed: STATE === "repeat",
           tip: "Recordings of a visit that also has a longer recording (same patient ID and visit ID). Kept and listed; only not counted under Actual patients." }),
    ...(isCollector() ? [] : [tile({ id: "short_conv", value: num(v.short_conv || 0), label: "Short conv",
           note: "under 1.5 min", tone: v.short_conv ? "warn" : "good", pressed: STATE === "short_conv",
           tip: "Finished recordings shorter than 1.5 minutes, repeats included. Too short to give much of a transcript. Kept, never deleted." })]),
    tile({ id: "confirmed", value: rate == null ? "–" : rate + "%", label: "Confirmed by CMED",
           note: `${num(confirmed)} of ${num(total)}`, pressed: STATE === "confirmed",
           tone: rate == null ? "quiet" : rate >= 98 ? "good" : rate >= 90 ? "warn" : "bad",
           tip: "Matched to a CMED visit (API 2)." }),
    tile({ id: "pending", value: num(c.pending || 0), label: "Waiting for CMED",
           note: "stored, not confirmed", tone: c.pending ? "warn" : "good",
           pressed: STATE === "pending",
           tip: "Saved on the server. CMED has not sent the visit details (API 2) yet." }),
    tile({ id: "unconfirmed", value: num(c.unconfirmed || 0), label: "Not confirmed",
           note: "stored, marked unconfirmed", tone: tone0(c.unconfirmed, true),
           pressed: STATE === "unconfirmed",
           tip: "Stored, not in the dataset yet. Confirmed when CMED's API 2 arrives, or by an administrator." }),
    tile({ id: "quarantined", value: num(i.quarantined_total || 0), label: "Held",
           note: "kept, never deleted", tone: tone0(i.quarantined_total, true),
           pressed: STATE === "quarantined",
           tip: "Quarantined on the server, usually a hash mismatch. Never deleted." }),
    tile({ id: "offline", value: num(offline), label: offline === 1 ? "PC offline" : "PCs offline",
           note: `${num(pcs.length - offline)} of ${num(pcs.length)} online`,
           tone: !pcs.length ? "quiet" : tone0(offline, true), pressed: PC_FILTER === "offline",
           tip: "No heartbeat for 3 min or more." }),
    tile({ id: "uncopied", value: num(uncopied), label: "No cloud copy",
           note: oldest != null ? `oldest ${Math.round(oldest)} h` : "all copied",
           tone: !uncopied ? "good" : oldest != null && oldest > 48 ? "bad" : "warn",
           pressed: STATE === "uncopied",
           tip: "Archived on the server but not yet copied to the cloud. All dates." }),
    tile({ id: "alerts", value: num(i.alerts_total || 0), label: "Alerts",
           note: r.held && r.held.length ? `${num(r.held.length)} held on PCs` : "integrity alerts",
           tone: tone0(i.alerts_total, true),
           tip: "Integrity alerts raised in the date range. Click to see types." }),
  ].join("");
}

$("kpis").addEventListener("click", (e) => {
  const t = e.target.closest("[data-tile]");
  if (!t) return;
  const id = t.dataset.tile;
  if (id === "offline") { setPcFilter(PC_FILTER === "offline" ? "all" : "offline"); go("pcsPanel"); return; }
  if (id === "alerts") { go("problemsPanel"); return; }
  setState(id === "all" ? "" : (STATE === id ? "" : id));
  go("recPanel");
});

function go(id) {
  const el = $(id);
  if (!el) return;
  // Open the section it is in first, as a step the Back button undoes.
  const view = el.closest(".view");
  if (view && view.hidden) {
    history.pushState(null, "", "#" + view.dataset.view);
    showView(view.dataset.view);
  }
  const smooth = !matchMedia("(prefers-reduced-motion: reduce)").matches;
  el.scrollIntoView({ behavior: smooth ? "smooth" : "auto", block: "start" });
}

/* ============================================================
   Sections: one shown at a time, named in the address (#recordings),
   so Back, a bookmark and a shared link all land in the right place.
   ============================================================ */
const VIEWS = {
  overview: ["Overview", "How the clinics, the recordings and the server are doing", true],
  recordings: ["Recordings", "Every consultation, its confirmation, and where its audio is", true],
  events: ["Event log", "Every start, end, pause, refusal, microphone change, CMED message and alert", true],
  pcs: ["PCs", "The recorders in the consulting rooms", true],
  patient: ["Patients", "One patient's visits, newest first: demographics, prescriptions and recordings", false],
  shift: ["My shift", "Your shift, and the alerts mailed to you", false],
  watch: ["My alerts", "The hospitals you look after: alerts, and the evening report", false],
  downloads: ["Data & Lab", "What reached the lab and came back, and every file of your hospitals in bulk", false],
  cmed: ["CMED", "CMED's EHR addresses and the key each hospital signs with", false],
  people: ["People", "Who may sign in, and their database logins", false],
};

function showView(name) {
  const link = document.querySelector(`#nav a[data-view="${name}"]`);
  if (!VIEWS[name] || !link || link.hidden) name = "overview";
  document.querySelectorAll("main .view").forEach((v) => { v.hidden = v.dataset.view !== name; });
  document.querySelectorAll("#nav a").forEach((a) => {
    if (a.dataset.view === name) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  });
  const [title, sub, filtered] = VIEWS[name];
  $("viewTitle").textContent = title;
  $("viewSub").textContent = sub;
  $("filters").hidden = !filtered;
  document.title = `${title} - AIMScribe`;
  // The chart is sized to its panel, which has no width while hidden.
  if (name === "overview" && LAST) drawChart(LAST);
}

addEventListener("hashchange", () => {
  const name = location.hash.slice(1);
  if (VIEWS[name]) showView(name);          // "#main" is the skip link, not a section
});

function setBadge(id, n, bad) {
  const b = $(id);
  if (!b) return;
  b.hidden = !n;
  b.textContent = n > 99 ? "99+" : String(n || "");
  b.className = "badge" + (bad ? " bad" : "");
}

function drawBadges(d) {
  const c = d.confirmation.totals || {}, i = d.integrity;
  setBadge("badge-overview", i.alerts_total || 0, true);
  setBadge("badge-recordings", (c.unconfirmed || 0) + (i.quarantined_total || 0), true);
  setBadge("badge-pcs", activePcs(d).filter((q) => q.silent).length, false);
}

/* ============================================================
   Clinics: one card each. Click to filter the whole page.
   ============================================================ */
function drawClinics(d) {
  const byClinic = new Map((d.volume.by_clinic || []).map((c) => [c.hospital_id, c]));
  const max = Math.max(1, ...[...byClinic.values()].map((c) => c.recordings || 0));
  const current = $("clinic").value;
  const rooms = d.recorders.rooms || [];
  const held = d.recorders.held || [];
  const waiting = new Map();
  (d.confirmation.by_day || []).forEach((row) => {
    waiting.set(row.hospital_id, (waiting.get(row.hospital_id) || 0) + (row.pending || 0));
  });

  if (!CLINICS.length) {
    $("clinicBoard").innerHTML = empty("No clinics registered", "Add a hospital on the server first.");
    return;
  }
  $("clinicBoard").innerHTML = CLINICS.map((c) => {
    const id = c.hospital_id;
    const row = byClinic.get(id) || { recordings: 0, hours: 0 };
    const pcs = rooms.filter((q) => q.hospital_id === id && !q.revoked);
    const off = pcs.filter((q) => q.silent).length;
    const h = held.filter((x) => x.hospital_id === id).length;
    const w = waiting.get(id) || 0;
    const pct = Math.round(((row.recordings || 0) / max) * 100);
    const pcTag = !pcs.length ? tag("quiet", "no PCs")
      : off ? tag("bad", `${off} of ${pcs.length} PCs offline`)
      : tag("good", `${plural(pcs.length, "PC")} online`);
    return `<button type="button" class="clinic${current && current !== id ? " dim" : ""}"`
      + ` data-id="${esc(id)}" aria-pressed="${current === id}">`
      + `<span class="top-row"><span class="name">${esc(c.name || id)}</span>`
      + `<span class="n">${num(row.recordings)}</span></span>`
      + `<span class="sub"><span class="code">${esc(id)}</span>·<span>${num(row.hours)} h</span></span>`
      + `<span class="meter" aria-hidden="true"><i data-pct="${pct}"></i></span>`
      + `<span class="tags">${pcTag}`
      + (w ? tag("warn", `${num(w)} waiting`) : "")
      + (h ? tag("bad", `${num(h)} held on PC`) : "")
      + `</span></button>`;
  }).join("");
  // Widths through the DOM: the page policy allows no inline style attribute.
  $("clinicBoard").querySelectorAll(".meter i").forEach((bar) => {
    bar.style.width = `${bar.dataset.pct}%`;
  });
}

$("clinicBoard").addEventListener("click", (e) => {
  const el = e.target.closest(".clinic");
  if (!el) return;
  const id = el.dataset.id;
  // Click again to clear - except a data collector, who stays on their hospital.
  const ownOnly = PORTAL && PORTAL.role === "collector";
  $("clinic").value = ($("clinic").value === id && !ownOnly) ? "" : id;
  refresh();
});

/* ============================================================
   Needs attention: number first, short label, "?" for detail.
   ============================================================ */
function drawAttention(d) {
  const c = d.confirmation.totals || {}, i = d.integrity,
        x = d.reconciliation, p = d.copies;
  const items = [
    { n: c.unconfirmed || 0, what: "Not confirmed", bad: true, state: "unconfirmed",
      tip: "Stored, marked unconfirmed: no details from CMED yet." },
    { n: x.records_without_a_recording || 0, what: "CMED visit, no recording", bad: true,
      tip: "CMED sent a visit (older than 15 min) that has no recording." },
    { n: x.recordings_without_a_record || 0, what: "Recording, nothing from CMED",
      state: "pending", tip: "Waiting for CMED plus not confirmed. Click lists the waiting ones." },
    { n: i.quarantined_total || 0, what: "Held on server", bad: true, state: "quarantined",
      tip: "A hash did not match. Kept, never deleted." },
    { n: i.stopped_early_total || 0, what: "Stopped early", state: "stopped_early",
      tip: "Closed for a reason other than the prescription being built." },
    { n: p.recordings_without_a_cloud_copy || 0, what: "No cloud copy", state: "uncopied",
      tip: "On the server archive only. All dates." },
    { n: p.pieces_older_than_48h || 0, what: "Pieces in transit > 48 h",
      tip: "Audio pieces still in the segment store after 48 h. All dates." },
    { n: i.alerts_total || 0, what: "Integrity alerts", bad: true, go: "problemsPanel",
      tip: "Raised in this date range. See Problems by type." },
  ];
  if (items.every((it) => !it.n)) {
    $("attention").innerHTML = empty("All clear", "Nothing needs attention in this range.", true);
    return;
  }
  // Problems first, then the zeros.
  items.sort((a, b) => (b.n ? 1 : 0) - (a.n ? 1 : 0));
  $("attention").innerHTML = items.map((it) => {
    const tone = !it.n ? "good" : it.bad ? "bad" : "warn";
    const open = it.n && (it.state || it.go);
    const inner = `<span class="n">${num(it.n)}</span><span class="what">${esc(it.what)}</span>`
      + (open ? `<span class="go" aria-hidden="true">List &rsaquo;</span>` : `<span></span>`);
    return open
      ? `<button type="button" class="att-row ${tone}" data-tip="${esc(it.tip)}"`
        + (it.state ? ` data-state="${esc(it.state)}"` : ` data-go="${esc(it.go)}"`)
        + `>${inner}</button>`
      : `<div class="att-row ${tone}" data-tip="${esc(it.tip)}">${inner}</div>`;
  }).join("");
}

$("attention").addEventListener("click", (e) => {
  const el = e.target.closest("[data-state],[data-go]");
  if (!el) return;
  if (el.dataset.go) { go(el.dataset.go); return; }
  setState(el.dataset.state);
  go("recPanel");
});

/* ============================================================
   Problems by type: why recordings were held or stopped, and
   which alerts were raised.
   ============================================================ */
function drawProblems(d) {
  const i = d.integrity;
  const q = i.quarantined || [], s = i.stopped_early || [], a = i.alerts || [];
  const total = (i.quarantined_total || 0) + (i.stopped_early_total || 0) + (i.alerts_total || 0);
  $("probHint").textContent = total ? `${num(total)} in range` : "";
  if (!q.length && !s.length && !a.length) {
    $("problems").innerHTML = empty("No problems", "No held recordings, early stops or alerts in this range.", true);
    return;
  }
  const who = (r) => `<small>${esc(clinicName(r.hospital_id))}${r.doctor_id ? " · " + esc(r.doctor_id) : ""}</small>`;
  let html = "";
  if (q.length) {
    html += `<div class="group-title">Held on server</div><ul class="list">`
      + q.map((r) => `<li><span class="n">${num(r.n)}</span>`
        + `<span>${tag("bad", "Held: " + human(r.quarantine_reason))} ${who(r)}</span></li>`).join("")
      + `</ul>`;
  }
  if (s.length) {
    html += `<div class="group-title">Stopped early</div><ul class="list">`
      + s.map((r) => `<li><span class="n">${num(r.n)}</span>`
        + `<span>${tag("warn", (ENDED[r.close_reason] || [0, human(r.close_reason)])[1])} ${who(r)}</span></li>`).join("")
      + `</ul>`;
  }
  if (a.length) {
    html += `<div class="group-title">Alerts</div><ul class="list">`
      + a.map((r) => {
          const sev = String(r.severity || "").toLowerCase();
          const tone = /crit|error|high/.test(sev) ? "bad" : /warn/.test(sev) ? "warn" : "info";
          return `<li><span class="n">${num(r.n)}</span>`
            + `<span>${tag(tone, human(r.alert_type))} <small>${esc(sev)}</small></span></li>`;
        }).join("") + `</ul>`;
  }
  $("problems").innerHTML = html;
}

/* ============================================================
   Archive and cloud copy, and the last restore test.
   ============================================================ */
function drawCopies(d) {
  const p = d.copies;
  const n = p.recordings_without_a_cloud_copy || 0;
  const oldest = p.oldest_uncopied_hours;
  const pieces = p.pieces_older_than_48h || 0;
  const rt = p.last_restore_test || {};
  const detail = rt.detail || {};
  const rtAge = minutesSince(rt.at);
  const rtTone = !rt.at ? "warn" : rtAge > 90 * 1440 ? "warn" : "good";
  const rtText = rt.at
    ? `${when(rt.at)}${detail.result ? " · " + detail.result : ""}${detail.by ? " · " + detail.by : ""}`
    : "No restore test recorded";
  const rtSub = [detail.what, detail.notes].filter(Boolean).join(" · ");
  $("copies").innerHTML = `<div class="kv">`
    + `<div class="kv-row ${n ? (oldest > 48 ? "bad" : "warn") : "good"}"><span class="n">${num(n)}</span>`
    + `<span class="what">No cloud copy<small>${oldest != null ? `oldest ${Math.round(oldest)} h` : "every archived recording is copied"}</small></span></div>`
    + `<div class="kv-row ${pieces ? "warn" : "good"}"><span class="n">${num(pieces)}</span>`
    + `<span class="what">Pieces in transit &gt; 48 h<small>segment store</small></span></div>`
    + `<div class="kv-row ${rtTone}"><span class="n">${rt.at ? esc(ago(rtAge).replace(" ago", "")) : "–"}</span>`
    + `<span class="what">Last restore test<small>${esc(rtText)}${rtSub ? "<br>" + esc(rtSub) : ""}</small></span></div>`
    + `</div>`;
}

/* ============================================================
   PCs (recorders), grouped by clinic.
   ============================================================ */
const PC_FILTERS = [
  // 24 Nov 2026: revoked PCs are hidden unless "Revoked" is chosen - since
  // the beta split every test PC is revoked here and lives on beta.
  ["all", "All", (q) => !q.revoked],
  // 30 Nov 2026: the strip's own two.
  ["online", "Online", (q) => !q.silent && !q.revoked],
  ["recording", "Recording now", (q) => q.recording_now && !q.revoked],
  ["approval", "Waiting for approval", (q) => q.approval === "pending" && !q.revoked],
  ["offline", "Offline", (q) => q.silent && !q.revoked],
  ["outdated", "Needs update", (q) => q.outdated && !q.revoked],
  ["unencrypted", "Disk not encrypted", (q) => q.disk_encrypted === false && !q.revoked],
  ["microphone", "Not on the Jabra", (q) => q.microphone_is_clinic === false && !q.revoked],
  ["holding", "Audio waiting", (q) => (q.pending_segments || 0) > 0],
  ["held", "Holding a recording", (q) => (q.held_count || 0) > 0],
  ["blocked", "Blocked", (q) => q.blocked],
  ["revoked", "Revoked", (q) => q.revoked],
];

function setPcFilter(f) {
  PC_FILTER = f;
  if (LAST) { drawPcFilters(LAST); drawRooms(LAST); drawTiles(LAST); }
}

/* 30 Nov 2026: every PC at a glance - always all eight numbers, zero
   included, so "which is online, which is offline" needs no reading.
   [filter, label, tone when not zero, note] */
const PC_STRIP = [
  ["online", "Online", "good"],
  ["offline", "Offline", "bad"],
  ["recording", "Recording now", "info"],
  ["microphone", "Not on the Jabra", "warn"],
  ["unencrypted", "Disk not encrypted", "bad"],
  ["holding", "Audio waiting", "warn"],
  ["held", "Holding a recording", "bad"],
  ["outdated", "Needs update", "warn"],
];

function drawPcStrip(d) {
  const rooms = d.recorders.rooms || [];
  const live = rooms.filter((q) => !q.revoked);
  $("pcStrip").innerHTML = PC_STRIP.map(([id, label, tone]) => {
    const test = PC_FILTERS.find((f) => f[0] === id)[2];
    const these = rooms.filter(test);
    const n = these.length;
    let note = id === "online" ? `of ${plural(live.length, "PC")}` : n ? "PCs - show them" : "none";
    if (id === "holding" && n) {
      const pieces = these.reduce((s, q) => s + (q.pending_segments || 0), 0);
      const mb = these.reduce((s, q) => s + (q.spool_mb || 0), 0);
      note = `${plural(pieces, "piece")} · ${num(Math.round(mb))} MB on ${plural(n, "PC")}`;
    }
    const shade = id === "online" ? (n === live.length ? "good" : "warn")
      : id === "recording" ? (n ? "info" : "") : (n ? tone : "good");
    return `<button type="button" class="tile ${shade}" data-pc="${id}" aria-pressed="${PC_FILTER === id}">`
      + `<span class="t-value">${num(n)}</span><span class="t-label">${esc(label)}</span>`
      + `<span class="t-note">${esc(note)}</span></button>`;
  }).join("");
}
$("pcStrip").addEventListener("click", (e) => {
  const b = e.target.closest("[data-pc]");
  if (b) setPcFilter(b.dataset.pc === PC_FILTER ? "all" : b.dataset.pc);
});

function drawPcFilters(d) {
  drawPcStrip(d);
  const rooms = d.recorders.rooms || [];
  const inStrip = new Set(PC_STRIP.map((s) => s[0]));
  $("pcFilters").innerHTML = PC_FILTERS.map(([id, label, test]) => {
    if (inStrip.has(id) && PC_FILTER !== id) return "";
    const n = rooms.filter(test).length;
    if (id !== "all" && !n && PC_FILTER !== id) return "";
    return `<button type="button" class="chip" data-pc="${id}" aria-pressed="${PC_FILTER === id}">`
      + `<b>${num(n)}</b> ${esc(label)}</button>`;
  }).join("");
}
$("pcFilters").addEventListener("click", (e) => {
  const b = e.target.closest("[data-pc]");
  if (b) setPcFilter(b.dataset.pc === PC_FILTER ? "all" : b.dataset.pc);
});

function offlineText(periods) {
  if (!periods || !periods.length) return `<span class="hint">none</span>`;
  const at = (iso) => new Date(iso).toLocaleTimeString([],
    { hour: "2-digit", minute: "2-digit", timeZone: "Asia/Dhaka" });
  const day = (iso) => new Date(iso).toLocaleDateString([],
    { day: "numeric", month: "short", timeZone: "Asia/Dhaka" });
  return periods.map((p) => {
    const mic = p.microphone === "fine" ? tag("good", "mic OK")
      : tag("warn", "mic " + p.microphone);
    return `<span>${esc(day(p.from))} ${esc(at(p.from))}–${esc(at(p.to))}`
      + ` · ${plural(p.consultations, "consultation")} ${mic}</span>`;
  }).join("<br>");
}

function drawRooms(d) {
  const all = d.recorders.rooms || [];
  if (!all.length) {
    $("rooms").innerHTML = empty("No PCs enrolled", "A PC appears here after it enrols with this server.");
    return;
  }
  const test = (PC_FILTERS.find((f) => f[0] === PC_FILTER) || PC_FILTERS[0])[2];
  const rooms = all.filter(test);
  if (!rooms.length) {
    $("rooms").innerHTML = empty("No PCs match", "Clear the filter to see all PCs.", true);
    return;
  }
  const minV = d.recorders.minimum_version;
  const groups = new Map();
  rooms.forEach((q) => {
    if (!groups.has(q.hospital_id)) groups.set(q.hospital_id, []);
    groups.get(q.hospital_id).push(q);
  });
  const COLS = 10;
  let body = "";
  groups.forEach((list, hid) => {
    const live = list.filter((q) => !q.revoked);
    const off = live.filter((q) => q.silent).length;
    body += `<tr class="grp"><th colspan="${COLS}">${esc(clinicName(hid))}`
      + `<span class="hint">${plural(live.length, "PC")}${off ? ` · ${off} offline` : " · all online"}</span></th></tr>`;
    // Offline first inside each clinic.
    list.sort((a, b) => (b.silent && !b.revoked) - (a.silent && !a.revoked));
    body += list.map((q) => {
      const waits = q.approval === "pending" && !q.revoked;
      const state = (q.blocked ? tag("bad", "Blocked", q.blocked_reason || "")
          + `<br><button type="button" class="chip" data-decide="unblock" data-device="${esc(q.device_id)}">Unblock</button>`
        : q.revoked ? tag("quiet", "Revoked")
        : q.silent ? tag("bad", "Offline") : tag("good", "Online")
          + (q.recording_now ? " " + tag("info", "Recording") : ""))
        + (waits ? " " + tag("warn", "Waiting for CMED",
          "Registered itself. Approved when CMED confirms 2 of its recordings, or here.")
          + `<br><button type="button" class="chip" data-decide="approve" data-device="${esc(q.device_id)}">Approve</button>`
          + ` <button type="button" class="chip" data-decide="reject" data-device="${esc(q.device_id)}">Reject</button>`
          : "");
      const version = q.outdated
        ? tag("warn", `${q.app_version || "?"} · update`, `Below ${minV}`)
        : esc(q.app_version || "–");
      const disk = q.disk_encrypted === true ? tag("good", "Encrypted")
        : q.disk_encrypted === false ? tag("bad", "Not encrypted")
        : `<span class="hint">not reported</span>`;
      const key = q.key === "tpm" ? tag("good", "TPM chip", "Its key is inside the PC's security chip: it cannot be copied off this PC")
        : q.key === "software" ? tag("warn", "Software key", "No usable TPM chip (or joined before 3.6): its key is locked to this PC by Windows, but a person with full control of the PC could copy it. Revoke the PC here if it is ever lost or misused.")
        : `<span class="hint">–</span>`;
      const mic = !q.microphone ? `<span class="hint">not reported</span>`
        : q.microphone_is_clinic ? tag("good", "Jabra", q.microphone)
        : tag("warn", "PC microphone", `${q.microphone} - the Jabra is not plugged in`);
      const off = q.clock_offset_seconds;
      const clock = off == null ? `<span class="hint">–</span>`
        : Math.abs(off) >= 120 ? tag("warn", `${off > 0 ? "+" : ""}${num(off)} s`, "Server time minus PC time")
        : `${off > 0 ? "+" : ""}${num(off)} s`;
      const held = q.held_count
        ? tag("bad", `${num(q.held_count)} held`, (q.held || []).map((h) => human(h.code)).join(", "))
        : `<span class="hint">0</span>`;
      const waiting = q.pending_segments
        ? `<b>${num(q.pending_segments)}</b> pieces · ${num(q.spool_mb)} MB`
        : `<span class="hint">0 · ${num(q.spool_mb)} MB</span>`;
      const rowTone = q.revoked ? "" : q.silent || q.held_count ? "row-bad"
        : waits ? "row-warn"
        : q.outdated || q.disk_encrypted === false || q.microphone_is_clinic === false
          ? "row-warn" : "";
      const move = q.revoked ? "" : `<br><button type="button" class="chip" data-move="${esc(q.device_id)}"`
        + ` data-from="${esc(q.hospital_id)}" title="Move this PC to another clinic">Move</button>`;
      return `<tr class="${rowTone}">`
        + td("PC", `<b>${esc(q.machine_name || String(q.device_id).slice(0, 8))}</b>${move}`)
        + td("State", state)
        + td("Last seen", esc(ago(q.minutes_since_seen)))
        + td("Version", version)
        + td("Audio waiting", waiting, "num")
        + td("Held", held, "num")
        + td("Microphone", mic)
        + td("Disk", disk)
        + td("Key", key)
        + td("Clock", clock, "num")
        + td("Offline (7 days)", offlineText(q.offline_periods))
        + `</tr>`;
    }).join("");
  });
  $("rooms").innerHTML = `<table><thead><tr><th>PC</th><th>State</th><th>Last seen</th>`
    + `<th>Version</th><th class="num">Audio waiting</th><th class="num">Held</th><th>Microphone</th><th>Disk</th><th>Key</th>`
    + `<th class="num">Clock</th><th>Offline (7 days)</th></tr></thead><tbody>${body}</tbody></table>`;
}

// Move a PC to another clinic: a PC never moves itself.
$("rooms").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-move]");
  if (!b) return;
  const ids = CLINICS.map((c) => c.hospital_id).filter((h) => h !== b.dataset.from);
  const to = (window.prompt(`Move this PC from ${clinicName(b.dataset.from)} to which clinic?\n`
    + `Type one of: ${ids.join(", ")}`) || "").trim();
  if (!to) return;
  if (!ids.includes(to)) { window.alert(`No clinic "${to}".`); return; }
  const again = window.confirm("Was this PC reinstalled, or its AIMScribe folder cleared?\n\n"
    + "OK = yes: let it register again at the new clinic.\nCancel = no: it keeps working as it is.");
  const who = (window.prompt("Your name, for the audit log:") || "").trim();
  if (who.length < 2) return;
  if (!PORTAL && !ADMIN_KEY) await askKey();
  b.disabled = true;
  try {
    const response = await fetch(`/api/v2/admin/device/${encodeURIComponent(b.dataset.move)}/move`,
      { method: "POST", headers: { ...portalHeaders(), "Content-Type": "application/json" },
        body: JSON.stringify({ moved_by: who, hospital_id: to, register_again: again }) });
    if (!response.ok) throw new Error(`Server error ${response.status}`);
    await refresh();
  } catch (err) {
    b.disabled = false;
    window.alert(`Not moved: ${err.message}`);
  }
});

// A PC that registered itself: a person approves or rejects it, by name.
$("rooms").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-decide]");
  if (!b) return;
  const approve = b.dataset.decide === "approve";
  const unblock = b.dataset.decide === "unblock";
  const who = (window.prompt(`${approve ? "Approve" : unblock ? "Unblock" : "Reject"} this PC. Your name, for the audit log:`) || "").trim();
  if (who.length < 2) return;
  if (unblock && !window.confirm("Unblock this PC? It becomes pending again, and is approved once CMED confirms two of its new recordings.")) return;
  if (!approve && !unblock && !window.confirm("Reject and revoke this PC? Anything it recorded that CMED did not confirm is erased on its date.")) return;
  if (!PORTAL && !ADMIN_KEY) await askKey();
  b.disabled = true;
  try {
    const response = await fetch(`/api/v2/admin/device/${encodeURIComponent(b.dataset.device)}/${b.dataset.decide}`,
      { method: "POST", headers: { ...portalHeaders(), "Content-Type": "application/json" },
        body: JSON.stringify({ decided_by: who }) });
    if (!response.ok) throw new Error(`Server error ${response.status}`);
    await refresh();
  } catch (err) {
    b.disabled = false;
    window.alert(`Not done: ${err.message}`);
  }
});

/* ============================================================
   Held on PCs: kept on a PC because this server said no.
   ============================================================ */
function drawHeld(d) {
  const held = (d.recorders && d.recorders.held) || [];
  $("heldHint").textContent = held.length ? plural(held.length, "recording") : "";
  if (!held.length) {
    $("held").innerHTML = empty("Nothing held", "No PC is keeping a refused recording.", true);
    return;
  }
  $("held").innerHTML = `<table><thead><tr><th>Reason</th><th>PC</th><th>Clinic</th>`
    + `<th>Since</th><th>Recording</th></tr></thead><tbody>`
    + held.map((h) => `<tr class="row-bad">`
        + td("Reason", tag("bad", "Held: " + (human(h.code) || "unknown")))
        + td("PC", esc(h.machine_name || ""))
        + td("Clinic", esc(clinicName(h.hospital_id)))
        + td("Since", h.since ? `${esc(ago(minutesSince(h.since)))}<span class="sub2">${esc(when(h.since))}</span>` : "–")
        + td("Recording", `<span class="mono" title="${esc(h.session_id || "")}">${esc(shortId(h.session_id))}</span>`)
        + `</tr>`).join("")
    + `</tbody></table>`;
}

/* ============================================================
   Needs review: labels the rules could not settle.
   ============================================================ */
function drawReview(d) {
  const items = (d.review && d.review.items) || [];
  $("reviewHint").textContent = items.length ? plural(items.length, "open item") : "";
  if (!items.length) {
    $("review").innerHTML = empty("Nothing to review", "Every label in the archive is settled.", true);
    return;
  }
  $("review").innerHTML = `<table><thead><tr><th>Why</th><th>Raised</th><th>Recording</th>`
    + `<th>Files and rule</th></tr></thead><tbody>`
    + items.map((it) => {
        const why = it.alert_type === "relabelled_after_archive"
          ? tag("warn", "Relabelled after archive") : tag("warn", "Rules unsure");
        const parts = (it.parts || []).map((p) =>
          `${esc(p.file_stem || p.patient_id)} ${tag("quiet", p.rule || "")}`
          + (p.needs_review ? " " + tag("bad", "check") : "")).join("<br>")
          || esc(it.file_stem || "–");
        return `<tr class="row-warn">`
          + td("Why", why)
          + td("Raised", `${esc(ago(minutesSince(it.raised_at)))}<span class="sub2">${esc(when(it.raised_at))}</span>`)
          + td("Recording", `${esc(clinicName(it.hospital_id))}`
            + `<span class="sub2">${it.doctor_id ? esc(it.doctor_id) + " · " : ""}`
            + `<span class="mono">${esc(shortId(it.session_id))}</span></span>`)
          + td("Files", parts, "wrap")
          + `</tr>`;
      }).join("") + `</tbody></table>`;
}

/* ============================================================
   Recordings table, with the folder to delete by hand.
   ============================================================ */
const CONFIRM = {
  confirmed: ["good", "Confirmed"], pending: ["warn", "Waiting for CMED"],
  unconfirmed: ["bad", "Not confirmed"], refused: ["quiet", "Refused"],
  expired: ["quiet", "Expired"], legacy: ["quiet", "Legacy"],
};
const confirmTag = (v) => {
  const m = CONFIRM[v] || ["quiet", v || "–"];
  return tag(m[0], m[1]);
};
// How a recording ended. Green: the two ordinary ends - the next patient, or
// the consultation finished (dashboard.py, _ENDED_NORMALLY). Everything else is
// "stopped early", and alerts the collectors and researchers.
const ENDED = {
  superseded_by_new_patient: ["good", "Next patient"],
  consultation_ended: ["good", "CMED closed the visit (API 4)"],
  counselling_limit: ["good", "2 min after prescription"],
  prescription_built: ["good", "Prescription"],
  doctor_stopped: ["good", "Consultation finished"],
  consultation_finished: ["good", "Consultation finished"],
  patient_did_not_consent: ["bad", "Patient did not consent"],
  "doctor_stopped:patient_left": ["warn", "Patient left the room"],
  "doctor_stopped:urgent_interruption": ["warn", "Emergency or urgent interruption"],
  "doctor_stopped:technical_problem": ["bad", "Recorder or microphone problem"],
  "doctor_stopped:other": ["warn", "Stopped: other reason"],
  patient_left: ["warn", "Patient left the room"],
  urgent_interruption: ["warn", "Emergency or urgent interruption"],
  technical_problem: ["bad", "Recorder or microphone problem"],
  recovered_after_unclean_shutdown: ["bad", "Recorder crashed, recovered"],
  no_activity_limit: ["warn", "Nobody pressed Stop"],
  stopped_from_tray: ["warn", "Stopped by the doctor"],
  pc_shutdown: ["bad", "PC shut down"],
  agent_shutdown: ["bad", "Recorder closed"],
  software_update: ["quiet", "Recorder updated"],
};
const timeOf = (v) => { const m = /(\d{2}:\d{2})/.exec(String(v || "")); return m ? m[1] : ""; };

function filesText(r) {
  const files = r.files || [];
  if (!files.length) return r.patient_id ? pidHtml(r, r.patient_id, 0) : "–";
  return files.map((f) => {
    const from = files.length > 1
      ? ` <span class="hint">from ${num(Math.round(f.start_seconds || 0))} s</span>` : "";
    const flag = f.needs_review ? " " + tag("warn", "review") : "";
    return `${pidHtml(r, f.patient_id, files.length > 1 ? f.part_no : 0)} ${tag("quiet", f.rule || "")}${from}${flag}`;
  }).join("<br>");
}

/* 12 Dec 2026 (the owner): a recording heard to the end is marked on its
   patient ID - purple with a tick - for the person who heard it; hover says
   who else has. The row's background stays for "playing now". A recording
   cut into several patient files is marked file by file (part 0 = whole). */
function showsReviews() {
  return !PORTAL || PORTAL.role === "admin" || PORTAL.role === "researcher";
}

function pidHtml(r, id, part) {
  if (!r.heard && !r.heard_by) return esc(id || "–");
  const mine = (r.heard || {})[String(part || 0)] || null;
  const others = (r.heard_by || [])
    .filter((h) => (h.part || 0) === (part || 0) && !(PORTAL && h.by === PORTAL.email));
  const done = !!(mine && mine.full_at);
  const lines = [];
  if (done) lines.push(`You heard it to the end (${when(mine.full_at)})`);
  else if (mine) lines.push(`You have heard ${mine.pct}% of it`);
  for (const o of others) lines.push(`${o.by} heard it to the end (${when(o.at)})`);
  const tipText = lines.length ? lines.join(" · ") : "Not heard to the end by anyone yet";
  const pct = mine && !done && mine.pct > 0 ? `<span class="heardpct">${mine.pct}% heard</span>` : "";
  return `<span class="pid${done ? " heard" : ""}" data-tip="${esc(tipText)}">${esc(id || "–")}</span>${pct}`;
}

/* 12 Dec 2026: Good, Mediocre or Bad content - one rating per recording, by a
   researcher (their hospitals) or an admin. The choices open on hover or tap. */
const RATE_WORDS = {
  good: ["Good", "Clear, the whole visit is there"],
  mediocre: ["Mediocre", "Usable, but parts are lost or noisy"],
  bad: ["Bad", "Mostly unusable"],
};

function rateChip(r) {
  const v = r.review && r.review.rating;
  const can = !!PORTAL && mayListen(r);
  if (!v && !can) return `<span class="hint">–</span>`;
  const by = v ? `${RATE_WORDS[v][0]} content · rated by ${r.review.by} (${when(r.review.at)})` : "";
  return `<button type="button" class="rate${v ? " " + v : ""}${can ? "" : " readonly"}"`
    + ` data-rate="${esc(r.session_id)}"${can ? ` aria-haspopup="menu"` : ` data-tip="${esc(by)}"`}`
    + ` aria-label="${esc(v ? by : "Rate the content")}">${esc(v ? RATE_WORDS[v][0] : "Rate")}</button>`;
}

function storedTag(r) {
  if (r.archived && r.copied) return tag("good", "Archive + cloud");
  if (r.archived) return tag("warn", "Archive only");
  return tag("warn", "Not archived");
}

/* The audio, decrypted from the cloud copy by the server as it downloads.
   Only for someone signed in: each download is logged against their email.
   One link per patient file when a recording was cut into several. */
function audioLinks(r) {
  if (PORTAL && PORTAL.role === "collector") return `<span class="hint">view only</span>`;
  if (!r.copied || r.confirmation !== "confirmed") return `<span class="hint">–</span>`;
  if (!PORTAL) return `<span class="hint">sign in</span>`;
  // 049: a researcher downloads only the hospitals assigned to them.
  if (PORTAL.role === "researcher" && !(PORTAL.download_hospitals || []).includes(r.hospital_id)) {
    return `<span class="hint" title="You can download only the hospitals assigned to you`
      + ` (People page)">Not your hospital</span>`;
  }
  const base = `/api/v2/dashboard/recordings/${encodeURIComponent(r.session_id)}/audio`;
  const files = r.files || [];
  const link = (href, label, title) =>
    `<a class="copy dl" href="${esc(href)}" title="${esc(title)}">${esc(label)}</a>`;
  // 17 Nov: the clinical record CMED sent (JSON), decrypted the same way, for
  // the same people: researchers and admins (a data collector stopped above).
  const record = files.length > 1
      ? "<br>" + files.map((f) => link(`${recordUrl(r)}?part=${f.part_no}`, `Record ${f.part_no}`,
          `Download the clinical record of patient file ${f.part_no} (JSON)`)).join(" ")
      : "<br>" + link(recordUrl(r), "Record (JSON)", "Download the clinical record CMED sent (JSON)");
  // 049: CMED staff take the clinical record only, never the audio.
  if (PORTAL.role === "cmed") return record.slice("<br>".length);
  if (files.length > 1) {
    return listenButton(r) + files.map((f) => link(`${base}?part=${f.part_no}`, `Part ${f.part_no}`,
      `Download patient file ${f.part_no} (WAV)`)).join(" ") + record;
  }
  return listenButton(r) + link(base, "Audio (WAV)", "Download the WAV") + record;
}

function recordUrl(r) {
  return `/api/v2/dashboard/recordings/${encodeURIComponent(r.session_id)}/record`;
}

/* 036: which microphone a recording used - the Jabra, the PC's own, or both. */
/* 1 Dec 2026: the sound map. A recording that lost its sound after it had
   begun gets one link in its Microphone cell; the map opens in a pop-up.
   Nothing is added to a row that kept its sound. */
function soundLink(r) {
  const s = r.sound;
  if (!s) {
    // 9 Dec 2026 (the owner): every recording's sound graph, not only the ones
    // that lost their sound - a quiet link, the same pop-up.
    if (!(Number(r.segments) > 0) && !r.archived) return "";
    const tip = "Open the sound graph: the level each second"
      + (mayListen(r) ? ". Click a point on it to play from there" : "");
    return `<span class="soundline"><a class="tag quiet soundlink graph" role="button" tabindex="0" `
      + `data-soundmap="${esc(r.session_id)}" title="${esc(tip)}">Sound graph \u2197</a></span>`;
  }
  const tone = ["cut", "to_end", "no_sound"].includes(s.worst) ? "bad" : "warn";
  const tip = s.measured ? "Open the sound map: where the sound went"
    : "Estimated from whole silent pieces until the sound map is made. Open it";
  return `<span class="soundline"><a class="tag ${tone} soundlink" role="button" tabindex="0" `
    + `data-soundmap="${esc(r.session_id)}" title="${esc(tip)}">${esc(s.words)} \u2197</a></span>`;
}

const SOUND_NAMES = { sound: "sound", quiet: "quiet room", gate: "drop 1-2 s (normal)",
  short: "short drop 3-9 s", cut: "NO SIGNAL · sound cut", end: "NO SIGNAL · lost to the end",
  start: "silent at the start (not counted)" };
const SOUND_KIND = { drop: "gate", short: "short", cut: "cut", to_end: "end", start: "start" };
const SOUND_EVENT_KINDS = ["doctor", "mic", "cmed", "alert"];
const SOUND_EVENT_WORDS = { doctor: "doctor", mic: "microphone", cmed: "CMED", alert: "recorder alert" };
const smKind = (k) => (SOUND_EVENT_KINDS.includes(k) ? k : "alert");
const mmss = (sec) => `${Math.floor(sec / 60)}:${String(Math.floor(sec % 60)).padStart(2, "0")}`;
const SOUND_SHORT = 30;          // under this many seconds a recording is too short to judge

/* 1 Dec 2026: one way to read every sound map, top to bottom - a verdict in one
   sentence, legend chips that exist only for what this recording has (hover to
   light them up, click to keep them lit), the chart, "What happened" with the
   likely cause from the recorder's log, then the log itself, folded. */
function soundMapModel(m) {
  const lv = m.levels || [];
  const n = lv.length;
  const dead = lv.map((v) => v == null);
  const live = lv.filter((v) => v != null).sort((a, b) => a - b);
  const floor = live.length >= 10 ? live[Math.floor(live.length * 0.1)] : null;
  const cls = new Array(n).fill("sound");
  if (floor != null) for (let i = 0; i < n; i++) if (!dead[i] && lv[i] < floor + 6) cls[i] = "quiet";
  const runs = ((m.summary || {}).runs || []).map((r) => ({ a: r.start, L: r.seconds, k: SOUND_KIND[r.kind] || r.kind }));
  let lead = 0;
  while (lead < n && dead[lead]) lead++;
  if (lead > 0 && lead < n) runs.unshift({ a: 0, L: lead, k: "start" });
  runs.forEach((r) => { for (let i = r.a; i < Math.min(n, r.a + r.L); i++) cls[i] = r.k; });
  const sum = (ks) => runs.filter((r) => ks.includes(r.k)).reduce((t, r) => t + r.L, 0);
  const count = (k) => cls.filter((c) => c === k).length;
  return { lv, n, dead, floor, cls, runs, sum, count };
}

/* The recorder's alert codes, said plainly. */
const SOUND_ALERT_WORDS = {
  silent_session: "the recorder saw zeros: microphone muted, or not working",
  capture_failed: "the microphone stopped and no other one was available",
  microphone_switched: "the microphone stopped; the recorder switched to another one",
  microphone_unavailable: "the microphone could not be opened",
  capture_read_errors: "the recorder could not read the microphone",
};

/* The likeliest cause of one lost stretch: what the recorder logged around it. */
function soundCause(m, r) {
  if (r.k === "start") return "the microphone opening";
  // Only what can take the sound away counts as a cause - not CMED's messages, not
  // "not confirmed". The recorder tells "no sound" after two silent pieces, so up
  // to 30 s after a stretch still belongs to it.
  const CAUSES = { "recorder alert": 0, "microphone switch": 1, "Pause": 2, "doctor paused": 2,
                   "recording paused": 2, "Stop pressed": 3 };
  const pick = (m.events || []).filter((e) => e.phase !== "before" && e.what in CAUSES
      && e.at >= r.a - 10 && e.at <= r.a + r.L + 30)
    .sort((x, y) => (CAUSES[x.what] - CAUSES[y.what]) || (Math.abs(x.at - r.a) - Math.abs(y.at - r.a)))[0];
  if (pick) {
    const code = (pick.detail || "").split(":")[0].trim();
    if (SOUND_ALERT_WORDS[code]) return SOUND_ALERT_WORDS[code];
    return `${pick.what}${pick.detail ? `: ${pick.detail}` : ""}`;
  }
  return "nothing logged: muted by hand (the Jabra key) or blocked by Windows";
}

function soundVerdict(m, md) {
  const { n, runs, sum } = md;
  const s = m.summary || {};
  const lost = sum(["cut", "end"]);
  const cuts = runs.filter((r) => r.k === "cut" || r.k === "end");
  const start = runs.find((r) => r.k === "start");
  let icon, tone, line;
  if (s.worst === "no_sound") {
    icon = "🔴"; tone = "bad"; line = "No sound at all: the microphone gave zeros or only faint hiss for the whole recording.";
  } else if (n < SOUND_SHORT) {
    icon = "⚪"; tone = "quiet"; line = `Too short to judge (${n} s).`;
  } else if (lost) {
    const longest = cuts.slice().sort((a, b) => b.L - a.L)[0];
    icon = "🔴"; tone = "bad";
    line = `Sound lost ${mmss(lost)} in ${cuts.length} cut${cuts.length > 1 ? "s" : ""}. Longest: `
      + `${mmss(longest.a)}–${mmss(longest.a + longest.L)}${longest.k === "end" ? ", it never came back" : ""}.`;
  } else if (runs.some((r) => r.k === "short")) {
    icon = "🟠"; tone = "warn"; line = `Short drops only: ${mmss(sum(["short"]))} in total.`;
  } else {
    icon = "🟢"; tone = "good"; line = "Sound throughout.";
  }
  const notes = [];
  if (start) notes.push(`Silent for the first ${mmss(start.L)} while the microphone opened: not counted.`);
  if (!m.closed) notes.push("● Live: updates every 15 s from the pieces as they arrive (30-90 s behind). The second-by-second map follows a few minutes after the recording closes.");
  else if (m.source === "pieces_rms") notes.push("Estimated from whole pieces; the second-by-second map is made a few minutes after the recording closes.");
  return `<div class="smverdict ${tone}"><span class="smicon">${icon}</span><span>${esc(line)}</span></div>`
    + notes.map((x) => `<div class="smverdict-note${x.startsWith("●") ? " live" : ""}">${esc(x)}</div>`).join("");
}

function soundChips(md) {
  const { runs, sum, count } = md;
  const chips = [
    ["red", "No signal 10 s+", runs.filter((r) => r.k === "cut" || r.k === "end").length, sum(["cut", "end"])],
    ["short", "Short drop 3-9 s", runs.filter((r) => r.k === "short").length, sum(["short"])],
    ["gate", "Drop 1-2 s (normal)", runs.filter((r) => r.k === "gate").length, sum(["gate"])],
    ["start", "Silent at start", runs.filter((r) => r.k === "start").length, sum(["start"])],
    ["quiet", "Quiet room", null, count("quiet")],
    ["sound", "Sound", null, count("sound")],
  ].filter(([, , c, t]) => (c == null ? t > 0 : c > 0));
  return `<div class="smchips" role="group" aria-label="What this recording has: hover or tap to show it on the map">`
    + chips.map(([k, label, c, t]) => `<button type="button" class="smchip ${k}" data-smk="${k}" aria-pressed="false">`
      + `<i class="sw ${k}"></i>${esc(label)}${c != null ? ` <b>×${c}</b>` : ""} <span>${mmss(t)}</span></button>`).join("")
    + `</div>`;
}

function soundHappened(m, md) {
  const rows = md.runs.filter((r) => r.k !== "gate");
  if (!rows.length) return "";
  const what = { cut: "no signal", end: "no signal to the end", short: "short drop", start: "silent at start" };
  return `<table class="smwhat"><thead><tr><th>When</th><th>Length</th><th>What</th><th>Likely cause (from the recorder's log)</th></tr></thead><tbody>`
    + rows.map((r) => `<tr tabindex="0" data-smat="${r.a + Math.floor(r.L / 2)}" data-smk="${r.k === "end" || r.k === "cut" ? "red" : r.k}">`
      + `<td><b>${mmss(r.a)}–${mmss(r.a + r.L)}</b></td><td>${mmss(r.L)}</td>`
      + `<td><i class="sw ${r.k === "end" || r.k === "cut" ? "red" : r.k}"></i>${what[r.k]}</td>`
      + `<td class="cause">${esc(soundCause(m, r))}</td></tr>`).join("")
    + `</tbody></table>`;
}

function soundLog(m) {
  const list = m.events || [];
  if (!list.length) {
    return `<p class="smnote">The recorder's log arrives with the recording when it closes${m.closed ? "; this one carried none" : ""}.</p>`;
  }
  // Repeats fold into one line: the same entry, one after another.
  const folded = [];
  list.forEach((e) => {
    const last = folded[folded.length - 1];
    if (last && last.phase === e.phase && last.what === e.what && last.detail === e.detail) last.times += 1;
    else folded.push({ ...e, times: 1 });
  });
  const group = (phase, title) => {
    const items = folded.filter((e) => (e.phase || "during") === phase);
    if (!items.length) return "";
    return `<li class="smgroup">${title}</li>` + items.map((e) => `<li tabindex="0" data-smat="${e.at}" `
      + `title="${esc(e.what)}${e.detail ? `: ${esc(e.detail)}` : ""}"><b>${phase === "during" ? mmss(e.at) : ""}</b>`
      + `<i class="dia ${smKind(e.kind)}"></i><span class="what">${esc(e.what)}${e.times > 1 ? ` <b class="times">×${e.times}</b>` : ""}`
      + `${e.detail ? ` <span class="smdet">· ${esc(e.detail)}</span>` : ""}</span></li>`).join("");
  };
  const kinds = SOUND_EVENT_KINDS.filter((k) => list.some((e) => smKind(e.kind) === k));
  return `<details class="smlog"><summary>Recorder log · ${list.length} entr${list.length > 1 ? "ies" : "y"}`
    + `<span class="smlogkey">${kinds.map((k) => `<i class="dia ${k}"></i>${SOUND_EVENT_WORDS[k]}`).join("")}</span></summary><ol>`
    + group("before", "Before the recording") + group("during", "During the recording") + group("after", "After the recording")
    + `</ol></details>`;
}

function soundMapHtml(m) {
  const md = soundMapModel(m);
  const { lv, n, floor, runs } = md;
  if (!n) {
    return `<div class="smverdict quiet"><span class="smicon">⚪</span><span>No audio to map.</span></div>`
      + `<p class="smnote">${esc(m.unavailable || "The recording has no readable audio.")}</p>`;
  }
  const W = 900, H = 330, L = 52, R = 14, T = 40, B = 74;
  const bottom = H - B;
  const x = (t) => L + (t / n) * (W - L - R);
  const y = (v) => T + (0 - Math.max(-90, Math.min(0, v))) / 90 * (bottom - T);
  let g = "";
  for (let v = 0; v >= -90; v -= 15) {
    g += `<line x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}" class="smgrid"/>`
      + `<text x="${L - 8}" y="${y(v) + 4}" text-anchor="end" class="smaxis">${v}</text>`;
  }
  g += `<text x="12" y="${T - 22}" class="smaxis">dBFS</text>`;
  const step = [5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600].find((s) => n / s <= 10) || 7200;
  for (let t = 0; t <= n; t += step) {
    g += `<line x1="${x(t)}" x2="${x(t)}" y1="${T}" y2="${bottom}" class="smgrid" stroke-dasharray="2 3"/>`
      + `<text x="${x(t)}" y="${bottom + 16}" text-anchor="middle" class="smaxis">${mmss(t)}</text>`;
  }
  if (floor != null && floor + 6 > -75) {
    g += `<rect x="${L}" y="${y(floor + 6)}" width="${W - L - R}" height="${y(-75) - y(floor + 6)}" class="smquiet"/>`;
  }
  g += `<line x1="${L}" x2="${W - R}" y1="${y(-78)}" y2="${y(-78)}" class="smfloor"/>`
    + `<text x="${W - R - 4}" y="${y(-78) + 13}" text-anchor="end" class="smfloortxt">very quiet below -78</text>`;
  runs.forEach((r) => {
    g += `<rect x="${x(r.a)}" y="${T}" width="${Math.max(1.5, x(r.a + r.L) - x(r.a))}" height="${bottom - T}" class="smrun ${r.k}"/>`;
  });
  let path = "";
  for (let i = 0; i < n; i++) path += `${i ? "L" : "M"}${x(i + 0.5).toFixed(1)},${y(lv[i] == null ? -90 : lv[i]).toFixed(1)}`;
  g += `<path d="${path}" class="smline"/>`;
  let lastEnd = -1e9;
  runs.filter((r) => r.k === "cut" || r.k === "end").forEach((r) => {
    const cx = Math.min(W - R - 60, Math.max(L + 60, x(r.a + r.L / 2)));
    const row = cx - lastEnd < 150 ? 1 : 0;
    g += `<text x="${cx}" y="${T - 8 - row * 13}" text-anchor="middle" class="smcut">${mmss(r.a)}-${mmss(r.a + r.L)} · ${r.L} s</text>`;
    if (!row) lastEnd = cx;
  });
  const laneP = bottom + 30, laneE = bottom + 52;
  g += `<text x="${L - 8}" y="${laneP + 4}" text-anchor="end" class="smaxis">pieces</text>`
    + `<line x1="${L}" x2="${W - R}" y1="${laneP}" y2="${laneP}" class="smgrid"/>`;
  (m.pieces || []).forEach((p) => {
    const px = x(Math.min(n, p.start));
    g += p.missing
      ? `<path d="M${px - 4},${laneP - 4}L${px + 4},${laneP + 4}M${px + 4},${laneP - 4}L${px - 4},${laneP + 4}" class="smmiss"/>`
      : `<line x1="${px}" x2="${px}" y1="${laneP - 5}" y2="${laneP + 5}" class="smpiece${p.silent ? " silent" : ""}"/>`;
  });
  g += `<text x="${L - 8}" y="${laneE + 4}" text-anchor="end" class="smaxis">log</text>`
    + `<line x1="${L}" x2="${W - R}" y1="${laneE}" y2="${laneE}" class="smgrid"/>`;
  (m.events || []).filter((e) => (e.phase || "during") === "during").forEach((e) => {
    const ex = x(Math.min(n, e.at));
    g += `<path d="M${ex},${laneE - 6}L${ex + 5},${laneE}L${ex},${laneE + 6}L${ex - 5},${laneE}Z" class="smdia ${smKind(e.kind)}"/>`;
  });
  g += `<line id="smHead" x1="0" x2="0" y1="${T - 4}" y2="${laneE + 8}" class="smhead"/>`;
  g += `<rect id="smHov" x="0" y="${T}" width="0" height="${laneE + 8 - T}" class="smhov"/>`
    + `<rect id="smHit" x="${L}" y="${T}" width="${W - L - R}" height="${laneE + 8 - T}" fill="transparent" class="smhit"/>`;
  const svg = `<div class="smbox"><div class="smscroll"><svg id="smSvg" class="smsvg" viewBox="0 0 ${W} ${H}" `
    + `role="img" aria-label="Sound level each second, lost parts shaded, pieces and the recorder's log below">${g}</svg>`
    + `</div><div id="smTip" class="smtip" hidden></div></div>`;
  const lanes = `<div class="smkey small"><span><i class="sw tick"></i>piece starts</span>`
    + `<span><i class="sw tick silent"></i>silent piece</span>`
    + ((m.pieces || []).some((p) => p.missing) ? `<span><b class="smbad">×</b>piece never arrived</span>` : "")
    + `<span><i class="dia alert"></i>log entry: see the log below</span>`
    + `<span>Drag across the map to read each second${SM.canPlay ? "; click a point to play from there" : ""}.</span></div>`;
  return soundVerdict(m, md) + soundChips(md) + svg + lanes + soundHappened(m, md) + soundLog(m)
    + `<p class="smnote">No signal = the microphone gave zeros (muted, or blocked by Windows). A silent room behind the Jabra's noise suppression can fall below -78 dBFS: that is a quiet room, not lost sound.`
    + `${m.computed_at ? ` Measured ${when(m.computed_at)}.` : ""}</p>`;
}

function wireSoundMap(m) {
  const svg = $("smSvg");
  if (!svg) return;
  const { lv, n, dead, cls } = soundMapModel(m);
  const W = 900, L = 52, R = 14;
  const x = (t) => L + (t / n) * (W - L - R);
  const tip = $("smTip"), hov = $("smHov"), hit = $("smHit");
  const pieces = (m.pieces || []).filter((p) => !p.missing);
  const near = (t, span) => (m.events || []).filter((e) => (e.phase || "during") === "during" && Math.abs(e.at - t) <= span);
  function at(t, clientX, clientY) {
    t = Math.max(0, Math.min(n - 1, Math.floor(t)));
    hov.setAttribute("x", x(t)); hov.setAttribute("width", Math.max(1.5, x(t + 1) - x(t)));
    const piece = pieces.filter((p) => p.start <= t).pop();
    const span = Math.max(2, n * 8 / (W - L - R));
    const lines = [`<b>${mmss(t)}</b> · ${dead[t] ? "digital silence" : `${lv[t]} dBFS`} · ${esc(SOUND_NAMES[cls[t]] || cls[t])}`];
    if (piece) lines.push(`piece ${piece.seq_no} (${mmss(piece.start)}-${mmss(piece.start + piece.seconds)})${piece.silent ? " · silent piece" : ""}`);
    (m.pieces || []).filter((p) => p.missing && Math.abs(p.start - t) <= span)
      .forEach((p) => lines.push(`<span class="smbad">piece ${p.seq_no} never arrived</span>`));
    near(t, span).forEach((e) => lines.push(`${mmss(e.at)} ${esc(e.what)}${e.detail ? `: ${esc(e.detail)}` : ""}`));
    if (SM.canPlay) lines.push(`<span class="smplayhint">\u25B6 click to play from ${mmss(t)}</span>`);
    tip.innerHTML = lines.join("<br>");
    tip.hidden = false;
    const box = tip.parentElement.getBoundingClientRect();
    const r = svg.getBoundingClientRect();
    const left = clientX != null ? clientX - box.left : r.left - box.left + (x(t) / W) * r.width;
    const top = clientY != null ? clientY - box.top : r.height * 0.45;
    const half = Math.min(170, tip.offsetWidth / 2 + 4);
    tip.style.left = `${Math.max(half, Math.min(box.width - half, left))}px`;
    tip.style.top = `${top}px`;
    tip.classList.toggle("below", top < tip.offsetHeight + 16);
  }
  function fromPointer(ev) {
    const r = svg.getBoundingClientRect();
    const px = (ev.clientX - r.left) * (W / r.width);
    at((px - L) / (W - L - R) * n, ev.clientX, ev.clientY);
  }
  hit.addEventListener("pointermove", fromPointer);
  // 9 Dec 2026: a click (not a drag) plays the recording from that second.
  let downX = null;
  hit.addEventListener("pointerdown", (ev) => {
    downX = ev.clientX;
    hit.setPointerCapture && hit.setPointerCapture(ev.pointerId); fromPointer(ev);
  });
  hit.addEventListener("pointerup", (ev) => {
    const moved = downX == null ? 99 : Math.abs(ev.clientX - downX);
    downX = null;
    if (moved > 6 || !SM.canPlay) return;
    const r = svg.getBoundingClientRect();
    const px = (ev.clientX - r.left) * (W / r.width);
    smPlayFrom(Math.max(0, Math.min(n - 1, Math.floor((px - L) / (W - L - R) * n))));
  });
  hit.addEventListener("pointerleave", () => { tip.hidden = true; hov.setAttribute("width", 0); });
  // The chips: hover or focus lights their stretches; a click keeps them lit.
  let pinned = "";
  const light = (k) => {
    ["red", "short", "gate", "start", "quiet", "sound"].forEach((c) => svg.classList.toggle(`f-${c}`, c === k));
    svg.classList.toggle("focused", !!k);
  };
  document.querySelectorAll(".smchip").forEach((b) => {
    b.addEventListener("mouseenter", () => light(b.dataset.smk));
    b.addEventListener("focus", () => light(b.dataset.smk));
    b.addEventListener("mouseleave", () => light(pinned));
    b.addEventListener("blur", () => light(pinned));
    b.addEventListener("click", () => {
      pinned = pinned === b.dataset.smk ? "" : b.dataset.smk;
      document.querySelectorAll(".smchip").forEach((c) => c.setAttribute("aria-pressed", String(c.dataset.smk === pinned)));
      document.querySelectorAll(".smwhat tbody tr").forEach((tr) => { tr.hidden = !!pinned && tr.dataset.smk !== pinned; });
      light(pinned);
    });
  });
  document.querySelectorAll("[data-smat]").forEach((el) => {
    const go = () => at(Number(el.dataset.smat));
    el.addEventListener("mouseenter", go);
    el.addEventListener("focus", go);
    el.addEventListener("click", go);
  });
}

/* While a recording is open, the map is redrawn every 15 s from the pieces. */
let SOUND_LIVE = null;
async function openSoundMap(id) {
  const dlg = $("soundDialog");
  clearTimeout(SOUND_LIVE);
  SM.id = id; SM.m = null; SM.row = REC_LIST.find((x) => x.session_id === id) || null;
  SM.canPlay = !!SM.row && mayListen(SM.row);
  SM.msg = null;
  smTransport();
  $("soundWhere").textContent = "";
  $("soundBody").innerHTML = `<p class="smnote">Loading the sound map…</p>`;
  if (!dlg.open) {
    // 9 Dec 2026: not modal - the player and the page stay usable behind it,
    // and the window is dragged by its top bar to wherever it is out of the way.
    if (typeof dlg.show === "function") dlg.show(); else dlg.setAttribute("open", "");
    smPlace(SM.pos ? SM.pos.left : (window.innerWidth - dlg.offsetWidth) / 2,
            SM.pos ? SM.pos.top : 24);
  }
  const draw = async (first) => {
    try {
      const m = await api(`/recordings/${encodeURIComponent(id)}/sound-map`);
      if (!dlg.open) return;
      const logOpen = !first && document.querySelector("details.smlog[open]");
      $("soundWhere").textContent = [m.hospital_id, m.pc, m.doctor_id,
        m.patient_id ? `patient ${m.patient_id}` : "", when(m.opened_at)].filter(Boolean).join(" · ");
      SM.m = m;
      $("soundBody").innerHTML = soundMapHtml(m);
      if (logOpen) document.querySelector("details.smlog").open = true;
      wireSoundMap(m);
      smHead();
      if (!m.closed) SOUND_LIVE = setTimeout(() => draw(false), 15000);
    } catch (e) {
      if (first) $("soundBody").innerHTML = empty("Could not open the sound map", e.message || String(e));
      else SOUND_LIVE = setTimeout(() => draw(false), 30000);
    }
  };
  await draw(true);
}

document.addEventListener("click", (e) => {
  const a = e.target.closest && e.target.closest("[data-soundmap]");
  if (a) { e.preventDefault(); openSoundMap(a.dataset.soundmap); }
});
document.addEventListener("keydown", (e) => {
  const a = e.target.closest && e.target.closest("[data-soundmap]");
  if (a && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); openSoundMap(a.dataset.soundmap); }
});
$("soundDialog").addEventListener("close", () => clearTimeout(SOUND_LIVE));
function closeSoundMap() {
  const d = $("soundDialog");
  if (!d.open) return;
  if (d.close) d.close(); else { d.removeAttribute("open"); clearTimeout(SOUND_LIVE); }
}
$("soundClose").addEventListener("click", closeSoundMap);
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && $("soundDialog").open) closeSoundMap();
});

/* ============================================================
   9 Dec 2026 (the owner): the sound graph plays. A click on the graph starts
   the recording at that second in the page's player (researchers of that
   hospital and admins - mayListen, and the server asks again). The window
   does not block the page and is dragged by its top bar, so the player is
   never under it. A data collector sees the graph and nothing plays.
   ============================================================ */
const SM = { id: null, m: null, row: null, canPlay: false, msg: null, pos: null };

/* Where second t of the recording is: which patient file, and how far into it. */
function smPartAt(r, t) {
  const files = (r.files || []).filter((f) => f.start_seconds != null);
  if (!files.length) return { part: null, offset: t };
  let f = files.find((x) => t >= Number(x.start_seconds) && (x.end_seconds == null || t < Number(x.end_seconds)));
  if (!f) {
    f = files.reduce((best, x) => (Math.abs(Number(x.start_seconds) - t)
      < Math.abs(Number(best.start_seconds) - t) ? x : best));
  }
  return { part: (r.files || []).length > 1 ? f.part_no : null,
           offset: Math.max(0, t - Number(f.start_seconds)) };
}

/* Where the file now in the player begins, on the recording's clock. */
function smPartStart(r, part) {
  const files = r.files || [];
  const f = part != null ? files.find((x) => x.part_no === part) : files[0];
  return f && f.start_seconds != null ? Number(f.start_seconds) : 0;
}

function smWhyNot(r) {
  if (!PORTAL) return "Sign in with Google to play recordings.";
  if (PORTAL.role === "collector") return "View only: playing and downloading recordings are for researchers and admins.";
  if (PORTAL.role === "cmed") return "View only.";
  if (!r) return "Open this recording from the Recordings list to play it.";
  if (r.confirmation !== "confirmed") return "Not playable: only recordings CMED confirmed are kept.";
  if (!r.copied) return "Not playable yet: its cloud copy is made within minutes of archiving.";
  if (PORTAL.role === "researcher") return "Not your hospital: you play the hospitals assigned to you (People page).";
  return "Not playable.";
}

function smMine() {
  const audio = $("plAudio");
  return !!SM.row && PLAYER.sid === SM.id && !!audio.getAttribute("src");
}

function smTransport() {
  const btn = $("smPlayBtn");
  btn.hidden = !SM.canPlay;
  $("smPlayAt").hidden = !SM.canPlay;
  $("smPlay").classList.toggle("off", !SM.canPlay);
  const msg = $("smPlayMsg");
  if (!SM.canPlay) { msg.textContent = smWhyNot(SM.row); msg.className = "smplay-msg"; return; }
  const audio = $("plAudio");
  const mine = smMine();
  const on = mine && !audio.paused && !audio.ended;
  btn.querySelector(".ico").className = `ico ${on ? "ico-pause" : "ico-play"}`;
  btn.setAttribute("aria-label", on ? "Pause" : "Play");
  $("smPlayAt").textContent = mmss(mine ? smPartStart(SM.row, PLAYER.part) + audio.currentTime : 0);
  if (SM.msg) { msg.textContent = SM.msg.text; msg.className = `smplay-msg${SM.msg.bad ? " bad" : ""}`; return; }
  msg.className = "smplay-msg";
  msg.textContent = on ? "Playing. Click the graph to jump; drag the top bar to move this window."
    : "Click any point on the graph to play from that second.";
}

/* The playhead: where the player is, on this graph. */
function smHead() {
  smTransport();
  const head = $("smHead");
  if (!head) return;
  const n = SM.m ? (SM.m.levels || []).length : 0;
  if (!n || !smMine() || !$("soundDialog").open) { head.classList.remove("on"); return; }
  const t = smPartStart(SM.row, PLAYER.part) + $("plAudio").currentTime;
  const x = 52 + (Math.max(0, Math.min(n, t)) / n) * (900 - 52 - 14);
  head.setAttribute("x1", x.toFixed(1)); head.setAttribute("x2", x.toFixed(1));
  head.classList.add("on");
}

async function smPlayFrom(t) {
  const r = SM.row;
  if (!r || !mayListen(r)) return;
  const { part, offset } = smPartAt(r, t);
  const audio = $("plAudio");
  SM.msg = null;
  if (PLAYER.sid === r.session_id && PLAYER.part === part && audio.getAttribute("src")) {
    audio.currentTime = offset;
    audio.play().catch(() => {});
    smHead();
    return;
  }
  SM.msg = { text: `Loading, to play from ${mmss(t)}…` };
  smTransport();
  PLAYER.seekTo = offset;
  await listenTo(r, part);
  SM.msg = $("plSub").classList.contains("bad") ? { text: $("plSub").textContent, bad: true } : null;
  smHead();
}

$("smPlayBtn").addEventListener("click", () => {
  const audio = $("plAudio");
  if (smMine()) { if (audio.paused) audio.play().catch(() => {}); else audio.pause(); return; }
  smPlayFrom(0);
});
for (const ev of ["timeupdate", "play", "pause", "seeked", "ended", "emptied"]) {
  $("plAudio").addEventListener(ev, smHead);
}

/* Drag the window by its top bar; it keeps at least a corner on screen. */
function smPlace(left, top) {
  const dlg = $("soundDialog");
  const w = dlg.offsetWidth || 600;
  left = Math.max(Math.min(8, window.innerWidth - w), Math.min(window.innerWidth - 140, left));
  left = Math.max(120 - w, left);
  top = Math.max(0, Math.min(window.innerHeight - 56, top));
  dlg.style.left = `${Math.round(left)}px`;
  dlg.style.top = `${Math.round(top)}px`;
  SM.pos = { left, top };
}
(function dragSoundWindow() {
  const dlg = $("soundDialog"), head = $("soundHead");
  let drag = null;
  head.addEventListener("pointerdown", (e) => {
    if (e.button !== 0 || e.target.closest("button, a, input, select")) return;
    const r = dlg.getBoundingClientRect();
    drag = { dx: e.clientX - r.left, dy: e.clientY - r.top };
    head.setPointerCapture && head.setPointerCapture(e.pointerId);
    dlg.classList.add("dragging");
    e.preventDefault();
  });
  head.addEventListener("pointermove", (e) => { if (drag) smPlace(e.clientX - drag.dx, e.clientY - drag.dy); });
  const end = () => { drag = null; dlg.classList.remove("dragging"); };
  head.addEventListener("pointerup", end);
  head.addEventListener("pointercancel", end);
  window.addEventListener("resize", () => { if (dlg.open && SM.pos) smPlace(SM.pos.left, SM.pos.top); });
})();

function micTag(m) {
  if (!m || m.kind === "unknown") return `<span class="hint">not reported</span>`;
  const names = (m.names || []).join(", ");
  return tag(m.kind === "jabra" ? "good" : "warn", m.label, names);
}

/* 18 Nov: when CMED's API 2 / API 3 for this recording's visit reached us. */
function cmedArrival(r, iso, what) {
  if (!r.cmed_matched) return `<span class="hint">–</span>`;
  if (!iso) return tag("warn", "not received", `CMED's ${what} for this visit has not reached the server`);
  const at = new Date(iso);
  const time = at.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", timeZone: "Asia/Dhaka" });
  const day = at.toLocaleDateString("en-CA", { timeZone: "Asia/Dhaka" });
  const other = r.date && day !== String(r.date).slice(0, 10);
  return tag("good", other ? `${day} ${time}` : time, `CMED's ${what} arrived ${at.toLocaleString([], { timeZone: "Asia/Dhaka" })}`);
}

/* 20 Nov: each pause - when it began and how long - without the reason. */
// 9 Dec 2026 (usability.py): a finished recording's usable minutes, when any
// minute of it is not usable, with every reason on hover. Never for collectors
// (the server sends them nothing).
function usableLine(u) {
  if (!u || u.state !== "measured" || !u.unusable_minutes) return "";
  const t = (m) => mmss(Math.round((m || 0) * 60));
  const why = (u.reasons || []).map((x) => `${x.words}: ${t(x.minutes)}`).join(" · ");
  return `<span class="uline" data-tip="${esc(`Not usable ${t(u.unusable_minutes)} - ${why}`)}">`
    + `usable <b>${t(u.usable_minutes)}</b></span>`;
}
// 9 Dec 2026 (usability.speech): the grade A-E and the good speech minutes,
// with every part on hover. Never for collectors (the server sends nothing).
function speechLine(sp) {
  if (!sp) return "";
  const t = (m) => mmss(Math.round((m || 0) * 60));
  const tip = `Grade ${sp.grade} (${sp.grade_words}). Good ${t(sp.good_minutes)} · fair ${t(sp.fair_minutes)} · `
    + `weak ${t(sp.weak_minutes)} · pauses and room ${t(sp.quiet_minutes)} · no signal ${t(sp.no_signal_minutes)}`
    + (sp.floor_dbfs != null ? ` · room level ${sp.floor_dbfs} dBFS` : "");
  return `<span class="uline" data-tip="${esc(tip)}"><i class="ugrade g-${esc(sp.grade)}">${esc(sp.grade)}</i>`
    + (sp.grade === "E" ? "no sound" : `good <b>${t(sp.good_minutes)}</b>`) + `</span>`;
}
function pauseLine(r) {
  const list = r.pause_list || [];
  if (!list.length) return "";
  const at = (iso) => new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", timeZone: "Asia/Dhaka" });
  const parts = list.map((p) => `${p.at ? at(p.at) : "?"} · ${num(p.minutes)} min${p.open ? " (still)" : ""}`);
  return `<span class="sub2" title="Paused by the doctor: nothing was recorded then">`
    + `Paused ${list.length}×: ${esc(parts.join(", "))}</span>`;
}

/* 26 Nov: the doctor's Stop and Pause choices on the recorder's buttons, in
   order, each with its Dhaka time and its place in the audio. They never
   stopped the recording; they arrive with the recording when it closes. */
function doctorLog(r) {
  const list = r.doctor_log || [];
  if (!list.length) {
    return r.status === "active"
      ? `<span class="hint" title="The doctor's choices arrive with the recording when it closes">after it closes</span>`
      : `<span class="hint">–</span>`;
  }
  const at = (iso) => iso ? new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit", timeZone: "Asia/Dhaka" }) : "?";
  const mmss = (s) => s == null ? "" : `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}`;
  return `<span class="tags">` + list.map((e) => {
    const tone = e.button === "Stop" ? "bad" : "warn";
    const words = e.button === "Pause ended" ? "Pause ended" : `${e.button}: ${e.reason}`;
    const where = e.audio_seconds == null ? "" : ` · ${mmss(e.audio_seconds)}`;
    return tag(tone, `${words}${where}`, `${at(e.at)} (Dhaka)${e.reason ? " - " + e.reason : ""}. The recording continued.`);
  }).join("") + `</span>`;
}

function recordingsTable(list) {
  if (!list.length) {
    return STATE
      ? empty(`No recordings: ${STATE_LABELS[STATE] || human(STATE)}`, "Nothing in this state for this range.", true)
      : empty("No recordings in this range", "Pick a wider range or another clinic.");
  }
  const showClinic = !$("clinic").value;
  // 1 Dec 2026: a data collector sees no length (the server sends none).
  const showLength = !(PORTAL && PORTAL.role === "collector");
  const showReview = showsReviews();       // 12 Dec 2026: the content rating
  return `<table><thead><tr><th>Date</th>${showClinic ? "<th>Clinic</th>" : ""}<th>PC</th><th>Doctor</th>`
    + `<th>Patient files and rule</th><th>Visit</th>${showLength ? `<th class="num">Length</th>` : ""}<th>Microphone</th>`
    + `<th>CMED</th><th>Demographics</th><th>Prescription</th><th>Status</th><th>Doctor's log</th>`
    + `<th>Stored</th><th>Listen · download</th>${showReview ? "<th>Content</th>" : ""}<th>Pieces</th><th>Folder on server</th></tr></thead><tbody>`
    + list.map((r) => {
        const rel = r.archive_relpath || "";
        const folder = rel ? rel.replace(/\/[^/]*$/, "") : "";
        const t = timeOf(r.local_start);
        const status = [];
        if (r.quarantine_reason) status.push(tag("bad", "Held: " + human(r.quarantine_reason)));
        if (r.close_reason) {
          const [tone, text] = ENDED[r.close_reason] || ["warn", "Stopped: " + human(r.close_reason)];
          status.push(tag(tone, text));
        }
        // 18 Nov: open, but its PC has gone quiet - the audio waits on that PC.
        if (r.on_pc_offline_since) {
          status.push(tag("warn", "Waiting on the PC (offline since "
            + esc(r.on_pc_offline_since.replace("T", " ").slice(0, 16)) + " UTC)",
            "The PC went offline with this recording open. Its audio is on the PC and is sent, and the recording closed, when the PC is back online."));
        }
        // 18 Nov: the doctor has it paused now - nothing is being recorded.
        if (r.paused_since) {
          const at = new Date(r.paused_since).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", timeZone: "Asia/Dhaka" });
          status.push(tag("warn", `Paused since ${at}` + (r.pause_reason ? ` (${human(r.pause_reason)})` : ""),
            "The doctor paused this recording; nothing is recorded until they press Resume."));
        }
        // 20 Nov (recorder 3.9.6+): pieces its PC still holds, by number.
        if (r.pc_waiting && r.pc_waiting.length) {
          status.push(tag("warn", `On the PC: ${r.pc_waiting.length} piece${r.pc_waiting.length === 1 ? "" : "s"} not sent (${esc(pieceRanges(r.pc_waiting))})`,
            "The PC has recorded these pieces but not sent them yet. It keeps trying every 10 seconds; they arrive when it is back online."));
        }
        if (!status.length) status.push(`<span class="hint">${esc(human(r.status) || "–")}</span>`);
        const tone = r.quarantine_reason || r.confirmation === "unconfirmed" ? "row-bad"
          : r.confirmation === "pending" ? "row-warn" : "";
        return `<tr class="${tone}${PLAYER.sid === r.session_id ? " playing" : ""}" data-sid="${esc(r.session_id)}">`
          + td("Date", `${esc(r.date || "")}${t ? `<span class="sub2">${esc(t)}</span>` : ""}`)
          + (showClinic ? td("Clinic", esc(clinicName(r.hospital_id))) : "")
          + td("PC", r.pc ? `<span title="${esc(r.pc_id || "")}">${esc(r.pc)}</span>` : `<span class="hint">–</span>`)
          + td("Doctor", esc(r.doctor_id))
          + td("Patient", filesText(r), "wrap")
          + td("Visit", (r.visit_id ? esc(r.visit_id) : `<span class="hint">–</span>`)
               + (r.actual_patient === false ? `<span class="tags sub2">${tag("quiet", "Repeat",
                   "This visit has a longer recording; that one is counted under Actual patients. This one stays stored.")}</span>` : ""))
          + (showLength ? td("Length", `${num(r.minutes || 0)} min`
               + (r.short_conv ? `<span class="tags sub2">${tag("warn", "Short", "Shorter than 1.5 minutes.")}</span>` : "")
               + pauseLine(r) + speechLine(r.speech) + usableLine(r.usable), "num") : "")
          + td("Microphone", micTag(r.microphone) + soundLink(r))
          + td("CMED", confirmTag(r.confirmation))
          + td("Demographics", cmedArrival(r, r.api2_at, "demographics (API 2)"))
          + td("Prescription", cmedArrival(r, r.api3_at, "prescription (API 3)"))
          + td("Status", `<span class="tags">${status.join("")}</span>`)
          + td("Doctor's log", doctorLog(r), "wrap")
          + td("Stored", storedTag(r))
          + td("Listen · download", audioLinks(r))
          + (showReview ? td("Content", rateChip(r)) : "")
          + td("Pieces", piecesButton(r))
          + td("Folder", folder
            ? `<span title="${esc(folder)}">${esc(folder)}</span>`
              + ` <button type="button" class="copy" data-copy="${esc(folder)}">Copy</button>`
            : `<span class="hint">–</span>`, "path")
          + `</tr>`;
      }).join("") + `</tbody></table>`;
}

// 1 2 3 5 7 8 -> "1-3, 5, 7-8"
function pieceRanges(numbers) {
  const out = [];
  let start = null, prev = null;
  for (const n of [...numbers].sort((a, b) => a - b)) {
    if (start !== null && n === prev + 1) { prev = n; continue; }
    if (start !== null) out.push(start === prev ? `${start}` : `${start}-${prev}`);
    start = prev = n;
  }
  if (start !== null) out.push(start === prev ? `${start}` : `${start}-${prev}`);
  return out.join(", ");
}

/* 20 Nov 2026: the pieces log - every piece of a recording, when it was
   recorded, when it arrived, and where it is now. */
function piecesButton(r) {
  if (PORTAL && (PORTAL.role === "collector" || PORTAL.role === "cmed")) {
    return `<span class="hint">view only</span>`;
  }
  return `<button type="button" class="copy" data-pieces="${esc(r.session_id)}"`
    + ` title="${esc(r.pieces_folder || "")}">Pieces (CSV)</button>`;
}
$("recTable").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-pieces]");
  if (b) downloadCsv({ table: "pieces", session_id: b.dataset.pieces }, b, $("piecesMsg"),
    "/api/v2/dashboard/pieces.csv");
});
document.querySelectorAll("[data-pieces-log]").forEach((b) => b.addEventListener("click", () => {
  const from = $("piecesFrom").value, to = $("piecesTo").value;
  if (from && to && from > to) {
    $("piecesMsg").textContent = "From is after To.";
    return;
  }
  downloadCsv({ table: b.dataset.piecesLog, from, to, hospital_id: $("piecesClinic").value },
    b, $("piecesMsg"), "/api/v2/dashboard/pieces.csv");
}));

$("recTable").addEventListener("click", async (e) => {
  const b = e.target.closest("button[data-copy]");
  if (!b) return;
  try {
    await navigator.clipboard.writeText(b.dataset.copy);
    b.textContent = "Copied";
    setTimeout(() => { b.textContent = "Copy"; }, 1200);
  } catch { b.textContent = "Select it"; }   // clipboard blocked: the path is on screen
});

/* 26 Nov 2026: the chips count exactly what is chosen - clinic, dates, doctor,
   patient or visit - from /recordings/facets; the Overview's totals until it answers. */
let FACETS = null;
function drawStateFilters() {
  const c = (LAST && LAST.confirmation.totals) || {};
  const i = (LAST && LAST.integrity) || {};
  const counts = FACETS ? { "": FACETS.total, ...FACETS } : {
    actual_patient: LAST && LAST.volume.actual_patients,
    short_conv: LAST && LAST.volume.short_conv,
    repeat: LAST && LAST.volume.repeat_recordings,
    pending: c.pending, unconfirmed: c.unconfirmed, confirmed: c.confirmed,
    quarantined: i.quarantined_total, stopped_early: i.stopped_early_total,
    on_jabra: i.on_jabra_total, not_jabra: i.not_jabra_total, unarchived: i.unarchived_total,
    uncopied: LAST && LAST.copies.recordings_without_a_cloud_copy,
    refused: c.refused, expired: c.expired, legacy: c.legacy,
  };
  const order = ["", "actual_patient", "repeat", "short_conv", "pending", "unconfirmed", "confirmed", "quarantined", "stopped_early",
                 "on_jabra", "not_jabra", "no_sound", "sound_cut", "unarchived", "uncopied", "refused",
                 "expired", "legacy"]
    // 1 Dec 2026: the sound map is not a data collector's.
    // 5 Dec 2026: nor is Short conv - a collector sees no lengths.
    .filter((s) => !(["sound_cut", "short_conv"].includes(s) && isCollector()));
  $("stateFilters").innerHTML = order.map((s) => {
    const n = counts[s];
    if (["refused", "expired", "legacy"].includes(s) && !n && STATE !== s) return "";
    return `<button type="button" class="chip" data-st="${s}" aria-pressed="${STATE === s}">`
      + (n != null ? `<b>${num(n)}</b> ` : "") + `${esc(STATE_LABELS[s])}</button>`;
  }).join("");
}
$("stateFilters").addEventListener("click", (e) => {
  const b = e.target.closest("[data-st]");
  if (b) setState(b.dataset.st);
});

function setState(s) {
  STATE = s || "";
  drawStateFilters();
  if (LAST) drawTiles(LAST);
  loadRecordings();
}

let recSeq = 0;
/* 26 Nov 2026: only the doctors with a recording in the chosen clinic and dates
   (every clinic the viewer may see, with none chosen), with how many. */
function fillRecDoctors(doctors) {
  const sel = $("recDoctor");
  const chosen = sel.value;
  const ids = doctors.map((d) => d.doctor_id);
  sel.innerHTML = `<option value="">All doctors (${num(doctors.length)})</option>`
    + doctors.map((d) => `<option value="${esc(d.doctor_id)}">`
      + `${esc(d.doctor_id)} · ${num(d.recordings)}</option>`).join("");
  sel.value = ids.includes(chosen) ? chosen : "";
  return sel.value !== chosen;           // the chosen doctor has nothing in this range
}
$("recDoctor").addEventListener("change", () => loadRecordings());
$("recShift").addEventListener("change", () => loadRecordings());

/* 26 Nov 2026: a patient ID or a visit ID, exactly - on Enter, or as typing pauses. */
let findTimer = null;
$("recFind").addEventListener("input", () => {
  clearTimeout(findTimer);
  findTimer = setTimeout(() => loadRecordings(), 500);
});
$("recFind").addEventListener("keydown", (e) => {
  if (e.key === "Enter") { clearTimeout(findTimer); loadRecordings(); }
});

/* 12 Dec 2026: Review - heard to the end by you, and the content rating -
   with how many of the chosen recordings are in each. */
const REVIEW_LABELS = { "": "All", unheard: "Not heard by me", heard: "Heard by me",
  good: "Good content", mediocre: "Mediocre content", bad: "Bad content", unrated: "Not rated" };
function fillReviewMenu() {
  const field = $("recReviewField");
  field.hidden = !showsReviews();
  if (field.hidden) return;
  const c = FACETS || {};
  const total = c.total;
  const counts = { "": total, heard: c.review_heard,
    unheard: c.review_heard != null && total != null ? total - c.review_heard : null,
    good: c.review_good, mediocre: c.review_mediocre, bad: c.review_bad, unrated: c.review_unrated };
  const sel = $("recReview");
  for (const o of sel.options) {
    // The heard choices need a signed-in person: the admin key has no "me".
    o.hidden = !PORTAL && (o.value === "heard" || o.value === "unheard");
    const n = counts[o.value];
    o.textContent = REVIEW_LABELS[o.value] + (n != null ? ` (${num(n)})` : "");
  }
  if (sel.selectedOptions[0] && sel.selectedOptions[0].hidden) sel.value = "";
}
function reviewSummary() {
  if (!showsReviews() || !FACETS || FACETS.review_unrated == null) return "";
  const total = FACETS.total || 0;
  const rated = total - (FACETS.review_unrated || 0);
  return (FACETS.review_heard != null ? ` · heard by you ${num(FACETS.review_heard)} of ${num(total)}` : "")
    + ` · rated ${num(rated)}`;
}
$("recReview").addEventListener("change", () => loadRecordings());

async function loadRecordings() {
  const clinic = $("clinic").value;
  const label = clinic ? $("clinic").selectedOptions[0].textContent : "All clinics";
  const find = $("recFind").value.trim();
  const shift = $("recShift").value;
  $("recTitle").textContent = STATE ? `Recordings · ${STATE_LABELS[STATE] || human(STATE)}` : "Recordings";
  const seq = ++recSeq;
  if (!$("recTable").firstChild) $("recTable").innerHTML = empty("Loading");
  try {
    const range = { from: $("from").value, to: $("to").value, hospital_id: clinic, shift };
    // The doctor menu first: a doctor with nothing in this range is let go.
    const facets = await api("/recordings/facets",
                             { ...range, doctor_id: $("recDoctor").value, find });
    if (seq !== recSeq) return;
    if (fillRecDoctors(facets.doctors || [])) {
      FACETS = (await api("/recordings/facets", { ...range, find })).counts || null;
      if (seq !== recSeq) return;
    } else {
      FACETS = facets.counts || null;
    }
    drawStateFilters();
    fillReviewMenu();
    const doctor = $("recDoctor").value;
    const review = showsReviews() ? $("recReview").value : "";
    const params = { ...range, limit: 200 };
    if (doctor) params.doctor_id = doctor;
    if (find) params.find = find;
    if (STATE) params.state = STATE;
    if (review) params.review = review;
    const d = await api("/recordings", params);
    if (seq !== recSeq) return;
    const list = d.recordings || [];
    REC_LIST = list;
    $("recTable").innerHTML = recordingsTable(list);
    drawPlayer();
    $("recHint").textContent = `${label}${doctor ? ` · ${doctor}` : ""}`
      + `${shift ? ` · ${shift} shift` : ""}`
      + `${find ? ` · “${find}”` : ""} · ${num(list.length)}`
      + `${list.length >= 200 ? " (first 200)" : ""} · newest first` + reviewSummary();
  } catch (err) {
    if (seq !== recSeq) return;
    $("recTable").innerHTML = empty("Could not load recordings", err.message);
  }
}

/* 18 Nov: the event log - what happened to each recording, newest first. */
let EVENT_KIND = "";
let eventSeq = 0;
const EVENT_TONES = { "Patient did not consent": "bad", "Recording stopped unusually": "warn",
  "Paused by the doctor": "warn", "Resumed": "good", "Not received from CMED": "bad",
  "Microphone changed": "warn", "Alert sent": "quiet", "Recording ended": "good" };

function eventParams() {
  return { from: $("from").value, to: $("to").value, hospital_id: $("clinic").value,
           doctor_id: $("eventDoctor").value.trim(), kind: EVENT_KIND };
}

async function loadEvents() {
  const seq = ++eventSeq;
  if (!$("eventsTable").firstChild) $("eventsTable").innerHTML = empty("Loading");
  try {
    const d = await api("/events", eventParams());
    if (seq !== eventSeq) return;
    const list = d.events || [];
    $("eventsHint").textContent = `${num(d.count)} events${d.count > list.length ? ` (newest ${num(list.length)} shown; the CSV has all)` : ""} · newest first`;
    if (!list.length) { $("eventsTable").innerHTML = empty("Nothing in this range", "Pick a wider range or another clinic."); return; }
    const showClinic = !$("clinic").value;
    $("eventsTable").innerHTML = `<table><thead><tr><th>Time</th>${showClinic ? "<th>Clinic</th>" : ""}`
      + `<th>PC</th><th>Doctor</th><th>Patient</th><th>Event</th><th>Detail</th></tr></thead><tbody>`
      + list.map((e) => `<tr>`
        + td("Time", esc(e.time))
        + (showClinic ? td("Clinic", esc(clinicName(e.hospital))) : "")
        + td("PC", esc(e.pc || "–"))
        + td("Doctor", esc(e.doctor || "–"))
        + td("Patient", esc(e.patient_id || "–") + (e.visit_id ? `<span class="sub2">visit ${esc(e.visit_id)}</span>` : ""))
        + td("Event", tag(EVENT_TONES[e.event] || "quiet", e.event))
        + td("Detail", esc(e.detail || ""), "wrap")
        + `</tr>`).join("") + `</tbody></table>`;
  } catch (err) {
    if (seq !== eventSeq) return;
    $("eventsTable").innerHTML = empty("Could not load the event log", err.message);
  }
}

$("eventKinds").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-kind]");
  if (!b) return;
  EVENT_KIND = b.dataset.kind;
  document.querySelectorAll("#eventKinds [data-kind]").forEach((x) =>
    x.setAttribute("aria-pressed", String(x === b)));
  loadEvents();
});
$("eventDoctor").addEventListener("change", loadEvents);

function fileLink(path, params) {
  const query = new URLSearchParams(Object.entries(params).filter(([, v]) => v !== "" && v != null));
  window.location.href = `/api/v2/dashboard${path}?${query}`;
}
$("eventsCsv").addEventListener("click", () => fileLink("/events", { ...eventParams(), format: "csv" }));
$("cmedMissingCsv").addEventListener("click", () => fileLink("/cmed-missing.csv",
  { from: $("from").value, to: $("to").value, hospital_id: $("clinic").value }));
addEventListener("hashchange", () => { if (location.hash === "#events") loadEvents(); });

/* ============================================================
   Refresh, auto-refresh and the "updated" pill.
   ============================================================ */
function notice(text, bad) {
  const n = $("notice");
  n.textContent = text || "";
  n.className = "notice" + (bad ? " bad" : "");
  n.style.display = text ? "block" : "none";
}

function markRanges() {
  const from = $("from").value, to = $("to").value;
  document.querySelectorAll("#ranges [data-range]").forEach((b) => {
    b.setAttribute("aria-pressed", String(to === today() && from === daysAgo(Number(b.dataset.range))));
  });
}

function drawAll(d) {
  drawBadges(d);
  drawTiles(d);
  drawClinics(d);
  drawAttention(d);
  drawProblems(d);
  drawCopies(d);
  drawPcFilters(d);
  drawRooms(d);
  drawHeld(d);
  drawReview(d);
  drawStateFilters();
  drawChart(d);
}

function drawChart(d) {
  const rows = fillDays(d.volume.by_day || [], d.from || $("from").value, d.to || $("to").value);
  $("dayHint").textContent = `${num(d.volume.total_recordings)} · ${num(d.volume.total_hours)} h`;
  barChart($("byDay"), rows);
}

async function refresh() {
  if (BUSY) return;
  BUSY = true;
  markRanges();
  try {
    const d = await api("/summary", { from: $("from").value, to: $("to").value,
                                      hospital_id: $("clinic").value });
    LAST = d;
    drawAll(d);
    await loadRecordings();
    if (!$("eventsTable").closest(".view").hidden) loadEvents();
    if (PORTAL && PORTAL.role === "collector") loadShift();
    FAILED = false;
    UPDATED_AT = Date.now();
    if (!(d.volume.total_recordings)) {
      notice(`No recordings ${$("from").value} to ${$("to").value}`
        + ($("clinic").value ? ` at ${$("clinic").selectedOptions[0].textContent}` : "")
        + ". The server is answering.");
    } else notice("");
  } catch (err) {
    FAILED = true;
    notice(`Update failed: ${err.message}`, true);
  } finally {
    BUSY = false;
    tick();
  }
}

function tick() {
  const el = $("when");
  if (!UPDATED_AT && !FAILED) { el.textContent = "Connecting"; el.className = "live"; return; }
  const s = Math.max(0, Math.round((Date.now() - UPDATED_AT) / 1000));
  const age = !UPDATED_AT ? "never" : s < 60 ? `${s} s ago` : `${Math.round(s / 60)} min ago`;
  if (FAILED) { el.textContent = `Update failed · last ${age}`; el.className = "live fail"; return; }
  if (PAUSED) { el.textContent = `Paused · updated ${age}`; el.className = "live paused"; return; }
  el.textContent = `Live · updated ${age}`;
  el.className = "live " + (s > STALE_SECONDS ? "stale" : "ok");
}

setInterval(() => {
  tick();
  if (PAUSED || document.hidden || BUSY || $("keyDialog").open) return;
  if (UPDATED_AT && Date.now() - UPDATED_AT >= AUTO_SECONDS * 1000) refresh();
  else if (FAILED && Date.now() - UPDATED_AT >= AUTO_SECONDS * 1000) refresh();
}, 1000);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && !PAUSED && Date.now() - UPDATED_AT >= AUTO_SECONDS * 1000) refresh();
});

$("refresh").addEventListener("click", refresh);
$("pause").addEventListener("click", () => {
  PAUSED = !PAUSED;
  $("pause").setAttribute("aria-pressed", String(PAUSED));
  $("pause").textContent = PAUSED ? "Resume" : "Pause";
  tick();
});
["from", "to", "clinic"].forEach((id) => $(id).addEventListener("change", refresh));
$("ranges").addEventListener("click", (e) => {
  const b = e.target.closest("[data-range]");
  if (!b) return;
  $("from").value = daysAgo(Number(b.dataset.range));
  $("to").value = today();
  refresh();
});
addEventListener("resize", () => {
  clearTimeout(window._rz);
  window._rz = setTimeout(() => { if (LAST) drawChart(LAST); }, 200);
});

/* Light / dark: follows the system until chosen here. */
$("theme").addEventListener("click", () => {
  const root = document.documentElement;
  const dark = root.dataset.theme
    ? root.dataset.theme === "dark"
    : matchMedia("(prefers-color-scheme: dark)").matches;
  root.dataset.theme = dark ? "light" : "dark";
  try { localStorage.setItem("aims.theme", root.dataset.theme); } catch { /* private mode */ }
});
try {
  const saved = localStorage.getItem("aims.theme");
  if (saved === "light" || saved === "dark") document.documentElement.dataset.theme = saved;
} catch { /* follow the system */ }

/* ============================================================
   Who is signed in, and the People panel (admins only).
   ============================================================ */
async function whoAmI() {
  let reply;
  try { reply = await fetch("/auth/me", { headers: { Accept: "application/json" } }); }
  catch { return; }
  if (reply.status === 404) return;                 // the loopback door: the admin key
  const me = await reply.json().catch(() => ({}));
  if (reply.ok && me.signed_in) {
    PORTAL = { email: me.email, role: me.role, place_id: me.place_id,
               download_hospitals: me.download_hospitals || [] };
    $("who").textContent = `${me.email} \u00b7 ${me.role}`;
    $("who").hidden = false;
    $("signout").hidden = false;
    if (me.role === "admin") {
      $("recDeleteNote").hidden = false;     // 30 Nov 2026: server paths, admins only
      $("peoplePanel").hidden = false;
      $("navPeople").hidden = false;
      loadPeople();
      $("originsPanel").hidden = false;
      $("codesPanel").hidden = false;
      $("deviceLogPanel").hidden = false;
      $("clientsPanel").hidden = false;
      $("navCmed").hidden = false;
      loadCmed();
      $("placesPanel").hidden = false;
      $("shiftLogPanel").hidden = false;
      loadPlaces();
    }
    if (me.role === "collector") {
      $("navShift").hidden = false;
      $("piecesPanel").hidden = true;      // a download: researchers and admins
      loadShift();
    }
    if (me.role === "cmed") {
      // 049: CMED staff download the clinical record (JSON) and nothing else.
      $("piecesPanel").hidden = true;
      $("clinicalCsvPanel").hidden = true;
    }
    if (me.role === "researcher" || me.role === "admin") {
      $("navWatch").hidden = false;
      loadWatch(true);
      // 9 Dec 2026: the consultation audit system, under People.
      if (me.audit_url && /^https:\/\//.test(me.audit_url)) {
        $("navAudit").href = me.audit_url;
        $("navAudit").hidden = false;
      }
    }
    if (me.role === "researcher") {
      // 30 Nov 2026: a researcher adds the data collectors of their own hospitals.
      $("navPeople").hidden = false;
      const label = $("navPeople").querySelector(".label");
      if (label) label.textContent = "Data collectors";
      VIEWS.people = ["Data collectors", "Add, move and remove data collectors at every hospital", false];
      $("teamPanel").hidden = false;
      loadTeam();
    }
  } else if (me.google) {
    window.location.href = "/auth/login?next=/dashboard";
    throw new Error("Not signed in.");
  }
}

async function adminCall(method, path, body) {
  const response = await fetch(path, {
    method, headers: { ...portalHeaders(), "Content-Type": "application/json" },
    body: body ? JSON.stringify(body) : undefined });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.detail || `Server error ${response.status}`);
  return data;
}

/* ============================================================
   CMED: the EHR addresses recorders obey, and each hospital's key.
   ============================================================ */
const dhaka = (iso) => (iso ? new Date(iso).toLocaleString([], { timeZone: "Asia/Dhaka" }) : "never");

/* 10 Dec 2026: every API 4 call each PC answered (recorder 3.9.14), and what it means. */
const API4_ANSWERS = {
  RECORDING_ENDED: ["good", "Ended the recording"],
  VISIT_ALREADY_ENDED: ["warn", "Late: already ended"],
  VISIT_MISMATCH: ["warn", "Another visit"],
  NO_ACTIVE_SESSION: ["warn", "Nothing recording"],
  RECORDING_CONTINUES: ["quiet", "Logged only (2-min clinic)"],
  AGENT_NOT_READY: ["warn", "Recorder not ready"],
  MISSING_FIELD: ["bad", "Field missing or wrong"],
  INVALID_IDENTIFIER: ["bad", "Identifier not allowed"],
  MALFORMED_MESSAGE: ["bad", "Message not readable"],
  ORIGIN_NOT_ALLOWED: ["bad", "Page not trusted"],
  PREFLIGHT_REFUSED: ["bad", "Browser check refused"],
  UNKNOWN_ADDRESS: ["bad", "Wrong address"],
  UNKNOWN_COMMAND: ["bad", "Wrong command"],
  FORBIDDEN_HOST: ["bad", "Wrong host"],
  OTHER_WINDOWS_SESSION: ["bad", "Other Windows user"],
};
const api4Answer = (code, tip) => {
  const [tone, words] = API4_ANSWERS[code] || ["warn", code || "unknown"];
  return tag(tone, words, tip || code);
};

async function loadApi4Calls() {
  let data;
  try { data = await adminCall("GET", "/api/v2/admin/api4-calls?days=7"); }
  catch (err) {
    $("api4Calls").innerHTML = empty("API 4 calls could not be loaded", err.message, true);
    $("api4Recent").innerHTML = "";
    return;
  }
  const pcs = data.pcs || [];
  $("api4Calls").innerHTML = !pcs.length
    ? empty("No PC yet", "PCs appear here once they join.", true)
    : `<table><thead><tr><th>Clinic</th><th>PC</th><th>Calls</th><th>Answers</th>`
      + `<th>Last call</th></tr></thead><tbody>`
      + pcs.map((p) => {
        const calls = !p.can_report
          ? tag("quiet", "cannot report", `Recorder ${p.app_version || "unknown"}: needs 3.9.14 or later`)
          : p.total ? `<b>${esc(String(p.total))}</b>`
          : tag(p.end_rule === "api4" ? "warn" : "quiet", "none received");
        const answers = Object.entries(p.codes || {}).sort((a, b) => b[1] - a[1])
          .map(([code, n]) => `${api4Answer(code)} <span class="hint">${esc(String(n))}</span>`).join("<br>");
        const last = p.last
          ? `${esc(dhaka(p.last.at))}<br><span class="hint">${esc(p.last.message || "")}</span>`
          : `<span class="hint">-</span>`;
        return `<tr>`
          + td("Clinic", `<code>${esc(p.hospital_id || "")}</code>`
            + (p.end_rule === "api4" ? "" : ` ${tag("quiet", "2 min after API 3")}`))
          + td("PC", `${esc(p.machine_name || "")}<br><span class="hint">recorder ${esc(p.app_version || "?")}</span>`)
          + td("Calls", calls)
          + td("Answers", answers || `<span class="hint">-</span>`)
          + td("Last call", last)
          + `</tr>`;
      }).join("") + `</tbody></table>`;
  const recent = data.recent || [];
  $("api4Recent").innerHTML = !recent.length
    ? empty("None yet", "No PC has reported an API 4 call in the last 7 days.", true)
    : `<table><thead><tr><th>When</th><th>Where</th><th>Answer</th><th>Page</th><th>Detail</th></tr></thead><tbody>`
      + recent.map((c) => `<tr>`
        + td("When", esc(dhaka(c.at)))
        + td("Where", `<code>${esc(c.hospital_id || "")}</code><br><span class="hint">${esc(c.machine_name || "")}</span>`)
        + td("Answer", api4Answer(c.code))
        + td("Page", `${esc(c.origin || "(none)")}<br><span class="hint">${esc(c.channel || "")}</span>`)
        + td("Detail", [c.message, c.visit_id && `visit ${c.visit_id}`, c.end_time && `end_time ${c.end_time}`,
          c.asked && `asked ${c.asked}`, c.path].filter(Boolean).map((t) => esc(t)).join("<br>"))
        + `</tr>`).join("") + `</tbody></table>`;
}

/* 16 Nov: each clinic's CMED code, and PCs that could not join with the code they sent. */
let CLINIC_CODES = [];
async function loadCodes() {
  let data;
  try { data = await adminCall("GET", "/api/v2/admin/clinic-codes"); }
  catch (err) {
    $("codes").innerHTML = empty("Clinic codes could not be loaded", err.message, true);
    return;
  }
  CLINIC_CODES = data.clinics || [];
  // The connection form chooses among them, or a new one (16 Nov).
  const keep = $("cClinic").value;
  $("cClinic").innerHTML = `<option value="">Choose...</option>`
    + CLINIC_CODES.map((c) => `<option value="${esc(c.hospital_id)}">${esc(c.hospital_id)} ${esc(c.name || "")}`
      + `${c.cmed_hospital_id ? " (now " + esc(c.cmed_hospital_id) + ")" : ""}</option>`).join("")
    + `<option value="__new">A new clinic...</option>`;
  $("cClinic").value = keep;
  $("codes").innerHTML = !CLINIC_CODES.length
    ? empty("No clinic yet", "Clinics appear here once they are set up.", true)
    : `<table><thead><tr><th>Our clinic</th><th>CMED's code for it</th><th>PCs</th>`
      + `<th>Last from CMED</th><th>How recordings end</th><th>API 4 last seen</th></tr></thead><tbody>`
      + CLINIC_CODES.map((c) => `<tr>`
        + td("Our clinic", `<b><code>${esc(c.hospital_id)}</code></b><br><span class="hint">${esc(c.name || "")}</span>`
          + (c.active ? "" : ` ${tag("quiet", "inactive")}`))
        + td("CMED's code", `<input class="small" data-codefor="${esc(c.hospital_id)}" value="${esc(c.cmed_hospital_id || "")}" `
          + `placeholder="${esc(c.hospital_id)} (our ID)" aria-label="CMED code for ${esc(c.hospital_id)}"> `
          + `<button type="button" class="chip" data-savecode="${esc(c.hospital_id)}">Save</button>`)
        + td("PCs", esc(String(c.pcs || 0)))
        + td("Last from CMED", esc(c.cmed_last_message_at ? dhaka(c.cmed_last_message_at) : "never"))
        // 26 Nov: the end rule, and whether CMED's API 4 reaches this clinic's PCs.
        + td("How recordings end", `<select class="small" data-endrule="${esc(c.hospital_id)}" `
          + `aria-label="How ${esc(c.hospital_id)} recordings end">`
          + `<option value="api3"${c.end_rule === "api4" ? "" : " selected"}>2 min after API 3</option>`
          + `<option value="api4"${c.end_rule === "api4" ? " selected" : ""}>CMED's API 4</option></select>`)
        + td("API 4 last seen", c.api4_last_at
          ? `${tag("good", esc(dhaka(c.api4_last_at)))}<br><span class="hint">${esc(String(c.api4_last_7_days || 0))} in the last 7 days</span>`
          : tag("quiet", "never"))
        + `</tr>`).join("") + `</tbody></table>`;
  const refused = data.refused || [];
  const options = CLINIC_CODES.map((c) =>
    `<option value="${esc(c.hospital_id)}">${esc(c.hospital_id)} ${esc(c.name || "")}</option>`).join("");
  $("refusedPcs").innerHTML = !refused.length
    ? empty("None", "No PC was refused in the last 30 days.", true)
    : `<table><thead><tr><th>Last tried</th><th>Code CMED sent</th><th>Why</th><th>PC</th>`
      + `<th>Fix</th></tr></thead><tbody>`
      + refused.map((r) => `<tr>`
        + td("Last tried", esc(dhaka(r.last_at)))
        + td("Code CMED sent", `<code>${esc(r.cmed_hospital_id || "")}</code>`)
        + td("Why", tag(r.code === "UNKNOWN_CLINIC" ? "bad" : "warn", r.code || ""))
        + td("PC", `${esc(r.machine_name || "")}<br><span class="hint">${esc(r.address || "")}`
          + `${r.app_version ? " · recorder " + esc(r.app_version) : ""}</span>`)
        + td("Fix", r.linked_now ? tag("good", "linked now: joins at the next patient")
          : r.code !== "UNKNOWN_CLINIC" ? `<span class="hint">see the reason</span>`
          : `<select class="small" data-linkcode="${esc(r.cmed_hospital_id || "")}" aria-label="Clinic for ${esc(r.cmed_hospital_id || "")}">`
            + `<option value="">Link to clinic...</option>${options}</select>`)
        + `</tr>`).join("") + `</tbody></table>`;
}

async function saveCode(hospitalId, code) {
  const clinic = CLINIC_CODES.find((c) => c.hospital_id === hospitalId);
  if (!clinic) return;
  if (!code) { window.alert("Type CMED's code first."); return; }
  if (clinic.cmed_hospital_id && clinic.cmed_hospital_id !== code
      && !window.confirm(`${hospitalId} answers to '${clinic.cmed_hospital_id}' now. Replace it with '${code}'? PCs sent the old code would no longer join.`)) return;
  try {
    await adminCall("POST", "/api/v2/admin/hospital", {
      hospital_id: hospitalId, name: clinic.name || hospitalId,
      timezone: clinic.timezone || "Asia/Dhaka", cmed_hospital_id: code });
  } catch (err) { window.alert(`Not saved: ${err.message}`); }
  loadCodes();
}

$("codes").addEventListener("change", async (e) => {
  const sel = e.target.closest("[data-endrule]");
  if (!sel) return;
  const clinic = sel.dataset.endrule;
  const rule = sel.value;
  const words = rule === "api4"
    ? `${clinic}: recordings will end when CMED's API 4 arrives (15 minutes after API 3 if it never comes). Switch only once CMED has API 4 live at this clinic. Continue?`
    : `${clinic}: recordings will end two minutes after CMED's API 3, as before. Continue?`;
  if (!window.confirm(words)) { loadCodes(); return; }
  try { await adminCall("POST", "/api/v2/admin/clinic-end-rule", { hospital_id: clinic, end_rule: rule }); }
  catch (err) { window.alert(`Not saved: ${err.message}`); }
  loadCodes();
});

$("codes").addEventListener("click", (e) => {
  const b = e.target.closest("[data-savecode]");
  if (!b) return;
  const input = document.querySelector(`[data-codefor="${CSS.escape(b.dataset.savecode)}"]`);
  saveCode(b.dataset.savecode, (input ? input.value : "").trim());
});
$("refusedPcs").addEventListener("change", (e) => {
  const sel = e.target.closest("[data-linkcode]");
  if (!sel || !sel.value) return;
  if (!window.confirm(`Link CMED's code '${sel.dataset.linkcode}' to clinic ${sel.value}?`)) { sel.value = ""; return; }
  saveCode(sel.value, sel.dataset.linkcode);
});

/* 042: what every PC was told - admins only (the server refuses anyone else). */
function deviceLogQuery() {
  return `days=${encodeURIComponent($("dlDays").value)}`
    + `&failed_only=${$("dlFailed").checked ? "true" : "false"}`
    + `&q=${encodeURIComponent($("dlSearch").value.trim())}`;
}
async function loadDeviceLog() {
  let rows;
  try { rows = (await adminCall("GET", `/api/v2/admin/device-log?${deviceLogQuery()}`)).rows || []; }
  catch (err) { $("deviceLog").innerHTML = empty("The device log could not be loaded", err.message, true); return; }
  $("deviceLog").innerHTML = !rows.length
    ? empty("Nothing in this period", "No PC tried to join, and no PC was refused anything.", true)
    : `<table><thead><tr><th>When</th><th>PC</th><th>Trying to</th><th>Result</th>`
      + `<th>What the server told it</th><th>What the PC sent</th></tr></thead><tbody>`
      + rows.map((r) => {
        const ok = r.status < 400;
        const when = r.repeats > 1
          ? `${esc(dhaka(r.last_at))}<br><span class="hint">${r.repeats} times since ${esc(dhaka(r.first_at))}</span>`
          : esc(dhaka(r.last_at));
        return `<tr class="${ok ? "" : "row-bad"}">`
          + td("When", when)
          + td("PC", `<b>${esc(r.machine_name || "unknown PC")}</b>`
            + `<br><span class="hint">${esc(r.address || "")}`
            + `${r.app_version ? " · recorder " + esc(r.app_version) : ""}`
            + `${r.device_id ? " · " + esc(String(r.device_id).slice(0, 8)) : ""}</span>`)
          + td("Trying to", esc(r.step || "")
            + (r.cmed_hospital_id ? `<br><span class="hint">CMED code <code>${esc(r.cmed_hospital_id)}</code></span>` : "")
            + (r.hospital_id ? `<br><span class="hint">clinic ${esc(r.hospital_id)}</span>` : ""))
          + td("Result", tag(ok ? "good" : (r.status >= 500 ? "bad" : "warn"),
                             `${r.status} ${r.code || ""}`))
          + td("What the server told it", esc(r.message || ""), "wrap")
          + td("What the PC sent", sentDetails(r.sent, r.repeats), "wrap")
          + `</tr>`;
      }).join("") + `</tbody></table>`;
}
/* 043: the headers and fields the PC sent (latest attempt); secrets and patient
   values were never kept, only that they came, their length and a fingerprint. */
function sentDetails(sent, repeats) {
  if (!sent || typeof sent !== "object") return `<span class="hint">not recorded</span>`;
  const lines = [];
  for (const [key, value] of Object.entries(sent)) {
    if (value && typeof value === "object" && !Array.isArray(value)) {
      for (const [k, v] of Object.entries(value)) {
        if (v && typeof v === "object" && !Array.isArray(v)) {
          for (const [k2, v2] of Object.entries(v)) lines.push([`${key}.${k}.${k2}`, v2]);
        } else lines.push([`${key}.${k}`, v]);
      }
    } else lines.push([key, value]);
  }
  const show = (v) => esc(Array.isArray(v) ? v.join(", ") : String(v));
  return `<details class="sent"><summary>${lines.length} item${lines.length === 1 ? "" : "s"}`
    + `${repeats > 1 ? " (latest try)" : ""}</summary><dl>`
    + lines.map(([k, v]) => `<dt>${esc(k.replace(/^fields\./, ""))}</dt><dd>${show(v)}</dd>`).join("")
    + `</dl></details>`;
}
$("dlShow").addEventListener("click", loadDeviceLog);
$("dlFailed").addEventListener("change", loadDeviceLog);
$("dlDays").addEventListener("change", loadDeviceLog);
$("dlSearch").addEventListener("keydown", (e) => { if (e.key === "Enter") loadDeviceLog(); });
$("dlCsv").addEventListener("click", () => {
  const link = document.createElement("a");
  link.href = `/api/v2/admin/device-log.csv?${deviceLogQuery()}`;
  link.rel = "noopener";
  document.body.appendChild(link);
  link.click();
  link.remove();
});

/* 24 Nov 2026: a list's removed or revoked entries, behind one switch each. */
const SHOW_REMOVED = { origins: false, clients: false };
function removedSwitch(list, n) {
  if (!n) return "";
  return `<button type="button" class="chip" data-removed-switch="${list}">`
    + (SHOW_REMOVED[list] ? `Hide removed (${n})` : `Show removed (${n})`) + `</button>`;
}
document.addEventListener("click", (e) => {
  const b = e.target.closest("button[data-removed-switch]");
  if (!b) return;
  SHOW_REMOVED[b.dataset.removedSwitch] = !SHOW_REMOVED[b.dataset.removedSwitch];
  loadCmed();
});

async function loadCmed() {
  await loadCodes();
  loadApi4Calls();
  loadDeviceLog();
  try {
    const { origins: everyOrigin } = await adminCall("GET", "/api/v2/admin/trusted-origins");
    // 24 Nov 2026: removed addresses are kept (history, audit) but hidden
    // unless asked for, so the list shows what recorders obey now.
    const goneOrigins = everyOrigin.filter((o) => o.removed_at).length;
    const origins = SHOW_REMOVED.origins ? everyOrigin : everyOrigin.filter((o) => !o.removed_at);
    $("originsRemoved").innerHTML = removedSwitch("origins", goneOrigins);
    $("origins").innerHTML = !origins.length
      ? empty("No address trusted yet", "Add CMED's EHR address: until then no recorder obeys any page.", true)
      : `<table><thead><tr><th>Address</th><th>Note</th><th>Added</th><th>State</th><th></th></tr></thead><tbody>`
        + origins.map((o) => `<tr class="${o.removed_at ? "" : ""}">`
          + td("Address", `<code>${esc(o.origin)}</code>`)
          + td("Note", esc(o.note || ""))
          + td("Added", `${esc(dhaka(o.added_at))}<br><span class="hint">by ${esc(o.added_by)}</span>`)
          + td("State", o.removed_at ? tag("quiet", "Removed", `${o.removed_by} · ${dhaka(o.removed_at)}`)
                                     : tag("good", "Trusted"))
          + td("", o.removed_at ? "" : `<button type="button" class="chip" data-unorigin="${esc(o.origin)}">Remove</button>`)
          + `</tr>`).join("") + `</tbody></table>`;
  } catch (err) {
    $("origins").innerHTML = empty("Addresses could not be loaded", err.message, true);
  }
  try {
    const { clients: everyClient } = await adminCall("GET", "/api/v2/admin/cmed-clients");
    const goneClients = everyClient.filter((c) => c.revoked_at).length;
    const clients = SHOW_REMOVED.clients ? everyClient : everyClient.filter((c) => !c.revoked_at);
    $("clientsRemoved").innerHTML = removedSwitch("clients", goneClients);
    $("clients").innerHTML = !clients.length
      ? empty("No hospital connected", "Register CMED's public key for a hospital.", true)
      : `<table><thead><tr><th>Client id</th><th>Hospital</th><th>Key (kid)</th><th>Last used</th>`
        + `<th>Valid until</th><th>State</th><th></th></tr></thead><tbody>`
        + clients.map((c) => {
          const live = !c.revoked_at;
          return `<tr class="${live ? "" : ""}">`
            + td("Client id", `<b><code>${esc(c.client_id)}</code></b><br><span class="hint">${esc(c.label || "")}</span>`)
            + td("Hospital", (c.cmed_hospital_ids || []).map((code) => {
              const clinic = CLINIC_CODES.find((k) => k.cmed_hospital_id === code || k.hospital_id === code);
              return `<code>${esc(code)}</code> `
                + (clinic ? tag("good", "clinic " + clinic.hospital_id)
                          : tag("bad", "no clinic: PCs cannot join"));
            }).join("<br>"))
            + td("Key", (c.kids || []).map((k) => `<code title="Confirm with CMED by phone">${esc(k)}</code>`).join("<br>") || `<span class="hint">none</span>`)
            + td("Last used", esc(dhaka(c.last_used_at)))
            + td("Valid until", esc(dhaka(c.expires_at)))
            + td("State", live ? tag("good", "Active") : tag("quiet", "Revoked"))
            + td("", live ? `<button type="button" class="chip" data-renew="${esc(c.client_id)}">Renew a year</button> `
              + `<button type="button" class="chip" data-unclient="${esc(c.client_id)}">Revoke</button>` : "")
            + `</tr>`;
        }).join("") + `</tbody></table>`;
  } catch (err) {
    $("clients").innerHTML = empty("Connections could not be loaded", err.message, true);
  }
}

function adminName() {
  return (PORTAL && PORTAL.email) || (window.prompt("Your name, for the audit log:") || "").trim();
}

$("originForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const origin = $("oAddress").value.trim();
  const by = adminName();
  if (!origin || by.length < 2) return;
  try {
    const r = await adminCall("POST", "/api/v2/admin/trusted-origins", { origin, by, note: $("oNote").value.trim() });
    $("originMsg").textContent = `${r.origin} is trusted. Every recorder takes it within a minute.`;
    $("oAddress").value = ""; $("oNote").value = "";
    loadCmed();
  } catch (err) { $("originMsg").textContent = `Not done: ${err.message}`; }
});

$("origins").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-unorigin]");
  if (!b) return;
  if (!window.confirm(`Stop trusting ${b.dataset.unorigin}? Recorders refuse that page within a minute.`)) return;
  const by = adminName();
  if (by.length < 2) return;
  try { await adminCall("POST", "/api/v2/admin/trusted-origins/remove", { origin: b.dataset.unorigin, by }); }
  catch (err) { window.alert(`Not done: ${err.message}`); }
  loadCmed();
});

$("cHospital").addEventListener("input", () => {
  // The rule CMED is told in advance: client id = the hospital code, lower case.
  $("cClient").value = $("cHospital").value.trim().toLowerCase();
});

/* 16 Nov: a CMED connection lets CMED's server send API 2 and 3 for a code;
   only a clinic linked to the code lets a PC join. Both are done here, the
   clinic first - Nabila's PC was refused because only the first was done. */
$("cClinic").addEventListener("change", () => {
  const isNew = $("cClinic").value === "__new";
  $("cNewWrap").hidden = !isNew;
  $("cNewNameWrap").hidden = !isNew;
});

async function linkCodeToClinic(code, clinicId, newName) {
  const clinic = CLINIC_CODES.find((c) => c.hospital_id === clinicId);
  if (clinic && clinic.cmed_hospital_id && clinic.cmed_hospital_id !== code
      && !window.confirm(`${clinicId} answers to '${clinic.cmed_hospital_id}' now. Replace it with '${code}'? `
        + "PCs sent the old code would no longer join.")) {
    throw new Error("not linked: the clinic keeps its code");
  }
  await adminCall("POST", "/api/v2/admin/hospital", {
    hospital_id: clinicId, name: clinic ? (clinic.name || clinicId) : newName,
    timezone: clinic ? (clinic.timezone || "Asia/Dhaka") : "Asia/Dhaka", cmed_hospital_id: code });
}

$("clinicForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const id = $("ncId").value.trim();
  const name = $("ncName").value.trim();
  const code = $("ncCode").value.trim();
  if (CLINIC_CODES.some((c) => c.hospital_id === id)) {
    $("clinicMsg").textContent = `${id} already exists: give it a code in the table below.`;
    return;
  }
  try {
    await adminCall("POST", "/api/v2/admin/hospital", {
      hospital_id: id, name, timezone: "Asia/Dhaka", cmed_hospital_id: code });
    $("clinicMsg").textContent = code
      ? `Added ${id}, answering to '${code}': a PC CMED starts with that code joins at its next patient.`
      : `Added ${id}. Give it CMED's code in the table below before its PCs can join.`;
    $("ncId").value = ""; $("ncName").value = ""; $("ncCode").value = "";
    loadCmed();
  } catch (err) { $("clinicMsg").textContent = `Not added: ${err.message}`; }
});

$("clientForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  let jwk;
  try { jwk = JSON.parse($("cJwk").value); }
  catch { $("clientMsg").textContent = "The public key is not valid JSON: paste the whole .public.json."; return; }
  if (jwk.d) { $("clientMsg").textContent = "That is a PRIVATE key. Ask CMED for the public one; tell them to keep this secret."; return; }
  const by = adminName();
  if (by.length < 2) return;
  const hospital = $("cHospital").value.trim();
  const alg = jwk.crv === "P-256" ? "ES256" : jwk.kty === "RSA" ? "RS384" : "ES384";
  let clinicId = $("cClinic").value;
  const isNew = clinicId === "__new";
  if (isNew) clinicId = $("cNewId").value.trim();
  if (!clinicId || (isNew && !$("cNewName").value.trim())) {
    $("clientMsg").textContent = "Choose our clinic for this code (or give the new clinic's ID and name): "
      + "without it, PCs CMED starts with this code cannot join.";
    return;
  }
  if (isNew && CLINIC_CODES.some((c) => c.hospital_id === clinicId)) {
    $("clientMsg").textContent = `${clinicId} already exists: choose it in the list instead.`;
    return;
  }
  try {
    await linkCodeToClinic(hospital, clinicId, $("cNewName").value.trim());
  } catch (err) { $("clientMsg").textContent = `Not registered: ${err.message}`; return; }
  try {
    const r = await adminCall("POST", "/api/v2/admin/cmed-client", {
      client_id: $("cClient").value.trim(), label: `CMED - ${hospital}`,
      cmed_hospital_ids: [hospital], created_by: by, jwk, alg });
    $("clientMsg").innerHTML = `Registered, and '${esc(hospital)}' linked to clinic ${esc(clinicId)}. `
      + `Send CMED: client_id <code>${esc(r.client_id)}</code>, `
      + `kid <code>${esc(r.kid)}</code>. Before they use it, read the kid to them by phone: `
      + `their key tool printed the same value.`;
    $("cJwk").value = "";
    loadCmed();
  } catch (err) { $("clientMsg").textContent = `Not registered: ${err.message}`; }
});

$("clients").addEventListener("click", async (e) => {
  const renew = e.target.closest("[data-renew]");
  const revoke = e.target.closest("[data-unclient]");
  if (!renew && !revoke) return;
  const by = adminName();
  if (by.length < 2) return;
  try {
    if (renew) {
      const r = await adminCall("POST", `/api/v2/admin/cmed-client/${encodeURIComponent(renew.dataset.renew)}/renew`,
        { days: 365, created_by: by });
      window.alert(`Valid until ${dhaka(r.expires_at)}.`);
    } else {
      if (!window.confirm(`Revoke ${revoke.dataset.unclient}? Its key and every live token stop at once: `
        + "CMED's messages for that hospital are refused until a new key is registered.")) return;
      await adminCall("POST", `/api/v2/admin/cmed-client/${encodeURIComponent(revoke.dataset.unclient)}/revoke`);
    }
  } catch (err) { window.alert(`Not done: ${err.message}`); }
  loadCmed();
});

let HOSPITAL_LIST = [];   // 038: for "Looks after"
async function loadPeople() {
  try {
    const { people, mail, mail_status } = await adminCall("GET", "/api/v2/admin/people");
    PEOPLE = people || [];
    try { TEAM = await adminCall("GET", TEAM_PATH); } catch (err) { TEAM = null; }
    fillHospitalPicker();
    if (!HOSPITAL_LIST.length) {
      try { HOSPITAL_LIST = (await adminCall("GET", "/api/v2/admin/places")).hospitals || []; }
      catch (err) { HOSPITAL_LIST = []; }
    }
    const watchCell = (p) => {
      const mine = p.watching || [];
      if (p.role === "collector") {
        // 18 Nov: assigned as a researcher, then made a collector - the
        // researcher alerts skip them, so they hear nothing for these hospitals.
        if (!mine.length) return `<span class="hint">from their place</span>`;
        return tag("bad", "Gets no researcher alerts",
            "A data collector is sent only their place's alerts. Make them a researcher, or take these hospitals off.")
          + " " + mine.map((h) => `<button type="button" class="chip" title="Take ${esc(h)} off"`
          + ` data-unwatch="${esc(p.email)}" data-hospital="${esc(h)}">${esc(h)} ×</button>`).join(" ");
      }
      return mine.map((h) => `<button type="button" class="chip" title="Stop looking after ${esc(h)}" `
          + `data-unwatch="${esc(p.email)}" data-hospital="${esc(h)}">${esc(h)} \u00d7</button>`).join(" ")
        + ` <select class="small" data-watchsel="${esc(p.email)}" aria-label="Give ${esc(p.email)} a hospital">`
        + `<option value="">+ hospital</option>`
        + HOSPITAL_LIST.filter((h) => !mine.includes(h.hospital_id)).map((h) =>
          `<option value="${esc(h.hospital_id)}">${esc(h.hospital_id)} ${esc(h.name || "")}</option>`).join("")
        + `</select>`;
    };
    $("peopleHint").textContent = mail_status && mail_status.ready
      ? "An invitation email is sent when you give access"
      : "Invitation emails are not working yet, so send them the link yourself. "
        + ((mail_status && mail_status.problem) || "");
    const when = (iso) => (iso ? new Date(iso).toLocaleString([], { timeZone: "Asia/Dhaka" }) : "never");
    drawPeopleTabs();
    // 30 Nov 2026: data collectors are shown by hospital (the team page).
    if (PEOPLE_TAB === "collector") {
      $("people").innerHTML = TEAM ? teamHtml(TEAM, true)
        : empty("Data collectors could not be loaded", "Reload the page.", true);
      applyPeopleSearch();
      return;
    }
    const shown = people.filter((p) => p.role === PEOPLE_TAB);
    if (!shown.length) {
      $("people").innerHTML = empty("Nobody here yet", "Give access with the form above.", true);
      return;
    }
    $("people").innerHTML = `<table><thead><tr><th>Google account</th><th>Role</th>`
      + `<th>Looks after</th><th>Given by</th><th>Last signed in</th><th>Database login</th><th>Telegram</th><th></th></tr></thead><tbody>`
      + shown.map((p) => `<tr>`
        + td("Google account", `<b>${esc(p.email)}</b>${p.display_name ? `<br><span class="hint">${esc(p.display_name)}</span>` : ""}`
          + (p.role === "collector"
            ? `<br>${p.official_name ? esc(p.official_name) : tag("warn", "no official name")} `
              + `${p.collector_code ? `<code>${esc(p.collector_code)}</code>` : tag("warn", "no ID")} `
              + `<button type="button" class="chip" data-detail="official_name" data-who="${esc(p.email)}" `
              + `data-current="${esc(p.official_name || "")}">Name</button> `
              + `<button type="button" class="chip" data-detail="collector_code" data-who="${esc(p.email)}" `
              + `data-current="${esc(p.collector_code || "")}">ID</button>`
            : ""))
        + td("Role", p.role === "admin" ? tag("warn", "Admin")
          : p.role === "cmed" ? tag("info", "CMED") + `<br><span class="hint">JSON only, no audio</span>`
          : p.role === "auditor" ? tag("info", "Auditor") + `<br><span class="hint">audit dashboard only</span>`
          : p.role === "collector" ? tag("info", "Data collector")
            + (p.place ? `<br><span class="hint">${esc(p.place)}</span>` : "")
          : tag("good", "Researcher"))
        + td("Looks after", watchCell(p))
        + td("Given by", esc(p.added_by || ""))
        + td("Last signed in", esc(when(p.last_signed_in)))
        + td("Database login", p.role === "collector" || p.role === "cmed" || p.role === "auditor"
          ? `<span class="hint">none</span>`
          : (p.db_user ? `<code>${esc(p.db_user)}</code><br>` : "")
          + `<button type="button" class="chip" data-dblogin="${esc(p.email)}">`
          + `${p.db_user ? "New password" : "Create login"}</button>`)
        + td("Telegram", (p.telegram ? tag("good", "connected")
          : tag(p.role === "collector" || (p.watching || []).length ? "warn" : "quiet", "not connected"))
          + (p.role === "collector"
            ? `<br>${p.phone ? esc(p.phone) : tag("warn", "no phone")} `
              + `<button type="button" class="chip" data-phone="${esc(p.email)}" `
              + `data-current="${esc(p.phone || "")}">Phone</button>`
            : ""))
        + td("", p.owner ? `<span class="hint">owner</span>`
          : `<button type="button" class="chip" data-remove="${esc(p.email)}">Remove</button>`)
        + `</tr>`).join("") + `</tbody></table>`;
    applyPeopleSearch();
  } catch (err) {
    $("people").innerHTML = empty("People could not be loaded", err.message, true);
  }
}

/* ============================================================
   30 Nov 2026: People by role, and the hospital team (team.py).
   The owner keeps every power; a researcher adds, corrects and takes
   off the data collectors of the hospitals they look after.
   ============================================================ */
let PEOPLE = [];
let TEAM = null;
let PEOPLE_TAB = "collector";
let TEAM_HOSPITAL = "";      // 30 Nov 2026: the hospital whose collectors are shown
const TEAM_PATH = "/api/v2/dashboard/team";
const PEOPLE_TABS = [["admin", "Admins"], ["cmed", "CMED"], ["researcher", "Researchers"],
                     ["collector", "Data collectors"]];

function drawPeopleTabs() {
  $("peopleTabs").innerHTML = PEOPLE_TABS.map(([role, label]) =>
    `<button type="button" class="chip" data-ptab="${role}" aria-pressed="${PEOPLE_TAB === role}">`
    + `<b>${num(PEOPLE.filter((p) => p.role === role).length)}</b> ${esc(label)}</button>`).join("");
}
$("peopleTabs").addEventListener("click", (e) => {
  const b = e.target.closest("[data-ptab]");
  if (!b) return;
  PEOPLE_TAB = b.dataset.ptab;
  try { localStorage.setItem("aims.peopleTab", PEOPLE_TAB); } catch (err) { /* private window */ }
  loadPeople();
});
try { PEOPLE_TAB = localStorage.getItem("aims.peopleTab") || PEOPLE_TAB; } catch (err) { /* none */ }
try { TEAM_HOSPITAL = localStorage.getItem("aims.teamHospital") || ""; } catch (err) { /* none */ }

function applyPeopleSearch() {
  const q = ($("peopleSearch").value || "").trim().toLowerCase();
  document.querySelectorAll("#people tbody tr").forEach((tr) => {
    tr.hidden = !!q && !tr.textContent.toLowerCase().includes(q);
  });
}
$("peopleSearch").addEventListener("input", applyPeopleSearch);

function fillHospitalPicker() {
  const hs = (TEAM && TEAM.hospitals) || [];
  $("pHospital").innerHTML = `<option value="">Pick a hospital</option>`
    + hs.map((h) => `<option value="${esc(h.hospital_id)}">${esc(h.name || h.hospital_id)}</option>`).join("");
}

function teamHtml(data, admin) {
  const when = (iso) => (iso ? new Date(iso).toLocaleString([], { timeZone: "Asia/Dhaka" }) : "never");
  // 20 Dec 2026: researchers run every hospital's collectors, and move them.
  const allHospitals = (data.hospitals || []).map((h) => [h.hospital_id, h.name || h.hospital_id]);
  const moveMenu = (c) => `<select class="chip" data-tmove="${esc(c.email)}" aria-label="Move ${esc(c.email)} to another hospital">`
    + `<option value="">Move to…</option>`
    + allHospitals.filter(([id]) => !(c.hospitals || []).includes(id))
      .map(([id, name]) => `<option value="${esc(id)}">${esc(name)}</option>`).join("")
    + `</select>`;
  const rows = (list) => `<table><thead><tr><th>Data collector</th><th>Phone</th><th>Telegram</th>`
    + `<th>On shift now</th><th>Last signed in</th><th>Added by</th><th></th></tr></thead><tbody>`
    + list.map((c) => `<tr>`
      + td("Data collector", `<b>${esc(c.official_name || c.display_name || c.email)}</b> `
        + (c.collector_code ? `<code>${esc(c.collector_code)}</code>` : tag("warn", "no ID"))
        + `<br><span class="hint">${esc(c.email)}</span>`)
      + td("Phone", c.phone ? esc(c.phone) : tag("warn", "no phone"))
      + td("Telegram", c.telegram ? tag("good", "connected") : tag("warn", "not connected"))
      + td("On shift now", c.on_shift ? tag("good", c.on_shift) : `<span class="hint">no</span>`)
      + td("Last signed in", esc(when(c.last_signed_in)))
      + td("Added by", esc(c.added_by || ""))
      + td("", ["official_name:Name", "collector_code:ID", "phone:Phone"].map((pair) => {
          const [field, label] = pair.split(":");
          return `<button type="button" class="chip" data-tdetail="${field}" data-who="${esc(c.email)}" `
            + `data-current="${esc(c[field] || "")}">${label}</button>`;
        }).join(" ")
        + ` ${moveMenu(c)}`
        + ` <button type="button" class="chip" data-tremove="${esc(c.email)}">Remove</button>`)
      + `</tr>`).join("") + `</tbody></table>`;
  const hs = data.hospitals || [];
  if (!hs.length) {
    return empty("No working hospitals", "", true);
  }
  // 30 Nov 2026: one tile per hospital in a row; the chosen hospital's
  // collectors below it - no scrolling through every hospital.
  const unplaced = data.unplaced || [];
  const ids = hs.map((h) => h.hospital_id).concat(unplaced.length ? ["__none"] : []);
  if (!ids.includes(TEAM_HOSPITAL)) TEAM_HOSPITAL = unplaced.length ? "__none" : ids[0];
  const tile = (id, name, cs, extra) => {
    const onShift = cs.filter((c) => c.on_shift).length;
    const gaps = cs.filter((c) => !c.telegram || !c.phone || !c.collector_code).length;
    const tone = id === "__none" ? "bad" : !cs.length ? "warn" : gaps ? "warn" : "good";
    return `<button type="button" class="tile ${tone}" data-thosp="${esc(id)}" aria-pressed="${TEAM_HOSPITAL === id}">`
      + `<span class="t-value">${num(cs.length)}</span><span class="t-label">${esc(name)}</span>`
      + `<span class="t-note">${extra || `${num(onShift)} on shift now`
        + (gaps ? ` · ${num(gaps)} missing details` : "")}</span></button>`;
  };
  let html = `<div class="tiles teamtiles" role="group" aria-label="Choose a hospital">`
    + hs.map((h) => tile(h.hospital_id, h.name || h.hospital_id, h.collectors || [])).join("")
    + (unplaced.length ? tile("__none", "At no hospital", unplaced, "see and hear nothing") : "")
    + `</div>`;
  if (TEAM_HOSPITAL === "__none") {
    return html + `<section class="teamhosp"><div class="head wrap"><h4>${tag("bad", "At no hospital")}</h4>`
      + `<span class="hint">Their place covers no hospital, so they see and hear nothing. `
      + `Move them to their hospital, or remove them.</span></div>${rows(unplaced)}</section>`;
  }
  const h = hs.find((x) => x.hospital_id === TEAM_HOSPITAL);
  const cs = h.collectors || [];
  const onShift = cs.filter((c) => c.on_shift).length;
  const noTelegram = cs.filter((c) => !c.telegram).length;
  const leads = (h.researchers || []).map((r) => esc(r.name || r.email)).join(", ") || "none";
  html += `<section class="teamhosp"><div class="head wrap"><h4>${esc(h.name || h.hospital_id)}</h4>`
    + `<span class="hint">${plural(cs.length, "data collector")} · ${num(onShift)} on shift now`
    + (noTelegram ? ` · ${num(noTelegram)} without Telegram` : "")
    + ` · researchers: ${leads}</span></div>`
    + `<form class="peopleform body" data-tadd="${esc(h.hospital_id)}">`
    + `<label>Google email of a new data collector at ${esc(h.name || h.hospital_id)}`
    + `<input type="email" name="email" required autocomplete="off" placeholder="name@gmail.com"></label>`
    + `<label>DC ID<input type="text" name="collector_code" required autocomplete="off" `
    + `maxlength="20" pattern="[A-Za-z0-9-]{1,20}" placeholder="DC-07"></label>`
    + `<label>Official name<input type="text" name="official_name" autocomplete="off" maxlength="200"></label>`
    + `<label>Phone<input type="tel" name="phone" autocomplete="off" maxlength="40" placeholder="+8801…"></label>`
    + `<button type="submit" class="primary">Add data collector</button></form>`
    + (cs.length ? rows(cs) : `<p class="hint body">No data collectors here yet.</p>`)
    + `</section>`;
  return html;
}

function teamSay(text) {
  if (PORTAL && PORTAL.role === "admin") $("peopleMsg").textContent = text;
  else $("teamMsg").textContent = text;
}

async function reloadTeam() {
  if (PORTAL && PORTAL.role === "admin") { await loadPeople(); return; }
  await loadTeam();
}

async function loadTeam() {
  try {
    TEAM = await adminCall("GET", TEAM_PATH);
    $("team").innerHTML = teamHtml(TEAM, false);
  } catch (err) {
    $("team").innerHTML = empty("Data collectors could not be loaded", err.message, true);
  }
}

function wireTeam(el) {
  el.addEventListener("click", (e) => {
    const t = e.target.closest("[data-thosp]");
    if (!t) return;
    TEAM_HOSPITAL = t.dataset.thosp;
    try { localStorage.setItem("aims.teamHospital", TEAM_HOSPITAL); } catch (err) { /* none */ }
    el.innerHTML = teamHtml(TEAM, PORTAL && PORTAL.role === "admin");
    if (el.id === "people") applyPeopleSearch();
  });
  el.addEventListener("submit", async (e) => {
    const f = e.target.closest("form[data-tadd]");
    if (!f) return;
    e.preventDefault();
    const val = (name) => ((f.querySelector(`[name="${name}"]`) || {}).value || "").trim();
    try {
      const r = await adminCall("POST", `${TEAM_PATH}/collectors`, {
        email: val("email"), hospital_id: f.dataset.tadd, collector_code: val("collector_code"),
        official_name: val("official_name") || null, phone: val("phone") || null });
      await reloadTeam();
      teamSay(r.invited ? `Added ${r.email}. An invitation email was sent.`
        : `Added ${r.email}. No invitation email was sent (${r.invite_error || "mail is not set up"}): `
          + `send them ${r.link} yourself.`);
    } catch (err) { teamSay(`Not added: ${err.message}`); }
  });
  el.addEventListener("click", async (e) => {
    const dt = e.target.closest("[data-tdetail]");
    if (dt) {
      const what = { official_name: "Official name", collector_code: "ID (like DC-07)",
                     phone: "Phone number" }[dt.dataset.tdetail];
      const value = window.prompt(`${what} for ${dt.dataset.who} (empty to clear):`,
                                  dt.dataset.current || "");
      if (value === null) return;
      try {
        await adminCall("POST", `${TEAM_PATH}/collectors/details`,
                        { email: dt.dataset.who, [dt.dataset.tdetail]: value });
        await reloadTeam();
      } catch (err) { window.alert(`Not saved: ${err.message}`); }
      return;
    }
    const rm = e.target.closest("[data-tremove]");
    if (!rm) return;
    if (!window.confirm(`Remove data collector ${rm.dataset.tremove}? Their access ends now, on every device.`)) return;
    try {
      await adminCall("POST", `${TEAM_PATH}/collectors/remove`, { email: rm.dataset.tremove });
      await reloadTeam();
      teamSay(`${rm.dataset.tremove} was removed.`);
    } catch (err) { window.alert(`Not removed: ${err.message}`); }
  });
}
function wireTeamMove(el) {
  el.addEventListener("change", async (e) => {
    const sel = e.target.closest("select[data-tmove]");
    if (!sel || !sel.value) return;
    const to = sel.options[sel.selectedIndex].text;
    if (!window.confirm(`Move ${sel.dataset.tmove} to ${to}? From now on they see and get the alerts of ${to}.`)) {
      sel.value = "";
      return;
    }
    try {
      await adminCall("POST", `${TEAM_PATH}/collectors/move`,
                      { email: sel.dataset.tmove, hospital_id: sel.value });
      await reloadTeam();
      teamSay(`${sel.dataset.tmove} now works at ${to}.`);
    } catch (err) { sel.value = ""; window.alert(`Not moved: ${err.message}`); }
  });
}
wireTeam($("people"));
wireTeam($("team"));
wireTeamMove($("people"));
wireTeamMove($("team"));

$("peopleForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const email = $("pEmail").value.trim();
  if (!email) return;
  try {
    const role = $("pRole").value;
    const body = { email, role };
    if (role === "collector") {
      // 30 Nov 2026: a data collector is given a hospital (team.py finds its place).
      if (!$("pHospital").value) { $("peopleMsg").textContent = "Pick the collector's hospital first."; return; }
      const r = await adminCall("POST", `${TEAM_PATH}/collectors`,
                                { email, hospital_id: $("pHospital").value });
      $("pEmail").value = "";
      PEOPLE_TAB = "collector";
      await loadPeople();
      teamSay(r.invited ? `Added ${r.email}. An invitation email was sent.`
        : `Added ${r.email}. No invitation email was sent (${r.invite_error || "mail is not set up"}): send them ${r.link} yourself.`);
      return;
    }
    const r = await adminCall("POST", "/api/v2/admin/people", body);
    $("peopleMsg").textContent = r.invited ? `Invitation sent to ${r.email}.`
      : `${r.email} can now sign in at ${r.link} - send them this link yourself; `
        + `no invitation email was sent (${r.invite_error || "mail is not set up"}).`;
    if (r.db_login) showDbLogin(r.email, r.db_login);
    else if (r.db_login_error) $("peopleMsg").textContent += ` (No database login: ${r.db_login_error})`;
    $("pEmail").value = "";
    loadPeople();
  } catch (err) { $("peopleMsg").textContent = `Not done: ${err.message}`; }
});

/* The password is shown here once and never again: the server keeps no copy. */
function showDbLogin(email, login) {
  $("peopleMsg").innerHTML = `Database login for <b>${esc(email)}</b>: user `
    + `<code>${esc(login.db_user)}</code>, password <code>${esc(login.password)}</code>. `
    + `Send it to them privately now; it is not shown again. They open the database `
    + `viewer (/db/) signed in with Google, then use this login.`;
}

$("people").addEventListener("change", async (e) => {
  const sel = e.target.closest("[data-watchsel]");
  if (!sel || !sel.value) return;
  try {
    await adminCall("POST", "/api/v2/admin/people/watch",
                    { email: sel.dataset.watchsel, hospital_id: sel.value });
  } catch (err) { window.alert(`Not done: ${err.message}`); }
  loadPeople();
});
$("people").addEventListener("click", async (e) => {
  const w = e.target.closest("[data-unwatch]");
  if (w) {
    if (!window.confirm(`${w.dataset.unwatch} stops looking after ${w.dataset.hospital}?`)) return;
    try {
      await adminCall("POST", "/api/v2/admin/people/watch",
                      { email: w.dataset.unwatch, hospital_id: w.dataset.hospital, remove: true });
    } catch (err) { window.alert(`Not done: ${err.message}`); }
    loadPeople();
    return;
  }
  const dt = e.target.closest("[data-detail]");
  if (dt) {
    const what = dt.dataset.detail === "official_name" ? "Official name" : "ID (like DC-07)";
    const value = window.prompt(`${what} for ${dt.dataset.who} (empty to clear):`,
                                dt.dataset.current || "");
    if (value === null) return;
    try {
      await adminCall("POST", "/api/v2/admin/people/details",
                      { email: dt.dataset.who, [dt.dataset.detail]: value });
    } catch (err) { window.alert(`Not saved: ${err.message}`); }
    loadPeople();
    return;
  }
  const ph = e.target.closest("[data-phone]");
  if (ph) {
    const phone = window.prompt(`Phone number for ${ph.dataset.phone} (empty to clear):`,
                                ph.dataset.current || "");
    if (phone === null) return;
    try { await adminCall("POST", "/api/v2/admin/people/phone", { email: ph.dataset.phone, phone }); }
    catch (err) { window.alert(`Not saved: ${err.message}`); }
    loadPeople();
    return;
  }
  const k = e.target.closest("[data-dblogin]");
  if (k) {
    const who = k.dataset.dblogin;
    if (!window.confirm(`Set a new database password for ${who}? Any old one stops working.`)) return;
    try { showDbLogin(who, await adminCall("POST", "/api/v2/admin/people/db-login", { email: who })); }
    catch (err) { window.alert(`Not done: ${err.message}`); }
    loadPeople();
    return;
  }
  const b = e.target.closest("[data-remove]");
  if (!b) return;
  if (!window.confirm(`Remove ${b.dataset.remove}? Their access ends now, on every device.`)) return;
  try { await adminCall("POST", "/api/v2/admin/people/remove", { email: b.dataset.remove }); }
  catch (err) { window.alert(`Not done: ${err.message}`); }
  loadPeople();
});

/* ============================================================
   Download in batches (bulk.py): a selection, and the next files of
   it this person does not have yet, one ZIP at a time.
   ============================================================ */
let BULK = null;            // last /bulk/preview answer
let BULK_DOCTORS = null;    // null: every doctor; else the chosen ids
let bulkSeq = 0;
let bulkTimer = 0;

const size = (b) => {
  const n = Number(b || 0);
  if (n >= 1e9) return `${(n / 1e9).toFixed(1)} GB`;
  if (n >= 1e6) return `${Math.round(n / 1e6)} MB`;
  return `${Math.max(1, Math.round(n / 1e3))} KB`;
};
const shortDay = (iso) => {
  const d = new Date(`${iso}T00:00:00`);
  return isNaN(d) ? iso : d.toLocaleDateString([], { day: "numeric", month: "short" });
};

async function bulkCall(method, path, params, body) {
  const query = new URLSearchParams();
  Object.entries(params || {}).forEach(([k, v]) => {
    if (Array.isArray(v)) v.forEach((x) => query.append(k, x));
    else if (v !== "" && v != null) query.append(k, v);
  });
  const response = await fetch(`/api/v2/dashboard/bulk${path}${method === "GET" ? `?${query}` : ""}`, {
    method, headers: { ...portalHeaders(), "Content-Type": "application/json" },
    body: body ? JSON.stringify(body) : undefined });
  if (response.status === 401) { window.location.href = "/auth/login?next=/dashboard"; throw new Error("Signed out."); }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.detail || `Server error ${response.status}`);
  return data;
}

function bulkSelection() {
  return { hospital_id: $("bClinic").value, from: $("bFrom").value, to: $("bTo").value,
           doctor: BULK_DOCTORS || [], size: $("bSize").value || 200,
           lab_only: $("bLabOnly").checked ? "true" : "" };
}

/* 058: which of a recording's files each batch carries. */
function bulkContents() {
  return Array.from(document.querySelectorAll('input[name="bContent"]:checked')).map((x) => x.value);
}

function bulkSoon(ms) { clearTimeout(bulkTimer); bulkTimer = setTimeout(loadBulk, ms || 250); }

async function loadBulk() {
  if (!PORTAL) return;
  const seq = ++bulkSeq;
  try {
    const d = await bulkCall("GET", "/preview", bulkSelection());
    if (seq !== bulkSeq) return;
    BULK = d;
    drawBulk(d);
  } catch (err) {
    if (seq !== bulkSeq) return;
    $("bSummary").innerHTML = empty("Could not load this selection", err.message);
    $("bGo").disabled = true;
  }
  loadBatches();
  loadJobs();
}

function drawBulk(d) {
  const lim = d.limits;
  // The batch sizes this person may ask for, keeping their choice.
  const chosen = Number($("bSize").value) || Math.min(200, lim.batch_max);
  $("bSize").innerHTML = lim.sizes.map((s) =>
    `<option value="${s}"${s === chosen ? " selected" : ""}>${num(s)}</option>`).join("");
  if (!lim.sizes.includes(chosen)) $("bSize").value = String(lim.sizes[lim.sizes.length - 1]);

  // Doctors, with what each has and what this person already took.
  const all = BULK_DOCTORS === null;
  $("bAll").setAttribute("aria-pressed", String(all));
  $("bDoctors").innerHTML = d.doctors.length ? d.doctors.map((x) => {
    const on = all || BULK_DOCTORS.includes(x.doctor_id);
    return `<button type="button" class="chip" data-doc="${esc(x.doctor_id)}" aria-pressed="${on}"`
      + ` title="${esc(`${x.downloaded} of ${x.files} already downloaded by you`)}">`
      + `${esc(x.doctor_id)} · <b>${num(x.files)}</b>`
      + (x.downloaded ? ` <span class="hint">(${num(x.downloaded)} yours)</span>` : "") + `</button>`;
  }).join("") : `<span class="hint">No downloadable recordings for these days.</span>`;

  const pct = d.total ? Math.round((d.downloaded / d.total) * 100) : 0;
  $("bSummary").innerHTML = d.total ? `<div class="bnums">`
      + `<div><b>${num(d.total)}</b><small>files in this selection · ${size(d.bytes_total)}</small></div>`
      + `<div class="good"><b>${num(d.downloaded)}</b><small>already downloaded by you</small></div>`
      + `<div class="info"><b>${num(d.remaining)}</b><small>left · about ${size(d.bytes_remaining)}</small></div>`
      + (d.lab_finished != null ? `<div><b>${num(d.lab_finished)}</b><small>with transcript + NER from the lab</small></div>`
        + `<div><b>${num(d.with_prescription)}</b><small>with CMED's prescription</small></div>` : "")
      + `</div><div class="meter" title="${pct}% downloaded"><i data-pct="${pct}"></i></div>`
      + `<div class="bdays">${d.days.map((y) => `<span>${esc(shortDay(y.date))}: <b>${num(y.files)}</b>`
        + (y.downloaded ? ` <span class="hint">(${num(y.downloaded)} yours)</span>` : "") + `</span>`).join("")}</div>`
    : empty("Nothing to download here", "Only recordings CMED confirmed and copied to the cloud can be downloaded.");
  // Set from script: the page policy allows no inline style.
  $("bSummary").querySelectorAll(".meter i").forEach((bar) => { bar.style.width = `${bar.dataset.pct}%`; });

  // The button says exactly which files come next, or why none can.
  const go = $("bGo");
  const w = lim.window || { open: true };
  let reason = "";
  if (d.running) reason = `Batch ${d.running.batch_no} is downloading: ${num(d.running.files_done)} of ${num(d.running.files)} files so far.`;
  else if (!w.open) reason = `Batch downloads for researchers open at ${w.hours.split("-")[0]} (in ${Math.floor(w.opens_in_minutes / 60)} h ${w.opens_in_minutes % 60} min) and close at ${w.hours.split("-")[1]}, clinic time.`;
  else if (!d.total) reason = "";
  else if (!d.remaining) reason = `You have all ${num(d.total)} files of this selection.`;
  else if (lim.left_today === 0) reason = `You have taken today's ${num(lim.daily_files)} files.`
    + (lim.frees_at ? ` More from ${when(lim.frees_at)}.` : "");
  else if (!bulkContents().length) reason = "Tick at least one kind of file.";
  go.disabled = !!reason || !d.next;
  go.textContent = d.next
    ? `Download batch ${d.next.batch_no} · recordings ${num(d.next.first_no)}–${num(d.next.last_no)} of ${num(d.total)}`
      + (bulkContents().includes("audio") ? ` · about ${size(d.next.bytes)}` : "")
    : "Download next batch";
  $("bMsg").textContent = reason;
  // 2 Jan 2027: no daily limit for anyone; researchers keep the download hours.
  $("bulkHint").textContent = lim.window && lim.window.hours
    ? `No daily limit · downloads run ${lim.window.hours}, clinic time`
    : "No daily limit, any time";

  // The folder download: everything left, in one go, resumable.
  const f = $("bFolder");
  f.hidden = !FOLDER_OK;
  f.disabled = !d.remaining || !bulkContents().length || (lim.left_today === 0);
  f.textContent = d.remaining
    ? `Download all ${num(d.remaining)} left into a folder` + (bulkContents().includes("audio") ? ` · about ${size(d.bytes_remaining)}` : "")
    : "Download all left into a folder";
  $("bFolderNote").textContent = FOLDER_OK
    ? "Resumable: pause any time; a lost network or a closed browser continues from the last byte."
    : "To download everything into a folder, resumable, open the dashboard in Chrome or Edge.";
}

$("bDoctors").addEventListener("click", (e) => {
  const b = e.target.closest("[data-doc]");
  if (!b || !BULK) return;
  const ids = BULK.doctors.map((x) => x.doctor_id);
  let picked = BULK_DOCTORS === null ? ids.slice() : BULK_DOCTORS.slice();
  picked = picked.includes(b.dataset.doc) ? picked.filter((x) => x !== b.dataset.doc) : picked.concat(b.dataset.doc);
  BULK_DOCTORS = picked.length === ids.length || !picked.length ? null : picked;
  bulkSoon(0);
});
$("bAll").addEventListener("click", () => { BULK_DOCTORS = null; bulkSoon(0); });
["bClinic", "bFrom", "bTo"].forEach((id) => $(id).addEventListener("change", () => {
  BULK_DOCTORS = null;           // another selection: its own doctors
  bulkSoon(0);
}));
$("bSize").addEventListener("change", () => bulkSoon(0));
$("bLabOnly").addEventListener("change", () => bulkSoon(0));
$("bContents").addEventListener("change", (e) => { if (e.target.name === "bContent" && BULK) drawBulk(BULK); });

$("bGo").addEventListener("click", async () => {
  const go = $("bGo");
  go.disabled = true;
  $("bMsg").textContent = "Preparing the batch…";
  try {
    const s = bulkSelection();
    const batch = await bulkCall("POST", "/batches", null, {
      hospital_id: s.hospital_id || null, from: s.from, to: s.to,
      doctors: BULK_DOCTORS, size: Number(s.size),
      contents: bulkContents(), lab_only: $("bLabOnly").checked });
    startZip(batch);
  } catch (err) {
    $("bMsg").textContent = `Not started: ${err.message}`;
    bulkSoon(1500);
  }
});

/* 2 Jan 2027: exactly the recordings of a list (the IDs pasted from a
   spreadsheet), the next of them this person does not have yet. */
function listedIds() {
  return Array.from(new Set($("bList").value.toUpperCase().match(/\b[0-9A-HJKMNP-TV-Z]{26}\b/g) || []));
}
$("bList").addEventListener("input", () => {
  const n = listedIds().length;
  $("bListGo").disabled = !n;
  $("bListMsg").textContent = n ? `${num(n)} recordings in the list.` : "No recording ID found in this text.";
});
$("bListGo").addEventListener("click", async () => {
  const go = $("bListGo"), ids = listedIds();
  go.disabled = true;
  $("bListMsg").textContent = "Preparing the ZIP…";
  try {
    const batch = await bulkCall("POST", "/batches", null, {
      recordings: ids, size: Number($("bSize").value) || 50, contents: bulkContents() });
    const missing = (batch.not_available || []).length;
    await startZip(batch);
    $("bListMsg").textContent = `Recordings ${num(batch.first_no)}–${num(batch.last_no)} of ${num(batch.selection_total)}, about ${size(batch.bytes_estimate)}.`
      + (missing ? ` ${num(missing)} of the list cannot be downloaded.` : "")
      + " When it has finished, press again for the next ones.";
  } catch (err) { $("bListMsg").textContent = `Not started: ${err.message}`; }
  go.disabled = false;
});

/* The browser saves the ZIP itself; this page only watches the batch. Asked
   first whether it may start, so a refusal is said here, not on a bare page. */
async function startZip(batch) {
  try {
    const ok = await bulkCall("GET", `/batches/${encodeURIComponent(batch.id)}/check`, {});
    if (!ok.ok) { $("bMsg").textContent = `Not started: ${ok.detail}`; bulkSoon(1500); return; }
  } catch (err) { $("bMsg").textContent = `Not started: ${err.message}`; return; }
  const a = document.createElement("a");
  a.href = `/api/v2/dashboard/bulk/batches/${encodeURIComponent(batch.id)}/zip`;
  a.download = "";
  a.rel = "noopener";
  document.body.appendChild(a);
  a.click();
  a.remove();
  $("bMsg").textContent = (batch.batch_no
    ? `Batch ${batch.batch_no} (files ${num(batch.first_no)}–${num(batch.last_no)}) is downloading. `
    : "The batch is downloading again. ")
    + "Your browser shows its progress; the next batch can start when it finishes.";
  setTimeout(loadBulk, 2000);
}

async function loadBatches() {
  try {
    const { batches } = await bulkCall("GET", "/batches", { everyone: $("bEveryone").checked ? 1 : "" });
    drawBatches(batches || []);
    clearTimeout(window._bpoll);
    if (batches.some((b) => b.outcome === "started")) window._bpoll = setTimeout(loadBulk, 5000);
  } catch (err) {
    $("bBatches").innerHTML = empty("Could not load batches", err.message);
  }
}

function batchStatus(b) {
  if (b.outcome === "started") return tag("info", `Downloading ${num(b.files_done)}/${num(b.files)}`);
  if (b.outcome === "completed") {
    return tag("good", "Done", `${b.files_done} files arrived whole`)
      + (b.files_failed ? " " + tag("warn", `${b.files_failed} failed`, "These come again in your next batch.") : "");
  }
  if (b.outcome === "failed") return tag("bad", "Stopped", b.reason || "");
  return tag("quiet", "Not started");
}

function drawBatches(list) {
  if (!list.length) {
    $("bBatches").innerHTML = empty("No batches yet", "Choose a selection above and download its first batch.", true);
    return;
  }
  const everyone = $("bEveryone").checked;
  $("bBatches").innerHTML = `<table><thead><tr><th>Batch</th>${everyone ? "<th>Who</th>" : ""}`
    + `<th>Selection</th><th class="num">Files</th><th>Started</th>`
    + `<th>Status</th><th></th></tr></thead><tbody>`
    + list.map((b) => {
      const docs = b.doctors ? (b.doctors.length > 3 ? `${b.doctors.length} doctors` : b.doctors.join(", ")) : "all doctors";
      const days = b.from === b.to ? shortDay(b.from) : `${shortDay(b.from)} – ${shortDay(b.to)}`;
      const what = (b.contents || ["audio"]).map((c) => CONTENT_NAMES[c] || c).join(" · ")
        + (b.lab_only ? " · lab finished only" : "");
      const mine = !PORTAL || b.email === PORTAL.email;
      const again = !mine || b.outcome === "started" ? ""
        : `<button type="button" class="chip" data-again="${b.id}">${b.outcome === "completed" ? "Download again" : "Try again"}</button>`;
      return `<tr class="${b.outcome === "failed" ? "row-bad" : ""}">`
        + td("Batch", `<b>${num(b.batch_no)}</b><span class="sub2">files ${num(b.first_no)}–${num(b.last_no)} of ${num(b.selection_total)}</span>`)
        + (everyone ? td("Who", esc(b.email)) : "")
        + td("Selection", `${esc(clinicName(b.hospital_id) || "All clinics")}<span class="sub2">${esc(days)} · ${esc(docs)}</span>`
          + `<span class="sub2">${esc(what)}</span>`, "wrap")
        + td("Files", `${num(b.files)}<span class="sub2">${size(b.bytes_sent || b.bytes_estimate)}</span>`, "num")
        + td("Started", esc(when(b.started_at || b.created_at)))
        + td("Status", `<span class="tags">${batchStatus(b)}</span>`)
        + td("", again)
        + `</tr>`;
    }).join("") + `</tbody></table>`;
}

$("bBatches").addEventListener("click", (e) => {
  const b = e.target.closest("[data-again]");
  if (!b) return;
  b.disabled = true;
  startZip({ id: b.dataset.again }).finally(() => { b.disabled = false; });
});
$("bEveryone").addEventListener("change", loadBatches);

/* ============================================================
   2 Jan 2027: download into a folder (bulk_jobs.py). Every file of the
   selection this person does not have yet - no batch size, no daily limit -
   fetched in pieces straight into a folder they chose. A pause, a lost
   network or a closed browser continues from the last byte written; each
   file counts only once its SHA-256 is the fingerprint kept at archiving.
   Chrome and Edge (the File System Access API); other browsers keep the ZIPs.
   ============================================================ */
const FOLDER_OK = typeof window.showDirectoryPicker === "function";
const BJ_PIECE = 16 * 1024 * 1024;          // at most what one answer carries (PIECE_MAX)
const BJ_AT_ONCE = 2;                        // files at a time
const BJ_WAIT = [10, 30, 120, 300, 600];     // seconds before the 2nd, 3rd, ... try
let BJ = null;                               // the download running in this page
let BJ_JOBS = [];

/* SHA-256 fed piece by piece, so a file of any size is checked without
   holding it in memory (crypto.subtle only takes the whole file at once). */
const SHA_K = new Uint32Array([
  0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
  0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
  0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
  0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
  0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
  0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
  0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
  0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2]);
class Sha256 {
  constructor() {
    this.h = new Uint32Array([0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
                              0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19]);
    this.buf = new Uint8Array(64); this.n = 0; this.len = 0; this.w = new Uint32Array(64);
  }
  update(data) {
    let i = 0;
    this.len += data.length;
    if (this.n) {
      const take = Math.min(64 - this.n, data.length);
      this.buf.set(data.subarray(0, take), this.n);
      this.n += take; i = take;
      if (this.n === 64) { this.block(this.buf, 0); this.n = 0; }
    }
    for (; i + 64 <= data.length; i += 64) this.block(data, i);
    if (i < data.length) { this.buf.set(data.subarray(i), 0); this.n = data.length - i; }
  }
  block(d, o) {
    const w = this.w, h = this.h;
    for (let t = 0; t < 16; t++) {
      const j = o + 4 * t;
      w[t] = (d[j] << 24) | (d[j + 1] << 16) | (d[j + 2] << 8) | d[j + 3];
    }
    for (let t = 16; t < 64; t++) {
      const x = w[t - 15], y = w[t - 2];
      const s0 = ((x >>> 7) | (x << 25)) ^ ((x >>> 18) | (x << 14)) ^ (x >>> 3);
      const s1 = ((y >>> 17) | (y << 15)) ^ ((y >>> 19) | (y << 13)) ^ (y >>> 10);
      w[t] = (w[t - 16] + s0 + w[t - 7] + s1) | 0;
    }
    let a = h[0], b = h[1], c = h[2], e4 = h[3], e = h[4], f = h[5], g = h[6], k = h[7];
    for (let t = 0; t < 64; t++) {
      const S1 = ((e >>> 6) | (e << 26)) ^ ((e >>> 11) | (e << 21)) ^ ((e >>> 25) | (e << 7));
      const t1 = (k + S1 + ((e & f) ^ (~e & g)) + SHA_K[t] + w[t]) | 0;
      const S0 = ((a >>> 2) | (a << 30)) ^ ((a >>> 13) | (a << 19)) ^ ((a >>> 22) | (a << 10));
      const t2 = (S0 + ((a & b) ^ (a & c) ^ (b & c))) | 0;
      k = g; g = f; f = e; e = (e4 + t1) | 0; e4 = c; c = b; b = a; a = (t1 + t2) | 0;
    }
    h[0] += a; h[1] += b; h[2] += c; h[3] += e4; h[4] += e; h[5] += f; h[6] += g; h[7] += k;
  }
  hex() {
    const bits = this.len * 8;
    const padLen = this.n < 56 ? 56 - this.n : 120 - this.n;
    const pad = new Uint8Array(padLen + 8);
    pad[0] = 0x80;
    const hi = Math.floor(bits / 4294967296), lo = bits >>> 0;
    [hi >>> 24, hi >>> 16, hi >>> 8, hi, lo >>> 24, lo >>> 16, lo >>> 8, lo].forEach((v, i) => { pad[padLen + i] = v & 255; });
    this.update(pad);
    return Array.from(this.h, (v) => v.toString(16).padStart(8, "0")).join("");
  }
}

/* Where each download's folder is kept, so Continue finds it after a reload. */
function bjStore(mode, use) {
  return new Promise((ok, no) => {
    const open = indexedDB.open("aimscribe-downloads", 1);
    open.onupgradeneeded = () => open.result.createObjectStore("folders");
    open.onerror = () => no(open.error);
    open.onsuccess = () => {
      const db = open.result;
      const tx = db.transaction("folders", mode);
      const req = use(tx.objectStore("folders"));
      tx.oncomplete = () => { db.close(); ok(req ? req.result : undefined); };
      tx.onerror = () => { db.close(); no(tx.error); };
    };
  });
}
const bjKeepFolder = (id, dir) => bjStore("readwrite", (s) => s.put(dir, `job-${id}`)).catch(() => {});
const bjFolderOf = (id) => bjStore("readonly", (s) => s.get(`job-${id}`)).catch(() => null);

class BjStop extends Error {
  constructor(kind, message, extra) { super(message || kind); this.kind = kind; this.extra = extra || {}; }
}

async function bjPost(path, body) {
  const r = await fetch(`/api/v2/dashboard/bulk${path}`, {
    method: "POST", headers: { ...portalHeaders(), "Content-Type": "application/json" },
    body: JSON.stringify(body || {}), cache: "no-store" });
  const data = await r.json().catch(() => ({}));
  if (r.status === 401) throw new BjStop("signedout", "You are signed out. Sign in again, then press Continue.");
  if (r.status === 410) throw new BjStop("gone", data.detail || "no longer part of this download");
  if (!r.ok) throw new BjStop(r.status >= 500 || r.status === 429 ? "retry" : "refused",
                              data.detail || `Server error ${r.status}`);
  return data;
}

async function bjHttp(r) {
  const data = await r.json().catch(() => ({}));
  const said = data.detail || `the server answered ${r.status}`;
  if (r.status === 401) return new BjStop("signedout", "You are signed out. Sign in again, then press Continue.");
  if (r.status === 423) return new BjStop("hours", said, data.window || {});
  if (r.status === 429) return new BjStop("busy", said);
  if (r.status === 410) return new BjStop("gone", said);
  if (r.status === 403 || r.status === 404) return new BjStop("refused", said);
  return new BjStop("retry", said);
}

function bjNet(err) {
  if (err instanceof BjStop) return err;
  if (err && err.name === "AbortError") return new BjStop("paused");
  if (!navigator.onLine) return new BjStop("offline");
  return new BjStop("retry", `the connection broke (${err && err.message ? err.message : "network"})`);
}

async function bjFile(dir, path, create) {
  const parts = path.split("/");
  let d = dir;
  for (const p of parts.slice(0, -1)) d = await d.getDirectoryHandle(p, { create });
  return d.getFileHandle(parts[parts.length - 1], { create });
}

async function bjEmpty(fh) {
  const w = await fh.createWritable({ keepExistingData: false });
  await w.close();
}

async function bjSum(fh) {
  const sha = new Sha256();
  const reader = (await fh.getFile()).stream().getReader();
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    sha.update(value);
  }
  return sha.hex();
}

/* One file: from the byte already in the folder to its end, then its check. */
async function bjOne(run, it) {
  const fh = await bjFile(run.dir, it.path, true);
  let have = (await fh.getFile()).size;
  if (it.k !== "audio" && have) { await bjEmpty(fh); have = 0; }   // a few KB: whole again
  const url = `/api/v2/dashboard/bulk/jobs/${run.id}/files/${it.p}/${it.k}`;
  let total = null;
  it.have = have;
  for (;;) {
    if (run.state !== "running") throw new BjStop("paused");
    const ctl = new AbortController();
    it.ctl = ctl;
    let r;
    try {
      r = await fetch(url, { headers: { Range: `bytes=${have}-${have + BJ_PIECE - 1}` },
                             signal: ctl.signal, cache: "no-store", credentials: "same-origin" });
    } catch (err) { throw bjNet(err); }
    if (r.status === 416) {
      total = Number((r.headers.get("content-range") || "").split("/")[1]);
      if (total && total === have) break;                   // already whole in the folder
      await bjEmpty(fh); have = 0; it.have = 0;             // longer than the file: again
      continue;
    }
    if (r.status !== 206) throw await bjHttp(r);
    const m = /^bytes (\d+)-(\d+)\/(\d+)$/.exec(r.headers.get("content-range") || "");
    if (!m || Number(m[1]) !== have) throw new BjStop("retry", "the server answered another part of the file");
    total = Number(m[3]);
    it.total = total;
    const before = have;
    // Written into a copy the browser swaps in on close: closed after every
    // piece, and when a piece breaks off, so what arrived is kept.
    const w = await fh.createWritable({ keepExistingData: true });
    try {
      await w.seek(have);
      const reader = r.body.getReader();
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        await w.write(value);
        have += value.length;
        it.have = have;
        bjMoved(run, value.length);
      }
    } catch (err) {
      await w.close().catch(() => {});
      throw bjNet(err);
    }
    await w.close();
    if (have >= total) break;
    if (have === before) throw new BjStop("retry", "the server sent nothing");
  }
  it.checking = true;
  bjDraw();
  const sum = await bjSum(fh);
  it.checking = false;
  const ans = await bjPost(`/jobs/${run.id}/files/${it.p}/${it.k}/done`, { sha256: sum, bytes: have });
  if (ans.job) run.job = ans.job;
  if (!ans.ok) {
    await bjEmpty(fh).catch(() => {});
    throw new BjStop("mismatch", "the file written did not match its fingerprint", ans);
  }
  it.o = "sent";
  it.b = have;
}

function bjMoved(run, n) {
  const now = Date.now();
  run.samples.push([now, n]);
  while (run.samples.length && run.samples[0][0] < now - 15000) run.samples.shift();
  if (now - run.drawn > 700) bjDraw();
}

function bjNext(run) {
  const now = Date.now();
  return run.queue.find((it) => !run.busy.has(it) && (it.after || 0) <= now);
}

async function bjTrouble(run, it, err) {
  const e = bjNet(err);
  if (e.kind === "paused") return;
  if (e.kind === "offline") { bjHold(run, "offline"); return; }
  if (e.kind === "busy") { it.after = Date.now() + 5000; return; }
  if (e.kind === "signedout" || e.kind === "refused") { run.message = e.message; bjHold(run, "stopped"); return; }
  if (e.kind === "hours") {
    const mins = Number(e.extra.opens_in_minutes || 0);
    run.message = e.message;
    bjHold(run, "hours");
    clearTimeout(run.hoursTimer);
    run.hoursTimer = setTimeout(() => { if (BJ === run && run.state === "hours") bjGo(run); },
                                (mins * 60 + 30) * 1000);
    return;
  }
  let outcome = "waiting", attempts = (it.a || 0) + 1;
  if (e.kind === "mismatch") {
    outcome = e.extra.outcome; attempts = e.extra.attempts;   // counted by the server
  } else {
    try {
      const ans = await bjPost(`/jobs/${run.id}/files/${it.p}/${it.k}/failed`,
                               { error: e.message, gave_up: e.kind === "gone" });
      outcome = ans.outcome; attempts = ans.attempts || attempts;
    } catch (again) {
      it.after = Date.now() + 10000;        // not even the note arrived: the network
      return;
    }
  }
  it.a = attempts;
  it.e = e.message;
  if (outcome === "sent") { it.o = "sent"; bjDrop(run, it); return; }
  if (outcome === "failed") { it.o = "failed"; bjDrop(run, it); run.aside.push(it); return; }
  it.after = Date.now() + BJ_WAIT[Math.min(attempts, BJ_WAIT.length) - 1] * 1000;
}

function bjDrop(run, it) { run.queue = run.queue.filter((x) => x !== it); }

async function bjWorker(run) {
  while (BJ === run && run.state === "running") {
    const it = bjNext(run);
    if (!it) {
      if (!run.queue.length && !run.busy.size) { bjFinished(run); return; }
      await new Promise((ok) => setTimeout(ok, 1000));
      continue;
    }
    run.busy.add(it);
    try {
      await bjOne(run, it);
      bjDrop(run, it);
    } catch (err) {
      await bjTrouble(run, it, err);
    } finally {
      run.busy.delete(it);
      it.ctl = null;
      bjDraw();
    }
  }
}

function bjGo(run) {
  if (BJ !== run) return;
  run.state = "running";
  run.message = "";
  run.queue.forEach((it) => { if (it.after && it.after > Date.now() + 10000) it.after = 0; });
  for (let n = run.workers; n < BJ_AT_ONCE; n++) {
    run.workers += 1;
    bjWorker(run).finally(() => { run.workers -= 1; });
  }
  bjDraw();
}

function bjHold(run, state) {
  run.state = state;
  run.busy.forEach((it) => { if (it.ctl) it.ctl.abort(); });
  bjDraw();
}

function bjFinished(run) {
  if (run.state !== "running") return;
  run.state = run.aside.length ? "aside" : "done";
  bjDraw();
  bulkSoon(500);
  loadJobs();
}

async function bjStart(id, dir) {
  if (BJ) {                                  // one download writes at a time, never two
    const old = BJ;
    clearTimeout(old.hoursTimer);
    bjHold(old, "paused");
    BJ = null;
    for (let n = 0; n < 100 && old.busy.size; n++) await new Promise((ok) => setTimeout(ok, 100));
  }
  const d = await bulkCall("GET", `/jobs/${encodeURIComponent(id)}`, {});
  const items = d.items.map((x) => ({ ...x }));
  const run = {
    id, dir, job: d, items, state: "paused", message: "", workers: 0, samples: [], drawn: 0,
    giveUp: d.give_up_after || 5,
    busy: new Set(), hoursTimer: 0,
    queue: items.filter((x) => x.o === "waiting" && !x.gone),
    aside: items.filter((x) => x.o === "failed" || (x.gone && x.o !== "sent")),
  };
  run.aside.forEach((x) => { if (x.gone && !x.e) x.e = "no longer as it was when this download was made"; });
  BJ = run;
  bjGo(run);
}

/* ---- what the page shows ---- */
function bjNumbers(run) {
  const all = run.items.length;
  const sent = run.items.filter((x) => x.o === "sent").length;
  const doneBytes = run.items.reduce((s, x) => s + (x.o === "sent" ? Number(x.b || 0) : Number(x.have || 0)), 0);
  const totalBytes = run.items.reduce((s, x) => s + Number(x.b || x.total || x.est || 0), 0);
  const span = run.samples.length ? (Date.now() - run.samples[0][0]) / 1000 : 0;
  const speed = span > 2 ? run.samples.reduce((s, x) => s + x[1], 0) / span : 0;
  const left = Math.max(0, totalBytes - doneBytes);
  return { all, sent, doneBytes, totalBytes, speed, eta: speed > 0 ? left / speed : null };
}

function bjClock(seconds) {
  if (seconds == null || !isFinite(seconds)) return "–";
  const m = Math.round(seconds / 60);
  if (m < 1) return "under a minute";
  return m < 60 ? `${m} min` : `${Math.floor(m / 60)} h ${m % 60} min`;
}

const BJ_SAID = {
  running: ["info", "Downloading"], paused: ["quiet", "Paused"],
  offline: ["warn", "No network: continues by itself when it is back"],
  hours: ["warn", "Waiting for the download hours"], stopped: ["bad", "Stopped"],
  aside: ["warn", "Finished, some files set aside"], done: ["good", "All files are in the folder"],
};

function bjDraw() {
  const run = BJ;
  const box = $("bjNow");
  if (!box) return;
  if (run) run.drawn = Date.now();
  if (!run) { box.innerHTML = ""; $("bjControls").hidden = true; drawJobs(); return; }
  const n = bjNumbers(run);
  const pct = n.totalBytes ? Math.min(100, Math.round((n.doneBytes / n.totalBytes) * 100)) : 0;
  const said = BJ_SAID[run.state] || ["quiet", run.state];
  const now = Array.from(run.busy).map((it) => `<span>${esc(it.path.split("/").pop())}`
    + (it.checking ? " · checking" : it.total ? ` · ${Math.round((it.have / it.total) * 100)}%` : "") + `</span>`).join("");
  box.innerHTML = `<div class="bjhead">${tag(said[0], said[1])}`
      + `<span class="hint">${esc(clinicName(run.job.hospital_id) || run.job.hospital_id || "")} · `
      + `${esc(shortDay(run.job.from))}${run.job.to !== run.job.from ? ` – ${esc(shortDay(run.job.to))}` : ""}`
      + ` · into the folder “${esc(run.dir.name)}”</span></div>`
    + `<div class="bnums">`
    + `<div class="good"><b>${num(n.sent)}</b><small>of ${num(n.all)} files in the folder, checked</small></div>`
    + `<div><b>${size(n.doneBytes)}</b><small>of about ${size(n.totalBytes)}</small></div>`
    + `<div class="info"><b>${run.state === "running" && n.speed ? `${(n.speed / 1e6).toFixed(1)} MB/s` : "–"}</b><small>speed</small></div>`
    + `<div><b>${run.state === "running" ? esc(bjClock(n.eta)) : "–"}</b><small>time left, about</small></div>`
    + `<div class="${run.aside.length ? "bad" : ""}"><b>${num(run.aside.length)}</b><small>set aside after ${run.giveUp} tries</small></div>`
    + `</div><div class="meter" title="${pct}%"><i data-pct="${pct}"></i></div>`
    + (now ? `<div class="bdays">${now}</div>` : "")
    + (run.message ? `<p class="hint">${esc(run.message)}</p>` : "")
    + (run.state === "done" ? `<p class="hint">Every file passed its check against the fingerprint kept when it was archived.</p>` : "");
  box.querySelectorAll(".meter i").forEach((bar) => { bar.style.width = `${bar.dataset.pct}%`; });
  $("bjControls").hidden = false;
  const live = ["running", "offline", "hours"].includes(run.state);
  $("bjPause").hidden = !live;
  $("bjResume").hidden = live || run.state === "done" || (run.state === "aside" && !run.queue.length);
  $("bjRetry").hidden = !run.aside.length;
  $("bjRetry").textContent = run.aside.length === 1 ? "Try the set-aside file again"
    : `Try the ${num(run.aside.length)} set-aside files again`;
  $("bjStop").hidden = run.state === "done";
  $("bjAside").innerHTML = run.aside.length ? `<table><thead><tr><th>Set aside</th><th class="num">Tries</th><th>Last error</th></tr></thead><tbody>`
    + run.aside.slice(0, 50).map((it) => `<tr>${td("Set aside", esc(it.path), "wrap")}`
      + `${td("Tries", num(it.a), "num")}${td("Last error", esc(it.e || ""), "bjwhy")}</tr>`).join("")
    + `</tbody></table>` + (run.aside.length > 50 ? `<p class="hint">and ${num(run.aside.length - 50)} more</p>` : "") : "";
  drawJobs();
}

async function loadJobs() {
  if (!PORTAL || $("bjPanel").hidden) return;
  try {
    const d = await bulkCall("GET", "/jobs", {});
    BJ_JOBS = d.jobs || [];
  } catch (err) { BJ_JOBS = []; }
  drawJobs();
}

function drawJobs() {
  const list = BJ_JOBS.filter((j) => !BJ || j.id !== BJ.id);
  $("bjList").innerHTML = list.length ? `<table><thead><tr><th>Download</th><th class="num">Files</th><th>Made</th><th>Status</th><th></th></tr></thead><tbody>`
    + list.map((j) => {
      const f = j.files || {};
      const days = j.from === j.to ? shortDay(j.from) : `${shortDay(j.from)} – ${shortDay(j.to)}`;
      const status = j.outcome === "completed" ? tag("good", "Done")
        : f.failed ? tag("warn", `${num(f.failed)} set aside`) : tag("quiet", "Paused");
      const act = j.outcome === "started"
        ? `<button type="button" class="chip" data-job="${j.id}">Continue</button>` : "";
      return `<tr>${td("Download", `${esc(clinicName(j.hospital_id) || j.hospital_id)}<span class="sub2">${esc(days)}</span>`)}`
        + td("Files", `${num(f.sent)} of ${num(f.total)}`, "num")
        + td("Made", esc(when(j.created_at))) + td("Status", status) + td("", act) + `</tr>`;
    }).join("") + `</tbody></table>`
    : (BJ ? "" : empty("No folder downloads yet", FOLDER_OK
        ? "Choose a selection above, then Download all left into a folder."
        : "This browser cannot write into a folder. Open the dashboard in Chrome or Edge, or use the ZIP batches.", true));
}

/* The folder: picked first, while the click still counts as the person's. */
async function bjPick() {
  return window.showDirectoryPicker({ id: "aimscribe-downloads", mode: "readwrite", startIn: "downloads" });
}

async function bjAllowed(dir) {
  const opts = { mode: "readwrite" };
  if ((await dir.queryPermission(opts)) === "granted") return true;
  return (await dir.requestPermission(opts)) === "granted";
}

$("bFolder").addEventListener("click", async () => {
  const b = $("bFolder");
  if (!FOLDER_OK) return;
  let dir;
  try { dir = await bjPick(); } catch (err) { return; }     // the person closed the picker
  b.disabled = true;
  $("bMsg").textContent = "Listing the files…";
  try {
    const s = bulkSelection();
    const job = await bulkCall("POST", "/jobs", null, {
      hospital_id: s.hospital_id || null, from: s.from, to: s.to, doctors: BULK_DOCTORS,
      contents: bulkContents(), lab_only: $("bLabOnly").checked });
    await bjKeepFolder(job.id, dir);
    $("bMsg").textContent = job.added
      ? `${num(job.added)} recordings added to the download. Files already in the folder are checked, not downloaded again.`
      : "Nothing new: continuing the download already made for this selection.";
    await bjStart(job.id, dir);
    $("bjPanel").scrollIntoView({ behavior: "smooth", block: "start" });
  } catch (err) {
    $("bMsg").textContent = `Not started: ${err.message}`;
  } finally {
    b.disabled = false;
    loadJobs();
  }
});

$("bjList").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-job]");
  if (!b) return;
  const id = Number(b.dataset.job);
  let dir = await bjFolderOf(id);
  try {
    if (dir && !(await bjAllowed(dir))) dir = null;
    if (!dir) {
      $("bjHint").textContent = "Choose the folder this download was going into (files already there are checked and kept).";
      dir = await bjPick();
      await bjKeepFolder(id, dir);
    }
    $("bjHint").textContent = "";
    await bjStart(id, dir);
  } catch (err) {
    if (err && err.name !== "AbortError") $("bjHint").textContent = `Not continued: ${err.message}`;
  }
});

$("bjPause").addEventListener("click", () => { if (BJ) { clearTimeout(BJ.hoursTimer); bjHold(BJ, "paused"); } });
$("bjResume").addEventListener("click", async () => {
  if (!BJ) return;
  try { if (!(await bjAllowed(BJ.dir))) { $("bjHint").textContent = "The browser was not allowed to write in the folder."; return; } }
  catch (err) { $("bjHint").textContent = err.message; return; }
  bjGo(BJ);
});
$("bjRetry").addEventListener("click", async () => {
  if (!BJ) return;
  const run = BJ;
  try {
    await bjPost(`/jobs/${run.id}/retry`, {});
    bjHold(run, "paused");
    await bjStart(run.id, run.dir);
  } catch (err) { $("bjHint").textContent = `Not retried: ${err.message}`; }
});
$("bjStop").addEventListener("click", async () => {
  if (!BJ) return;
  if (!window.confirm("Stop this download? The files already in the folder stay there and count as downloaded.")) return;
  const run = BJ;
  bjHold(run, "stopped");
  try { await bjPost(`/jobs/${run.id}/stop`, {}); } catch (err) { /* shown by the list */ }
  BJ = null;
  bjDraw();
  loadJobs();
  bulkSoon(200);
});

window.addEventListener("offline", () => { if (BJ && BJ.state === "running") bjHold(BJ, "offline"); });
window.addEventListener("online", () => { if (BJ && BJ.state === "offline") bjGo(BJ); });
window.addEventListener("beforeunload", (e) => {
  if (BJ && BJ.state === "running") { e.preventDefault(); e.returnValue = ""; }
});

/* ============================================================
   One patient's history (18 Nov 2026): type the ID, see every visit.
   ============================================================ */
/* 19 Nov: every field is shown, filled or not, so a message CMED sent empty
   reads as empty instead of looking like data the page failed to show. */
const EMPTY = `<span class="hint">–</span>`;
function pText(label, value) {
  return value ? `<div class="prow"><span class="pl">${esc(label)}</span><span class="pv">${esc(value)}</span></div>` : "";
}
function pField(label, value) {
  const shown = value === null || value === undefined || value === "" ? EMPTY : esc(value);
  return `<div class="pf"><span class="pl">${esc(label)}</span><span class="pv">${shown}</span></div>`;
}
function pRow(label, value) {
  // A list joined on the server can start or end with an empty item ("; BP ...").
  const text = value ? String(value).replace(/^(\s*;\s*)+|(\s*;\s*)+$/g, "") : "";
  return `<div class="prow"><span class="pl">${esc(label)}</span><span class="pv">${text ? esc(text) : EMPTY}</span></div>`;
}
function pArrived(iso, ok) {
  if (!ok) return tag("warn", "not received");
  if (!iso) return tag("good", "received");
  return tag("good", `received ${String(iso).replace("T", " ").slice(0, 16)}`);
}
// What the page says when a message has not come, or came carrying nothing.
function pNote(received, filled, what) {
  if (!received) return `<p class="pnote hint">CMED has not sent the ${what} for this visit.</p>`;
  if (!filled) return `<p class="pnote empty">CMED sent the ${what} for this visit, but the message had nothing in it.</p>`;
  return "";
}
function demographicsBlock(v) {
  const d = v.demographics || {};
  // 2 Jan 2027: this visit's own sex, as CMED sent it, not the patient's latest.
  const fields = [["Sex", v.sex_sent || d.sex], ["Date of birth", d.date_of_birth], ["Age", d.age],
    ["Blood group", d.blood_group], ["Blood pressure", d.blood_pressure], ["Pulse", d.pulse],
    ["Temperature", d.temperature], ["Weight", d.weight], ["Height", d.height], ["SpO2", d.spo2]];
  const filled = fields.some(([, x]) => x);
  return `<div class="psec"><div class="psh"><h4>Demographics and vitals (API 2)</h4> ${pArrived(v.api2_received_at, v.api2_received)}</div>
    ${pNote(v.api2_received, filled, "demographics")}
    <div class="pgrid">${fields.map(([n, x]) => pField(n, x)).join("")}</div></div>`;
}
function prescriptionBlock(v) {
  const p = v.prescription || {};
  const meds = v.medicines || [];
  const medTable = meds.length
    ? `<div class="pscroll"><table class="pmeds"><thead><tr><th>Medicine</th><th>Strength</th><th>Dose</th><th>How often</th><th>When</th><th>For</th></tr></thead><tbody>`
      + meds.map((m) => `<tr><td>${esc([m.form, m.medicine].filter(Boolean).join(" "))}</td>`
        + `<td>${esc(m.strength || "")}</td><td>${esc(m.dose || "")}</td><td>${esc(m.frequency || "")}</td>`
        + `<td>${esc(m.timing || "")}</td><td>${esc(m.duration || "")}</td></tr>`).join("")
      + `</tbody></table></div>`
    : (p.medicines ? esc(p.medicines) : EMPTY);
  const before = [["Complaints", p.chief_complaints], ["Examination", p.examination],
    ["Diagnoses", p.diagnoses]];
  const after = [["Tests", p.investigations], ["Advice", p.advice], ["Follow-up", p.follow_up]];
  const filled = meds.length > 0 || !!p.medicines || [...before, ...after].some(([, x]) => x);
  return `<div class="psec"><div class="psh"><h4>Prescription (API 3)</h4> ${pArrived(v.api3_received_at, v.api3_received)}</div>
    ${pNote(v.api3_received, filled, "prescription")}
    <div class="pbody">
      ${before.map(([n, x]) => pRow(n, x)).join("")}
      <div class="prow"><span class="pl">Medicines</span><span class="pv">${medTable}</span></div>
      ${after.map(([n, x]) => pRow(n, x)).join("")}
      ${pText("Issued", p.issued_at)}
    </div></div>`;
}
function visitCard(v) {
  const recs = (v.recordings_detail || []).map((r) => {
    const base = `/api/v2/dashboard/recordings/${encodeURIComponent(r.session_id)}`;
    const record = ` <a class="copy dl" href="${esc(base)}/record">Record (JSON)</a>`;
    // 049: CMED staff the record only; a researcher their own hospitals only.
    const links = !(r.copied && r.confirmation === "confirmed" && PORTAL) ? ""
      : PORTAL.role === "cmed" ? record
      : PORTAL.role === "researcher" && !(PORTAL.download_hospitals || []).includes(r.hospital_id)
        ? ` <span class="hint">Not your hospital</span>`
      : ` <a class="copy dl" href="${esc(base)}/audio">Audio (WAV)</a>` + record;
    return `<div class="prec">${confirmTag(r.confirmation)} <span class="mono">${esc(r.session_id)}</span>`
      + ` <span class="hint">${esc(String(r.local_start || "").slice(0, 5))} · ${num(r.minutes || 0)} min</span>`
      // 9 Dec 2026: repeat recordings and usable minutes, as in Recordings.
      + (r.actual_patient === false ? ` ${tag("quiet", "Repeat", "This visit has a longer recording.")}` : "")
      + speechLine(r.speech) + usableLine(r.usable) + `${links}</div>`;
  }).join("");
  const visitDl = v.visit_id && !(PORTAL && PORTAL.role === "cmed")       // 049: no CSV
    ? `<button type="button" class="ghost small" data-pcsv="visits" data-visit="${esc(v.visit_id)}">This visit (CSV)</button>`
    : "";
  return `<section class="panel pvisit">
    <div class="head wrap"><h3>${esc(v.visit_date || "")} <span class="hint">${esc(v.start_time || "")}</span></h3>
      <span class="tags">${tag("quiet", v.visit_id || "no visit ID")} ${tag("quiet", v.doctor_id || "")}
        ${tag("quiet", v.clinic ? clinicName(v.clinic) : v.cmed_clinic_code || "")}</span>
      ${visitDl}</div>
    <div class="body">
      ${demographicsBlock(v)}
      ${prescriptionBlock(v)}
      <div class="psec pbody">
        <div class="prow"><span class="pl">Recordings</span><span class="pv">${recs || `<span class="hint">none</span>`}</span></div>
        ${pText("Archive folder", v.archive_folder)}
      </div>
    </div>
  </section>`;
}

// One CSV download, fetched so the admin key goes with it and a refusal is
// said on the page instead of replacing it.
async function downloadCsv(params, button, msg, path = "/api/v2/dashboard/clinical.csv") {
  const query = new URLSearchParams(Object.entries(params)
    .filter(([, v]) => v !== "" && v != null));
  msg.textContent = "Preparing...";
  button.disabled = true;
  try {
    const response = await fetch(`${path}?${query}`,
      { headers: portalHeaders() });
    if (!response.ok) {
      let detail = `Server error ${response.status}`;
      try { detail = (await response.json()).detail || detail; } catch { /* not JSON */ }
      throw new Error(detail);
    }
    const blob = await response.blob();
    const named = /filename="([^"]+)"/.exec(response.headers.get("Content-Disposition") || "");
    const link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = named ? named[1] : `${params.table}.csv`;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(link.href), 10000);
    msg.textContent = `Downloaded ${link.download}.`;
  } catch (err) {
    msg.textContent = `Not downloaded: ${err.message}`;
  } finally {
    button.disabled = false;
  }
}

// 2 Jan 2027: CMED sent one patient as female on one visit and male on another.
function sexCheckNote(c) {
  if (!c) return "";
  const days = c.visits.map((x) => x.visit_date || "an undated visit").join(", ");
  const other = c.visits[0].sex;
  return `<p class="pnote empty">Check this patient's sex: saved as ${esc(c.saved)}, but CMED sent `
    + `${esc(other)} for ${c.visits.length === 1 ? "the visit" : "the visits"} of ${esc(days)}. `
    + `Only CMED can say which is right.</p>`;
}

// The patient (and visit) on screen, for its download buttons.
let SHOWN_PATIENT = null;
async function loadPatient(ref, visit) {
  $("patientMsg").textContent = "Looking up…";
  $("patientOut").innerHTML = "";
  SHOWN_PATIENT = null;
  try {
    const d = await api(`/patient/${encodeURIComponent(ref)}`, visit ? { visit_id: visit } : {});
    if (!d.found) {
      $("patientMsg").textContent = ref === visit
        ? `No visit "${visit}" is held.`
        : `No patient or visit "${ref}" is held.`;
      return;
    }
    const pt = d.patient || {};
    if (d.visit_found === false) {
      $("patientMsg").textContent = `${pt.patient_id || ref} has no visit "${visit}". Clear the visit ID to see every visit.`;
      return;
    }
    SHOWN_PATIENT = { patient_id: pt.patient_id || ref, visit_id: visit || "" };
    $("patientMsg").textContent = visit
      ? `Visit ${visit} of ${pt.patient_id || ref}.`
      : `${d.visits.length} visit${d.visits.length === 1 ? "" : "s"}, newest first.`;
    const scope = visit ? "this visit" : "every visit of this patient";
    $("patientOut").innerHTML = `<section class="panel"><div class="head wrap"><h3>${esc(pt.patient_id || ref)}</h3>
      <span class="tags">${tag("quiet", pt.cmed_clinic_code || "")}${d.sex_check ? " " + tag("warn", "Check sex") : ""}</span></div>
      <div class="body">
        ${sexCheckNote(d.sex_check)}
        <div class="pgrid">
          ${pField("Sex", d.sex_check ? "to be checked" : pt.sex)}${pField("Date of birth", pt.date_of_birth)}${pField("Age", pt.age)}
          ${pField("Blood group", pt.blood_group)}${pField("Visits", String(pt.visits || d.visits.length))}
          ${pField("First visit", pt.first_visit)}${pField("Last visit", pt.last_visit)}
        </div>
        <div class="pfind pdl">
          <button type="button" class="primary" data-pcsv="visits">Download ${scope} (CSV)</button>
          <button type="button" class="ghost" data-pcsv="medicines">Medicines (CSV)</button>
          <span id="pcsvMsg" class="hint" role="status"></span>
        </div>
        <p class="hint">One row per visit: demographics, vitals and prescription side by side.
          The medicines file has one row per medicine.</p>
      </div></section>` + d.visits.map(visitCard).join("");
  } catch (err) {
    $("patientMsg").textContent = `Not shown: ${err.message}`;
  }
}
$("patientOut").addEventListener("click", (e) => {
  const b = e.target.closest("[data-pcsv]");
  if (!b || !SHOWN_PATIENT) return;
  const params = { table: b.dataset.pcsv, ...SHOWN_PATIENT };
  if (b.dataset.visit) params.visit_id = b.dataset.visit;      // a visit card's own button
  downloadCsv(params, b, $("pcsvMsg"));
});
// Patient ID, visit ID, or both. A visit ID alone finds its patient and shows
// that one consultation.
$("patientForm").addEventListener("submit", (e) => {
  e.preventDefault();
  const ref = $("patientRef").value.trim();
  const visit = $("visitRef").value.trim();
  if (!ref && !visit) {
    $("patientMsg").textContent = "Type a patient ID, a visit ID, or both.";
    return;
  }
  loadPatient(ref || visit, visit);
});

/* 19 Nov 2026: the demographics, prescriptions or medicines of every visit
   in the dates chosen, as a CSV. The server checks the dates and the role. */
function fillCsvClinics() {
  for (const id of ["csvClinic", "piecesClinic"]) {
    const sel = $(id);
    const chosen = sel.value;
    sel.innerHTML = `<option value="">All clinics</option>`
      + CLINICS.map((c) => `<option value="${esc(c.hospital_id)}">${esc(c.name || c.hospital_id)}</option>`).join("");
    sel.value = chosen;
  }
}
document.querySelectorAll("[data-csv]").forEach((b) => b.addEventListener("click", () => {
  const from = $("csvFrom").value, to = $("csvTo").value;
  if (from && to && from > to) {
    $("csvMsg").textContent = "From is after To.";
    return;
  }
  downloadCsv({ table: b.dataset.csv, from, to, hospital_id: $("csvClinic").value }, b, $("csvMsg"));
}));


/* ============================================================
   2 Dec 2026: the Data & Lab page (datalab.py) - each hospital and the lab,
   and every recording's steps with its exact archive folder.
   ============================================================ */
const CONTENT_NAMES = { audio: "audio", prescription: "prescription", transcript: "transcript", ner: "NER" };
const LAB_STEP = {
  finished: ["good", "Transcript + NER"], at_lab: ["info", "At the lab"], waiting: ["warn", "Waiting"],
  queued: ["warn", "Queued"], old: ["quiet", "Old · goes at night"], failed: ["bad", "Failed"],
  archiving: ["quiet", "Being archived"], not_confirmed: ["warn", "Not confirmed by CMED"],
  skipped: ["quiet", "Not sent: grade D or E, or 3 min or shorter"],
  approval: ["warn", "Waiting for the lab's approval"],
};
let LR_STATE = "all";
let LR_OFFSET = 0;
let LR_ROWS = [];
let lrSeq = 0;
let lrTimer = 0;

async function labCall(path, params) {
  const query = new URLSearchParams();
  Object.entries(params || {}).forEach(([k, v]) => { if (v !== "" && v != null) query.append(k, v); });
  const response = await fetch(`/api/v2/dashboard/lab${path}?${query}`, { headers: portalHeaders() });
  if (response.status === 401) { window.location.href = "/auth/login?next=/dashboard"; throw new Error("Signed out."); }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.detail || `Server error ${response.status}`);
  return data;
}

async function loadLab() {
  try {
    const d = await labCall("/summary", { hospital_id: $("bClinic").value });
    drawLab(d);
  } catch (err) {
    $("labCards").innerHTML = empty("Could not load the lab", err.message);
  }
}

function drawLab(d) {
  const cards = (d.hospitals || []).map((h) => {
    const atLab = h.at_lab || 0;
    const todayAll = (h.transcribed_today || 0) + atLab;
    const pct = todayAll ? Math.round(((h.transcribed_today || 0) / todayAll) * 100) : 0;
    const state = h.failed ? tag("bad", `${num(h.failed)} failed`)
      : atLab > 200 ? tag("warn", "Lab behind") : tag("good", "Lab keeping up");
    return `<article class="labcard"><div class="lc-head"><h4>${esc(clinicName(h.hospital_id) || h.hospital_id)}</h4>${state}</div>`
      + `<div class="nums">`
      + `<div><b>${num(h.archived_today)}</b><small>archived today</small></div>`
      + `<div class="good"><b>${num(h.transcribed_today)}</b><small>transcribed today</small></div>`
      + `<div class="warn"><b>${num(atLab)}</b><small>at the lab</small></div>`
      + `<div class="${h.failed ? "bad" : ""}"><b>${num(h.failed)}</b><small>failed</small></div>`
      + `</div><div class="lc-bar" title="${pct}% of today's work done"><i class="done" data-pct="${pct}"></i><i class="wait" data-pct="${100 - pct}"></i></div>`
      + `<div class="lc-foot">Not downloaded by you: <b>${num(h.not_downloaded_by_you)}</b> finished`
      + (h.old_waiting ? ` · older recordings waiting for night: <b>${num(h.old_waiting)}</b>` : "")
      + `</div></article>`;
  });
  $("labCards").innerHTML = cards.join("");
  $("labCards").querySelectorAll(".lc-bar i").forEach((bar) => { bar.style.width = `${bar.dataset.pct}%`; });
  $("labHint").textContent = d.you && d.you.hospitals ? `Your hospitals: ${d.you.hospitals.map((x) => clinicName(x) || x).join(", ")}` : "Admin: every hospital";
}

function lrSoon(ms) { clearTimeout(lrTimer); lrTimer = setTimeout(() => loadLabRecs(true), ms || 250); }

async function loadLabRecs(reset) {
  const seq = ++lrSeq;
  if (reset) { LR_OFFSET = 0; LR_ROWS = []; }
  $("lrMsg").textContent = "Loading…";
  try {
    const d = await labCall("/recordings", {
      hospital_id: $("bClinic").value, from: $("bFrom").value, to: $("bTo").value,
      state: LR_STATE, find: $("lrFind").value.trim(), limit: 100, offset: LR_OFFSET });
    if (seq !== lrSeq) return;
    LR_ROWS = LR_ROWS.concat(d.recordings || []);
    LR_OFFSET = LR_ROWS.length;
    drawLabRecs(d.total);
  } catch (err) {
    if (seq !== lrSeq) return;
    $("lrTable").innerHTML = empty("Could not load the recordings", err.message);
    $("lrMsg").textContent = "";
  }
}

function drawLabRecs(total) {
  if (!LR_ROWS.length) {
    $("lrTable").innerHTML = empty("No recordings here", "Change the clinic, the days or what to show.", true);
    $("lrMsg").textContent = "";
    $("lrMore").hidden = true;
    return;
  }
  $("lrTable").innerHTML = `<table><thead><tr><th>Visit</th><th>In the archive</th><th>Lab</th>`
    + `<th>You</th></tr></thead><tbody>`
    + LR_ROWS.map((r, i) => {
      const [tone, text] = LAB_STEP[r.lab] || ["quiet", r.lab];
      const archive = r.archived
        ? tag("good", "audio") + " " + (r.prescription ? tag("good", "prescription") : tag("warn", "no prescription yet"))
        : tag("quiet", r.confirmed ? "being archived" : "not archived yet");
      const result = r.transcript_chars != null
        ? `<span class="lr-sub">${num(r.transcript_chars)} characters, ${num(r.ner_entities || 0)} medical items</span>` : "";
      return `<tr class="${r.lab === "failed" ? "row-bad" : ""}">`
        + td("Visit", `<span class="mono lr-main">${esc(r.visit || r.session_id)}</span>`
          + `<span class="lr-sub">Doctor ${esc(r.doctor_id || "–")}, ${esc(shortDay(r.date))}${r.start ? " " + esc(r.start) : ""}</span>`, "wrap")
        + td("In the archive", `<span class="lr-files">${archive}</span>`)
        + td("Lab", tag(tone, text, r.done_at ? `Done ${when(r.done_at)}` : "") + result)
        + td("You", `<span class="lr-you">${r.downloaded_by_you ? tag("good", "downloaded") : tag("quiet", "not yet")}`
          + (r.folder ? `<button type="button" class="chip" data-copy="${i}" title="${esc(r.folder)}">Copy folder</button>` : "")
          + `</span>`)
        + `</tr>`;
    }).join("") + `</tbody></table>`;
  $("lrMsg").textContent = `${num(LR_ROWS.length)} of ${num(total)} shown`;
  $("lrMore").hidden = LR_ROWS.length >= total;
}

$("lrState").addEventListener("click", (e) => {
  const b = e.target.closest("[data-state]");
  if (!b) return;
  LR_STATE = b.dataset.state;
  $("lrState").querySelectorAll("[data-state]").forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
  lrSoon(0);
});
$("lrFind").addEventListener("input", () => lrSoon(400));
$("lrMore").addEventListener("click", () => loadLabRecs(false));
$("lrTable").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-copy]");
  if (!b) return;
  const r = LR_ROWS[Number(b.dataset.copy)];
  try {
    await navigator.clipboard.writeText(r.folder);
    b.textContent = "Copied";
  } catch {
    b.textContent = "Select it";
    window.prompt("The archive folder:", r.folder);
  }
  setTimeout(() => { b.textContent = "Copy folder"; }, 2000);
});
["bClinic", "bFrom", "bTo"].forEach((id) => $(id).addEventListener("change", () => {
  if (!$("labPanel").hidden) { loadLab(); lrSoon(0); }
}));

function startBulk() {
  $("bulkPanel").hidden = false;
  $("bjPanel").hidden = false;
  $("batchesPanel").hidden = false;
  $("navDownloads").hidden = false;
  $("bEveryoneLabel").hidden = PORTAL.role !== "admin";
  // 049: a researcher's batch is one of the hospitals assigned to them.
  const mine = PORTAL.role === "researcher" ? (PORTAL.download_hospitals || []) : null;
  const offered = mine ? CLINICS.filter((c) => mine.includes(c.hospital_id)) : CLINICS;
  $("bClinic").innerHTML = (mine ? (offered.length ? ""
      : `<option value="">No hospital assigned to you</option>`)
    : `<option value="">All clinics</option>`)
    + offered.map((c) => `<option value="${esc(c.hospital_id)}">${esc(c.name || c.hospital_id)}</option>`).join("");
  if (!mine || mine.includes($("clinic").value)) $("bClinic").value = $("clinic").value;
  $("bFrom").value = $("from").value;
  $("bTo").value = $("to").value;
  loadBulk();
  // 2 Dec 2026: the lab and each recording's files - admins and researchers.
  if (PORTAL.role === "admin" || PORTAL.role === "researcher") {
    $("labPanel").hidden = false;
    $("labRecsPanel").hidden = false;
    loadLab();
    loadLabRecs(true);
  }
}

async function start() {
  try { await whoAmI(); } catch { return; }
  $("from").value = daysAgo(6);
  $("to").value = today();
  markRanges();
  try {
    const { clinics, doctors } = await api("/clinics", {});
    CLINICS = clinics || [];
    DOCTORS = doctors || [];
    // The summary's hospital list was filled before the clinics arrived.
    if (PORTAL && PORTAL.role === "admin") loadWatch();
    // 30 Nov 2026: a data collector is offered their own hospital only - no
    // "All clinics" - and it is chosen from the start (the server already
    // gives them nothing else).
    const ownOnly = PORTAL && PORTAL.role === "collector" && CLINICS.length > 0;
    $("clinic").innerHTML = (ownOnly ? "" : `<option value="">All clinics</option>`)
      + CLINICS.map((c) => `<option value="${esc(c.hospital_id)}">`
        + `${esc(c.name || c.hospital_id)}</option>`).join("");
    if (ownOnly) $("clinic").value = CLINICS[0].hospital_id;
  } catch { /* refresh reports it */ }
  // A batch is audio: never for a data collector (036) or CMED staff (049).
  if (PORTAL && PORTAL.role !== "collector" && PORTAL.role !== "cmed") startBulk();
  // 18 Nov: a patient's clinical record - researchers and admins only.
  if (!PORTAL || PORTAL.role !== "collector") {
    $("navPatient").hidden = false;
    fillCsvClinics();
  }
  // A data collector views the event log but downloads nothing (036).
  // 049: nor CMED staff, who download the clinical record (JSON) only.
  if (PORTAL && (PORTAL.role === "collector" || PORTAL.role === "cmed")) {
    $("eventFiles").querySelectorAll("button").forEach((b) => { b.hidden = true; });
  }
  showView(location.hash.slice(1));
  await refresh();
}

start();

/* ============================================================
   036: data collectors. Their own shift page, and the admin's
   places and monthly shift log.
   ============================================================ */
async function collectorCall(method, path, body) {
  const response = await fetch(`/api/v2/dashboard/collector${path}`, {
    method, headers: { ...portalHeaders(), Accept: "application/json",
                       ...(body ? { "Content-Type": "application/json" } : {}) },
    body: body ? JSON.stringify(body) : undefined });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.detail || `Server error ${response.status}`);
  return data;
}

/* How an alert went out; 'held' = quiet hours, kept for the next summary (16 Nov). */
// 18 Nov: alerts about something that just happened (watchers.REAL_TIME_EVENTS):
// how long from the event to the message reaching them.
const REAL_TIME = ["jabra_unplugged", "jabra_back", "jabra_not_plugged", "recording_problem",
                   "recording_without_jabra", "stopped_unusually", "stopped_technical"];

function tookWords(n) {
  if (!n.delivered_at) return "";
  const from = REAL_TIME.includes(n.event) && n.happened_at ? n.happened_at : n.created_at;
  const s = Math.max(0, Math.round((Date.parse(n.delivered_at) - Date.parse(from)) / 1000));
  return s < 90 ? `${s} s` : `${Math.floor(s / 60)} min ${s % 60} s`;
}

function sentTag(n) {
  if (n.delivered) {
    const took = tookWords(n);
    return tag(took && /min/.test(took) && REAL_TIME.includes(n.event) ? "warn" : "good",
               (n.channel === "telegram" ? "Telegram" : "email") + (took ? ` · ${took}` : ""),
               took ? (REAL_TIME.includes(n.event) ? "From the event to the message reaching them"
                                                   : "From the alert to the message reaching them") : "");
  }
  if (n.channel === "held") return tag("quiet", "held (night)");
  // 17 Nov: no Telegram yet - sent, marked late, the moment they connect it.
  if (n.channel === "waiting") return tag("warn", "waiting for Telegram", n.error || "");
  return tag("warn", "not sent", n.error || "");
}

const EVENT_LABELS = {
  jabra_unplugged: "Jabra unplugged", jabra_back: "Jabra back", jabra_not_plugged: "Jabra not plugged in",
  recording_problem: "Recording problem", pc_silent: "PC not reporting",
  recording_finished: "Recording saved", shift_summary: "Shift summary",
  no_shift_started: "Nobody on shift", escalation: "Not yet seen",
  recording_without_jabra: "Recorded without the Jabra", send_failures: "Alerts not sent",
  recording_too_long: "Recording not stopped", handled: "Seen", daily_report: "Daily report",
  pc_not_on: "PC not on today", patients_not_recorded: "Patients not recorded",
  silent_recording: "Recording is silent",
  still_not_fixed: "Still not fixed", problem_fixed: "Fixed", repeated_stops: "Repeated stops",
  shift_report: "Shift summary", summary_csv: "Summary CSV", summary_xlsx: "Summary workbook",
  stopped_unusually: "Stopped unusually", stopped_technical: "Stopped: technical problem",
};

let tgWaiting = false;   // 037: Connect Telegram was pressed; watch for the link
let tgTimer = null;
let shiftSeq = 0;
async function loadShift() {
  const seq = ++shiftSeq;
  let me;
  try { me = await collectorCall("GET", "/me"); }
  catch (err) {
    $("shiftState").textContent = `Could not load your shift: ${err.message}`;
    return;
  }
  if (seq !== shiftSeq) return;
  const p = me.place || {};
  $("shiftPlace").textContent = `${p.name || ""} · morning ${(p.morning || []).join("–")}`
    + ` · evening ${(p.evening || []).join("–")} · ${(me.hospitals || []).map(clinicName).join(", ") || "no hospitals yet"}`;
  const on = me.shift;
  $("shiftState").textContent = on
    ? `On shift (${on.shift}) since ${dhaka(on.started_at)}.`
    : "You are not on shift.";
  $("shiftStart").hidden = !!on;
  $("shiftEnd").hidden = !on;
  const tg = me.telegram || {};
  myTelegram = tg;
  $("shiftHint").textContent = tg.linked
    ? "While you are on shift, Telegram alerts you at once when the Jabra is unplugged, a patient "
      + "is recorded without the Jabra, a recording has a problem or a PC stops reporting. "
      + "Recordings that finish normally are only shown on the dashboard."
    : (me.mail_ready
      ? "Connect Telegram below so alerts reach your phone at once. Until then they come by email."
      : "Connect Telegram below so alerts reach your phone at once. Until then every alert is "
        + "listed below as soon as it happens, so keep this page open during your shift.");
  $("tgState").innerHTML = !tg.ready
    ? tag("warn", "Telegram not set up yet") + ` <span class="hint">AIMS LAB is finishing it.</span>`
    : tg.linked
      ? tag("good", "Telegram connected")
        + ` <span class="hint">${tg.username ? "@" + esc(tg.username) + " · " : ""}since ${esc(dhaka(tg.linked_at))}</span>`
      : tag("bad", "Telegram not connected")
        + ` <span class="hint">Press Connect Telegram, then Start in Telegram.</span>`;
  $("tgLink").hidden = !tg.ready;
  $("tgLink").textContent = tg.linked ? "Connect again" : "Connect Telegram";
  $("tgTest").hidden = !tg.linked;
  if (tg.linked && tgWaiting) { tgWaiting = false; clearInterval(tgTimer); }
  showDetails(me);
  const mails = me.notifications || [];
  const unseen = mails.filter((n) => n.urgent && !n.seen_at).length;
  const badge = $("badge-shift");
  badge.textContent = unseen ? String(unseen) : "";
  badge.hidden = !unseen;
  $("myMails").innerHTML = !mails.length
    ? empty("No alerts yet", "They appear here, and on Telegram, while you are on shift.", true)
    : `<table><thead><tr><th>When</th><th>What</th><th>Hospital</th><th>Message</th>`
      + `<th>Sent</th><th></th></tr></thead><tbody>`
      + mails.map((n) => `<tr class="${n.urgent && !n.seen_at ? "row-bad" : ""}">`
        + td("When", esc(dhaka(n.happened_at || n.created_at)))
        + td("What", tag(n.urgent ? "bad" : "good", EVENT_LABELS[n.event] || human(n.event)))
        + td("Hospital", esc(n.hospital_id ? clinicName(n.hospital_id) : ""))
        + td("Message", esc(n.subject), "wrap")
        + td("Sent", sentTag(n))
        + td("", n.seen_at ? `<span class="hint">seen</span>`
          : `<button type="button" class="chip" data-seen="${esc(n.id)}">Mark seen</button>`)
        + `</tr>`).join("") + `</tbody></table>`;
}

$("shiftStart").addEventListener("click", async () => {
  if (myTelegram.ready && !myTelegram.linked && !window.confirm(
      "Your Telegram is not connected, so alerts will not reach your phone during this "
      + "shift. Press Cancel, then Connect Telegram (it takes a minute). Or press OK to "
      + "start anyway: alerts then wait and arrive, marked late, once you connect.")) return;
  $("shiftStart").disabled = true;
  try { await collectorCall("POST", "/shift/start"); }
  catch (err) { window.alert(`Not started: ${err.message}`); }
  $("shiftStart").disabled = false;
  loadShift();
});
$("shiftEnd").addEventListener("click", async () => {
  if (!window.confirm("End your shift now? A summary of the shift is emailed to you.")) return;
  $("shiftEnd").disabled = true;
  try { await collectorCall("POST", "/shift/end"); }
  catch (err) { window.alert(`Not ended: ${err.message}`); }
  $("shiftEnd").disabled = false;
  loadShift();
});
$("myMails").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-seen]");
  if (!b) return;
  b.disabled = true;
  try { await collectorCall("POST", `/notifications/${encodeURIComponent(b.dataset.seen)}/seen`); }
  catch (err) { window.alert(`Not marked: ${err.message}`); }
  loadShift();
});

/* Places (admins): which hospitals each place's collectors see. */
let PLACES = [];
async function loadPlaces() {
  try {
    const { places, hospitals, mail, telegram } = await adminCall("GET", "/api/v2/admin/places");
    $("tgAdminState").innerHTML = telegram && telegram.ready
      ? tag("good", "Telegram works") + ` <span class="hint">bot @${esc(telegram.bot)}</span>`
      : tag("bad", "Telegram not working") + ` <span class="hint">${esc((telegram && telegram.problem) || "")}</span>`;
    PLACES = places || [];
    $("placesHint").textContent = "A place is a group of hospitals. Its data collectors see only these hospitals.";
    $("mailState").innerHTML = mail && mail.ready
      ? tag("good", "Email works") + ` <span class="hint">sent as ${esc(mail.sender)}</span>`
      : tag("bad", "Email not working") + ` <span class="hint">${esc((mail && mail.problem) || "")}</span>`;
    const options = (hospitals || []).map((h) =>
      `<option value="${esc(h.hospital_id)}">${esc(h.name || h.hospital_id)}</option>`).join("");
    $("places").innerHTML = !PLACES.length
      ? empty("No places yet", "Add one above, then put its hospitals in it.", true)
      : `<table><thead><tr><th>Place</th><th>Shifts</th><th>Hospitals</th><th>Data collectors</th>`
        + `<th>On shift now</th></tr></thead><tbody>`
        + PLACES.map((p) => `<tr>`
          + td("Place", `<b>${esc(p.name)}</b>`)
          + td("Shifts", `morning ${esc(p.morning.join("–"))}<br>evening ${esc(p.evening.join("–"))}`)
          + td("Hospitals", `<span class="placehosp">`
            + p.hospitals.map((h) => `${tag("info", clinicName(h))}`
              + `<button type="button" class="chip" data-unhosp="${esc(h)}" data-place="${esc(p.place_id)}" `
              + `title="Take ${esc(h)} out of ${esc(p.name)}">×</button>`).join("")
            + ` <select data-addfor="${esc(p.place_id)}" aria-label="Add a hospital to ${esc(p.name)}">`
            + `<option value="">Add hospital…</option>${options}</select></span>`)
          + td("Data collectors", p.collectors.length
            ? p.collectors.map((c) => esc(c.name || c.email)).join("<br>") : `<span class="hint">none yet</span>`)
          + td("On shift now", p.on_shift.length
            ? p.on_shift.map((c) => `${esc(c.email)} (${esc(c.shift)})`).join("<br>") : `<span class="hint">nobody</span>`)
          + `</tr>`).join("") + `</tbody></table>`;
  } catch (err) {
    $("places").innerHTML = empty("Places could not be loaded", err.message, true);
  }
}

$("placeForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    await adminCall("POST", "/api/v2/admin/places", {
      name: $("plName").value.trim(), morning_start: $("plMs").value, morning_end: $("plMe").value,
      evening_start: $("plEs").value, evening_end: $("plEe").value });
    $("placeMsg").textContent = `Added ${$("plName").value.trim()}. Now add its hospitals.`;
    $("plName").value = "";
    loadPlaces();
  } catch (err) { $("placeMsg").textContent = `Not added: ${err.message}`; }
});

$("places").addEventListener("change", async (e) => {
  const sel = e.target.closest("select[data-addfor]");
  if (!sel || !sel.value) return;
  try {
    await adminCall("POST", `/api/v2/admin/places/${encodeURIComponent(sel.dataset.addfor)}/hospitals`,
                    { hospital_id: sel.value });
  } catch (err) { window.alert(`Not added: ${err.message}`); }
  loadPlaces();
});

$("places").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-unhosp]");
  if (!b) return;
  if (!window.confirm(`Take ${b.dataset.unhosp} out of this place? Its collectors stop seeing it.`)) return;
  try {
    await adminCall("POST", `/api/v2/admin/places/${encodeURIComponent(b.dataset.place)}/hospitals`,
                    { hospital_id: b.dataset.unhosp, remove: true });
  } catch (err) { window.alert(`Not done: ${err.message}`); }
  loadPlaces();
});

$("pRole").addEventListener("change", () => {
  $("pPlaceLabel").hidden = $("pRole").value !== "collector";
});

/* The shift log: one month, as a CSV for salaries. */
function setShiftLogLink() {
  const month = $("slMonth").value;
  $("slDownload").href = "/api/v2/admin/shifts.csv" + (month ? `?month=${encodeURIComponent(month)}` : "");
}
$("slMonth").value = today().slice(0, 7);
setShiftLogLink();
$("slMonth").addEventListener("change", setShiftLogLink);

/* 036: one test mail, with Resend's exact answer, so mail problems are found at once. */
$("mailTest").addEventListener("click", async () => {
  $("mailTest").disabled = true;
  $("mailState").innerHTML = `<span class="hint">Sending a test mail to you...</span>`;
  try {
    const r = await adminCall("POST", "/api/v2/admin/mail-test", {});
    $("mailState").innerHTML = r.sent
      ? tag("good", "Test mail sent") + ` <span class="hint">to ${esc(r.to)}: check the inbox and spam folder</span>`
      : tag("bad", "Test mail not sent") + ` <span class="hint">${esc(r.error || "")}</span>`;
  } catch (err) {
    $("mailState").innerHTML = tag("bad", "Test failed") + ` <span class="hint">${esc(err.message)}</span>`;
  }
  $("mailTest").disabled = false;
});

/* 037: Telegram - a one-time link, then the page watches until it is connected. */
$("tgLink").addEventListener("click", async () => {
  $("tgLink").disabled = true;
  try {
    const r = await collectorCall("POST", "/telegram/link");
    window.open(r.url, "_blank", "noopener");
    $("tgState").innerHTML = `<span class="hint">Telegram opened: press <b>Start</b> there. `
      + `If it did not open, <a href="${esc(r.url)}" target="_blank" rel="noopener">tap here</a>. `
      + `This page shows Connected within half a minute.</span>`;
    tgWaiting = true;
    clearInterval(tgTimer);
    let polls = 0;
    tgTimer = setInterval(() => {
      if (++polls > 40 || !tgWaiting) { clearInterval(tgTimer); return; }
      loadShift();
    }, 5000);
  } catch (err) {
    $("tgState").innerHTML = tag("bad", "Could not connect") + ` <span class="hint">${esc(err.message)}</span>`;
  }
  $("tgLink").disabled = false;
});
/* 040: official name, lab ID and phone - yellow until all three are saved. */
function showDetails(d, saved) {
  const fields = [["myName", "official_name"], ["myCode", "collector_code"], ["myPhone", "phone"]];
  for (const [id, key] of fields) {
    if (document.activeElement !== $(id)) $(id).value = d[key] || "";
  }
  const missing = [["official name", d.official_name], ["ID", d.collector_code],
                   ["phone", d.phone]].filter((x) => !x[1]).map((x) => x[0]);
  $("detailsPanel").classList.toggle("needs", missing.length > 0);
  $("detailsState").innerHTML = missing.length
    ? tag("warn", "Fill in your details") + ` <span class="hint">Missing: ${esc(missing.join(", "))}</span>`
    : tag("good", saved ? "Saved" : "Complete");
}
$("myDetailsSave").addEventListener("click", async () => {
  $("myDetailsSave").disabled = true;
  try {
    const r = await collectorCall("POST", "/details", {
      official_name: $("myName").value, collector_code: $("myCode").value,
      phone: $("myPhone").value });
    showDetails(r, true);
  } catch (err) {
    $("detailsState").innerHTML = tag("bad", "Not saved") + ` <span class="hint">${esc(err.message)}</span>`;
  }
  $("myDetailsSave").disabled = false;
});
$("tgTest").addEventListener("click", async () => {
  $("tgTest").disabled = true;
  try {
    const r = await collectorCall("POST", "/telegram/test");
    $("tgState").innerHTML = r.sent
      ? tag("good", "Test alert sent") + ` <span class="hint">Your phone should have made a sound. If not, turn on Telegram's notifications.</span>`
      : tag("bad", "Test alert not sent") + ` <span class="hint">${esc(r.error || "")}</span>`;
  } catch (err) {
    $("tgState").innerHTML = tag("bad", "Test failed") + ` <span class="hint">${esc(err.message)}</span>`;
  }
  $("tgTest").disabled = false;
});

/* ============================================================
   038: researchers. The hospitals they look after, Telegram, how
   many alerts they want, the evening report, and their alerts.
   ============================================================ */
async function watchCall(method, path, body) {
  const response = await fetch(`/api/v2/dashboard/watch${path}`, {
    method, headers: { ...portalHeaders(), Accept: "application/json",
                       ...(body ? { "Content-Type": "application/json" } : {}) },
    body: body ? JSON.stringify(body) : undefined });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.detail || `Server error ${response.status}`);
  return data;
}

let watchWaiting = false;
let watchTimer = null;
async function loadWatch(first) {
  let me;
  try { me = await watchCall("GET", "/me"); }
  catch (err) { $("wState").textContent = `Could not load: ${err.message}`; return; }
  const hs = me.hospitals || [];
  $("wHospitals").textContent = hs.length
    ? hs.map((h) => `${h.hospital_id}${h.name ? " " + h.name : ""}`).join(", ")
    : "None yet: an admin gives you hospitals in People.";
  $("mineField").hidden = !hs.length;
  if (first && hs.length) {          // start on their own hospitals; one click shows all
    $("mine").checked = true;
    MINE = true;
    const again = () => (BUSY ? setTimeout(again, 800) : refresh());
    again();
  }
  $("wMode").value = me.mode || "everything";
  $("wReportAt").textContent = me.report_at || "21:00";
  $("wMiddayAt").textContent = me.midday_at || "14:30";
  if (first) {   // the summary most recently sent
    const hm = new Date().toLocaleTimeString("en-GB", { timeZone: "Asia/Dhaka", hour12: false }).slice(0, 5);
    $("wRepShift").value = hm >= (me.report_at || "21:00") ? "evening" : (hm >= (me.midday_at || "14:30") ? "morning" : "evening");
  }
  // 24 Nov 2026: an admin may take any clinic's summary and workbook; a
  // researcher, the hospitals they look after. Before, an admin who looks
  // after none had an empty list, and the workbook asked for "no hospital".
  const choices = PORTAL && PORTAL.role === "admin" && CLINICS.length ? CLINICS : hs;
  $("wRepHosp").innerHTML = choices.map((h) =>
    `<option value="${esc(h.hospital_id)}">${esc(h.hospital_id)} ${esc(h.name || "")}</option>`).join("");
  $("wRepShow").disabled = !choices.length;
  $("wRepCsv").disabled = !choices.length;
  const tg = me.telegram || {};
  $("wTgState").innerHTML = !tg.ready
    ? tag("warn", "Telegram not set up on the server yet")
    : tg.linked
      ? tag("good", "Telegram connected")
        + ` <span class="hint">${tg.username ? "@" + esc(tg.username) + " \u00b7 " : ""}since ${esc(dhaka(tg.linked_at))}</span>`
      : tag("bad", "Telegram not connected")
        + ` <span class="hint">Press Connect Telegram, then Start in Telegram.</span>`;
  $("wTgLink").hidden = !tg.ready;
  $("wTgLink").textContent = tg.linked ? "Connect again" : "Connect Telegram";
  $("wTgTest").hidden = !tg.linked;
  if (tg.linked && watchWaiting) { watchWaiting = false; clearInterval(watchTimer); }
  const groups = me.contacts || [];
  $("wContacts").innerHTML = !groups.length
    ? empty("Nobody to show", "No place holds your hospitals yet, so no collector is alerted for them.", true)
    : `<table><thead><tr><th>Hospital</th><th>Place</th><th>Data collector</th><th>Phone</th>`
      + `<th>Telegram</th><th>On shift</th></tr></thead><tbody>`
      + groups.map((g) => (g.people.length ? g.people : [null]).map((c) => `<tr>`
        + td("Hospital", esc(clinicName(g.hospital_id)))
        + td("Place", esc(g.place))
        + td("Data collector", c ? esc(c.name) + (c.code ? ` <code>${esc(c.code)}</code>` : "")
          + ((c.missing || []).length ? ` ${tag("warn", "missing: " + c.missing.join(", "))}` : "")
          : tag("bad", "No collector"))
        + td("Phone", c && c.phone
          ? `<a href="tel:${esc(c.phone.replace(/[^0-9+]/g, ""))}">${esc(c.phone)}</a>`
          : (c ? tag("warn", "not given") : ""))
        + td("Telegram", c && c.telegram
          ? `<a href="https://t.me/${esc(c.telegram)}" target="_blank" rel="noopener">@${esc(c.telegram)}</a>`
          : (c ? tag(c.telegram_linked ? "quiet" : "warn",
                     c.telegram_linked ? "connected, no username" : "not connected") : ""))
        + td("On shift", g.on_shift && c
          ? tag("good", `${c.shift || ""} since ${dhaka(c.since)}`)
          : tag("bad", "Nobody on shift"))
        + `</tr>`).join("")).join("") + `</tbody></table>`;
  const notes = me.notifications || [];
  $("wAlerts").innerHTML = !notes.length
    ? empty("No alerts yet", "Alerts for your hospitals appear here, and on Telegram.", true)
    : `<table><thead><tr><th>When</th><th>What</th><th>Hospital</th><th>Message</th><th>Sent</th></tr></thead><tbody>`
      + notes.map((n) => `<tr>`
        + td("When", esc(dhaka(n.happened_at || n.created_at)))
        + td("What", tag(n.urgent ? "bad" : (["handled", "problem_fixed"].includes(n.event) ? "good" : "info"),
                         EVENT_LABELS[n.event] || human(n.event)))
        + td("Hospital", esc(n.hospital_id ? clinicName(n.hospital_id) : ""))
        + td("Message", esc(n.subject), "wrap")
        + td("Sent", sentTag(n))
        + `</tr>`).join("") + `</tbody></table>`;
}

$("mine").addEventListener("change", () => { MINE = $("mine").checked; refresh(); });
$("wMode").addEventListener("change", async () => {
  try { await watchCall("POST", "/mode", { mode: $("wMode").value }); }
  catch (err) { window.alert(`Not saved: ${err.message}`); }
  loadWatch();
});
$("wRepShow").addEventListener("click", async () => {
  $("wReport").textContent = "Building the summary...";
  try {
    const r = await watchCall("GET", `/report?hospital_id=${encodeURIComponent($("wRepHosp").value)}`
      + `&shift=${encodeURIComponent($("wRepShift").value)}`
      + ($("wRepDay").value ? `&day=${encodeURIComponent($("wRepDay").value)}` : ""));
    $("wReport").textContent = r.text;
  } catch (err) { $("wReport").textContent = `Could not build it: ${err.message}`; }
});
$("wRepCsv").addEventListener("click", () => {
  // 20 Nov: the chosen hospital's workbook (four sheets), not one CSV of all.
  const link = document.createElement("a");
  link.href = `/api/v2/dashboard/watch/summary.xlsx?hospital_id=${encodeURIComponent($("wRepHosp").value)}`
    + `&shift=${encodeURIComponent($("wRepShift").value)}`
    + ($("wRepDay").value ? `&day=${encodeURIComponent($("wRepDay").value)}` : "");
  link.rel = "noopener";
  document.body.appendChild(link);
  link.click();
  link.remove();
});
$("wTgLink").addEventListener("click", async () => {
  $("wTgLink").disabled = true;
  try {
    const r = await watchCall("POST", "/telegram/link");
    window.open(r.url, "_blank", "noopener");
    $("wTgState").innerHTML = `<span class="hint">Telegram opened: press <b>Start</b> there. `
      + `If it did not open, <a href="${esc(r.url)}" target="_blank" rel="noopener">tap here</a>.</span>`;
    watchWaiting = true;
    clearInterval(watchTimer);
    let polls = 0;
    watchTimer = setInterval(() => {
      if (++polls > 40 || !watchWaiting) { clearInterval(watchTimer); return; }
      loadWatch();
    }, 5000);
  } catch (err) {
    $("wTgState").innerHTML = tag("bad", "Could not connect") + ` <span class="hint">${esc(err.message)}</span>`;
  }
  $("wTgLink").disabled = false;
});
$("wTgTest").addEventListener("click", async () => {
  $("wTgTest").disabled = true;
  try {
    const r = await watchCall("POST", "/telegram/test");
    $("wTgState").innerHTML = r.sent ? tag("good", "Test alert sent")
      : tag("bad", "Test alert not sent") + ` <span class="hint">${esc(r.error || "")}</span>`;
  } catch (err) {
    $("wTgState").innerHTML = tag("bad", "Test failed") + ` <span class="hint">${esc(err.message)}</span>`;
  }
  $("wTgTest").disabled = false;
});


/* ============================================================
   26 Nov 2026: the recording player. A researcher (their own hospitals) or
   an admin plays a recording in the page - play, pause, drag to any point -
   without downloading it. The browser asks the server for the part it needs;
   the server decrypts only the 4 MB pieces that hold it. The list on screen
   is the playlist: Previous and Next move through it.
   ============================================================ */

function mayListen(r) {
  if (!PORTAL || PORTAL.role === "collector" || PORTAL.role === "cmed") return false;
  if (!r.copied || r.confirmation !== "confirmed") return false;
  if (PORTAL.role === "researcher" && !(PORTAL.download_hospitals || []).includes(r.hospital_id)) return false;
  return true;
}

function listenButton(r) {
  if (!mayListen(r)) return "";
  const on = PLAYER.sid === r.session_id;
  return `<button type="button" class="copy dl listen" data-listen="${esc(r.session_id)}" aria-pressed="${on}"`
    + ` title="Play in the page - nothing is downloaded"><span class="ico ico-listen" aria-hidden="true"></span>`
    + `${on ? "Playing" : "Listen"}</button><br>`;
}

function clock(seconds) {
  if (!isFinite(seconds) || seconds < 0) seconds = 0;
  const s = Math.floor(seconds);
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = String(s % 60).padStart(2, "0");
  return h ? `${h}:${String(m).padStart(2, "0")}:${sec}` : `${m}:${sec}`;
}

function playable() { return REC_LIST.filter(mayListen); }

function listenUrl(sid, part) {
  return `/api/v2/dashboard/recordings/${encodeURIComponent(sid)}/listen` + (part ? `?part=${part}` : "");
}

function playerSay(words, bad) {
  const sub = $("plSub");
  sub.textContent = words;
  sub.className = bad ? "bad" : "";
}

async function listenTo(r, part) {
  const audio = $("plAudio");
  const seekTo = PLAYER.seekTo;          // 9 Dec 2026: set by a click on the sound graph
  PLAYER.seekTo = null;
  const files = r.files || [];
  part = part || (files.length > 1 ? files[0].part_no : null);
  PLAYER.sid = r.session_id; PLAYER.part = part; PLAYER.row = r;
  $("player").hidden = false;
  const patient = files.length > 1
    ? (files.find((f) => f.part_no === part) || {}).patient_id : (r.patient_id || (files[0] || {}).patient_id);
  $("plTitle").textContent = [clinicName(r.hospital_id), r.doctor_id, patient].filter(Boolean).join(" · ");
  const sel = $("plPart");
  sel.hidden = files.length < 2;
  sel.innerHTML = files.map((f) => `<option value="${f.part_no}">Part ${f.part_no}`
    + `${f.patient_id ? " · " + esc(f.patient_id) : ""}</option>`).join("");
  if (part) sel.value = String(part);
  audio.pause();
  audio.removeAttribute("src");
  setSeek(0, 0);
  playerSay(`${r.date || ""}${timeOf(r.local_start) ? " " + timeOf(r.local_start) : ""} · loading…`);
  $("plPlay").classList.add("loading");
  markPlaying();
  try {
    const check = await fetch(listenUrl(r.session_id, part) + (part ? "&" : "?") + "check=1",
                              { headers: { ...portalHeaders(), Accept: "application/json" } });
    if (!check.ok) {
      let why = `status ${check.status}`;
      try { why = (await check.json()).detail || why; } catch { /* not JSON */ }
      throw new Error(why);
    }
  } catch (err) {
    if (PLAYER.sid !== r.session_id) return;
    $("plPlay").classList.remove("loading");
    playerSay(`Cannot play: ${err.message}`, true);
    return;
  }
  if (PLAYER.sid !== r.session_id || PLAYER.part !== part) return;
  audio.src = listenUrl(r.session_id, part);
  if (seekTo) {
    audio.addEventListener("loadedmetadata", () => {
      audio.currentTime = isFinite(audio.duration) ? Math.min(seekTo, Math.max(0, audio.duration - 0.5)) : seekTo;
    }, { once: true });
  }
  audio.playbackRate = Number($("plSpeed").value) || 1;
  playerSay(`${r.date || ""}${timeOf(r.local_start) ? " " + timeOf(r.local_start) : ""}`
    + `${r.visit_id ? " · visit " + r.visit_id : ""}`);
  audio.play().catch(() => { /* the browser wants a click first: the Play button is there */ });
  if ("mediaSession" in navigator) {
    try {
      navigator.mediaSession.metadata = new MediaMetadata({ title: $("plTitle").textContent,
                                                            artist: "AIMScribe recording" });
    } catch { /* not supported */ }
  }
  drawPlayer();
}

function markPlaying() {
  document.querySelectorAll("#recTable tr[data-sid]").forEach((tr) => {
    const on = tr.dataset.sid === PLAYER.sid;
    tr.classList.toggle("playing", on);
    const b = tr.querySelector("[data-listen]");
    if (b) {
      b.setAttribute("aria-pressed", String(on));
      b.lastChild.textContent = on ? "Playing" : "Listen";
    }
  });
}

function drawPlayer() {
  const list = playable();
  const i = list.findIndex((r) => r.session_id === PLAYER.sid);
  $("plPrev").disabled = i <= 0;
  $("plNext").disabled = i < 0 || i >= list.length - 1;
  markPlaying();
}

function setSeek(at, length) {
  const seek = $("plSeek");
  seek.max = String(length || 0);
  if (!PLAYER.dragging) seek.value = String(at || 0);
  const shown = PLAYER.dragging ? Number(seek.value) : at;
  seek.style.setProperty("--p", length ? `${(shown / length) * 100}%` : "0%");
  $("plAt").textContent = clock(shown);
  $("plLen").textContent = clock(length);
}

function bufferedTo(audio) {
  const b = audio.buffered;
  for (let k = 0; k < b.length; k++) {
    if (b.start(k) <= audio.currentTime + 0.5 && audio.currentTime <= b.end(k)) return b.end(k);
  }
  return audio.currentTime;
}

(function wirePlayer() {
  const audio = $("plAudio");
  const play = $("plPlay");
  const showPlaying = () => {
    const on = !audio.paused && !audio.ended;
    play.querySelector(".ico").className = `ico ${on ? "ico-pause" : "ico-play"}`;
    play.setAttribute("aria-label", on ? "Pause" : "Play");
  };
  const tick = () => {
    setSeek(audio.currentTime, audio.duration || 0);
    const length = audio.duration || 0;
    $("plSeek").style.setProperty("--b", length ? `${(bufferedTo(audio) / length) * 100}%` : "0%");
  };
  audio.addEventListener("timeupdate", tick);
  audio.addEventListener("progress", tick);
  audio.addEventListener("loadedmetadata", tick);
  audio.addEventListener("durationchange", tick);
  audio.addEventListener("play", showPlaying);
  audio.addEventListener("pause", showPlaying);
  audio.addEventListener("ended", () => { showPlaying(); playerSay("Finished. Next ▸ plays the next recording in the list."); });
  audio.addEventListener("waiting", () => play.classList.add("loading"));
  audio.addEventListener("seeking", () => play.classList.add("loading"));
  for (const ev of ["playing", "canplay", "seeked", "pause"]) {
    audio.addEventListener(ev, () => play.classList.remove("loading"));
  }
  audio.addEventListener("error", () => {
    if (!audio.getAttribute("src")) return;
    play.classList.remove("loading");
    playerSay("The recording stopped loading. Press Play to try again, or download it.", true);
  });

  play.addEventListener("click", () => {
    if (!audio.getAttribute("src") && PLAYER.row) { listenTo(PLAYER.row, PLAYER.part); return; }
    if (audio.error) {                      // load again from where it stopped
      const at = audio.currentTime;
      audio.load();
      audio.currentTime = at;
    }
    if (audio.paused) audio.play().catch(() => {}); else audio.pause();
  });
  const jump = (by) => {
    if (!isFinite(audio.duration)) return;
    audio.currentTime = Math.max(0, Math.min(audio.duration - 0.05, audio.currentTime + by));
    tick();
  };
  $("plBack").addEventListener("click", () => jump(-10));
  $("plFwd").addEventListener("click", () => jump(10));
  $("plRestart").addEventListener("click", () => {
    audio.currentTime = 0;
    if (audio.paused) audio.play().catch(() => {});
  });
  const seek = $("plSeek");
  seek.addEventListener("input", () => { PLAYER.dragging = true; setSeek(Number(seek.value), audio.duration || 0); });
  seek.addEventListener("change", () => {
    PLAYER.dragging = false;
    if (isFinite(audio.duration)) audio.currentTime = Number(seek.value);
    tick();
  });
  try {
    const saved = localStorage.getItem("aims.playerSpeed");
    if (saved && [...$("plSpeed").options].some((o) => o.value === saved)) $("plSpeed").value = saved;
  } catch { /* storage blocked: 1x */ }
  $("plSpeed").addEventListener("change", () => {
    audio.playbackRate = Number($("plSpeed").value) || 1;
    try { localStorage.setItem("aims.playerSpeed", $("plSpeed").value); } catch { /* fine */ }
  });
  $("plPart").addEventListener("change", () => {
    if (PLAYER.row) listenTo(PLAYER.row, Number($("plPart").value));
  });
  const step = (by) => {
    const list = playable();
    const i = list.findIndex((r) => r.session_id === PLAYER.sid);
    const r = list[i + by];
    if (r) listenTo(r);
  };
  $("plPrev").addEventListener("click", () => step(-1));
  $("plNext").addEventListener("click", () => step(1));
  $("plClose").addEventListener("click", () => {
    audio.pause();
    audio.removeAttribute("src");
    audio.load();
    PLAYER.sid = PLAYER.part = PLAYER.row = null;
    $("player").hidden = true;
    markPlaying();
  });
  $("recTable").addEventListener("click", (e) => {
    const b = e.target.closest("[data-listen]");
    if (!b) return;
    const r = REC_LIST.find((x) => x.session_id === b.dataset.listen);
    if (!r) return;
    if (PLAYER.sid === r.session_id && audio.getAttribute("src")) {
      if (audio.paused) audio.play().catch(() => {}); else audio.pause();
      return;
    }
    listenTo(r);
  });
  // Space plays or pauses, the arrows jump 10 seconds - while the player is
  // open and nobody is typing in a field.
  document.addEventListener("keydown", (e) => {
    if ($("player").hidden || e.ctrlKey || e.metaKey || e.altKey) return;
    const t = e.target;
    if (t && (t.isContentEditable || /^(INPUT|SELECT|TEXTAREA)$/.test(t.tagName)) && t.id !== "plSeek") return;
    if (e.key === " " && !(t && t.tagName === "BUTTON")) { e.preventDefault(); play.click(); }
    else if (e.key === "ArrowLeft" && t.id !== "plSeek") { e.preventDefault(); jump(-10); }
    else if (e.key === "ArrowRight" && t.id !== "plSeek") { e.preventDefault(); jump(10); }
  });
  if ("mediaSession" in navigator) {
    const on = (what, fn) => { try { navigator.mediaSession.setActionHandler(what, fn); } catch { /* fine */ } };
    on("play", () => audio.play().catch(() => {}));
    on("pause", () => audio.pause());
    on("seekbackward", () => jump(-10));
    on("seekforward", () => jump(10));
    on("previoustrack", () => step(-1));
    on("nexttrack", () => step(1));
  }
})();

/* ============================================================
   12 Dec 2026: the content rating's menu, and what the player has heard.
   ============================================================ */

function rowOf(sid) { return REC_LIST.find((r) => r.session_id === sid) || null; }
function cellOf(sid, label) {
  const tr = document.querySelector(`#recTable tr[data-sid="${CSS.escape(sid)}"]`);
  return tr ? tr.querySelector(`td[data-label="${label}"]`) : null;
}
function redrawReview(r) {
  const pid = cellOf(r.session_id, "Patient");
  if (pid) pid.innerHTML = filesText(r);
  const content = cellOf(r.session_id, "Content");
  if (content) content.innerHTML = rateChip(r);
}

async function reviewCall(method, path, body, keepalive) {
  const response = await fetch(`/api/v2/dashboard${path}`, {
    method, keepalive: !!keepalive,
    headers: { ...portalHeaders(), Accept: "application/json", "Content-Type": "application/json" },
    body: JSON.stringify(body) });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.detail || `Server error ${response.status}`);
  return data;
}

/* The menu: opens on hover (and on a click or tap, for touch screens and the
   keyboard), stays while the pointer is on the chip or the menu. */
const RATE = { sid: null, chip: null, closeTimer: null };
const rateMenu = $("rateMenu");

function openRateMenu(chip) {
  clearTimeout(RATE.closeTimer);
  const r = rowOf(chip.dataset.rate);
  if (!r) return;
  RATE.sid = r.session_id; RATE.chip = chip;
  const now = r.review && r.review.rating;
  rateMenu.innerHTML = Object.entries(RATE_WORDS).map(([k, [word, why]]) =>
      `<button type="button" role="menuitemradio" data-pick="${k}" aria-pressed="${now === k}">`
      + `<span class="rate ${k}">${word}</span><span class="why">${esc(why)}</span></button>`).join("")
    + (now ? `<button type="button" class="clear" data-pick="">Clear the rating</button>`
           + `<div class="who">Rated by ${esc(r.review.by)} · ${esc(when(r.review.at))}</div>` : "");
  rateMenu.hidden = false;
  const box = chip.getBoundingClientRect();
  const menu = rateMenu.getBoundingClientRect();
  let top = box.bottom + 4;
  if (top + menu.height > innerHeight - 8) top = Math.max(8, box.top - menu.height - 4);
  rateMenu.style.top = `${top}px`;
  rateMenu.style.left = `${Math.max(8, Math.min(box.left, innerWidth - menu.width - 8))}px`;
  hideTip();
}
function closeRateMenu() {
  clearTimeout(RATE.closeTimer);
  rateMenu.hidden = true;
  RATE.sid = null; RATE.chip = null;
}
function closeRateMenuSoon() {
  clearTimeout(RATE.closeTimer);
  RATE.closeTimer = setTimeout(closeRateMenu, 300);
}

document.addEventListener("mouseover", (e) => {
  const chip = e.target.closest && e.target.closest(".rate[data-rate]:not(.readonly)");
  if (chip && RATE.chip !== chip) openRateMenu(chip);
  else if (chip || (e.target.closest && e.target.closest("#rateMenu"))) clearTimeout(RATE.closeTimer);
});
document.addEventListener("mouseout", (e) => {
  if (rateMenu.hidden || !e.target.closest) return;
  const from = e.target.closest(".rate[data-rate], #rateMenu");
  const to = e.relatedTarget && e.relatedTarget.closest && e.relatedTarget.closest(".rate[data-rate], #rateMenu");
  if (from && !to) closeRateMenuSoon();
});
document.addEventListener("click", async (e) => {
  const chip = e.target.closest(".rate[data-rate]:not(.readonly)");
  if (chip && !e.target.closest("#rateMenu")) {
    if (RATE.chip === chip && !rateMenu.hidden && e.detail === 0) { closeRateMenu(); return; }
    openRateMenu(chip);
    if (e.detail === 0) { const first = rateMenu.querySelector("button"); if (first) first.focus(); }
    return;
  }
  const pick = e.target.closest("#rateMenu [data-pick]");
  if (pick && RATE.sid) {
    const sid = RATE.sid;
    const r = rowOf(sid);
    const rating = pick.dataset.pick || null;
    closeRateMenu();
    if (!r) return;
    const before = r.review;
    r.review = rating ? { rating, by: PORTAL ? PORTAL.email : "", at: new Date().toISOString() } : null;
    redrawReview(r);
    try {
      const saved = await reviewCall("PUT", `/recordings/${encodeURIComponent(sid)}/rating`, { rating });
      r.review = saved.review;
    } catch (err) {
      r.review = before;
      alert(`The rating was not saved: ${err.message}`);
    }
    redrawReview(r);
    return;
  }
  if (!rateMenu.hidden && !e.target.closest("#rateMenu")) closeRateMenu();
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !rateMenu.hidden) {
    const chip = RATE.chip;
    closeRateMenu();
    if (chip) chip.focus();
  }
});
document.addEventListener("scroll", () => { if (!rateMenu.hidden) closeRateMenu(); }, true);

/* What the player has heard: whole seconds actually played - a jump (the
   10-second buttons, the slider, the sound graph) is not "heard". Sent every
   10 seconds while playing, on pause, at the end, when another recording
   starts, and as the page closes. */
const HEARD = { sid: null, part: 0, last: null, seconds: 0, ranges: [] };

function heardAdd(a, b) {
  const list = HEARD.ranges;
  const last = list[list.length - 1];
  if (last && a <= last[1] && b >= last[0]) { last[0] = Math.min(last[0], a); last[1] = Math.max(last[1], b); }
  else list.push([a, b]);
}

function heardFlush(keepalive) {
  if (!HEARD.sid || !HEARD.ranges.length || !HEARD.seconds) return;
  const sid = HEARD.sid, part = HEARD.part;
  const body = { part: part || null, seconds: HEARD.seconds, ranges: HEARD.ranges.slice(0, 500) };
  HEARD.ranges = [];
  reviewCall("POST", `/recordings/${encodeURIComponent(sid)}/heard`, body, keepalive).then((d) => {
    const r = rowOf(sid);
    if (!r) return;
    r.heard = r.heard || {};
    r.heard[String(part || 0)] = { pct: d.heard_pct, full_at: d.fully_heard_at };
    if (d.fully_heard_at && PORTAL) {
      r.heard_by = (r.heard_by || []).filter((h) => !(h.by === PORTAL.email && (h.part || 0) === (part || 0)));
      r.heard_by.push({ by: PORTAL.email, part: part || 0, at: d.fully_heard_at });
    }
    redrawReview(r);
  }).catch(() => { /* kept on the server next time: what was heard is heard again */ });
}

(function wireHeard() {
  const audio = $("plAudio");
  const tracking = () => !!PORTAL && (PORTAL.role === "admin" || PORTAL.role === "researcher");
  const restart = () => { HEARD.last = audio.currentTime; };
  audio.addEventListener("timeupdate", () => {
    if (!tracking() || !PLAYER.sid || !audio.getAttribute("src")) return;
    const part = PLAYER.part || 0;
    if (HEARD.sid !== PLAYER.sid || HEARD.part !== part) {
      heardFlush();
      HEARD.sid = PLAYER.sid; HEARD.part = part; HEARD.ranges = []; HEARD.last = audio.currentTime;
    }
    if (isFinite(audio.duration) && audio.duration > 0) HEARD.seconds = audio.duration;
    const t = audio.currentTime;
    if (!audio.paused && !audio.seeking && HEARD.last != null) {
      const step = t - HEARD.last;
      if (step > 0 && step <= 1.5 * (audio.playbackRate || 1) + 0.75) {
        heardAdd(Math.floor(HEARD.last), Math.floor(t) + 1);
      }
    }
    HEARD.last = t;
  });
  audio.addEventListener("seeked", restart);
  audio.addEventListener("play", restart);
  audio.addEventListener("pause", () => heardFlush());
  audio.addEventListener("ended", () => {
    if (isFinite(audio.duration)) heardAdd(Math.floor(HEARD.last || 0), Math.ceil(audio.duration));
    heardFlush();
  });
  setInterval(() => { if (!audio.paused) heardFlush(); }, 10000);
  addEventListener("pagehide", () => heardFlush(true));
})();
