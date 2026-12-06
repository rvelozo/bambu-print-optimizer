import { LayerView, parseLayer } from "./layerview.js";
import { featureColor, RAMP_CSS } from "./colors.js";
import { layerBars, layerLines, featureBars } from "./charts.js";
import { enableDrop, quitApp, STALE_NOTICE } from "./opener.js";
import { appStopped, baselineOf, COST_UNIT, delta, escapeHtml, fmtDelta, fmtGrams, fmtTime, latest, pollEvery, rebaseNote, roving, safeColor, seg,
  setRoving, withButton } from "./shared.js";
import { findSetting, nameOf, openPicker, valueText } from "./settingpicker.js";

const $ = (id) => document.getElementById(id);
const PID = (location.pathname.match(/^\/p\/([0-9a-f]{16})/) || [])[1];  // this project's id, from /p/<id>/
const state = {
  project: null, runs: [], plate: null, A: null, B: null, tab: "layers",
  layer: null, colorBy: "feature", showTravel: false, showSeams: false, overlay: false, fitted: null,
};
const analyses = new Map();    // run id -> promise of its analysis: one request, shared by everything that asks
const layerCache = new Map();  // "run id:layer" -> promise of that layer's toolpaths
const stamps = new Map();      // run id -> what its numbers were measured from (runStamp)
const retryAt = new Map();     // run id -> when a failed analysis request may be tried again
const tabs = new Map();   // extra tabs registered by later phases: name -> render(state, ctx)
const summaryHooks = [];  // extra summary stats: (state, runA, runB) -> html

