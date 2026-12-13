"use strict";

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const enc = encodeURIComponent;
const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));

async function api(url, opts) {
  const r = await fetch(url, opts);
  if (!r.ok) {
    let msg = r.statusText;
    try {
      const d = (await r.json()).detail;
      msg = typeof d === "string" ? d : JSON.stringify(d);
    } catch { /* keep statusText */ }
    throw new Error(msg);
  }
  return r.json();
}
const post = (url, body) => api(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body ?? {}) });

function fmtTime(s) {
  s = Math.max(0, Math.round(s));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), x = s % 60;
  const mm = String(m).padStart(h ? 2 : 1, "0"), xx = String(x).padStart(2, "0");
  return h ? `${h}:${mm}:${xx}` : `${mm}:${xx}`;
}
/** "1:02:03", "62:03", "3723" -> seconds; "" -> null; anything else -> NaN. */
function parseTime(str) {
  str = (str || "").trim();
  if (!str) return null;
  const p = str.split(":");
  if (p.length > 3 || p.some((x) => x.trim() === "" || Number.isNaN(Number(x)) || Number(x) < 0)) return NaN;
  return p.reduce((a, x) => a * 60 + Number(x), 0);
}
const fmtSize = (b) => (b >= 1e9 ? (b / 1e9).toFixed(1) + " GB" : Math.round(b / 1e6) + " MB");

const MIN_LEN = 1; // shortest period, seconds

const state = {
  info: null,    // probe result of the chosen video (+ .path)
  periods: [],   // sorted, never overlapping: {start, end, kind: "region"|"skip", rect: [x,y,w,h] | null}
  time: 0,       // playhead, seconds
  es: null,
  job: null,
  note: null,
  health: null,
};
const D = () => state.info?.duration || 0;

/* ================================================================== tabs */

function route() {
  const [tab, arg] = location.hash.slice(1).split("/");
  const t = tab === "library" ? "library" : "run";
  $("#view-run").hidden = t !== "run";
  $("#view-library").hidden = t !== "library";
  $$(".top nav a").forEach((a) => a.classList.toggle("on", a.dataset.tab === t));
  if (t === "library") loadLibrary(arg ? decodeURIComponent(arg) : null);
  else requestAnimationFrame(() => { sizeCanvas(); renderTimeline(); });
}
addEventListener("hashchange", route);

function setStatus(kind, text) {
  const el = $("#status");
  el.dataset.state = kind;
  $("span", el).textContent = text;
}

/* ================================================================== saved form values */

const FIELDS = { video: "#video", focus: "#focus", hint: "#hint", language: "#language", notesLang: "#notesLang", maxFrames: "#maxFrames" };
function saveForm() {
  const d = Object.fromEntries(Object.entries(FIELDS).map(([k, s]) => [k, $(s).value]));
  d.mode = state.preferScreen ? "screen" : modeValue(); // what the user chose, not what an audio file forced
  localStorage.setItem("vidimus.form", JSON.stringify(d));
}
function restoreForm() {
  try {
    const d = JSON.parse(localStorage.getItem("vidimus.form") || "{}");
    for (const [k, s] of Object.entries(FIELDS)) if (d[k] !== undefined) $(s).value = d[k];
    const mode = d.mode || (d.readScreen === false ? "audio" : "screen");
    $(`input[name="mode"][value="${mode === "audio" ? "audio" : "screen"}"]`).checked = true;
  } catch { /* ignore */ }
}
for (const s of ["#focus", "#hint", "#language", "#notesLang", "#maxFrames"]) $(s).addEventListener("change", saveForm);

/* mode: speech + screen, or speech only (always the case for an audio file) */
const modeValue = () => $('input[name="mode"]:checked').value;
const isAudioFile = () => !!state.info && !state.info.has_video;
const readScreen = () => modeValue() === "screen" && !isAudioFile();
function applyMode() {
  const audioFile = isAudioFile();
  const screenRadio = $('input[name="mode"][value="screen"]');
  if (audioFile && screenRadio.checked) { // show "Speech only" for an audio file, and give the choice back later
    state.preferScreen = true;
    $('input[name="mode"][value="audio"]').checked = true;
  } else if (!audioFile && state.preferScreen) {
    state.preferScreen = false;
    screenRadio.checked = true;
  }
  screenRadio.disabled = audioFile;
  const on = readScreen();
  $("#audioPanel").hidden = !audioFile;
  $("#screenTools").hidden = audioFile;
  $("#modeNote").textContent = audioFile ? "This is an audio file, so only the speech is used."
    : on ? "Also reads slides, code and demos on screen, and adds the key slides to the notes."
    : "Only the speech is used: faster, and the screen areas are ignored.";
  $("#view-run .work").classList.toggle("off", !on);
  $("#workOff").hidden = on;
  $("#workOff").textContent = audioFile ? "Audio file: there is no picture to read." : "Speech only: the screen is not read.";
  $("#maxFrames").disabled = !on;
  $("#frameWrap .placeholder").textContent = audioFile ? "Audio only · no picture" : "Choose a video to preview its frames";
}
$$('input[name="mode"]').forEach((r) => r.addEventListener("change", () => { state.preferScreen = false; applyMode(); saveForm(); }));

