/* ============================================================
   Usable audio (usability.py), 9 Dec 2026, the owner's request.

   For admins and researchers, in two places, under the Insights charts:
     - the Overview: every hospital (one row each);
     - Data & Lab: the hospital chosen there (one row per doctor).

   It answers: actual patients vs repeat recordings (and how long the repeats
   are); how many are short, have no sound, or partial sound; and how many
   minutes carry a microphone signal, with the reason for every minute that
   does not. Speech, noise and overlap are not judged yet - the panel says so.

   Data collectors see none of it (they see no recording lengths): the panel
   is never mounted for them, and the server refuses them too.

   Uses dashboard.js's helpers ($, api, esc, num, clinicName, empty, refresh).
   No inline style attributes: widths are set through the DOM (page policy).
   ============================================================ */
(() => {
  "use strict";

  const PARTS = [
    { k: "usable", name: "Usable (has signal)", tip: "Minutes with a microphone signal all through." },
    { k: "no_sound", name: "No sound", tip: "The whole recording had no signal: muted, blocked or switched-off microphone." },
    { k: "silent_gaps", name: "Silent gaps", tip: "Gaps of 3 s or more after the sound began: the Jabra's mute key, or the sound cut." },
    { k: "lost_to_end", name: "Lost to the end", tip: "The sound went and never came back in this recording." },
    { k: "too_short", name: "Too short", tip: "Recordings under 1.5 minutes: kept, not counted as a consultation." },
    { k: "silent_start", name: "Silent start", tip: "Silence before the sound first began." },
  ];
  // 9 Dec 2026: the speech, by level, and the grade A-E (usability.speech).
  const SPEECH = [
    { k: "good", name: "Good speech", tip: "Speech at -30 dBFS or louder: 81% of such seconds were transcribed." },
    { k: "fair", name: "Fair speech", tip: "Speech at -42 to -30 dBFS: 54% transcribed." },
    { k: "weak", name: "Weak speech", tip: "Speech below -42 dBFS: 28% transcribed." },
    { k: "quiet", name: "Pauses and room", tip: "Sound, but not above the room's own level: pauses, writing, waiting." },
    { k: "no_signal", name: "No signal", tip: "Digital silence: muted, blocked or switched-off microphone." },
  ];
  const GRADES = ["A", "B", "C", "D", "E"];
  const GRADE_TIP = {
    A: "A: 75% or more of the speech is good. Train on it as it is.",
    B: "B: half or more of the speech is good. Train on it as it is.",
    C: "C: a quarter or more good. Train on the good and fair parts only.",
    D: "D: mostly fair or weak speech. Keep for hard tests only.",
    E: "E: no sound. Nothing to use.",
  };
  const collector = () => typeof PORTAL !== "undefined" && PORTAL && PORTAL.role === "collector";
  const hrs = (v) => (v == null ? "–" : `${Number(v).toLocaleString(undefined, { maximumFractionDigits: 1 })} h`);
  const pct = (v) => (v == null ? "–" : `${Number(v).toFixed(v >= 99.95 || v === 0 ? 0 : 1)}%`);
  const place = (root) => root.querySelectorAll("[data-width]").forEach((el) => { el.style.width = el.dataset.width; });

  function shares(t) {
    const r = t.reasons_hours || {};
    const vals = { usable: t.usable_hours || 0, ...r };
    const sum = PARTS.reduce((s, p) => s + (vals[p.k] || 0), 0);
    return { vals, sum };
  }

  function bar(t, small) {
    const { vals, sum } = shares(t);
    if (!sum) return `<span class="hint">–</span>`;
    return `<span class="ubar${small ? " small" : ""}">` + PARTS.filter((p) => vals[p.k] > 0).map((p) =>
      `<i class="u-${p.k}" data-width="${((vals[p.k] / sum) * 100).toFixed(2)}%"`
      + ` data-tip="${esc(`${p.name}: ${hrs(vals[p.k])} (${Math.round((vals[p.k] / sum) * 100)}%)`)}"></i>`).join("")
      + `</span>`;
  }

  function speechBar(t, small) {
    const v = t.speech_hours || {};
    const sum = SPEECH.reduce((s, p) => s + (v[p.k] || 0), 0);
    if (!sum) return `<span class="hint">–</span>`;
    return `<span class="ubar${small ? " small" : ""}">` + SPEECH.filter((p) => v[p.k] > 0).map((p) =>
      `<i class="s-${p.k}" data-width="${((v[p.k] / sum) * 100).toFixed(2)}%"`
      + ` data-tip="${esc(`${p.name}: ${hrs(v[p.k])} (${Math.round((v[p.k] / sum) * 100)}%)`)}"></i>`).join("") + `</span>`;
  }

  function gradeBar(t) {
    const g = t.grades || {};
    const sum = GRADES.reduce((s, k) => s + (g[k] || 0), 0);
    if (!sum) return `<span class="hint">–</span>`;
    return `<span class="ubar small grades">` + GRADES.filter((k) => g[k] > 0).map((k) =>
      `<i class="g-${k}" data-width="${((g[k] / sum) * 100).toFixed(2)}%"`
      + ` data-tip="${esc(`Grade ${k}: ${num(g[k])} recordings (${Math.round((g[k] / sum) * 100)}%). ${GRADE_TIP[k]}`)}"></i>`).join("") + `</span>`;
  }

  function Panel(name, opts) {
    const S = { root: null, seq: 0, cache: null, key: "", at: 0 };
    const q = (sel) => S.root.querySelector(`[data-u="${sel}"]`);

    function mount() {
      if (S.root) return true;
      const anchor = opts.anchor();
      if (!anchor) return false;
      const sec = document.createElement("section");
      sec.className = `panel uaudio ${name}`;
      sec.setAttribute("aria-labelledby", `h-ua-${name}`);
      sec.innerHTML = `
        <div class="head"><h3 id="h-ua-${name}" data-u="title">Usable audio</h3>
          <span class="hint">Has a microphone signal. Speech, noise and two voices at once are not judged yet.</span></div>
        <div class="body">
          <div class="bkpis" data-u="kpis"></div>
          <div class="bcard"><h4>Speech by level</h4>
            <p class="bnote">Every second of every recording, in one place each: speech that stands 6 dB or more over the
              recording's own room level, split by how loud it is; the lines come from 1,167 lab transcripts. Point at a colour.</p>
            <div data-u="sbar"></div><div class="ulegend" data-u="slegend"></div>
            <h4 class="usub">Grades</h4>
            <div data-u="gbar"></div><div class="ulegend" data-u="glegend"></div></div>
          <div class="bcard"><h4>Minutes without a microphone signal, and why</h4>
            <p class="bnote">Every minute of every finished recording, in one place each. Point at a colour for its hours.</p>
            <div data-u="bar"></div><div class="ulegend" data-u="legend"></div>
            <p class="bnote" data-u="foot"></p></div>
          <div class="bcard"><h4 data-u="thead">By hospital</h4>
            <p class="bnote">Partial sound: a gap of 10 s or more after the sound began. Short: under 1.5 min.
              Repeat: another recording of a visit that has a longer one.</p>
            <div class="utable" data-u="table"></div></div>
        </div>`;
      opts.insert(anchor, sec);
      S.root = sec;
      sec.addEventListener("click", (e) => {
        const b = e.target.closest("[data-uhosp]");
        if (b && opts.pick) opts.pick(b.dataset.uhosp);
      });
      return true;
    }

    async function load() {
      if (collector()) return;
      if (!mount()) return;
      const params = opts.params();
      const key = JSON.stringify(params) + (typeof MINE !== "undefined" && MINE ? "m" : "");
      if (S.cache && key === S.key && Date.now() - S.at < 25000) { draw(S.cache); return; }
      const seq = ++S.seq;
      try {
        const data = await api("/usability", params);
        if (seq !== S.seq) return;
        S.cache = data; S.key = key; S.at = Date.now();
        draw(data);
      } catch (err) {
        if (seq !== S.seq) return;
        if (err && /403|collector/i.test(String(err.message))) { S.root.hidden = true; return; }
        q("kpis").innerHTML = empty("Usable audio could not load", err.message);
      }
    }

    function draw(x) {
      S.root.hidden = false;
      const t = x.totals || {};
      const k = (label, value, note, tone, tip) =>
        `<div class="bkpi ${tone}"${tip ? ` data-tip="${esc(tip)}"` : ""}><span>${esc(label)}</span>`
        + `<b>${esc(value)}</b><small>${esc(note)}</small></div>`;
      const judged = (t.usable_hours || 0) + (t.unusable_hours || 0);
      q("kpis").innerHTML = [
        k("Actual patients", num(t.actual_patients), "one recording per visit (the longest)", "info"),
        k("Repeat recordings", num(t.repeats),
          `${hrs(t.repeat_hours)}${t.repeat_median_minutes != null ? `, median ${t.repeat_median_minutes} min` : ""}`, "info",
          "Another recording of a visit that has a longer one. Kept; counted apart."),
        k("Short", num(t.short), "under 1.5 min", t.short ? "warn" : "good"),
        k("No sound", num(t.no_sound), "no signal at all", t.no_sound ? "bad" : "good"),
        k("Partial sound", num(t.partial), "a gap of 10 s or more", t.partial ? "warn" : "good"),
        k("Has a signal", hrs(t.usable_hours), `${pct(t.usable_pct)} of ${hrs(Math.round(judged * 10) / 10)}; ${hrs(t.unusable_hours)} not`,
          t.usable_pct == null ? "quiet" : t.usable_pct >= 95 ? "good" : t.usable_pct >= 85 ? "warn" : "bad"),
        k("Good speech", hrs((t.speech_hours || {}).good), `${pct(t.good_pct)} of all seconds; -30 dBFS or louder`,
          t.good_pct == null ? "quiet" : t.good_pct >= 50 ? "good" : t.good_pct >= 35 ? "warn" : "bad",
          "Speech the recogniser transcribed 81% of the time. Fair and weak speech are in the bar below."),
      ].join("");
      q("sbar").innerHTML = speechBar(t, false);
      const sv = t.speech_hours || {}, ssum = SPEECH.reduce((s, p) => s + (sv[p.k] || 0), 0);
      q("slegend").innerHTML = SPEECH.filter((p) => sv[p.k] > 0).map((p) =>
        `<span class="ulg" data-tip="${esc(p.tip)}"><i class="sw s-${p.k}" aria-hidden="true"></i>${esc(p.name)}`
        + ` <em>${hrs(sv[p.k])} · ${ssum ? Math.round((sv[p.k] / ssum) * 100) : 0}%</em></span>`).join("");
      q("gbar").innerHTML = gradeBar(t);
      const gv = t.grades || {}, gsum = GRADES.reduce((s, k) => s + (gv[k] || 0), 0);
      q("glegend").innerHTML = GRADES.map((g) =>
        `<span class="ulg" data-tip="${esc(GRADE_TIP[g])}"><i class="sw g-${g}" aria-hidden="true"></i>${g}`
        + ` <em>${num(gv[g] || 0)} · ${gsum ? Math.round(((gv[g] || 0) / gsum) * 100) : 0}%</em></span>`).join("");

      q("bar").innerHTML = bar(t, false);
      const { vals, sum } = shares(t);
      q("legend").innerHTML = PARTS.filter((p) => vals[p.k] > 0).map((p) =>
        `<span class="ulg" data-tip="${esc(p.tip)}"><i class="sw u-${p.k}" aria-hidden="true"></i>${esc(p.name)}`
        + ` <em>${hrs(vals[p.k])} · ${sum ? Math.round((vals[p.k] / sum) * 100) : 0}%</em></span>`).join("");
      const notes = [];
      if (t.measuring) notes.push(`${num(t.measuring)} finished recording${t.measuring === 1 ? " is" : "s are"} still being measured (a few minutes after it ends).`);
      if (t.still_recording) notes.push(`${num(t.still_recording)} still recording.`);
      q("foot").textContent = notes.join(" ");
      q("foot").hidden = !notes.length;

      const doctors = Array.isArray(x.doctors) && x.doctors.length && opts.byDoctor();
      const list = doctors ? x.doctors : (x.hospitals || []);
      q("thead").textContent = doctors ? `By doctor, ${clinicName(list[0].hospital_id) || list[0].hospital_id}` : "By hospital";
      if (!list.length) { q("table").innerHTML = empty("No recordings in these dates", ""); return; }
      const head = ["", "Recordings", "Actual", "Repeats", "Repeat h", "Short", "No sound", "Partial",
        "Good h", "Fair h", "Weak h", "Good %", "Speech", "Grades A–E"];
      const rows = list.map((h) => {
        const who = doctors ? esc(h.doctor_id)
          : (opts.pick && !collector()
            ? `<button type="button" class="ulink" data-uhosp="${esc(h.hospital_id)}">${esc(clinicName(h.hospital_id) || h.hospital_id)}</button>`
            : esc(clinicName(h.hospital_id) || h.hospital_id));
        const tone = h.good_pct == null ? "" : h.good_pct < 35 ? " bad" : h.good_pct < 50 ? " warn" : "";
        return `<tr><th scope="row">${who}</th><td>${num(h.recordings)}</td><td>${num(h.actual_patients)}</td>`
          + `<td>${num(h.repeats)}</td><td>${hrs(h.repeat_hours)}</td><td>${num(h.short)}</td>`
          + `<td>${num(h.no_sound)}</td><td>${num(h.partial)}</td>`
          + `<td>${hrs((h.speech_hours || {}).good)}</td><td>${hrs((h.speech_hours || {}).fair)}</td>`
          + `<td>${hrs((h.speech_hours || {}).weak)}</td><td class="upct${tone}">${pct(h.good_pct)}</td>`
          + `<td class="ucell">${speechBar(h, true)}</td><td class="ucell">${gradeBar(h)}</td></tr>`;
      }).join("");
      q("table").innerHTML = `<table><thead><tr>${head.map((h, i) =>
        `<th scope="col"${i ? "" : ` class="uname"`}>${esc(h)}</th>`).join("")}</tr></thead><tbody>${rows}</tbody></table>`;
      place(S.root);
    }

    return { load };
  }

  /* the Overview: every hospital */
  const overview = Panel("ov", {
    anchor: () => document.querySelector(".binsights.ov") || $("kpis"),
    insert: (anchor, sec) => anchor.after(sec),
    params: () => ({ from: $("from").value, to: $("to").value, hospital_id: $("clinic").value }),
    byDoctor: () => !!$("clinic").value,
    pick: (hid) => { $("clinic").value = $("clinic").value === hid ? "" : hid; refresh(); },
  });
  const ovDraw = drawAll;
  drawAll = function (d) {        // eslint-disable-line no-global-assign
    ovDraw(d);
    overview.load();
  };
  if (LAST) overview.load();

  /* Data & Lab: the hospital chosen there, one row per doctor */
  const datalab = Panel("dl", {
    anchor: () => document.querySelector(".binsights.dl") || $("labPanel"),
    insert: (anchor, sec) => anchor.after(sec),
    params: () => ({ from: $("bFrom").value, to: $("bTo").value, hospital_id: $("bClinic").value }),
    byDoctor: () => !!$("bClinic").value,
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