async function api(path, opts = {}) {
  const res = await fetch(`/api/p/${PID}/${path}`, {
    method: opts.method || "GET",
    headers: opts.body ? { "Content-Type": "application/json" } : {},
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  const ctype = res.headers.get("Content-Type") || "";
  const data = ctype.includes("json") ? await res.json() : await res.arrayBuffer();
  if (!res.ok) {
    const err = new Error(data.error || `HTTP ${res.status}`);
    err.status = res.status;  // 503 while the project is still opening
    throw err;
  }
  return data;
}

const view = new LayerView({
  canvasA: $("canvas-a"), canvasB: $("canvas-b"), tooltip: $("tooltip"),
  plate: { bg: "#1e1b16", grid: "#2c2820" },
});

// ---- project and plates -------------------------------------------------------------

function plateTitle(p) {
  const names = p.objects.map((o) => o.name.replace(/\.stl$/i, "") + (o.copies > 1 ? ` ×${o.copies}` : ""));
  return names.join(", ") || "empty";
}

function renderPlates() {
  const nav = $("plates");
  nav.innerHTML = "";
  for (const p of state.project.plates) {
    const b = document.createElement("button");
    b.type = "button";
    if (p.index === state.plate) b.setAttribute("aria-current", "true");  // the plate that is showing
    b.innerHTML = (p.thumbnail ? `<img class="plate-thumb" alt="" src="${thumbnailUrl(p.index, true)}">` : "") +
      `Plate ${escapeHtml(p.index)}<span>${escapeHtml(plateTitle(p))}</span>`;
    b.onclick = () => selectPlate(p.index);
    nav.appendChild(b);
  }
}

function selectPlate(index) {
  state.plate = index;
  const base = baselineRun();
  state.A = base ? base.id : null;
  state.B = null;
  state.layer = null;
  state.fitted = null;
  renderPlates();
  renderRuns();
  refreshView();
  refreshTryRows();
}

// The plate picture saved in the project, by plate number
const thumbnailUrl = (index, small = false) => `/api/p/${PID}/thumbnail/${seg(index)}${small ? "?size=small" : ""}`;

const plateRuns = () => state.runs.filter((r) => r.plate === state.plate);
const baselineRun = () => baselineOf({ state });
const runById = (id) => state.runs.find((r) => r.id === id);

// ---- runs ---------------------------------------------------------------------------

// A run's difference from the current settings, in the runs list ("same" when it is below what is shown)
function deltaSpan(v, base, kind) {
  if (base == null || v == null) return "";
  const d = delta(kind, v - base);
  return ` <span class="${d.cls}">${d.text}</span>`;
}

let runsSignature = "";
function renderRuns(force = true) {
  // everything a row shows or decides with: a change in any of it redraws the list
  const sig = JSON.stringify([state.plate, state.A, state.B, plateRuns().map((r) => [r.id, r.kind, r.status, r.label, r.error, r.bambu_studio,
    !!r.pinned, (r.saved_as || []).length, r.slicer_label, r.metrics && [r.metrics.total_s, r.metrics.grams, r.metrics.support_s, r.metrics.rebase_missing]])]);
  if (!force && sig === runsSignature) return;
  runsSignature = sig;
  const list = $("runs");
  list.innerHTML = "";
  const base = baselineRun();
  const runs = plateRuns().filter((r) => (r.kind !== "search" && r.kind !== "revert") || r.pinned || r.id === state.A || r.id === state.B)
    .sort((a, b) => (a.kind === "baseline" ? -1 : b.kind === "baseline" ? 1 : a.created - b.created));
  for (const r of runs) {
    const li = document.createElement("li");
    li.className = "run" + (r.id === state.A ? " is-a" : "") + (r.id === state.B ? " is-b" : "");
    const m = r.metrics;
    let numbers = "";
    if (r.status === "done" && m) {
      const bm = base && base.metrics && r.id !== base.id ? base.metrics : null;
      numbers = `${fmtTime(m.total_s)}${bm ? deltaSpan(m.total_s, bm.total_s, "time") : ""}, ` +
                `${fmtGrams(m.grams)}${bm ? deltaSpan(m.grams, bm.grams, "grams") : ""}`;
      if (m.support_s > 0) numbers += `, <span class="bad">supports ${fmtTime(m.support_s)}</span>`;
      if (r.slicer_label) numbers += ` <span class="run-version" title="Sliced with ${escapeHtml(r.slicer_label)}">· ${escapeHtml(r.slicer_label)}</span>`;
    }
    const note = r.status === "done" ? rebaseNote(r) : "";
    const status = r.status === "done" ? "" :
      r.status === "error" ? `<div class="run-status error">${escapeHtml(r.error || "failed")}</div>` :
      `<div class="run-status">${{ queued: "Waiting to slice", slicing: "Slicing…", analysing: "Reading the G-code…" }[r.status] || escapeHtml(r.status)}</div>`;
    li.innerHTML = `
      <div class="run-label">${escapeHtml(r.label)}</div>
      <div class="run-pick">
        <button type="button" title="Show as A" aria-label="Show as A" aria-pressed="${r.id === state.A}" class="${r.id === state.A ? "on-a" : ""}" data-pick="A">A</button>
        <button type="button" title="Compare as B" aria-label="Compare as B" aria-pressed="${r.id === state.B}" class="${r.id === state.B ? "on-b" : ""}" data-pick="B">B</button>
      </div>
      <div class="run-numbers">${numbers}</div>
      ${note ? `<div class="run-note">${escapeHtml(note)}</div>` : ""}
      ${status}
      <div class="run-actions"></div>`;
    li.querySelector('[data-pick="A"]').onclick = () => { state.A = r.id; if (state.B === r.id) state.B = null; renderRuns(); refreshView(); };
    li.querySelector('[data-pick="B"]').onclick = () => { state.B = state.B === r.id ? null : r.id; if (state.A === r.id) state.A = baselineRun()?.id; renderRuns(); refreshView(); };
    const actions = li.querySelector(".run-actions");
    if (r.kind !== "baseline" && r.status === "done") actions.appendChild(actionButton("Save as .3mf", () => saveRun(r)));
    if (r.kind === "search" && r.pinned) actions.appendChild(actionButton("Unpin", async () => {
      await api(`runs/${seg(r.id)}/pin`, { method: "POST", body: { pinned: false } });
      if (state.B === r.id) state.B = null;
      await poll();
    }));
    if (r.status === "error") actions.appendChild(actionButton("Try again", async () => { await api(`runs/${seg(r.id)}/retry`, { method: "POST" }); await poll(); }));
    if (r.kind === "trial") actions.appendChild(actionButton("Remove", async () => {
      if (!window.confirm("Remove this run from the list? Its slice stays in the cache, so trying the same change again is quick.")) return;
      await api(`runs/${seg(r.id)}`, { method: "DELETE" });
      if (state.B === r.id) state.B = null;
      if (state.A === r.id) state.A = baselineRun()?.id;
      await poll();
    }));
    list.appendChild(li);
  }
}

function actionButton(text, fn) {
  const b = document.createElement("button");
  b.type = "button";
  b.className = "link";
  b.textContent = text;
  b.onclick = () => withButton(b, fn);  // off while it runs; a failure is said, not lost
  return b;
}

async function saveRun(r) {
  if (!state.project.dialogs) return savePrompt(r);
  // The macOS Save dialog asks for the name and place, and about replacing a file.
  try {
    const res = await api(`runs/${seg(r.id)}/save`, { method: "POST", body: { dialog: true } });
    if (!res.cancelled) window.alert(`Saved ${res.saved}\nIt is byte-for-byte the file that was sliced.`);
  } catch (e) {
    window.alert(e.message);
  }
}

async function savePrompt(r) {
  // Without a native dialog (Windows, Linux): ask for a path in the page.
  const dir = state.project.save_dir.replace(/[\\/]*$/, "/");
  const stem = state.project.name.replace(/\.3mf$/i, "");
  const safe = r.label.replace(/[^\w.=,+-]+/g, " ").trim().slice(0, 60);
  const dest = window.prompt("Save this variant as", `${dir}${stem} - ${safe}.3mf`);
  if (!dest) return;
  try {
    const res = await api(`runs/${seg(r.id)}/save`, { method: "POST", body: { path: dest } });
    window.alert(`Saved ${res.saved}\nIt is byte-for-byte the file that was sliced.`);
  } catch (e) {
    if (String(e.message).includes("already exists") && window.confirm(`${dest} already exists. Replace it?`)) {
      const res = await api(`runs/${seg(r.id)}/save`, { method: "POST", body: { path: dest, overwrite: true } });
      window.alert(`Saved ${res.saved}`);
    } else {
      window.alert(e.message);
    }
  }
}

// ---- the file on disk -----------------------------------------------------------------

let bannerState = "";
let lastBanner = { disk: "same", stale: false };
function renderBanner(disk, stale, silent = false) {
  const box = $("banner");
  const key = `${disk}|${stale}|${silent}`;
  if (key === bannerState) return;
  bannerState = key;
  const rows = [];
  if (silent) {
    rows.push(`<div class="banner-row"><span>Slicer optimizer isn't answering: it may have been quit or restarted. What this page shows may be out of date;
      it catches up by itself when the app is back.</span></div>`);
  }
  if (stale) rows.push(STALE_NOTICE);
  if (disk === "changed") {
    rows.push(`<div class="banner-row"><span>${escapeHtml(state.project.name)} changed on disk since it was loaded. These results are for the earlier version.</span>
      <button type="button" class="ghost" id="reload">Load the new version</button></div>`);
  } else if (disk === "missing") {
    rows.push(`<div class="banner-row"><span>${escapeHtml(state.project.name)} was moved or deleted. Its results stay here; to slice again, open the file from its new place.</span></div>`);
  }
  box.className = "banner" + ((disk === "missing" && !stale) || silent ? " bad" : "");
  box.innerHTML = rows.join("");
  box.hidden = !rows.length;
  if ($("reload")) $("reload").onclick = async () => {
    $("reload").disabled = true;
    try { await api("reload", { method: "POST" }); location.reload(); }
    catch (e) { $("reload").disabled = false; window.alert(e.message); }
  };
  if ($("stale-quit")) $("stale-quit").onclick = () => quitApp(state.waiting || 0);
}

function renderOlder(n) {
  const p = $("runs-older");
  p.hidden = !n;
  p.textContent = n ? `${n} run${n === 1 ? "" : "s"} of earlier versions of this file ${n === 1 ? "is" : "are"} hidden.` : "";
}

let otherState = "";
function renderOtherVersion(note) {
  // Runs another version of the slicer measured: hidden, never compared with this version's slices
  const box = $("runs-other");
  const key = JSON.stringify(note);
  if (key === otherState) return;
  otherState = key;
  box.hidden = !note;
  if (!note) { box.innerHTML = ""; return; }
  const n = Number(note.n) || 0, s = n === 1 ? "" : "s";
  const minutes = Math.max(1, Math.round(note.estimate_s / 60));
  box.innerHTML = `${n} run${s} measured with ${escapeHtml(note.versions.join(", "))} ${n === 1 ? "is" : "are"} hidden:
    another version slices the same file to other times, so ${n === 1 ? "it isn't" : "they aren't"} compared with ${escapeHtml(note.installed)}.
    <button type="button" class="link" id="remeasure">Re-measure ${n} run${s} with ${escapeHtml(note.installed)} (≈ ${minutes} min, estimate)</button>`;
  $("remeasure").onclick = async () => {
    $("remeasure").disabled = true;
    try { await api("remeasure", { method: "POST" }); await poll(); }
    catch (e) { $("remeasure").disabled = false; window.alert(e.message); }
  };
}

let silentPolls = 0;  // polls in a row with no answer at all (the app quit, or the network is gone)
async function poll() {
  if (appStopped()) return;
  try {
    const data = await api("runs");
    silentPolls = 0;
    state.runs = data.runs;
    state.waiting = data.waiting;
    forgetRemeasured();
    lastBanner = { disk: data.disk, stale: data.stale };
    renderBanner(data.disk, data.stale);
    renderOlder(data.older);
    renderOtherVersion(data.other_version);
  } catch (e) {
    // an error the app sent (503 while a project opens, say) is an answer; only silence counts
    if (e.status == null && ++silentPolls >= 3 && !appStopped()) renderBanner(lastBanner.disk, lastBanner.stale, true);
    return;
  }
  if (state.plate != null && !runById(state.A)) state.A = baselineRun()?.id;
  renderRuns(false);
  const a = runById(state.A), b = runById(state.B);
  const ready = (r) => r && r.status === "done" && !analyses.has(r.id) && (retryAt.get(r.id) || 0) <= Date.now();
  if (ready(a) || ready(b)) refreshView();
  else renderSummary();
}

// ---- analysis and layers ----------------------------------------------------------

// What a run's numbers and toolpaths were measured from. When it changes the run was measured
// again (another slicer version, a newer analysis), and what was cached for it is dropped.
function runStamp(r) {
  return [r.status, r.folder, r.sha, r.bambu_studio, r.started, r.metrics && r.metrics.v].join("|");
}

// A key for anything another tab caches per run: the same run measured again gets a new key.
const runKey = (run) => (run ? `${run.id}|${stamps.get(run.id) ?? runStamp(run)}` : "");

function forgetRemeasured() {
  const live = new Set();
  for (const r of state.runs) {
    live.add(r.id);
    const stamp = runStamp(r);
    if (stamps.get(r.id) === stamp) continue;
    if (stamps.has(r.id)) dropCached(r.id);
    stamps.set(r.id, stamp);
  }
  for (const id of [...stamps.keys()]) if (!live.has(id)) { stamps.delete(id); dropCached(id); }
}

function dropCached(id) {
  analyses.delete(id);
  retryAt.delete(id);
  for (const key of [...layerCache.keys()]) if (key.startsWith(`${id}:`)) layerCache.delete(key);
}

// One request per run, however many views ask while it loads. A failed request is forgotten, so
// it can be tried again (the poll waits a little before it does).
function analysisOf(run) {
  if (!run || run.status !== "done") return Promise.resolve(null);
  if (!analyses.has(run.id)) {
    const id = run.id;
    const p = api(`runs/${seg(id)}/analysis`);
    analyses.set(id, p);
    p.catch(() => { if (analyses.get(id) === p) { analyses.delete(id); retryAt.set(id, Date.now() + 10000); } });
  }
  return analyses.get(run.id);
}

function layerOf(run, index) {
  const key = `${run.id}:${index}`;
  if (!layerCache.has(key)) {
    if (layerCache.size > 40) layerCache.delete(layerCache.keys().next().value);
    const p = (async () => {
      const an = await analysisOf(run);
      return parseLayer(await api(`runs/${seg(run.id)}/layer/${seg(index)}`), ((an && an.ext_fields) || []).length || undefined);
    })();
    layerCache.set(key, p);
    p.catch(() => { if (layerCache.get(key) === p) layerCache.delete(key); });
  }
  return layerCache.get(key);
}

// One figure of the summary. label, value and delta.text are markup the caller built: anything
// from a file in them is already escaped.
function stat(label, value, delta, key) {
  return `<div class="stat"><div class="label">${key ? `<span class="key ${key}" style="background:var(--${key})"></span>` : ""}${label}</div>
          <div class="value">${value}</div>${delta ? `<div class="delta ${delta.cls}">${delta.text}</div>` : ""}</div>`;
}

function renderSummary() {
  const a = runById(state.A), b = runById(state.B);
  const box = $("summary");
  const plate = state.project && state.project.plates.find((p) => p.index === state.plate);
  if (plate && !plate.objects.length) { box.innerHTML = `<p class="muted">Plate ${escapeHtml(plate.index)} is empty in this project: nothing to slice.</p>`; return; }
  if (!a) { box.innerHTML = ""; return; }
  if (a.status === "error") { box.innerHTML = `<p class="error">Plate ${escapeHtml(a.plate)} couldn't be sliced: ${escapeHtml(a.error || "the slicer gave no reason")}</p>`; return; }
  if (a.status !== "done") { box.innerHTML = `<p class="muted">Slicing plate ${escapeHtml(a.plate)}. Times and previews appear when it's done.</p>`; return; }
  const ma = a.metrics, mb = b && b.status === "done" ? b.metrics : null;
  // B against A: "same in B" when the difference is below what is displayed, never a colored zero
  const d = (x, y, kind, more = "") => {
    if (y == null || x == null) return null;
    const dd = delta(kind, y - x);
    return dd.same ? { cls: "", text: "same in B" } : { cls: dd.cls, text: `B ${dd.text}${more}` };
  };
  const noise = mb && Math.abs(mb.total_s - ma.total_s) <= Math.max(ma.tolerance_s || 0, mb.tolerance_s || 0) ? " (within noise)" : "";
  let html = stat("Print time", fmtTime(ma.total_s), mb && d(ma.total_s, mb.total_s, "time", noise), "a");
  html += stat("Weight", fmtGrams(ma.grams), mb && d(ma.grams, mb.grams, "grams"));
  if (ma.cost != null) html += stat(`Filament cost <span class="unit-note">${COST_UNIT}</span>`, ma.cost.toFixed(2), mb && mb.cost != null && d(ma.cost, mb.cost, "cost"));
  html += stat("Supports", ma.support_s ? fmtTime(ma.support_s) : "none", mb && d(ma.support_s, mb.support_s, "time"));
  if (ma.flow_cap) html += stat(`Time near the ${escapeHtml(ma.flow_cap)} mm³/s cap`, fmtTime(ma.near_cap_s), mb && d(ma.near_cap_s, mb.near_cap_s, "time"));
  if (mb) html += stat("B", fmtTime(mb.total_s), null, "b");
  for (const hook of summaryHooks) html += hook(state, a, b) || "";
  // sliced without bringing a preset up to date: said next to the numbers it concerns
  const notes = [["A", rebaseNote(a)], ["B", mb ? rebaseNote(b) : ""]].filter(([, text]) => text);
  for (const [which, text] of notes) html += `<p class="summary-note">${notes.length > 1 || which === "B" ? `${which}: ` : ""}${escapeHtml(text)}</p>`;
  box.innerHTML = html;
}

// Why a view has nothing to draw for run A, as a line of markup
function emptyNote(a) {
  const plate = state.project && state.project.plates.find((p) => p.index === state.plate);
  if (plate && !plate.objects.length) return `<p class="muted">Plate ${escapeHtml(plate.index)} is empty: nothing to show.</p>`;
  if (a && a.status === "error") return `<p class="muted">Nothing to show: this plate couldn't be sliced.</p>`;
  if (a && a.status === "done") return `<p class="muted">This run's toolpaths aren't loaded.</p>`;
  return `<p class="muted">Appears when this plate has been sliced.</p>`;
}

function showViewError(message) {
  const p = $("view-error");
  if (p) { p.textContent = message || ""; p.hidden = !message; }
}

// Draws the open tab for runs A and B. Only the newest call draws: when the plate, the layer or
// a run changes while an analysis or a layer is still loading, the earlier call's answer is late
// and is dropped, so the page never shows one plate's toolpaths under another's name.
const viewRequests = latest();
async function refreshView() {
  const token = viewRequests.next();
  const current = () => viewRequests.current(token);
  renderSummary();
  const a = runById(state.A), b = runById(state.B);
  let aa = null, ab = null, failed = "";
  try {
    [aa, ab] = await Promise.all([analysisOf(a), analysisOf(b)]);
  } catch (e) {
    failed = `The toolpaths of this run couldn't be read: ${e.message}. It is tried again by itself.`;
  }
  if (!current()) return;
  showViewError(failed);
  const tab = state.tab;
  try {
    if (tab === "layers") await renderLayers(a, b, aa, ab, current);
    else if (tab === "time") renderTime(a, aa, ab);
    else if (tab === "flow") renderFlow(a, aa, ab);
    else if (tab === "features") renderFeatures(a, aa, ab);
    else if (tabs.has(tab)) await tabs.get(tab)();
  } catch (e) {
    if (current()) showViewError(`This view couldn't be drawn: ${e.message}`);
  }
}

function firstPrintedLayer(an) {
  const i = an.layers.findIndex((l) => l.ext_count > 0);
  return i < 0 ? 0 : i;
}

async function renderLayers(a, b, aa, ab, current = () => true) {
  const single = !ab || state.overlay;
  $("canvases").classList.toggle("single", single);
  $("pane-b").hidden = single;
  const slider = $("layer");
  slider.disabled = !aa;
  if (!aa) {
    // nothing sliced to show (yet): no toolpaths, and no layer, caption or legend left from before
    view.set({});
    slider.max = "0";
    slider.value = "0";
    $("layer-out").textContent = "";
    $("cap-a").textContent = "";
    $("cap-b").textContent = "";
    $("legend").innerHTML = emptyNote(a);
    return;
  }
  const n = aa.layers.length;
  slider.max = String(Math.max(0, n - 1));
  if (state.layer == null || state.layer >= n) state.layer = firstPrintedLayer(aa);
  slider.value = String(state.layer);
  const la = aa.layers[state.layer];
  const lb = ab && ab.layers[state.layer];
  $("layer-out").textContent = state.layer === 0 ? "Start G-code" : `Layer ${state.layer} of ${n - 1}, z ${la.z.toFixed(2)} mm`;
  const [da, db] = await Promise.all([layerOf(a, state.layer), lb ? layerOf(b, state.layer) : null]);
  if (!current()) return;  // another layer, run or plate was asked for while this one loaded
  const fitKey = `${a.id}|${single ? "1" : "2"}`;
  if (state.fitted !== fitKey) {
    const bb = ab ? [Math.min(aa.bbox[0], ab.bbox[0]), Math.min(aa.bbox[1], ab.bbox[1]), Math.max(aa.bbox[2], ab.bbox[2]), Math.max(aa.bbox[3], ab.bbox[3])] : aa.bbox;
    await new Promise(requestAnimationFrame);  // let the panes take their new size first
    if (!current()) return;
    view.fit(bb);
    state.fitted = fitKey;
  }
  view.set({ a: da, b: db, featuresA: aa.features, featuresB: ab ? ab.features : [], colorBy: state.colorBy,
             showTravel: state.showTravel, overlay: state.overlay && !!db, cap: aa.flow.cap,
             seamsA: la.seams, seamsB: lb ? lb.seams : [], showSeams: state.showSeams,
             filamentColors: filamentColors(aa) });
  // what each pane shows, for a screen reader; the legend below has the layer's times by feature
  const what = `${state.layer === 0 ? "the start G-code" : `layer ${state.layer} of ${n - 1}`}, toolpaths colored by ${state.colorBy === "width" ? "line width" : state.colorBy}`;
  const keys = "Up and Down change the layer, plus and minus zoom, Shift with an arrow moves the view.";
  $("canvas-a").setAttribute("aria-label", `${state.overlay && db ? "Runs A and B overlaid" : "Run A"}: ${what}. ${keys}`);
  $("canvas-b").setAttribute("aria-label", `Run B: ${what}. ${keys}`);
  $("cap-a").textContent = state.overlay && db ? `A (blue) and B (orange), ${fmtTime(la.time_s)} vs ${fmtTime(lb.time_s)}` : `A  ${fmtTime(la.time_s)} on this layer`;
  $("cap-b").textContent = lb ? `B  ${fmtTime(lb.time_s)} on this layer` : "";
  renderLegend(aa, la, ab && lb);
}

// slot (1-based) -> the filament's color, from the slicer's settings (checked: a color or a neutral gray)
export function filamentColors(an) {
  const out = {};
  for (const f of (an && an.filament && an.filament.filaments) || []) if (f.colour) out[f.slot] = safeColor(f.colour);
  return out;
}

function renderLegend(aa, la, lb) {
  const box = $("legend");
  if (state.overlay && lb) { box.innerHTML = `<span><span class="sw" style="background:var(--a)"></span>A</span><span><span class="sw" style="background:var(--b)"></span>B</span>`; return; }
  if (state.colorBy === "filament") {
    const colors = filamentColors(aa);
    const names = Object.fromEntries(((aa.filament && aa.filament.filaments) || []).map((f) => [f.slot, f.name]));
    const on = la.visits || [];
    box.innerHTML = on.length ? on.map((v) => {
      const slot = v.tool + 1, mm3 = v.part + v.tower + v.support + (v.other || 0);
      return `<span><span class="sw" style="background:${safeColor(colors[slot])}"></span>Filament ${escapeHtml(slot)}${names[slot] ? ` <span class="muted">${escapeHtml(names[slot])}</span>` : ""}: ` +
        `${mm3.toFixed(0)} mm³${v.tower ? `, ${Math.round(100 * v.tower / mm3)}% on the prime tower` : ""}</span>`;
    }).join("") + `<span class="muted">in the order they print on this layer</span>`
      : `<span class="muted">Nothing printed on this layer</span>`;
    return;
  }
  if (state.colorBy === "feature") {
    const roles = Object.entries(la.time_by_role).filter(([k]) => k !== "Undefined").sort((x, y) => y[1] - x[1]);
    const travel = la.time_by_role["Undefined"];
    box.innerHTML = roles.map(([k, t]) => `<span><span class="sw" style="background:${featureColor(k)}"></span>${escapeHtml(k)} ${fmtTime(t)}</span>`).join("") +
      (travel ? `<span class="muted">Travel ${fmtTime(travel)}</span>` : "");
    return;
  }
  const r = view.range;
  const unit = { speed: "mm/s", flow: "mm³/s", width: "mm" }[state.colorBy];
  const fmt = (v) => (state.colorBy === "width" ? v.toFixed(2) : v.toFixed(state.colorBy === "flow" ? 1 : 0));
  box.innerHTML = `<span>${fmt(r.min)} ${unit}<span class="ramp" style="background:${RAMP_CSS}"></span>${fmt(r.max)} ${unit}</span>` +
    (state.colorBy === "flow" && aa.flow.cap ? `<span class="muted">The filament's cap is ${escapeHtml(aa.flow.cap)} mm³/s</span>` : "");
}

function layerTip(aa, ab, i) {
  const l = aa.layers[i];
  const top = Object.entries(l.time_by_role).sort((x, y) => y[1] - x[1]).slice(0, 3)
    .map(([k, t]) => `${k === "Undefined" ? "Travel" : escapeHtml(k)} ${fmtTime(t)}`).join("<br>");
  const lb = ab && ab.layers[i];
  return `<strong>${i === 0 ? "Start G-code" : `Layer ${i}, z ${l.z.toFixed(2)}`}</strong><br>A ${fmtTime(l.time_s)}` +
    (lb ? `, B ${fmtTime(lb.time_s)} (${fmtDelta(lb.time_s - l.time_s)})` : "") + `<br><span class="muted">${top}</span>`;
}

function renderTime(a, aa, ab) {
  if (!aa) { $("time-chart").innerHTML = emptyNote(a); $("time-slowest").innerHTML = ""; return; }
  const n = aa.layers.length;
  layerBars($("time-chart"), {
    a: aa.layers.map((l) => l.time_s), b: ab ? Array.from({ length: n }, (_, i) => ab.layers[i]?.time_s || 0) : null,
    labels: (i) => (i === 0 ? "start" : String(i)), time: true, selected: state.layer, aria: "Time per layer",
    tip: (i) => layerTip(aa, ab, i), onPick: (i) => { state.layer = i; switchTab("layers"); },
  });
  const total = aa.total_s;
  const slow = aa.layers.map((l, i) => ({ ...l, i })).filter((l) => l.i > 0).sort((x, y) => y.time_s - x.time_s).slice(0, 5);
  $("time-slowest").innerHTML = `<h3>Slowest layers in A</h3><table class="table"><tr><th>Layer</th><th>Time</th><th>Share</th><th>Mostly</th></tr>` +
    slow.map((l) => {
      const [k] = Object.entries(l.time_by_role).sort((x, y) => y[1] - x[1])[0] || ["–"];
      return `<tr><td><button class="link" data-layer="${l.i}">Layer ${l.i}, z ${l.z.toFixed(2)}</button></td><td>${fmtTime(l.time_s)}</td><td>${(100 * l.time_s / total).toFixed(1)}%</td><td>${k === "Undefined" ? "Travel" : escapeHtml(k)}</td></tr>`;
    }).join("") + `</table><p class="muted small">Start G-code (heating, leveling, purge) takes ${fmtTime(aa.layers[0]?.time_s || 0)} before layer 1.</p>`;
  for (const btn of $("time-slowest").querySelectorAll("[data-layer]")) btn.onclick = () => { state.layer = +btn.dataset.layer; switchTab("layers"); };
}

function renderFlow(a, aa, ab) {
  if (!aa) { $("flow-chart").innerHTML = emptyNote(a); $("flow-notes").innerHTML = ""; return; }
  const n = aa.layers.length;
  const series = [
    { values: aa.layers.map((l) => l.p95_flow), color: "var(--a)", label: "A p95" },
    { values: aa.layers.map((l) => l.max_flow), color: "var(--a)", dash: "3 3", label: "A max" },
  ];
  if (ab) series.push({ values: Array.from({ length: n }, (_, i) => ab.layers[i]?.p95_flow || 0), color: "var(--b-line)", label: "B p95" });
  layerLines($("flow-chart"), {
    series, n, cap: aa.flow.cap, labels: (i) => (i === 0 ? "start" : String(i)), fmt: (v) => `${+v.toFixed(1)}`, aria: "Flow per layer",
    tip: (i) => {
      const l = aa.layers[i];
      const lb = ab && ab.layers[i];
      return `<strong>Layer ${i}</strong><br>A: 95% of extrusion at or below ${l.p95_flow.toFixed(1)} mm³/s, peak ${l.max_flow.toFixed(1)}<br>` +
        `${fmtTime(l.near_cap_s)} near the cap` + (lb ? `<br>B: ${lb.p95_flow.toFixed(1)} mm³/s, ${fmtTime(lb.near_cap_s)} near the cap` : "");
    },
  });
  const share = (an) => (100 * an.flow.near_cap_s / an.model_s).toFixed(0);
  if (!aa.flow.cap) {
    const caps = (aa.filament.filaments || []).map((f) => `${f.max_flow ?? "none"} (filament ${f.slot})`).join(", ");
    $("flow-notes").innerHTML = aa.filament.caps_differ
      ? `<p>The filaments on this plate have different flow caps: ${escapeHtml(caps)} mm³/s. Time near the cap is measured only when every filament on the plate has the same cap.</p>`
      : `<p>The filament profile sets no max volumetric speed, so there is no cap to compare against.</p>`;
    return;
  }
  $("flow-notes").innerHTML = `<p>A spends <strong>${fmtTime(aa.flow.near_cap_s)}</strong> (${share(aa)}% of the model time) printing at 95% or more of the ${escapeHtml(aa.flow.cap)} mm³/s cap` +
    (ab ? `; B spends ${fmtTime(ab.flow.near_cap_s)} (${share(ab)}%)` : "") + `. In those stretches only a higher cap (a faster filament profile, or a flow calibration) shortens the print.</p>` +
    `<p class="muted small">Solid line: 95% of the extrusion length is at or below this flow. Dashed: the layer's peak.</p>`;
}

function renderFeatures(a, aa, ab) {
  if (!aa) { $("feature-chart").innerHTML = emptyNote(a); $("feature-check").innerHTML = ""; return; }
  const fa = aa.time_by_feature, fb = ab ? ab.time_by_feature : {};
  const names = Object.keys(fa).filter((k) => k !== "Travel" && fa[k] > 0.5);
  for (const k of Object.keys(fb)) if (!names.includes(k) && k !== "Travel" && fb[k] > 0.5) names.push(k);
  names.sort((x, y) => (fa[y] || 0) - (fa[x] || 0));
  const rows = names.map((k) => ({ label: k === "Undefined" ? "Travel" : k, a: fa[k] || 0, b: fb[k] || 0, color: k === "Undefined" ? "#38489b" : featureColor(k) }));
  featureBars($("feature-chart"), rows, { hasB: !!ab });
  const name = state.project.slicer ? state.project.slicer.name : "Bambu Studio";
  const tot = aa.bambu_total_s ?? aa.total_s;
  const fs = aa.bambu_time_by_feature || fa;  // added up as the slicer does, to compare like with like
  // Snapmaker Orca reports no time per feature (its numbers are then this tool's own): only the totals compare
  const slicer = a.metrics.feature_s_from === "model" ? {} : a.metrics.feature_s;
  const keys = Object.keys(slicer).filter((k) => slicer[k] >= 0.5).sort((x, y) => slicer[y] - slicer[x]);
  $("feature-check").innerHTML = `<table class="table"><tr><th>Feature</th><th>${escapeHtml(name)}</th><th>This tool</th><th>Difference</th></tr>` +
    keys.map((k) => {
      const ours = fs[k] ?? 0;
      const pct = slicer[k] ? (100 * (ours - slicer[k]) / slicer[k]) : 0;
      return `<tr><td>${escapeHtml(k)}</td><td>${slicer[k].toFixed(1)} s</td><td>${ours.toFixed(1)} s</td><td>${pct >= 0 ? "+" : "−"}${Math.abs(pct).toFixed(2)}%</td></tr>`;
    }).join("") +
    `<tr><td>Total</td><td>${a.metrics.total_s.toFixed(1)} s</td><td>${tot.toFixed(1)} s</td><td>${((d) => `${d >= 0 ? "+" : "−"}${Math.abs(d).toFixed(2)}%`)((100 * (tot - a.metrics.total_s)) / a.metrics.total_s)}</td></tr></table>` +
    (a.metrics.feature_s_from === "model" ? `<p class="muted small">${escapeHtml(name)} reports only its total; the split by feature in these views is this tool's time model, which gives the total above.</p>` : "") +
    `<p class="muted small">${escapeHtml(name)} adds these times up in single precision, which loses seconds on plates with many tiny moves, so this table adds them up the same way. The exact total is ${fmtTime(aa.total_s)}; the other views use exact sums.</p>`;
}

// ---- tabs and controls --------------------------------------------------------------

function switchTab(tab) {
  state.tab = tab;
  const buttons = [...document.querySelectorAll(".tabs [role=tab]")];
  for (const b of buttons) b.setAttribute("aria-selected", String(b.dataset.tab === tab));
  setRoving(buttons, buttons.find((b) => b.dataset.tab === tab));  // one tab stop: the open tab
  for (const s of document.querySelectorAll(".tab")) s.hidden = s.id !== `tab-${tab}`;
  refreshView();
}

// A tab button and its panel name each other, for the built-in tabs and the registered ones.
function wireTab(button, panel) {
  const name = button.dataset.tab;
  button.id = `tabbtn-${name}`;
  button.type = "button";
  button.setAttribute("role", "tab");
  button.setAttribute("aria-controls", `tab-${name}`);
  if (!button.hasAttribute("aria-selected")) button.setAttribute("aria-selected", "false");
  panel.setAttribute("role", "tabpanel");
  panel.setAttribute("aria-labelledby", button.id);
  button.onclick = () => switchTab(name);
}

// A tab from another module. It goes last, first, or right after the tab named in `after`.
export function registerTab(name, label, render, { first = false, after = null } = {}) {
  tabs.set(name, render);
  const b = document.createElement("button");
  b.dataset.tab = name;
  b.textContent = label;
  b.tabIndex = -1;
  const nav = document.querySelector(".tabs");
  const anchor = after ? nav.querySelector(`[data-tab="${CSS.escape(after)}"]`) : null;
  if (anchor) anchor.after(b); else if (first) nav.prepend(b); else nav.appendChild(b);
  const section = document.createElement("section");
  section.id = `tab-${name}`;
  section.className = "tab";
  section.hidden = true;
  document.querySelector(".main").appendChild(section);
  wireTab(b, section);
  return section;
}

for (const b of document.querySelectorAll(".tabs button")) wireTab(b, $(`tab-${b.dataset.tab}`));
// Left and Right, Home and End move along the tabs; Enter or Space opens the one in focus.
roving(document.querySelector(".tabs"), "[role=tab]");
$("layer").addEventListener("input", (e) => { state.layer = +e.target.value; refreshView(); });
$("color-mode").addEventListener("change", (e) => { state.colorBy = e.target.value; refreshView(); });
$("show-travel").addEventListener("change", (e) => { state.showTravel = e.target.checked; refreshView(); });
$("overlay").addEventListener("change", (e) => { state.overlay = e.target.checked; refreshView(); });
$("show-seams").addEventListener("change", (e) => { state.showSeams = e.target.checked; refreshView(); });
$("first-layer").addEventListener("click", () => {
  state.layer = 1;
  state.colorBy = "speed";
  $("color-mode").value = "speed";
  refreshView();
});
$("fit").addEventListener("click", () => { state.fitted = null; refreshView(); });
// Keys for a layer pane that has focus: Up/Down and Page Up/Down change the layer, + and −
// zoom, 0 fits the plate, Shift with an arrow moves the view. Only on the canvas itself: the
// same keys anywhere else keep scrolling the page or working the control in focus.
$("canvases").addEventListener("keydown", (e) => {
  if (!e.target.matches || !e.target.matches("canvas") || e.altKey || e.ctrlKey || e.metaKey) return;
  const slider = $("layer");
  const step = { ArrowUp: 1, PageUp: 10, ArrowDown: -1, PageDown: -10 }[e.key];
  if (e.shiftKey && e.key.startsWith("Arrow")) {
    const d = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, 1], ArrowDown: [0, -1] }[e.key];
    view.pan(d[0], d[1]);
  } else if (step) {
    if (slider.disabled) return;
    state.layer = Math.max(0, Math.min(+slider.max, (state.layer || 0) + step));
    refreshView();
  } else if (e.key === "+" || e.key === "=") view.zoom(1.25);
  else if (e.key === "-" || e.key === "_") view.zoom(0.8);
  else if (e.key === "0") { state.fitted = null; refreshView(); }
  else return;
  e.preventDefault();
});