/* periods are remembered per video */
const periodsKey = () => "vidimus.periods:" + (state.info?.path || "");
function savePeriods() {
  if (state.info) localStorage.setItem(periodsKey(), JSON.stringify(state.periods));
}
function loadPeriods() {
  let list = [];
  try { list = JSON.parse(localStorage.getItem(periodsKey()) || "[]"); } catch { /* ignore */ }
  state.periods = (Array.isArray(list) ? list : [])
    .filter((p) => typeof p.start === "number" && typeof p.end === "number" && p.start < D())
    .map((p) => ({ start: p.start, end: Math.min(p.end, D()), kind: p.kind === "skip" ? "skip" : "region",
      rect: Array.isArray(p.rect) && p.rect.length === 4 ? p.rect : null }))
    .sort((a, b) => a.start - b.start)
    .filter((p, i, all) => i === 0 || p.start >= all[i - 1].end); // drop anything overlapping
}

/* ================================================================== video + preview */

async function loadVideo(raw) {
  const path = raw.trim().replace(/^"(.*)"$/, "$1"); // "Copy as path" in Explorer adds quotes
  $("#video").value = path;
  const prev = state.info?.path;
  state.info = null;
  setBusyUI();
  if (!path) { $("#videoInfo").textContent = ""; setFrameEmpty(); return; }
  try {
    const info = await api("/api/probe?path=" + enc(path));
    info.path = path;
    state.info = info;
    showVideoInfo();
    applyMode();
    if (info.has_video) {
      $("#frameWrap").style.setProperty("--ar", info.width / info.height);
      $("#frameWrap").classList.remove("empty");
    } else {
      $("#frameWrap").style.removeProperty("--ar");
      $("#frameWrap").classList.add("empty");
    }
    if (prev !== path) { loadPeriods(); state.time = 0; }
    $("#tlTrack").setAttribute("aria-valuemax", Math.floor(info.duration));
    renderAll();
    setTime(state.time || Math.min(60, info.duration * 0.1));
    saveForm();
  } catch (e) {
    $("#videoInfo").innerHTML = `<span class="error">${esc(e.message)}</span>`;
    setFrameEmpty();
  }
  setBusyUI();
}

function showVideoInfo() {
  const i = state.info;
  $("#videoInfo").innerHTML = `${esc(i.name)} · ${fmtTime(i.duration)} · ${i.has_video ? `${i.width}×${i.height}` : "audio only"}` +
    (i.has_notes ? ` · <a href="#library/${enc(i.out_name)}">notes exist</a>` : "");
}

function setFrameEmpty() {
  $("#frameWrap").classList.add("empty");
  state.periods = [];
  applyMode();
  renderAll();
}

let frameTimer = 0;
function setTime(t) {
  state.time = clamp(Math.round(t), 0, Math.floor(D()));
  positionHead();
  markActive();
  draw();
  clearTimeout(frameTimer);
  frameTimer = setTimeout(showFrame, 110);
}
function showFrame() {
  if (!state.info?.has_video) return;
  $("#frameWrap").classList.add("loading");
  $("#frame").src = `/api/frame?path=${enc(state.info.path)}&t=${state.time}`;
}
$("#frame").addEventListener("load", () => { $("#frameWrap").classList.remove("loading"); sizeCanvas(); });
$("#frame").addEventListener("error", () => $("#frameWrap").classList.remove("loading"));
$("#video").addEventListener("change", (e) => loadVideo(e.target.value));
$("#video").addEventListener("keydown", (e) => { if (e.key === "Enter") loadVideo(e.target.value); });

/* ================================================================== file browser */

