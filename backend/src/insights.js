/* ============================================================
   Insights charts (insights.py): built on beta 2 Dec 2026, on the real
   dashboard from 3 Dec 2026 at the owner's request.

   The same charts in two places:
     - the Overview: every hospital (or the Overview's chosen one);
     - Data & Lab: the hospital chosen there, drawn for one hospital.

   Charts: headline numbers; how the recordings sounded (donut); hospital
   performance (radar: patients recorded, confirmed by CMED, full sound, on
   the Jabra, ended normally); recording length; busiest hours (a heat map
   for many hospitals, a bar per hour for one); full sound by day.

   It uses dashboard.js's own helpers ($, api, esc, num, clinicName, empty,
   refresh), which classic scripts share. No inline style: positions are set
   through the DOM, as the page policy requires.
   ============================================================ */
(() => {
  "use strict";

  // 3 Dec 2026: "Microphone not reported" is no longer a slice (the owner:
  // not a requirement); such recordings are counted in a footnote instead.
  const KINDS = [
    { k: "jabra", name: "Jabra", what: "Sound all the way through, on the clinic's Jabra.",
      todo: "Nothing to do: this is how every recording should look." },
    { k: "pc_mic", name: "PC microphone",
      what: "Sound all the way through, but part or all of it on the laptop's own microphone.",
      todo: "Check the Jabra is plugged in and is the PC's microphone before the clinic opens." },
    { k: "partial", name: "Partial sound",
      what: "The sound began, then went for 10 seconds or more (the same rule as the sound map): "
        + "usually the Jabra's mute button, Windows taking the microphone, or a cable pulled during the visit.",
      todo: "Ask the doctor not to press mute, and check the cable is firm." },
    { k: "no_sound", name: "No sound",
      what: "Every part is completely silent: the microphone is muted, blocked or switched off.",
      todo: "Check the mute light and Windows' microphone privacy on that PC now. "
        + "These recordings cannot be recovered." },
  ];
  const AXES = [
    ["patients_recorded", "Patients recorded", "CMED patients that a recording was made for"],
    ["confirmed", "Confirmed by CMED", "recordings CMED confirmed, of those decided"],
    ["sound", "Full sound", "recordings with no silent stretch of 10 s or more"],
    ["jabra", "On the Jabra", "recordings made only on the Jabra"],
    ["ended_normally", "Ended normally", "next patient or consultation finished"],
  ];
  const LOW = 75;    // a measure under this is pointed out (never in red)
  const pct = (v) => (v == null ? "–" : `${Math.round(v)}%`);
  const mins = (v) => (v == null ? "–" : `${Number(v).toFixed(1)} min`);
  const hourName = (i) => (i === 0 ? "12 am" : i < 12 ? `${i} am` : i === 12 ? "12 pm" : `${i - 12} pm`);
  const hourShort = (i) => (i === 0 ? "12a" : i < 12 ? `${i}a` : i === 12 ? "12p" : `${i - 12}p`);
  const place = (root) => root.querySelectorAll("[data-left],[data-width],[data-height]").forEach((el) => {
    if (el.dataset.left) el.style.left = el.dataset.left;
    if (el.dataset.width) el.style.width = el.dataset.width;
    if (el.dataset.height) el.style.height = el.dataset.height;
  });

  /* ---------------- one radar ---------------- */
  function radar(m, big) {
    const W = big ? 440 : 160, H = big ? 280 : 150;
    const cx = W / 2, cy = big ? 136 : 74, R = big ? 92 : 52;
    const ang = (i) => -Math.PI / 2 + (i * 2 * Math.PI) / AXES.length;
    const at = (rr, i) => [cx + rr * Math.cos(ang(i)), cy + rr * Math.sin(ang(i))];
    const poly = (f) => AXES.map((_, i) => at(f(i), i).map((v) => v.toFixed(1)).join(",")).join(" ");
    let g = "";
    [0.25, 0.5, 0.75, 1].forEach((f) => {
      g += `<polygon class="brg${f === 0.75 ? " line75" : ""}" points="${poly(() => R * f)}"/>`;
    });
    AXES.forEach(([k, name], i) => {
      const [x, y] = at(R, i);
      g += `<line class="bspoke" x1="${cx}" y1="${cy}" x2="${x.toFixed(1)}" y2="${y.toFixed(1)}"/>`;
      if (big) {
        const [lx, ly] = at(R + 24, i);
        const anchor = Math.abs(lx - cx) < 8 ? "middle" : lx > cx ? "start" : "end";
        g += `<text class="baxis big" text-anchor="${anchor}" x="${lx.toFixed(1)}" y="${(ly + 2).toFixed(1)}">${esc(name)}</text>`
          + `<text class="bval" text-anchor="${anchor}" x="${lx.toFixed(1)}" y="${(ly + 16).toFixed(1)}">${pct(m[k])}</text>`;
      } else {
        const [lx, ly] = at(R + 11, i);
        g += `<text class="baxis" x="${lx.toFixed(1)}" y="${(ly + 4).toFixed(1)}">${i + 1}</text>`;
      }
    });
    g += `<polygon class="bshape" points="${poly((i) => (R * Math.max(0, m[AXES[i][0]] || 0)) / 100)}"/>`;
    AXES.forEach((a, i) => {
      if (m[a[0]] == null) return;
      const [x, y] = at((R * m[a[0]]) / 100, i);
      g += `<circle class="bdot${m[a[0]] < LOW ? " weak" : ""}" cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="${big ? 4 : 2.8}"/>`;
    });
    return `<svg viewBox="0 0 ${W} ${H}" aria-hidden="true">${g}</svg>`;
  }

  /* ---------------- one place on the page ---------------- */
  function Insights(name, opts) {
    const S = { cache: null, key: "", at: 0, seq: 0, pinned: "", root: null };
    const q = (sel) => S.root.querySelector(`[data-x="${sel}"]`);

    function mount() {
      if (S.root) return true;
      const anchor = opts.anchor();
      if (!anchor) return false;
      const sec = document.createElement("section");
      sec.className = `panel binsights ${name}`;
      sec.setAttribute("aria-labelledby", `h-ins-${name}`);
      sec.innerHTML = `
        <div class="head"><h3 id="h-ins-${name}" data-x="title">${esc(opts.title)}</h3>
          <span class="hint" data-x="hint">${esc(opts.hint)}</span></div>
        <div class="body">
          <div class="bkpis" data-x="kpis"></div>
          <div class="bgrid">
            <div class="bcard">
              <h4>How the recordings sounded</h4>
              <div class="bdonut"><svg data-x="donut" viewBox="0 0 200 200" role="img"
                   aria-label="Recordings by microphone and sound"></svg>
                <div class="bcentre"><b data-x="cn"></b><span data-x="cl"></span></div></div>
              <div class="blegend" data-x="legend"></div>
              <div class="binfo" data-x="info"></div>
              <p class="bfoot" data-x="foot" hidden></p>
            </div>
            <div class="bcard">
              <h4>Hospital performance</h4>
              <p class="bnote" data-x="rnote"></p>
              <div class="bradars" data-x="radars"></div>
              <ol class="baxes" data-x="axes">${AXES.map(([, n, what]) =>
                `<li><b>${esc(n)}</b>: ${esc(what)}</li>`).join("")}</ol>
            </div>
          </div>
          <div class="bgrid even">
            <div class="bcard">
              <h4>Recording length</h4>
              <p class="bnote">The dot is the median (half the recordings are shorter, half longer);
                the bar spans the middle half. "A day" is the median number of recordings on days with any.</p>
              <div data-x="lengths"></div>
            </div>
            <div class="bcard"><h4>Full sound by day</h4>
              <p class="bnote">Share of each day's recordings with no silent stretch of 10 s or more. Dashed line: ${LOW}%.</p>
              <div data-x="trend"></div></div>
          </div>
          <div class="bcard"><h4>Busiest hours</h4>
            <p class="bnote" data-x="hnote"></p>
            <div data-x="hours" class="bhours"></div></div>
        </div>`;
      opts.insert(anchor, sec);
      S.root = sec;

      const legend = q("legend"), donut = q("donut");
      legend.addEventListener("click", (e) => { const b = e.target.closest("[data-kind]"); if (b) pin(b.dataset.kind); });
      legend.addEventListener("mouseover", (e) => { const b = e.target.closest("[data-kind]"); if (b && !S.pinned) focusKind(b.dataset.kind); });
      legend.addEventListener("mouseleave", () => { if (!S.pinned) focusKind(""); });
      donut.addEventListener("click", (e) => { const s = e.target.closest("[data-kind]"); pin(s ? s.dataset.kind : ""); });
      donut.addEventListener("mouseover", (e) => { const s = e.target.closest("[data-kind]"); if (s && !S.pinned) focusKind(s.dataset.kind); });
      donut.addEventListener("mouseleave", () => { if (!S.pinned) focusKind(""); });
      donut.addEventListener("keydown", (e) => {
        const s = e.target.closest("[data-kind]");
        if (s && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); pin(s.dataset.kind); }
      });
      q("radars").addEventListener("click", (e) => {
        const b = e.target.closest("[data-hosp]");
        if (b && opts.pick) opts.pick(b.dataset.hosp);
      });
      return true;
    }

    async function load() {
      if (!mount()) return;
      const params = opts.params();
      const key = JSON.stringify(params) + (typeof MINE !== "undefined" && MINE ? "m" : "");
      if (S.cache && key === S.key && Date.now() - S.at < 25000) { draw(S.cache); return; }
      const seq = ++S.seq;
      try {
        const data = await api("/insights", params);
        if (seq !== S.seq) return;
        S.cache = data; S.key = key; S.at = Date.now();
        draw(data);
      } catch (err) {
        if (seq !== S.seq) return;
        q("kpis").innerHTML = empty("These charts could not load", err.message);
      }
    }

    function draw(x) {
      const list = (x.hospitals || []).filter((h) => h.recordings || (h.cmed && h.cmed.sent));
      const single = !!opts.params().hospital_id && list.length === 1;
      q("title").textContent = single && opts.singleTitle
        ? opts.singleTitle(clinicName(list[0].hospital_id) || list[0].hospital_id) : opts.title;
      drawKpis(x);
      drawDonut(x);
      drawRadars(list, single);
      drawLengths(x);
      if (single) drawHourBars(list[0]); else drawHeat(list);
      drawTrend(x);
    }

    /* headline numbers */
    function drawKpis(x) {
      const t = x.totals || {};
      const tone = (v) => (v == null ? "quiet" : v >= 95 ? "good" : v >= LOW ? "warn" : "bad");
      const k = (label, value, note, tn) =>
        `<div class="bkpi ${tn}"><span>${esc(label)}</span><b>${esc(value)}</b><small>${esc(note)}</small></div>`;
      q("kpis").innerHTML = [
        k("Recordings", num(t.recordings || 0), `${t.hours == null ? 0 : t.hours} hours`, "info"),
        k("Median recording", mins(t.minutes && t.minutes.median),
          t.minutes && t.minutes.p25 != null ? `middle half ${t.minutes.p25}–${t.minutes.p75} min` : "no recordings", "info"),
        k("Full sound", pct(t.full_sound), "no 10 s silent stretch", tone(t.full_sound)),
        k("Confirmed by CMED", pct(t.confirmed), "of those decided", tone(t.confirmed)),
        k("CMED patients recorded", pct(t.patients_recorded), "patients CMED sent", tone(t.patients_recorded)),
      ].join("");
    }

    /* donut */
    function drawDonut(x) {
      const counts = (x.totals && x.totals.kinds) || {};
      const parts = KINDS.filter((p) => (counts[p.k] || 0) > 0);
      const total = parts.reduce((s, p) => s + counts[p.k], 0);
      const svg = q("donut");
      const unknown = counts.unknown || 0;
      q("foot").hidden = !unknown;
      q("foot").textContent = unknown
        ? `${num(unknown)} more recording${unknown === 1 ? "" : "s"} had sound all the way through, from an older recorder that did not say which microphone; not shown.`
        : "";
      if (!total) {
        svg.innerHTML = `<circle cx="100" cy="100" r="73" class="bring"/>`;
        q("cn").textContent = "0";
        q("cl").textContent = "recordings";
        q("legend").innerHTML = "";
        q("info").textContent = "No recordings with sound data in these dates.";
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
      q("legend").innerHTML = parts.map((p) =>
        `<button type="button" data-kind="${p.k}" aria-pressed="false">`
        + `<i class="sw k-${p.k}" aria-hidden="true"></i><span>${esc(p.name)}</span>`
        + `<em>${num(counts[p.k])} · ${Math.round((counts[p.k] / total) * 100)}%</em></button>`).join("");
      if (S.pinned && !parts.some((p) => p.k === S.pinned)) S.pinned = "";
      focusKind(S.pinned);
    }

    function pin(kind) {
      S.pinned = S.pinned === kind ? "" : kind;
      focusKind(S.pinned);
    }

    function focusKind(kind) {
      const counts = (S.cache && S.cache.totals && S.cache.totals.kinds) || {};
      const total = KINDS.reduce((s, p) => s + (counts[p.k] || 0), 0);
      q("donut").classList.toggle("dim", !!kind);
      S.root.querySelectorAll("[data-kind]").forEach((el) => {
        const on = el.dataset.kind === kind;
        el.classList.toggle("on", on);
        if (el.tagName === "BUTTON") el.setAttribute("aria-pressed", String(on && S.pinned === kind));
      });
      const p = KINDS.find((k) => k.k === kind);
      if (!p) {
        q("cn").textContent = num(total);
        q("cl").textContent = "recordings";
        q("info").textContent = "Point at or tap a colour to see what it means and what to do.";
        return;
      }
      const n = counts[p.k] || 0, share = total ? Math.round((n / total) * 100) : 0;
      q("cn").textContent = `${share}%`;
      q("cl").textContent = p.name;
      q("info").innerHTML = `<b>${esc(p.name)}: ${num(n)} recordings (${share}%)</b>`
        + `<span>${esc(p.what)}</span><span><b>What to do:</b> ${esc(p.todo)}</span>`;
    }

    /* radars: small ones side by side, or one large one for one hospital */
    function drawRadars(list, single) {
      q("axes").hidden = single;
      q("rnote").textContent = single
        ? `Five shares, 0 to 100%. The bigger the shape, the better; the dashed ring is ${LOW}%.`
        : `Five shares, 0 to 100%. The bigger the shape, the better; the dashed ring is ${LOW}%. `
          + (opts.pick ? "Click a hospital to show only it." : "");
      if (!list.length) {
        q("radars").innerHTML = empty("No hospital has recordings in these dates", "");
        return;
      }
      const current = opts.params().hospital_id || "";
      q("radars").classList.toggle("one", single);
      q("radars").innerHTML = list.map((h) => {
        const m = h.measures || {};
        const known = AXES.filter(([k]) => m[k] != null);
        const worst = known.reduce((w, a) => (w == null || m[a[0]] < m[w[0]] ? a : w), null);
        const low = worst && m[worst[0]] < LOW;
        const tip = AXES.map(([k, n], i) => `${i + 1} ${n}: ${pct(m[k])}`).join(" · ");
        const sub = low ? `Lowest: ${worst[1]} ${pct(m[worst[0]])}` : `${num(h.recordings)} recordings`;
        if (single) {
          return `<div class="bradar big" aria-label="${esc(clinicName(h.hospital_id))}. ${esc(tip)}">`
            + radar(m, true) + `<span class="bsub${low ? " weak" : ""}">${esc(sub)}</span></div>`;
        }
        return `<button type="button" class="bradar" data-hosp="${esc(h.hospital_id)}"`
          + ` aria-pressed="${current === h.hospital_id}" data-tip="${esc(tip)}"`
          + ` aria-label="${esc(clinicName(h.hospital_id))}. ${esc(tip)}">`
          + radar(m, false)
          + `<span class="bname">${esc(clinicName(h.hospital_id))}</span>`
          + `<span class="bsub${low ? " weak" : ""}">${esc(sub)}</span></button>`;
      }).join("");
    }

    /* recording length */
    function drawLengths(x) {
      const list = (x.hospitals || []).filter((h) => h.minutes && h.minutes.median != null)
        .sort((a, b) => b.minutes.median - a.minutes.median);
      const box = q("lengths");
      if (!list.length) { box.innerHTML = empty("No recordings in these dates", ""); return; }
      const top = Math.max(5, ...list.map((h) => h.minutes.p75 || 0)) * 1.1;
      const at = (v) => `${Math.min(100, (v / top) * 100).toFixed(1)}%`;
      const ticks = [];
      for (let t = 0; t <= top; t += top > 30 ? 10 : 5) ticks.push(t);
      box.innerHTML = `<div class="blen head"><span></span><span class="bscale">${ticks.map((t) =>
        `<i data-left="${at(t)}">${t}</i>`).join("")}</span><span>Median</span><span>A day</span></div>`
        + list.map((h) => {
          const m = h.minutes, pd = h.per_day || {};
          const tip = `${clinicName(h.hospital_id)}: median ${m.median} min, middle half ${m.p25}–${m.p75} min, `
            + `${num(h.recordings)} recordings on ${num(h.days_recorded)} days`;
          return `<div class="blen" data-tip="${esc(tip)}"><span class="bname">${esc(clinicName(h.hospital_id))}</span>`
            + `<span class="btrack"><i class="biqr" data-left="${at(m.p25)}" data-width="${at(Math.max(0.05, m.p75 - m.p25))}"></i>`
            + `<i class="bmed" data-left="${at(m.median)}"></i></span>`
            + `<b>${mins(m.median)}</b><span>${pd.median == null ? "–" : num(Math.round(pd.median))}</span></div>`;
        }).join("");
      place(box);
    }

    /* busiest hours, many hospitals: a heat map, darker blue is busier */
    function drawHeat(list) {
      const box = q("hours");
      q("hnote").textContent = "Recordings started in each hour, clinic time. Darker blue is busier; "
        + "the last column is each hospital's busiest hour.";
      list = list.filter((h) => h.recordings);
      if (!list.length) { box.innerHTML = empty("No recordings in these dates", ""); return; }
      let lo = 23, hi = 0, max = 0;
      list.forEach((h) => h.hours_of_day.forEach((n, i) => {
        if (n) { lo = Math.min(lo, i); hi = Math.max(hi, i); max = Math.max(max, n); }
      }));
      lo = Math.min(lo, 8); hi = Math.max(hi, 20);
      const hours = [];
      for (let i = lo; i <= hi; i++) hours.push(i);
      const level = (n) => (!n ? 0 : Math.min(4, 1 + Math.floor((n / max) * 3.999)));
      box.innerHTML = `<table><thead><tr><th></th>${hours.map((i) =>
        `<th scope="col">${hourShort(i)}</th>`).join("")}<th scope="col">Busiest</th></tr></thead><tbody>`
        + list.map((h) => {
          const peak = h.hours_of_day.reduce((b, n, i) => (n > h.hours_of_day[b] ? i : b), 0);
          const days = Math.max(1, h.days_recorded || 1);
          return `<tr><th scope="row">${esc(clinicName(h.hospital_id))}</th>${hours.map((i) => {
            const n = h.hours_of_day[i] || 0;
            return `<td class="h${level(n)}" data-tip="${esc(`${clinicName(h.hospital_id)}, ${hourName(i)}: ${n} recordings (${(n / days).toFixed(1)} a day)`)}">`
              + `<span class="sr">${n}</span></td>`;
          }).join("")}<td class="bpeak">${hourName(peak)}</td></tr>`;
        }).join("") + `</tbody></table>`;
    }

    /* busiest hours, one hospital: a bar per hour, recordings a day */
    function drawHourBars(h) {
      const box = q("hours");
      const days = Math.max(1, h.days_recorded || 1);
      q("hnote").textContent = `Recordings started in each hour, clinic time: the average over `
        + `${num(days)} day${days === 1 ? "" : "s"} with recordings. The busiest hour is darker.`;
      const counts = h.hours_of_day || [];
      if (!counts.some((n) => n)) { box.innerHTML = empty("No recordings in these dates", ""); return; }
      let lo = 23, hi = 0;
      counts.forEach((n, i) => { if (n) { lo = Math.min(lo, i); hi = Math.max(hi, i); } });
      lo = Math.min(lo, 8); hi = Math.max(hi, 20);
      const max = Math.max(...counts);
      const peak = counts.indexOf(max);
      let bars = "";
      for (let i = lo; i <= hi; i++) {
        const n = counts[i] || 0, a = n / days;
        bars += `<div class="bbar${i === peak ? " peak" : ""}" data-tip="${esc(`${hourName(i)}: ${a.toFixed(1)} a day (${n} in all)`)}">`
          + `<em>${n ? a.toFixed(a < 10 ? 1 : 0) : ""}</em>`
          + `<i data-height="${max ? ((n / max) * 100).toFixed(1) : 0}%"></i>`
          + `<span>${hourShort(i)}</span></div>`;
      }
      box.innerHTML = `<div class="bbars">${bars}</div>`
        + `<p class="bnote">Busiest: <b>${hourName(peak)}</b>, about ${(max / days).toFixed(1)} recordings a day.</p>`;
      place(box);
    }

    /* full sound by day */
    function drawTrend(x) {
      const days = (x.sound_by_day || []).filter((d) => d.full_sound_pct != null);
      const box = q("trend");
      if (!days.length) { box.innerHTML = empty("No recordings in these dates", ""); return; }
      const W = 560, H = 200, L = 40, B = 24, T = 10, Rr = 12;
      const xAt = (i) => L + (days.length === 1 ? (W - L - Rr) / 2 : (i * (W - L - Rr)) / (days.length - 1));
      const yAt = (v) => T + ((100 - v) * (H - T - B)) / 100;
      let g = "";
      [0, 50, LOW, 100].forEach((v) => {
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
      box.innerHTML = `<svg viewBox="0 0 ${W} ${H}" class="btrend" role="img"
        aria-label="Full sound by day, ${days.length} days">${g}</svg>`;
    }

    return { load };
  }

  /* ---------------- the Overview: every hospital ---------------- */
  const overview = Insights("ov", {
    title: "Insights",
    hint: "Same dates and clinic as above",
    singleTitle: (h) => `Insights: ${h}`,
    anchor: () => $("kpis"),
    insert: (anchor, sec) => anchor.after(sec),
    params: () => ({ from: $("from").value, to: $("to").value, hospital_id: $("clinic").value }),
    pick: (hid) => {
      if (PORTAL && PORTAL.role === "collector") return;   // stays on their hospital
      $("clinic").value = $("clinic").value === hid ? "" : hid;
      refresh();
    },
  });
  const overviewDraw = drawAll;
  drawAll = function (d) {        // eslint-disable-line no-global-assign
    overviewDraw(d);
    overview.load();
  };
  if (LAST) overview.load();

  /* ---------------- Data & Lab: the hospital chosen there ---------------- */
  const datalab = Insights("dl", {
    title: "All hospitals at a glance",
    hint: "Same hospital and dates as the download",
    singleTitle: (h) => `${h} at a glance`,
    anchor: () => $("labPanel"),
    insert: (anchor, sec) => anchor.after(sec),
    params: () => ({ from: $("bFrom").value, to: $("bTo").value, hospital_id: $("bClinic").value }),
    pick: (hid) => {
      if (!Array.from($("bClinic").options).some((o) => o.value === hid)) return;
      $("bClinic").value = hid;
      $("bClinic").dispatchEvent(new Event("change"));
    },
  });
  const labLoad = loadLab;
  loadLab = function () {          // eslint-disable-line no-global-assign
    const done = labLoad();
    if (!$("labPanel").hidden) datalab.load();
    return done;
  };
})();