// ---- try a change -------------------------------------------------------------------
// Settings are picked from Bambu Studio's Process tab arrangement (settingpicker.js);
// the value field follows the setting: a list for choices, on/off, or a number with its unit.

let settingsData = null;
async function loadSettings() {
  const plate = state.plate;
  if (!settingsData || settingsData.plate !== plate) {
    settingsData = { ...(await api(`settings?plate=${seg(plate)}`)), plate };
  }
  return settingsData;
}

// The rows show each setting's value "now": that is the plate's. When the plate changes, every
// chosen setting is looked up again on the new plate (what was typed stays); one the new plate
// doesn't have is cleared.
async function refreshTryRows() {
  const rows = [...$("try-rows").children].filter((row) => row.dataset.key);
  if (!rows.length) return;
  const plate = state.plate;
  let data;
  try { data = await loadSettings(); } catch (e) { return; }
  if (plate !== state.plate) return;  // the plate changed again while this loaded
  for (const row of rows) {
    const s = findSetting(data, row.dataset.key);
    const typed = row.querySelector(".v").value;
    if (!s) { row.remove(); continue; }
    setRowSetting(row, s);
    const field = row.querySelector(".v");
    if (field.tagName === "INPUT") field.value = typed;
    else if ([...field.options].some((o) => o.value === typed)) field.value = typed;
  }
  if (!$("try-rows").children.length) addTryRow();
}