const dlg = $("#browse");
async function browse(path) {
  try {
    const d = await api("/api/browse?path=" + enc(path || ""));
    $("#bPath").textContent = d.path || "This computer";
    $("#bUp").disabled = d.parent === null;
    $("#bUp").dataset.path = d.parent ?? "";
    $("#bList").innerHTML = d.entries.length
      ? d.entries.map((e) =>
          `<li data-type="${e.type}" data-path="${esc(e.path)}"><svg><use href="#i-${e.type === "dir" ? "folder" : e.media === "audio" ? "audio" : "film"}"/></svg>` +
          `<span class="nm">${esc(e.name)}</span>${e.size ? `<span class="sz">${fmtSize(e.size)}</span>` : ""}</li>`).join("")
      : `<li class="empty">No folders or videos here</li>`;
  } catch (e) {
    $("#bList").innerHTML = `<li class="empty">${esc(e.message)}</li>`;
  }
}
$("#browseBtn").addEventListener("click", () => {
  const v = $("#video").value.trim();
  const cut = Math.max(v.lastIndexOf("\\"), v.lastIndexOf("/"));
  dlg.showModal();
  browse(cut > 0 ? v.slice(0, cut) : state.health?.videos_dir);
});
$("#bUp").addEventListener("click", (e) => browse(e.currentTarget.dataset.path));
$("#bClose").addEventListener("click", () => dlg.close());
$("#bList").addEventListener("click", (e) => {
  const li = e.target.closest("li[data-path]");
  if (!li) return;
  if (li.dataset.type === "dir") browse(li.dataset.path);
  else { dlg.close(); loadVideo(li.dataset.path); }
});

/* ================================================================== periods: model */

/** Index of the period under time t (the last one also owns the very end of the video). */
function periodAt(t) {
  return state.periods.findIndex((p) => p.start <= t && (t < p.end || (p.end >= D() - 0.5 && t >= D() - 0.5)));
}
const activeIndex = () => periodAt(state.time);

/** The free stretch around t: [end of the previous period, start of the next one]. */
function gapAt(t) {
  let lo = 0, hi = D();
  for (const p of state.periods) {
    if (p.end <= t) lo = Math.max(lo, p.end);
    if (p.start > t) hi = Math.min(hi, p.start);
  }
  return [lo, hi];
}

/** Move a start that falls inside another period to that period's end. */
function snapStart(s, others) {
  for (const o of others) if (s >= o.start && s < o.end) s = o.end; // others are sorted, so one pass is enough
  return s;
}
const nextStart = (s, others) => Math.min(D(), ...others.filter((o) => o.start >= s).map((o) => o.start));

function sortPeriods() { state.periods.sort((a, b) => a.start - b.start); }

let msgTimer = 0;
function msg(text) {
  $("#tlMsg").textContent = text;
  clearTimeout(msgTimer);
  if (text) msgTimer = setTimeout(() => ($("#tlMsg").textContent = ""), 7000);
}

function addPeriod() {
  const t = state.time, a = activeIndex();
  const s = snapStart(t, state.periods);
  const e = nextStart(s, state.periods);
  if (e - s < MIN_LEN) { msg(`No free time after ${fmtTime(t)}: shorten a period first.`); return; }
  msg(a >= 0 ? `${fmtTime(t)} is inside period ${a + 1}, so the new period starts at its end (${fmtTime(s)}).` : "");
  state.periods.push({ start: s, end: e, kind: "region", rect: null });
  sortPeriods();
  savePeriods();
  renderAll();
  setTime(s);
}
$("#addPeriod").addEventListener("click", addPeriod);

/** A time typed into the list. Starts snap past earlier periods; ends stop at the next period. */
function editTime(i, field, text) {
  const v = parseTime(text), p = state.periods[i], others = state.periods.filter((_, j) => j !== i);
  if (Number.isNaN(v)) { msg("Write times as H:MM:SS, M:SS or seconds."); renderPeriods(); return; }
  if (field === "start") {
    const typed = clamp(v ?? 0, 0, D());
    const s = snapStart(typed, others);
    const e = Math.min(p.end > s ? p.end : D(), nextStart(s, others));
    if (e - s < MIN_LEN) { msg(`No free time at ${fmtTime(typed)}.`); renderPeriods(); return; }
    msg(s !== typed ? `${fmtTime(typed)} is inside another period, so this one starts at its end (${fmtTime(s)}).` : "");
    p.start = s; p.end = e;
  } else {
    let e = v == null ? D() : clamp(v, 0, D());
    const limit = nextStart(p.start + 0.001, others);
    msg(e > limit ? `Period ${i + 1} now ends where the next one starts (${fmtTime(limit)}).` : "");
    e = Math.min(e, limit);
    if (e - p.start < MIN_LEN) { msg("The end must come after the start."); renderPeriods(); return; }
    p.end = e;
  }
  sortPeriods();
  savePeriods();
  renderAll();
  setTime(p.start);
}

