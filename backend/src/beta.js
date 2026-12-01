/* ============================================================
   BETA SERVER ONLY (2 Dec 2026, the owner's request).

   The real dashboard's structure must not change; experiments go on beta
   first. The beta server sends dashboard.html and dashboard.js exactly as the
   real one does, then this file, which adds an "Insights" panel to the
   Overview: how the recordings sounded (donut), one radar per hospital,
   recording length medians, the busiest hours and full sound by day.

   It uses dashboard.js's own helpers ($, api, esc, num, clinicName, refresh),
   which classic scripts share, and redraws whenever the Overview does.
   ============================================================ */
(() => {
  "use strict";

  const KINDS = [
    { k: "jabra", name: "Jabra", what: "Sound all the way through, on the clinic's Jabra.",
      todo: "Nothing to do: this is how every recording should look." },
    { k: "pc_mic", name: "PC microphone",
      what: "Sound all the way through, but part or all of it on the laptop's own microphone.",
      todo: "Check the Jabra is plugged in and is the PC's microphone before the clinic opens." },
    { k: "partial", name: "Partial sound",
      what: "Sound in some parts, and one or more whole parts (about 30 s each) completely silent: "
        + "usually the Jabra's mute button, or a cable pulled during the visit.",
      todo: "Ask the doctor not to press mute, and check the cable is firm." },
    { k: "no_sound", name: "No sound",
      what: "Every part is completely silent: the microphone is muted, blocked or switched off.",
      todo: "Check the mute light and Windows' microphone privacy on that PC now. "
        + "These recordings cannot be recovered." },
    { k: "unknown", name: "Microphone not reported",
      what: "Sound all the way through; an older recorder did not say which microphone.",
      todo: "Nothing to do; newer recorders report it." },
  ];
  const AXES = [
    ["patients_recorded", "Patients recorded", "CMED patients that a recording was made for"],
    ["confirmed", "Confirmed by CMED", "recordings CMED confirmed, of those decided"],
    ["sound", "Full sound", "recordings with no silent part"],
    ["jabra", "On the Jabra", "recordings made only on the Jabra"],
    ["ended_normally", "Ended normally", "next patient or consultation finished"],
  ];
  const LOW = 75;   // a hospital with any measure under this is marked

  let CACHE = null, KEY = "", AT = 0, SEQ = 0, PINNED = "";

  /* ---------------- the panel, once ---------------- */
  function mount() {
    if ($("bInsights")) return;
    const kpis = $("kpis");
    if (!kpis) return;
    const sec = document.createElement("section");
    sec.className = "panel binsights";
    sec.id = "bInsights";
    sec.setAttribute("aria-labelledby", "h-bins");
    sec.innerHTML = `
      <div class="head"><h3 id="h-bins">Insights</h3>
        <span class="btag">Beta</span>
        <span class="hint">Same dates and clinic as above</span></div>
      <div class="body">
        <div class="bkpis" id="bKpis"></div>
        <div class="bgrid">
          <div class="bcard">
            <h4>How the recordings sounded</h4>
            <div class="bdonut"><svg id="bDonut" viewBox="0 0 200 200" role="img"
                 aria-label="Recordings by microphone and sound"></svg>
              <div class="bcentre"><b id="bCentreN"></b><span id="bCentreL"></span></div></div>
            <div class="blegend" id="bLegend"></div>
            <div class="binfo" id="bInfo"></div>
          </div>
          <div class="bcard">
            <h4>Hospital performance</h4>
            <p class="bnote">Five shares, 0 to 100%. The bigger the shape, the better.
              Red: something is under ${LOW}%. Click a hospital to show only it.</p>
            <div class="bradars" id="bRadars"></div>
            <ol class="baxes">${AXES.map(([, name, what]) =>
              `<li><b>${esc(name)}</b>: ${esc(what)}</li>`).join("")}</ol>
          </div>
        </div>
        <div class="bcard">
          <h4>Recording length by hospital</h4>
          <p class="bnote">The dot is the median (half the recordings are shorter, half longer);
            the bar spans the middle half. Recordings a day is the median over days with any recording.</p>
          <div id="bLengths"></div>
        </div>
        <div class="bgrid even">
          <div class="bcard"><h4>Busiest hours</h4>
            <p class="bnote">Recordings started in each hour, clinic time. Darker is busier.</p>
            <div id="bHours" class="bhours"></div></div>
          <div class="bcard"><h4>Full sound by day</h4>
            <p class="bnote">Share of each day's recordings with no silent part.</p>
            <div id="bTrend"></div></div>
        </div>
      </div>`;
    kpis.after(sec);

    $("bLegend").addEventListener("click", (e) => {
      const b = e.target.closest("[data-kind]");
      if (b) pin(b.dataset.kind);
    });
    $("bLegend").addEventListener("mouseover", (e) => {
      const b = e.target.closest("[data-kind]");
      if (b && !PINNED) focusKind(b.dataset.kind);
    });
    $("bLegend").addEventListener("mouseleave", () => { if (!PINNED) focusKind(""); });
    const donut = $("bDonut");
    donut.addEventListener("click", (e) => {
      const s = e.target.closest("[data-kind]");
      pin(s ? s.dataset.kind : "");
    });
    donut.addEventListener("mouseover", (e) => {
      const s = e.target.closest("[data-kind]");
      if (s && !PINNED) focusKind(s.dataset.kind);
    });
    donut.addEventListener("mouseleave", () => { if (!PINNED) focusKind(""); });
    donut.addEventListener("keydown", (e) => {
      const s = e.target.closest("[data-kind]");
      if (s && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); pin(s.dataset.kind); }
    });
    $("bRadars").addEventListener("click", (e) => {
      const b = e.target.closest("[data-hosp]");
      if (!b) return;
      if (PORTAL && PORTAL.role === "collector") return;   // stays on their hospital
      $("clinic").value = $("clinic").value === b.dataset.hosp ? "" : b.dataset.hosp;
      refresh();
    });
  }

  /* ---------------- fetch with the Overview ---------------- */
  async function load(d) {
    mount();
    if (!$("bInsights")) return;
    const params = { from: d.from || $("from").value, to: d.to || $("to").value,
                     hospital_id: $("clinic").value };
    const key = JSON.stringify(params) + (typeof MINE !== "undefined" && MINE ? "m" : "");
    if (CACHE && key === KEY && Date.now() - AT < 25000) { draw(CACHE); return; }
    const seq = ++SEQ;
    try {
      const data = await api("/insights", params);
      if (seq !== SEQ) return;
      CACHE = data; KEY = key; AT = Date.now();
      draw(data);
    } catch (err) {
      if (seq !== SEQ) return;
      $("bKpis").innerHTML = empty("Insights could not load", err.message);
    }
  }

  const pct = (v) => (v == null ? "–" : `${Math.round(v)}%`);
  const mins = (v) => (v == null ? "–" : `${Number(v).toFixed(1)} min`);

  function draw(x) {
    drawKpis(x);
    drawDonut(x);
    drawRadars(x);
    drawLengths(x);
    drawHours(x);
    drawTrend(x);
  }

  /* ---------------- headline numbers ---------------- */
  function drawKpis(x) {
    const t = x.totals || {};
    const tone = (v) => (v == null ? "quiet" : v >= 95 ? "good" : v >= LOW ? "warn" : "bad");
    const k = (label, value, note, tn) =>
      `<div class="bkpi ${tn}"><span>${esc(label)}</span><b>${esc(value)}</b><small>${esc(note)}</small></div>`;
    $("bKpis").innerHTML = [
      k("Median recording", mins(t.minutes && t.minutes.median),
        t.minutes && t.minutes.p25 != null ? `middle half ${t.minutes.p25}–${t.minutes.p75} min` : "no recordings",
        "info"),
      k("Full sound", pct(t.full_sound), "no silent part", tone(t.full_sound)),
      k("Confirmed by CMED", pct(t.confirmed), "of those decided", tone(t.confirmed)),
      k("CMED patients recorded", pct(t.patients_recorded), "patients CMED sent", tone(t.patients_recorded)),
    ].join("");
  }

  /* ---------------- donut ---------------- */
  function drawDonut(x) {
    const counts = (x.totals && x.totals.kinds) || {};
    const parts = KINDS.filter((p) => (counts[p.k] || 0) > 0);
    const total = parts.reduce((s, p) => s + counts[p.k], 0);
    const svg = $("bDonut");
    if (!total) {
      svg.innerHTML = `<circle cx="100" cy="100" r="73" class="bring"/>`;
      $("bCentreN").textContent = "0";
      $("bCentreL").textContent = "recordings";
      $("bLegend").innerHTML = "";
      $("bInfo").textContent = "No recordings with sound data in these dates.";
      return;
    }
    const R = 88, r = 58, gap = parts.length > 1 ? 0.02 : 0;
    const pt = (rr, a) => `${(100 + rr * Math.cos(a)).toFixed(2)} ${(100 + rr * Math.sin(a)).toFixed(2)}`;
    let a0 = -Math.PI / 2, html = "";
    parts.forEach((p) => {
      const share = counts[p.k] / total;
      const a1 = a0 + share * 2 * Math.PI;
      if (share >= 0.9999) {
        html += `<path data-kind="${p.k}" tabindex="0" role="button" class="bslice k-${p.k}"
          aria-label="${esc(p.name)}: ${counts[p.k]}" fill-rule="evenodd"
          d="M100 ${100 - R}A${R} ${R} 0 1 1 99.99 ${100 - R}Z M100 ${100 - r}A${r} ${r} 0 1 0 100.01 ${100 - r}Z"/>`;
      } else {
        const s = a0 + gap / 2, e = a1 - gap / 2, big = e - s > Math.PI ? 1 : 0;
        html += `<path data-kind="${p.k}" tabindex="0" role="button" class="bslice k-${p.k}"
          aria-label="${esc(p.name)}: ${counts[p.k]}"
          d="M${pt(R, s)}A${R} ${R} 0 ${big} 1 ${pt(R, e)}L${pt(r, e)}A${r} ${r} 0 ${big} 0 ${pt(r, s)}Z"/>`;
      }
      a0 = a1;
    });
    svg.innerHTML = html;
    $("bLegend").innerHTML = parts.map((p) =>
      `<button type="button" data-kind="${p.k}" aria-pressed="false">`
      + `<i class="sw k-${p.k}" aria-hidden="true"></i><span>${esc(p.name)}</span>`
      + `<em>${num(counts[p.k])} · ${Math.round((counts[p.k] / total) * 100)}%</em></button>`).join("");
    if (PINNED && !parts.some((p) => p.k === PINNED)) PINNED = "";
    focusKind(PINNED);
  }

  function pin(kind) {
    PINNED = PINNED === kind ? "" : kind;
    focusKind(PINNED);
  }

  function focusKind(kind) {
    const counts = (CACHE && CACHE.totals && CACHE.totals.kinds) || {};
    const total = KINDS.reduce((s, p) => s + (counts[p.k] || 0), 0);
    $("bDonut").classList.toggle("dim", !!kind);
    document.querySelectorAll("#bInsights [data-kind]").forEach((el) => {
      const on = el.dataset.kind === kind;
      el.classList.toggle("on", on);
      if (el.tagName === "BUTTON") el.setAttribute("aria-pressed", String(on && PINNED === kind));
    });
    const p = KINDS.find((q) => q.k === kind);
    if (!p) {
      $("bCentreN").textContent = num(total);
      $("bCentreL").textContent = "recordings";
      $("bInfo").textContent = "Point at or tap a colour to see what it means and what to do.";
      return;
    }
    const n = counts[p.k] || 0, share = total ? Math.round((n / total) * 100) : 0;
    $("bCentreN").textContent = `${share}%`;
    $("bCentreL").textContent = p.name;
    $("bInfo").innerHTML = `<b>${esc(p.name)}: ${num(n)} recordings (${share}%)</b>`
      + `<span>${esc(p.what)}</span><span><b>What to do:</b> ${esc(p.todo)}</span>`;
  }

  /* ---------------- radar per hospital ---------------- */
  function radar(m) {
    const cx = 80, cy = 74, R = 52;
    const ang = (i) => -Math.PI / 2 + (i * 2 * Math.PI) / AXES.length;
    const at = (rr, i) => [cx + rr * Math.cos(ang(i)), cy + rr * Math.sin(ang(i))];
    const poly = (f) => AXES.map((_, i) => at(f(i), i).map((v) => v.toFixed(1)).join(",")).join(" ");
    let g = "";
    [0.5, 0.75, 1].forEach((f) => { g += `<polygon class="brg${f === 0.75 ? " line75" : ""}" points="${poly(() => R * f)}"/>`; });
    AXES.forEach((_, i) => {
      const [x, y] = at(R, i), [lx, ly] = at(R + 11, i);
      g += `<line class="bspoke" x1="${cx}" y1="${cy}" x2="${x.toFixed(1)}" y2="${y.toFixed(1)}"/>`
        + `<text class="baxis" x="${lx.toFixed(1)}" y="${(ly + 4).toFixed(1)}">${i + 1}</text>`;
    });
    g += `<polygon class="bshape" points="${poly((i) => (R * Math.max(0, m[AXES[i][0]] || 0)) / 100)}"/>`;
    AXES.forEach((a, i) => {
      if (m[a[0]] == null) return;
      const [x, y] = at((R * m[a[0]]) / 100, i);
      g += `<circle class="bdot" cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="2.6"/>`;
    });
    return `<svg viewBox="0 0 160 150" aria-hidden="true">${g}</svg>`;
  }

  function drawRadars(x) {
    const list = (x.hospitals || []).filter((h) => h.recordings || (h.cmed && h.cmed.sent));
    if (!list.length) {
      $("bRadars").innerHTML = empty("No hospital has recordings in these dates", "");
      return;
    }
    const current = $("clinic").value;
    $("bRadars").innerHTML = list.map((h) => {
      const m = h.measures || {};
      const known = AXES.filter(([k]) => m[k] != null);
      const worst = known.reduce((w, a) => (w == null || m[a[0]] < m[w[0]] ? a : w), null);
      const low = worst && m[worst[0]] < LOW;
      const tip = AXES.map(([k, name], i) => `${i + 1} ${name}: ${pct(m[k])}`).join(" · ");
      return `<button type="button" class="bradar${low ? " low" : ""}" data-hosp="${esc(h.hospital_id)}"`
        + ` aria-pressed="${current === h.hospital_id}" data-tip="${esc(tip)}"`
        + ` aria-label="${esc(clinicName(h.hospital_id))}. ${esc(tip)}">`
        + radar(m)
        + `<span class="bname">${esc(clinicName(h.hospital_id))}</span>`
        + `<span class="bsub">${low ? `${esc(worst[1])} ${pct(m[worst[0]])}` : `${num(h.recordings)} recordings`}</span>`
        + `</button>`;
    }).join("");
  }

  /* ---------------- recording length medians ---------------- */
  function drawLengths(x) {
    const list = (x.hospitals || []).filter((h) => h.minutes && h.minutes.median != null)
      .sort((a, b) => b.minutes.median - a.minutes.median);
    if (!list.length) { $("bLengths").innerHTML = empty("No recordings in these dates", ""); return; }
    const top = Math.max(5, ...list.map((h) => h.minutes.p75 || 0)) * 1.1;
    const at = (v) => `${Math.min(100, (v / top) * 100).toFixed(1)}%`;
    const ticks = [];
    for (let t = 0; t <= top; t += top > 30 ? 10 : 5) ticks.push(t);
    $("bLengths").innerHTML = `<div class="blen head"><span></span><span class="bscale">${ticks.map((t) =>
      `<i data-left="${at(t)}">${t}</i>`).join("")}</span><span>Median</span><span>A day</span></div>`
      + list.map((h) => {
        const q = h.minutes, pd = h.per_day || {};
        const tip = `${clinicName(h.hospital_id)}: median ${q.median} min, middle half ${q.p25}–${q.p75} min, `
          + `${num(h.recordings)} recordings on ${num(h.days_recorded)} days`;
        return `<div class="blen" data-tip="${esc(tip)}"><span class="bname">${esc(clinicName(h.hospital_id))}</span>`
          + `<span class="btrack"><i class="biqr" data-left="${at(q.p25)}" data-width="${at(Math.max(0.05, q.p75 - q.p25))}"></i>`
          + `<i class="bmed" data-left="${at(q.median)}"></i></span>`
          + `<b>${mins(q.median)}</b><span>${pd.median == null ? "–" : num(Math.round(pd.median))}</span></div>`;
      }).join("");
    // Positions through the DOM: the page policy allows no inline style attribute.
    $("bLengths").querySelectorAll("[data-left]").forEach((el) => {
      el.style.left = el.dataset.left;
      if (el.dataset.width) el.style.width = el.dataset.width;
    });
  }

  /* ---------------- busiest hours ---------------- */
  function drawHours(x) {
    const list = (x.hospitals || []).filter((h) => h.recordings);
    if (!list.length) { $("bHours").innerHTML = empty("No recordings in these dates", ""); return; }
    let lo = 23, hi = 0, max = 0;
    list.forEach((h) => h.hours_of_day.forEach((n, i) => {
      if (n) { lo = Math.min(lo, i); hi = Math.max(hi, i); max = Math.max(max, n); }
    }));
    lo = Math.min(lo, 8); hi = Math.max(hi, 20);
    const hours = [];
    for (let i = lo; i <= hi; i++) hours.push(i);
    const level = (n) => (!n ? 0 : Math.min(4, 1 + Math.floor((n / max) * 3.999)));
    const label = (i) => (i === 0 ? "12a" : i < 12 ? `${i}a` : i === 12 ? "12p" : `${i - 12}p`);
    $("bHours").innerHTML = `<table><thead><tr><th></th>${hours.map((i) =>
      `<th scope="col">${label(i)}</th>`).join("")}</tr></thead><tbody>`
      + list.map((h) => `<tr><th scope="row">${esc(clinicName(h.hospital_id))}</th>${hours.map((i) => {
        const n = h.hours_of_day[i] || 0;
        return `<td class="h${level(n)}" data-tip="${esc(`${clinicName(h.hospital_id)}, ${label(i)}: ${n} recordings`)}">`
          + `<span class="sr">${n}</span></td>`;
      }).join("")}</tr>`).join("") + `</tbody></table>`;
  }

  /* ---------------- full sound by day ---------------- */
  function drawTrend(x) {
    const days = (x.sound_by_day || []).filter((d) => d.full_sound_pct != null);
    if (!days.length) { $("bTrend").innerHTML = empty("No recordings in these dates", ""); return; }
    const W = 560, H = 200, L = 40, B = 24, T = 10, Rr = 12;
    const xAt = (i) => L + (days.length === 1 ? (W - L - Rr) / 2 : (i * (W - L - Rr)) / (days.length - 1));
    const yAt = (v) => T + ((100 - v) * (H - T - B)) / 100;
    let g = "";
    [0, 50, 75, 100].forEach((v) => {
      g += `<line class="bgl${v === LOW ? " line75" : ""}" x1="${L}" x2="${W - Rr}" y1="${yAt(v)}" y2="${yAt(v)}"/>`
        + `<text class="baxis left" x="${L - 4}" y="${yAt(v) + 3}">${v}%</text>`;
    });
    const pts = days.map((d, i) => `${xAt(i).toFixed(1)},${yAt(d.full_sound_pct).toFixed(1)}`).join(" ");
    if (days.length > 1) g += `<polyline class="bline" points="${pts}"/>`;
    days.forEach((d, i) => {
      g += `<circle class="bpt${d.full_sound_pct < LOW ? " low" : ""}" cx="${xAt(i).toFixed(1)}" cy="${yAt(d.full_sound_pct).toFixed(1)}" r="3.5"`
        + ` data-tip="${esc(`${d.date}: ${Math.round(d.full_sound_pct)}% full sound (${d.full_sound} of ${d.recordings})`)}"/>`;
    });
    const step = Math.max(1, Math.ceil(days.length / 6));
    days.forEach((d, i) => {
      if (i % step === 0 || i === days.length - 1) {
        const end = i === days.length - 1 && days.length > 1 ? " left" : "";
        g += `<text class="baxis${end}" x="${xAt(i).toFixed(1)}" y="${H - 6}">${esc(d.date.slice(5))}</text>`;
      }
    });
    $("bTrend").innerHTML = `<svg viewBox="0 0 ${W} ${H}" class="btrend" role="img"
      aria-label="Full sound by day, ${days.length} days">${g}</svg>`;
  }

  /* ---------------- ride on the Overview's redraw ---------------- */
  const overviewDraw = drawAll;
  drawAll = function (d) {        // eslint-disable-line no-global-assign
    overviewDraw(d);
    load(d);
  };
  if (LAST) load(LAST);
})();