function sourceText(src) {
  return { "print-wide": "for the whole project", object: "set on this plate's objects", part: "set on a part", varies: "differs between objects" }[src] || src;
}

function setRowSetting(row, s) {
  row.dataset.key = s.key;
  row.querySelector(".ps-name").textContent = nameOf(s);
  row.querySelector(".ps-path").textContent = `${s.page} › ${s.group}`;
  const wrap = row.querySelector(".v-wrap");
  const now = s.now;
  if (s.choices || s.type === "coBool" || s.type === "coBools") {
    const opts = s.choices || [["1", "On"], ["0", "Off"]];
    wrap.innerHTML = `<select class="v" aria-label="New value">` +
      opts.map(([v, l]) => `<option value="${escapeHtml(v)}" ${v === now ? "selected" : ""}>${escapeHtml(l)}${v === now ? " (now)" : ""}</option>`).join("") + `</select>`;
  } else {
    const shown = now == null ? "" : String(now).replace(/%$/, s.unit === "%" ? "" : "%");
    wrap.innerHTML = `<input type="text" class="v" aria-label="New value" inputmode="decimal" placeholder="${escapeHtml(shown)}">` +
      (s.unit ? `<span class="unit">${escapeHtml(s.unit)}</span>` : "");
  }
  row.querySelector(".now").textContent = `Now ${valueText(s)}, ${sourceText(s.source)}` +
    (s.default != null && s.default !== now ? `. The preset's default: ${valueText(s, s.default)}` : "");
  // what the setting does, in the slicer's own words: readable text, not a hover-only title
  const help = row.querySelector(".try-help");
  help.hidden = !s.tooltip;
  help.querySelector("p").textContent = s.tooltip || "";
}