/* ================================================================== periods: timeline */

const track = $("#tlTrack");
const pct = (t) => (D() ? (100 * t) / D() : 0).toFixed(4) + "%";

function renderTimeline() {
  const d = D();
  $("#timeline").classList.toggle("disabled", !d);
  $("#addPeriod").disabled = !d;
  if (!d) { $("#tlSegs").innerHTML = ""; $("#tlRuler").innerHTML = ""; positionHead(); return; }
  const W = track.clientWidth || 800;
  let html = "";

  // free time between periods = the whole screen is read
  let cursor = 0;
  const gaps = [];
  for (const p of state.periods) { if (p.start - cursor >= MIN_LEN) gaps.push([cursor, p.start]); cursor = p.end; }
  if (d - cursor >= MIN_LEN) gaps.push([cursor, d]);
  for (const [a, b] of gaps) if (((b - a) / d) * W > 110) html += `<div class="tl-gap" style="left:${pct(a)};width:${pct(b - a)}">whole screen</div>`;

  state.periods.forEach((p, i) => {
    const cls = p.kind === "skip" ? "skip" : p.rect ? "" : "norect";
    const label = p.kind === "skip" ? "skip" : p.rect ? "area" : "draw the area";
    const wide = ((p.end - p.start) / d) * W > 70;
    html += `<div class="tl-seg ${cls}" data-i="${i}" style="left:${pct(p.start)};width:${pct(p.end - p.start)}" title="Period ${i + 1}: ${fmtTime(p.start)}–${fmtTime(p.end)}">` +
      `<b>${i + 1}</b>${wide ? `<span>${label}</span>` : ""}</div>`;
    html += `<div class="tl-edge" data-i="${i}" data-side="start" style="left:${pct(p.start)}" title="Start ${fmtTime(p.start)}"></div>`;
    html += `<div class="tl-edge" data-i="${i}" data-side="end" style="left:${pct(p.end)}" title="End ${fmtTime(p.end)}"></div>`;
  });
  $("#tlSegs").innerHTML = html;

  const steps = [10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200];
  const step = steps.find((s) => d / s <= Math.max(2, Math.floor(W / 90))) || 7200;
  let ruler = "";
  for (let t = 0; t < d - step * 0.4; t += step) ruler += `<span class="${t ? "" : "first"}" style="left:${pct(t)}">${fmtTime(t)}</span>`;
  $("#tlRuler").innerHTML = ruler;

  markActive();
  positionHead();
}
new ResizeObserver(() => renderTimeline()).observe(track);

function positionHead() {
  $("#tlHead").style.left = pct(state.time);
  $("#timeLabel").textContent = D() ? `${fmtTime(state.time)} / ${fmtTime(D())}` : "0:00";
  $("#addPeriod").textContent = D() ? `Add period at ${fmtTime(state.time)}` : "Add period here";
  track.setAttribute("aria-valuenow", state.time);
  track.setAttribute("aria-valuetext", fmtTime(state.time));
}

function markActive() {
  const a = activeIndex();
  $$(".tl-seg").forEach((el) => el.classList.toggle("active", Number(el.dataset.i) === a));
  $$(".period[data-i]").forEach((el) => el.classList.toggle("active", Number(el.dataset.i) === a));
  const chip = $("#frameChip"), p = state.periods[a];
  chip.hidden = !state.info?.has_video;
  chip.textContent = !p ? "Whole screen · no period here"
    : `Period ${a + 1} · ${fmtTime(p.start)}–${fmtTime(p.end)} · ` +
      (p.kind === "skip" ? "skipped" : p.rect ? "reading the marked area" : "drag on the picture to mark the area");
  $("#frameWrap").classList.toggle("skip", p?.kind === "skip");
}

/* dragging on the track: scrub the playhead, or move a period edge (shared edges move together) */
const timeAt = (clientX) => {
  const b = track.getBoundingClientRect();
  return clamp((clientX - b.left) / b.width, 0, 1) * D();
};
let tdrag = null;
track.addEventListener("pointerdown", (e) => {
  if (!D() || e.button !== 0) return;
  const edge = e.target.closest(".tl-edge");
  if (edge) {
    const i = Number(edge.dataset.i), side = edge.dataset.side, P = state.periods;
    let pair = null;
    if (side === "end" && P[i + 1] && Math.abs(P[i + 1].start - P[i].end) < 0.5) pair = [i, i + 1];
    if (side === "start" && P[i - 1] && Math.abs(P[i - 1].end - P[i].start) < 0.5) pair = [i - 1, i];
    tdrag = { mode: pair ? "pair" : side, i, pair };
  } else {
    tdrag = { mode: "scrub" };
    setTime(timeAt(e.clientX));
  }
  track.setPointerCapture(e.pointerId);
  e.preventDefault();
});
track.addEventListener("pointermove", (e) => {
  showHover(e.clientX);
  if (!tdrag) return;
  const t = Math.round(timeAt(e.clientX)), P = state.periods;
  if (tdrag.mode === "scrub") return setTime(t);
  let show;
  if (tdrag.mode === "pair") {
    const [a, b] = tdrag.pair;
    show = P[a].end = P[b].start = clamp(t, P[a].start + MIN_LEN, P[b].end - MIN_LEN);
  } else if (tdrag.mode === "start") {
    const p = P[tdrag.i];
    show = p.start = clamp(t, P[tdrag.i - 1]?.end ?? 0, p.end - MIN_LEN);
  } else {
    const p = P[tdrag.i];
    p.end = clamp(t, p.start + MIN_LEN, P[tdrag.i + 1]?.start ?? D());
    show = p.end - 1; // the last second that still belongs to the period
  }
  renderTimeline();
  setTime(show);
});
function endTrackDrag() {
  if (!tdrag) return;
  if (tdrag.mode !== "scrub") { savePeriods(); renderPeriods(); }
  tdrag = null;
}
for (const t of ["pointerup", "pointercancel", "lostpointercapture"]) track.addEventListener(t, endTrackDrag);
track.addEventListener("pointerleave", () => { if (!tdrag) $("#tlHover").hidden = true; });
track.addEventListener("keydown", (e) => {
  const step = e.shiftKey ? 10 : 1;
  const k = { ArrowLeft: -step, ArrowRight: step, PageDown: -60, PageUp: 60 }[e.key];
  if (k) setTime(state.time + k);
  else if (e.key === "Home") setTime(0);
  else if (e.key === "End") setTime(D());
  else return;
  e.preventDefault();
});
function showHover(clientX) {
  if (!D()) return;
  const h = $("#tlHover"), t = timeAt(clientX);
  h.hidden = false;
  h.style.left = pct(t);
  $("span", h).textContent = fmtTime(t);
}

/* ================================================================== periods: list */

function renderPeriods() {
  const el = $("#periods");
  if (!state.periods.length) {
    el.innerHTML = `<div class="period empty">${state.info
      ? "No periods: the whole screen is read. Draw on the picture to read only part of it."
      : "Choose a video first."}</div>`;
    return;
  }
  el.innerHTML = state.periods.map((p, i) => {
    const toEnd = p.end >= D() - 0.5;
    const status = p.kind === "skip" ? `<span class="state">nothing is read</span>`
      : p.rect ? `<span class="state">area marked</span>` : `<span class="state warn">draw the area on the picture</span>`;
    return `
    <div class="period" data-i="${i}">
      <span class="num">${i + 1}</span>
      <input class="tm" data-f="start" value="${fmtTime(p.start)}" aria-label="Start of period ${i + 1}" spellcheck="false">
      <span class="dash">–</span>
      <input class="tm" data-f="end" value="${toEnd ? "" : fmtTime(p.end)}" placeholder="end" aria-label="End of period ${i + 1}" spellcheck="false">
      <select data-f="kind" aria-label="What to read in period ${i + 1}">
        <option value="region" ${p.kind === "region" ? "selected" : ""}>Read an area</option>
        <option value="skip" ${p.kind === "skip" ? "selected" : ""}>Skip the screen</option>
      </select>
      ${p.kind === "region" ? `<span class="presets">${["left", "right", "full"].map((k) =>
        `<button class="btn sm" data-act="${k}">${k[0].toUpperCase() + k.slice(1)}</button>`).join("")}</span>` : ""}
      ${status}
      <button class="x" data-act="del" aria-label="Remove period ${i + 1}" title="Remove">&times;</button>
    </div>`;
  }).join("");
  markActive();
}