function addTryRow() {
  const row = document.createElement("div");
  row.className = "try-row";
  row.innerHTML = `
    <div class="field"><span>Setting</span>
      <button type="button" class="pick-setting" aria-haspopup="dialog" aria-expanded="false">
        <span class="ps-name">Choose a setting</span><span class="ps-path"></span></button></div>
    <div class="field"><span>New value</span><span class="v-wrap"><input type="text" class="v" aria-label="New value" disabled></span></div>
    <button type="button" class="icon" aria-label="Remove this setting">✕</button>
    <div class="now"></div>
    <details class="try-help" hidden><summary>What this setting does</summary><p></p></details>`;
  const btn = row.querySelector(".pick-setting");
  btn.onclick = async () => {
    try {
      const data = await loadSettings();
      // the list is laid out as Bambu Studio's Process tab; say so when the project is another slicer's
      const sl = state.project.slicer;
      const note = sl && sl.id !== "bambu" ? `Arranged and named as in Bambu Studio's Process tab; ${sl.name} may name or place a setting differently.` : "";
      openPicker(btn, data, row.dataset.key, (s) => { setRowSetting(row, s); row.querySelector(".v").focus(); }, note);
    } catch (e) {
      $("try-error").textContent = e.message;
    }
  };
  row.querySelector(".icon").onclick = () => { row.remove(); if (!$("try-rows").children.length) addTryRow(); };
  $("try-rows").appendChild(row);
}