const PRESETS = { left: [0, 0, 0.5, 1], right: [0.5, 0, 0.5, 1], full: [0, 0, 1, 1] };
$("#periods").addEventListener("click", (e) => {
  const row = e.target.closest(".period[data-i]");
  if (!row || e.target.matches("input, select")) return;
  const i = Number(row.dataset.i), act = e.target.dataset.act, p = state.periods[i];
  if (act === "del") {
    state.periods.splice(i, 1);
    msg("");
  } else if (PRESETS[act]) {
    p.rect = [...PRESETS[act]];
  }
  savePeriods();
  renderAll();
  if (act !== "del" && activeIndex() !== i) setTime(p.start);
});
$("#periods").addEventListener("input", (e) => {
  if (e.target.classList.contains("tm")) e.target.classList.toggle("bad", Number.isNaN(parseTime(e.target.value)));
});
$("#periods").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && e.target.classList.contains("tm")) e.target.blur();
});
$("#periods").addEventListener("change", (e) => {
  const f = e.target.dataset.f;
  if (!f) return;
  const i = Number(e.target.closest(".period").dataset.i);
  if (f === "kind") {
    state.periods[i].kind = e.target.value;
    savePeriods();
    renderAll();
    setTime(state.periods[i].start);
  } else {
    editTime(i, f, e.target.value);
  }
});

function renderAll() {
  renderTimeline();
  renderPeriods();
  draw();
}

/* ================================================================== periods: drawing the area */

const cv = $("#overlay");
function sizeCanvas() {
  const dpr = devicePixelRatio || 1;
  cv.width = Math.round(cv.clientWidth * dpr);
  cv.height = Math.round(cv.clientHeight * dpr);
  draw();
}
new ResizeObserver(sizeCanvas).observe($("#frameWrap"));

/** The video frame may be letterboxed inside the canvas; map normalized frame coords to canvas pixels. */
function frameBox() {
  const w = cv.width, h = cv.height, ar = state.info ? state.info.width / state.info.height : 16 / 9;
  let fw = w, fh = w / ar;
  if (fh > h) { fh = h; fw = h * ar; }
  return { x: (w - fw) / 2, y: (h - fh) / 2, w: fw, h: fh };
}

function draw() {
  const ctx = cv.getContext("2d");
  ctx.clearRect(0, 0, cv.width, cv.height);
  const p = state.periods[activeIndex()];
  if (!state.info || !p) return;
  const dpr = devicePixelRatio || 1, B = frameBox();
  if (p.kind === "skip") {
    ctx.fillStyle = "rgba(0,0,0,.62)";
    ctx.fillRect(B.x, B.y, B.w, B.h);
    ctx.fillStyle = "#fff";
    ctx.font = `${15 * dpr}px system-ui, sans-serif`;
    ctx.textAlign = "center";
    ctx.fillText("The screen is not read in this period", B.x + B.w / 2, B.y + B.h / 2);
    return;
  }
  if (!p.rect) return;
  const accent = getComputedStyle(document.documentElement).getPropertyValue("--accent").trim();
  const [x, y, w, h] = [B.x + p.rect[0] * B.w, B.y + p.rect[1] * B.h, p.rect[2] * B.w, p.rect[3] * B.h];
  ctx.fillStyle = "rgba(0,0,0,.6)";
  ctx.beginPath();
  ctx.rect(B.x, B.y, B.w, B.h);
  ctx.rect(x, y, w, h);
  ctx.fill("evenodd");
  ctx.strokeStyle = accent;
  ctx.lineWidth = 2 * dpr;
  ctx.strokeRect(x, y, w, h);
  ctx.fillStyle = accent;
  for (const [cx, cy] of [[x, y], [x + w, y], [x, y + h], [x + w, y + h]]) ctx.fillRect(cx - 4 * dpr, cy - 4 * dpr, 8 * dpr, 8 * dpr);
}

/* drawing, moving and resizing the rectangle of the period under the playhead */
let drag = null;
function pointNorm(e) {
  const b = cv.getBoundingClientRect(), dpr = cv.width / b.width, B = frameBox();
  return [clamp(((e.clientX - b.left) * dpr - B.x) / B.w, 0, 1), clamp(((e.clientY - b.top) * dpr - B.y) / B.h, 0, 1)];
}
const rectFrom = (a, b) => [Math.min(a[0], b[0]), Math.min(a[1], b[1]), Math.abs(a[0] - b[0]), Math.abs(a[1] - b[1])];

cv.addEventListener("pointerdown", (e) => {
  if (!state.info || e.button !== 0) return;
  let a = activeIndex(), created = false;
  if (a >= 0 && state.periods[a].kind === "skip") return;
  if (a < 0) { // free time: the new period covers the whole free stretch around the playhead
    const [s, en] = gapAt(state.time);
    if (en - s < MIN_LEN) return;
    state.periods.push({ start: s, end: en, kind: "region", rect: null });
    sortPeriods();
    a = activeIndex();
    created = true;
  }
  const r = state.periods[a], p = pointNorm(e), B = frameBox();
  const slop = 12 * (cv.width / cv.getBoundingClientRect().width) / B.w; // ~12 css px, normalized
  drag = { r, start: p, mode: "new", before: r.rect && [...r.rect], created };
  if (r.rect) {
    const [x, y, w, h] = r.rect;
    const corner = [[x, y], [x + w, y], [x, y + h], [x + w, y + h]]
      .findIndex(([cx, cy]) => Math.abs(cx - p[0]) < slop && Math.abs(cy - p[1]) < slop * (B.w / B.h));
    if (corner >= 0) { drag.mode = "resize"; drag.anchor = [[x + w, y + h], [x, y + h], [x + w, y], [x, y]][corner]; }
    else if (p[0] >= x && p[0] <= x + w && p[1] >= y && p[1] <= y + h) { drag.mode = "move"; drag.offset = [p[0] - x, p[1] - y]; }
  }
  cv.setPointerCapture(e.pointerId);
});
cv.addEventListener("pointermove", (e) => {
  if (!drag) return;
  const p = pointNorm(e), r = drag.r;
  if (drag.mode === "move") {
    const [, , w, h] = r.rect;
    r.rect = [clamp(p[0] - drag.offset[0], 0, 1 - w), clamp(p[1] - drag.offset[1], 0, 1 - h), w, h];
  } else {
    r.rect = rectFrom(drag.mode === "resize" ? drag.anchor : drag.start, p);
  }
  draw();
});
function endDrag() {
  if (!drag) return;
  const { r, created, before } = drag;
  drag = null;
  if (!r.rect || r.rect[2] < 0.01 || r.rect[3] < 0.01) { // a click, not a drag
    if (created) state.periods.splice(state.periods.indexOf(r), 1);
    else r.rect = before;
  } else if (created) {
    msg(`Period ${state.periods.indexOf(r) + 1} covers the free time ${fmtTime(r.start)}–${fmtTime(r.end)}. Drag its edges on the timeline to change that.`);
  }
  savePeriods();
  renderAll();
}
for (const t of ["pointerup", "pointercancel", "lostpointercapture"]) cv.addEventListener(t, endDrag);

/* ================================================================== starting and following a run */

function setBusyUI() {
  const running = state.job?.state === "running";
  $("#start").disabled = running || !state.info;
  $("#start").textContent = running ? "Running…" : "Start";
}

function collectMasks() {
  if (!readScreen()) return [];
  return state.periods.map((p, i) => {
    if (p.kind === "region" && !p.rect) throw new Error(`Period ${i + 1} has no area yet: draw it on the picture, or set it to "Skip the screen".`);
    return { start: p.start, end: p.end >= D() - 0.5 ? null : p.end, kind: p.kind, rect: p.kind === "region" ? p.rect : null };
  });
}

function formError(text) {
  $("#formError").textContent = text || "";
  $("#formError").hidden = !text;
}

$("#start").addEventListener("click", async () => {
  formError("");
  try {
    const job = await post("/api/jobs", {
      video: state.info.path,
      focus: $("#focus").value,
      hint: $("#hint").value,
      language: $("#language").value,
      notes_lang: $("#notesLang").value,
      no_frames: !readScreen(),
      max_frames: Number($("#maxFrames").value) || 150,
      redo: $("#redo").value,
      masks: collectMasks(),
    });
    saveForm();
    attach(job.id);
  } catch (e) {
    formError(e.message);
  }
});

$("#cancel").addEventListener("click", async () => {
  if (!state.job) return;
  $("#cancel").disabled = true;
  try { await post(`/api/jobs/${state.job.id}/cancel`); } catch (e) { formError(e.message); }
});

function closeStream() {
  state.es?.close();
  state.es = null;
}

function attach(id) {
  closeStream();
  $("#log").textContent = "";
  $("#runBox").hidden = false;
  const es = new EventSource(`/api/jobs/${id}/events`);
  state.es = es;
  es.onmessage = (ev) => {
    const d = JSON.parse(ev.data);
    appendLog(d.lines);
    renderJob(d.job);
    if (d.job.state !== "running") closeStream();
  };
  es.onerror = () => { if (es.readyState === EventSource.CLOSED) closeStream(); };
}