$("try-add").onclick = () => addTryRow();
$("try-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const err = $("try-error");
  err.textContent = "";
  const changes = [];
  for (const row of $("try-rows").children) {
    const key = row.dataset.key || "";
    const value = (row.querySelector(".v").value || "").trim();
    if (!key && !value) continue;
    if (!key) { err.textContent = "Choose a setting for each row, or remove the row."; return; }
    if (!value) { err.textContent = `Give ${row.querySelector(".ps-name").textContent} a new value.`; return; }
    changes.push({ key, value, object_id: null });
  }
  if (!changes.length) { err.textContent = "Add a setting to change first."; return; }
  const btn = $("try-submit");
  btn.disabled = true;
  try {
    const run = await api("runs", { method: "POST", body: { plate: state.plate, changes, scope: $("try-scope").value } });
    state.B = run.id;
    await poll();
    refreshView();
  } catch (ex) {
    err.textContent = ex.message;
  } finally {
    btn.disabled = false;
  }
});

// ---- start --------------------------------------------------------------------------

// While the app is still reading the file it answers 503: wait for it instead of giving up.
async function loadProject() {
  const until = Date.now() + 180000;
  for (;;) {
    try {
      return await api("project");
    } catch (e) {
      if (e.status !== 503 || Date.now() > until) throw e;
      $("project-name").textContent = "Opening the project";
      $("project-meta").textContent = "Reading the file. A large model takes a moment.";
      await new Promise((resolve) => setTimeout(resolve, 700));
    }
  }
}