function appendLog(lines) {
  if (!lines.length) return;
  const pre = $("#log");
  const stick = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 24;
  pre.textContent += lines.join("\n") + "\n";
  if (stick) pre.scrollTop = pre.scrollHeight;
}
$("#showLog").addEventListener("click", () => { $("#logDlg").showModal(); const pre = $("#log"); pre.scrollTop = pre.scrollHeight; });
$("#logClose").addEventListener("click", () => $("#logDlg").close());

const STAGE_TEXT = { pending: "Waiting", running: "Running", done: "Done", cached: "Cached", skipped: "Skipped", failed: "Failed", cancelled: "Cancelled" };

function renderJob(j) {
  const prev = state.job?.state;
  state.job = j;
  $("#jobTitle").textContent = j.video;
  $("#jobTitle").title = j.video;
  $("#elapsed").textContent = fmtTime(j.elapsed);
  j.stages.forEach((s, i) => {
    const el = $(`.stage[data-i="${i}"]`);
    el.dataset.state = s.state;
    $(".bar i", el).style.width = s.pct + "%";
    $(".st", el).textContent = s.state === "running" && s.text ? s.text : STAGE_TEXT[s.state];
  });
  const running = j.state === "running";
  $("#cancel").hidden = !running;
  $("#cancel").disabled = false;
  $("#openNotes").hidden = j.state !== "done";
  $("#jobError").hidden = j.state !== "failed";
  $("#jobError").textContent = j.error;
  setStatus(running ? "running" : j.state === "done" ? "done" : j.state === "failed" ? "failed" : "idle",
    { running: "Running", done: "Finished", failed: "Failed", cancelled: "Cancelled" }[j.state]);
  setBusyUI();
  if (prev === "running" && !running) {
    if (document.hidden) document.title = `Vidimus · ${STAGE_TEXT[j.state]}`;
    if (j.state === "done" && state.info?.out_name === j.out_name) {
      state.info.has_notes = true;
      showVideoInfo();
    }
  }
}
$("#openNotes").addEventListener("click", () => { location.hash = "#library/" + enc(state.job.out_name); });
addEventListener("focus", () => { document.title = "Vidimus"; });

/* ================================================================== notes library */

async function loadLibrary(name) {
  let items = [];
  try { items = await api("/api/results"); } catch { /* shown empty */ }
  $("#noteList").innerHTML = items.map((it) => `
    <button class="note-item" data-name="${esc(it.name)}">
      <b>${esc(it.title)}</b>
      <small>${new Date(it.mtime * 1000).toLocaleDateString()}${it.duration ? " · " + fmtTime(it.duration) : ""}</small>
    </button>`).join("") || `<p class="muted" style="padding:8px 12px">Nothing here yet.</p>`;
  const pick = name || state.note || items[0]?.name;
  if (pick && items.some((i) => i.name === pick)) openNote(pick);
  else { $("#noteBar").hidden = true; $("#note").innerHTML = `<p class="muted">No notes yet. Start a run to create some.</p>`; }
}
$("#noteList").addEventListener("click", (e) => {
  const b = e.target.closest(".note-item");
  if (b) location.hash = "#library/" + enc(b.dataset.name);
});

async function openNote(name) {
  try {
    const d = await api("/api/results/" + enc(name));
    state.note = name;
    $("#note").innerHTML = d.html;
    $("#noteBar").hidden = false;
    $("#dlNotes").href = `/files/${enc(name)}/notes.md`;
    $("#dlNotes").download = name + ".md";
    $$(".note-item").forEach((b) => b.classList.toggle("on", b.dataset.name === name));
    $("#view-library .work").scrollTop = 0;
  } catch (e) {
    $("#note").innerHTML = `<p class="error">${esc(e.message)}</p>`;
  }
}
$("#openFolder").addEventListener("click", () => state.note && post("/api/open/" + enc(state.note)).catch((e) => alert(e.message)));
$("#note").addEventListener("click", (e) => { if (e.target.tagName === "IMG") window.open(e.target.src, "_blank"); });

/* ================================================================== start up */

(async function init() {
  restoreForm();
  applyMode();
  renderAll();
  try {
    const h = await api("/api/health");
    state.health = h;
    if (h.problems.length) {
      $("#banner").innerHTML = `<b>Setup needed</b><ul>${h.problems.map((p) => `<li>${esc(p)}</li>`).join("")}</ul>`;
      $("#banner").hidden = false;
    }
  } catch { /* the page comes from the server, so this only fails while it restarts */ }
  try {
    const cur = await api("/api/jobs/current");
    if (cur) attach(cur.id);
  } catch { /* no run yet */ }
  const v = $("#video").value.trim();
  if (v) await loadVideo(v);
  route();
})();