async function start() {
  if (!PID) { location.replace("/"); return; }
  state.project = await loadProject();
  $("project-name").textContent = state.project.name;
  const sl = state.project.slicer || { name: "Bambu Studio", version: state.project.bambu_studio, installed: true };
  const saved = (state.project.application || "").replace(/[-_]/g, " ") || `version ${state.project.studio_version}`;
  $("project-meta").textContent = `${state.project.printer}, ${state.project.process}. Saved by ${saved}; ` +
    (sl.installed ? `slicing with ${sl.name} ${sl.version}.` : `${sl.name} isn't installed, so nothing can be sliced: ${sl.hint}.`);
  document.title = `${state.project.name} – slicer optimizer`;
  $("quit").onclick = () => quitApp(state.waiting || 0);
  enableDrop((msg) => window.alert(msg));
  addTryRow();
  await poll();
  selectPlate(state.project.plates[0].index);
  pollEvery(2000, () => true, poll);
  window.slicerApp = { state, api, registerTab, refreshView, runById, runKey, analysisOf, layerOf, switchTab, poll, saveRun, renderRuns, summaryHooks, thumbnailUrl };
  window.dispatchEvent(new CustomEvent("slicer:ready", { detail: window.slicerApp }));
}

start().catch((e) => {
  $("project-name").textContent = "Couldn't open this project";
  $("project-meta").textContent = `${e.message}. Go to All projects to open it again.`;
  $("quit").onclick = () => quitApp(0);
});
