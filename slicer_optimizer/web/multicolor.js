// The Colors tab, for plates printed in several filaments: where each filament's plastic goes,
// what can be changed to spend less of it (measured by real slices), and a recommendation
// limited to what test prints on this printer have shown to look right.
import { baselineOf, compareWithCurrent, delta, escapeHtml as esc, fmtGrams as g2, fmtTime, keepFocus, latest, pollEvery, rebaseNote, roving, safeColor, seg, setRoving, signed, term as explained, withButton } from "./shared.js";

const DEPTH = "mmu_segmented_region_max_width", CORE = "@base_filament", PRIME = "prime_volume";
const INTERLOCK = "mmu_segmented_region_interlocking_depth", WALLS = "wipe_tower_wall_type", TOWER = "enable_prime_tower";
const ORDER = [DEPTH, CORE, PRIME, WALLS, TOWER, INTERLOCK];
const LIGHT_PLATE = "#8f949b";  // lines in their filament's color: black filament needs a light plate

const ui = { plate: null, data: null, cal: null, include: new Set(), sigs: {}, an: null, msg: "", error: "", busy: false, moreOpen: false };
const $ = (id) => document.getElementById(id);
const requests = latest();  // only the newest refresh draws: never another plate's numbers under this plate

// ---- words, with an explanation on hover and on keyboard focus ------------------------------

const WORDS = {
  "tool change": "Switching from one filament to another during the print. Each change takes time, and the new filament is primed on the prime tower before it prints on the part.",
  "prime tower": "A block printed beside the part. After each tool change the new filament is pushed through it first, so it reaches the part clean and at full pressure.",
  "prime volume": "How much plastic each tool change pushes into the prime tower.",
  "color depth": "How far a painted color reaches into the part from its surface. With no limit, colors run all the way to the middle.",
  "core filament": "The filament an object is made of. With a color depth, it fills everything behind the colored skin.",
  "test print": "A small plate made from this project's own printer, process and filaments, printed to see which values look right before the real print.",
  "slice": "One run of the slicer on the file. Every number on this page comes from one; nothing is estimated from formulas.",
};

const term = (word, shown = word) => explained(shown, WORDS[word]);

// ---- small formatting helpers -----------------------------------------------------------

const pct = (part, whole) => (whole ? `${Math.round((100 * part) / whole)}%` : "–");

// A difference from the current settings: "same" below what is shown, muted when it is inside
// the slicer's repeat noise, else good (less) or bad (more).
function deltaHtml(d, kind, small) {
  if (d == null) return "";
  const dd = delta(kind === "g" ? "grams" : kind, d);
  if (dd.same) return `<span class="muted">same</span>`;
  if (small) return `<span class="muted">${dd.text}*</span>`;   // the table's footnote says what * means
  return `<span class="${dd.cls}">${dd.text}</span>`;
}

function filaments(app) {
  return app.state.project.filaments || [];
}

// A filament's color as a small square. The color is checked (safeColor), so a file can't add
// style declarations of its own here.
function swatch(colour) {
  return `<span class="mc-sw" style="background:${safeColor(colour)}"></span>`;
}

function filamentLabel(app, slot, short = false) {
  const f = filaments(app).find((x) => x.slot === +slot) || {};
  return `${swatch(f.colour)}${short ? "" : "Filament "}${esc(slot)}${!short && f.name ? ` <span class="muted">${esc(f.name)}</span>` : ""}`;
}

// A setting's value as the page words it (markup). Values come from the project file, so every
// branch escapes what it shows.
function valueLabel(app, key, v) {
  if (key === DEPTH) return String(v) === "0" ? "no limit" : `${esc(v)} mm`;
  if (key === PRIME) return `${esc(v)} mm³`;
  if (key === CORE) return filamentLabel(app, v, true);
  if (key === WALLS) return v === "rectangle" ? "plain rectangle" : esc(v);
  if (key === TOWER) return String(v) === "0" ? "no tower" : "tower";
  if (key === INTERLOCK) return `${esc(v)} mm`;
  return esc(v);
}

const baseline = (app) => baselineOf(app);
// A plate without a prime tower: its columns, bars and card would only ever read 0.00 g
const towerless = () => {
  const f = ui.an && ui.an.filaments, ctx = ui.data && ui.data.context;
  return !!(ctx && ctx.tower === false) && !(f && (f.tower_g || 0) > 0.005);
};
const usable = (r) => r && r.status === "done" && r.metrics;

// ---- layout -------------------------------------------------------------------------------

function start(app) {
  if (filaments(app).length < 2) return;  // one filament: nothing to color
  // Bambu Studio projects open on the Overview and have Colors after "Where the time goes";
  // the others (Snapmaker Orca) open on Colors, so there it comes first.
  const opensHere = !document.querySelector('.tabs [data-tab="overview"]');
  const section = app.registerTab("colors", "Colors", () => render(app), opensHere ? { first: true } : { after: "features" });
  section.innerHTML = `
    <div class="mc">
      <div id="mc-state" role="status"></div>
      <section id="mc-plastic" class="mc-sec" aria-labelledby="mc-plastic-h"></section>
      <section id="mc-adjust" class="mc-sec" aria-labelledby="mc-adjust-h"></section>
      <section id="mc-measure" class="mc-sec" aria-label="Measure and recommend"></section>
      <section id="mc-tests" class="mc-sec" aria-labelledby="mc-tests-h">
        <h2 id="mc-tests-h">Test prints</h2>
        <p class="mc-lead">The settings that save the most plastic can also spoil the look: too thin a skin lets the core show through,
          too little priming smears one color into the next. So a value is recommended only after a ${term("test print")} on this printer,
          with these filaments, has shown it to look right. What you record here counts for every project on this printer.</p>
        <div class="mc-test-grid">
          <form id="mc-make" class="mc-panel" autocomplete="off"></form>
          <form id="mc-record" class="mc-panel" autocomplete="off"></form>
        </div>
        <div id="mc-records"></div>
      </section>
      <details class="mc-words"><summary>Words used here</summary><dl id="mc-words"></dl></details>
    </div>`;
  $("mc-words").innerHTML = Object.entries(WORDS).map(([w, t]) => `<dt>${esc(w[0].toUpperCase() + w.slice(1))}</dt><dd>${esc(t)}</dd>`).join("");
  if (opensHere) app.switchTab("colors");
  pollEvery(2000, () => app.state.tab === "colors" && !document.hidden, () => refresh(app));
  // "What was tested" is a radio group: one tab stop, the arrow keys move and choose
  roving($("mc-record"), "[role=radio]", { vertical: true, onMove: (b) => b.click() });
}

async function render(app) {
  if (ui.plate !== app.state.plate) {
    ui.plate = app.state.plate;
    ui.data = null;
    ui.cal = null;
    ui.sigs = {};
    ui.an = null;
    ui.msg = "";
    ui.error = "";
    ui.moreOpen = false;
    ui.formSig = null;
    ui.formDirty = false;
    $("mc-make").innerHTML = "";
    $("mc-record").innerHTML = "";
  }
  await refresh(app);
}

// Asks the app for the plate's colors, its test records and its baseline's analysis, then draws.
// Only the newest refresh draws, and only for the plate that is still showing: an answer (or an
// analysis) that arrives after the plate changed is dropped, not drawn over the new plate.
async function refresh(app) {
  const token = requests.next();
  const plate = app.state.plate;
  const fresh = () => requests.current(token) && plate === app.state.plate;
  let data, cal;
  try {
    const q = new URLSearchParams({ plate, include: [...ui.include].join(",") });
    [data, cal] = await Promise.all([app.api(`colors?${q}`), app.api(`calibration?plate=${seg(plate)}`)]);
  } catch (e) {
    if (fresh()) { ui.error = e.message; drawState(app); }
    return;
  }
  if (!fresh()) return;
  ui.error = "";
  ui.data = data;
  ui.cal = cal;
  const base = baseline(app);
  let an = null;
  try { an = usable(base) ? await app.analysisOf(base) : null; } catch (e) { /* the page says so above the tabs */ }
  if (!fresh()) return;
  ui.an = an;
  draw(app);
}

// Redraw a part of the tab only when what it shows changed; keyboard focus stays on the same control.
function once(region, sig, fn) {
  if (ui.sigs[region] === sig) return false;
  ui.sigs[region] = sig;
  keepFocus(document.querySelector(".mc"), fn);
  return true;
}

// The line at the top of the tab: what it is waiting for, or what went wrong. A request that
// failed is part of it, so the next good answer takes the message away again.
// Returns whether the plate prints with one filament (then the rest of the tab is hidden).
function drawState(app) {
  const d = ui.data || {};
  const base = baseline(app);
  const paint = d.paint || {};
  const pr = paint.result;
  const painted = pr ? pr.by_filament.length : 0;
  const used = ui.an && ui.an.filaments ? ui.an.filaments.by_filament.filter((f) => f.grams > 0.005).length : 0;
  let state = "";
  if (ui.error) state = `<p class="error">The app didn't answer (${esc(ui.error)}). What's below may be out of date; it is asked again by itself.</p>`;
  if (paint.status === "reading") state += `<p class="muted">Reading the model's paint…</p>`;
  else if (paint.status === "error") state += `<p class="error">${esc(paint.error)}</p>`;
  if (ui.data) {
    if (!base) state += `<p class="muted">This plate is empty in the project: nothing to color.</p>`;
    else if (base.status === "error") state += `<p class="error">Plate ${esc(base.plate)} couldn't be sliced: ${esc(base.error || "the slicer gave no reason")}</p>`;
    else if (!usable(base)) state += `<p class="muted">Slicing the plate with its current settings. Where the plastic goes appears when it's done.</p>`;
  }
  const single = !!(pr && painted < 2 && ui.an && used < 2);
  if (single) state = `<p>This plate prints with one filament, so there's nothing to change here. The Colors tab is for plates painted in several filaments.</p>`;
  once("state", state, () => { $("mc-state").innerHTML = state; });
  return single;
}

function draw(app) {
  const base = baseline(app);
  const single = drawState(app);
  for (const id of ["mc-plastic", "mc-adjust", "mc-measure", "mc-tests"]) $(id).hidden = !!single;
  if (single) return;
  drawPlastic(app, base);
  drawAdjust(app, base);
  drawMeasure(app, base);
  drawTests(app);
}

// ---- 1. where the plastic goes --------------------------------------------------------------

// How the counted grams compare with the slicer's own figure for each filament: said only as
// far as it was checked. Within 0.02 g counts as the same.
function slicerCheck(byFilament) {
  const used = byFilament.filter((x) => x.grams > 0.005);
  const off = used.filter((x) => x.slicer_g != null && Math.abs(x.grams - x.slicer_g) > 0.02);
  const unknown = used.filter((x) => x.slicer_g == null);
  if (off.length) {
    return `They differ from the slicer's own figures: ${off.map((x) => `filament ${esc(x.slot)} by ${signed(x.grams - x.slicer_g, " g")}`).join(", ")}.`;
  }
  if (unknown.length) {
    return unknown.length === used.length ? "The slicer gave no figure per filament to check them against."
      : `The slicer gave no figure to check filament ${unknown.map((x) => esc(x.slot)).join(", ")} against; the others match its own.`;
  }
  return "Each filament's total matches the slicer's own figure.";
}

function drawPlastic(app, base) {
  const an = ui.an, pr = ui.data.paint && ui.data.paint.result;
  const sig = JSON.stringify([base && base.id, base && base.status, base && app.runKey(base), !!an, pr && pr.version]);
  once("plastic", sig, () => {
    const box = $("mc-plastic");
    if (!an || !an.filaments) {
      // nothing counted to show: say why, not that it is on its way when it isn't
      const why = !base ? "This plate is empty: there is no plastic to count."
        : base.status === "error" ? "Nothing to show: the plate couldn't be sliced with its current settings."
        : "Waiting for the plate's current settings to be sliced.";
      box.innerHTML = `<h2 id="mc-plastic-h">Where the plastic goes</h2><p class="muted">${why}</p>`;
      return;
    }
    const m = base.metrics, f = an.filaments;
    const share = Object.fromEntries(((pr && pr.by_filament) || []).map((x) => [x.slot, x.share]));
    const coreSlot = ui.data.context && ui.data.context.base;
    const max = Math.max(...f.by_filament.map((x) => x.grams), 0.001);
    const purged = f.by_filament.some((x) => (x.flush_g || 0) > 0.005) || (f.flush_g || 0) > 0.005;
    const noTower = towerless();
    const pauses = an.pauses || [];
    const rows = f.by_filament.filter((x) => x.grams > 0.005 || share[x.slot]).map((x) => {
      const w = (g) => `${(100 * (g || 0)) / max}%`;
      const flush = x.flush_g || 0;
      const label = `In the part ${g2(x.part_g)}` + (noTower ? "" : `, on the prime tower ${g2(x.tower_g)}`) + (flush > 0.005 ? `, purged between colors ${g2(flush)}` : "") +
        (x.support_g > 0.005 ? `, supports ${g2(x.support_g)}` : "");
      const after = pauses.length && x.after_pause_g != null && x.after_pause_g > 0.005 && x.grams - x.after_pause_g > 0.005
        ? ` · <strong>${g2(x.grams - x.after_pause_g)} before the pause, ${g2(x.after_pause_g)} after</strong>` : "";
      const colour = safeColor(x.colour);
      return `<tr>
        <td class="mc-fname">${filamentLabel(app, x.slot)}${x.slot === coreSlot ? ` <span class="tag">${explained("core", "The objects on this plate are made of this filament.")}</span>` : ""}</td>
        <td class="mc-barcell"><div class="mc-bar" role="img" aria-label="${esc(label)}">
          <span class="mc-seg part" style="width:${w(x.part_g)};--c:${colour}"></span>
          <span class="mc-seg tower" style="width:${w(x.tower_g)};--c:${colour}"></span>
          ${flush > 0.005 ? `<span class="mc-seg flush" style="width:${w(flush)};--c:${colour}"></span>` : ""}
          <span class="mc-seg support" style="width:${w((x.support_g || 0) + (x.other_g || 0))};--c:${colour}"></span></div>
          <div class="mc-barnums">${g2(x.part_g)} in the part${noTower ? "" : ` · ${g2(x.tower_g)} on the tower`}${flush > 0.005 ? ` · ${g2(flush)} purged` : ""}${x.support_g > 0.005 ? ` · ${g2(x.support_g)} supports` : ""}${after}</div></td>
        <td><strong>${g2(x.grams)}</strong></td>
        <td>${share[x.slot] != null ? `${Math.round(100 * share[x.slot])}%` : "–"}</td>
        <td>${esc(x.layers)}${x.first_layer != null ? ` <span class="muted small">(${esc(x.first_layer)}–${esc(x.last_layer)})</span>` : ""}</td></tr>`;
    }).join("");
    const tower = f.tower_g || 0;
    const note = rebaseNote(base);
    box.innerHTML = `<h2 id="mc-plastic-h">Where the plastic goes</h2>
      <div class="opt-stats">
        ${stat(`${cap("tool change")}s`, (m.tool_changes ?? f.tool_changes ?? 0).toLocaleString())}
        ${stat("In the part", `${g2(f.part_g)} <span class="muted small">${pct(f.part_g, m.grams)}</span>`)}
        ${noTower ? "" : stat("On the prime tower", `${g2(tower)} <span class="muted small">${pct(tower, m.grams)}</span>`)}
        ${pauses.length ? stat(pauses.length === 1 ? "Manual pause" : "Manual pauses", pauses.map((p) => `${esc(Number(p.z).toFixed(2))} mm`).join(", ")) : ""}
        ${(f.flush_g || 0) > 0.005 ? stat("Purged between colors", `${g2(f.flush_g)} <span class="muted small">${pct(f.flush_g, m.grams)}</span>`) : ""}
        ${f.support_g > 0.005 ? stat("Supports", `${g2(f.support_g)} <span class="muted small">${pct(f.support_g, m.grams)}</span>`) : ""}
      </div>
      ${note ? `<p class="muted small">${esc(note)}</p>` : ""}
      ${pauseNote(app, pauses)}
      <p class="mc-lead">${noTower
        ? `This plate prints without a ${term("prime tower")}: after each ${term("tool change")} the new color starts on the part itself, so nothing is spent priming, and the time goes into the changes themselves.`
        : `Each ${term("tool change")} first pushes the new filament through the ${term("prime tower")}, so the more often colors
        alternate, the more plastic goes there instead of into the part.`}${purged ? " Plastic purged between colors is what the printer pushes out to clear the last color before the new one prints." : ""}
        The surface column is each filament's share of the painted surface; the layers column is how many layers it prints on (first to last).</p>
      <div class="chart"><table class="table mc-fil">
        <tr><th>Filament</th><th class="mc-barcell"><span class="mc-key part"></span>part ${noTower ? "" : `<span class="mc-key tower"></span>prime tower`}${
          purged ? ` <span class="mc-key flush"></span>purged` : ""} <span class="mc-key support"></span>supports</th>
          <th>Total</th><th>Surface</th><th>Layers</th></tr>
        ${rows}</table></div>
      <p class="muted small">Grams counted from the toolpaths (volume × the filament's density)${purged ? "; the plastic purged between colors is counted apart" : ""}. ${slicerCheck(f.by_filament)}</p>`;
  });
}

const cap = (w) => w[0].toUpperCase() + w.slice(1);

function stat(label, value) {
  return `<div class="opt-stat"><div class="label">${label}</div><div class="value">${value}</div></div>`;
}

// ---- 2. what you can change -----------------------------------------------------------------

function effectsOf(key) {
  const plan = ui.data.plan;
  return plan ? plan.effects.filter((e) => e.key === key) : [];
}

function skippedOf(key) {
  const plan = ui.data.plan;
  const list = plan ? plan.skipped : (ui.data.preview && ui.data.preview.skipped) || [];
  return list.filter((s) => s.key === key);
}

function drawAdjust(app, base) {
  const d = ui.data, ctx = d.context;
  const sig = JSON.stringify([ctx, d.plan && d.plan.effects, d.plan && d.plan.skipped, d.preview && d.preview.skipped, [...ui.include],
    base && base.id, !!ui.an, ui.cal && ui.cal.records.length]);
  if (!once("adjust", sig, () => {
    const box = $("mc-adjust");
    if (!ctx) { box.innerHTML = `<h2 id="mc-adjust-h">What you can change</h2><p class="muted">Reading the model's paint…</p>`; return; }
    // on a plate without a prime tower, its settings change nothing: they wait under "More adjustments"
    const noTowerKeys = towerless() ? [PRIME] : [];
    const main = ORDER.filter((k) => d.knobs[k] && !d.knobs[k].off_by_default && !noTowerKeys.includes(k));
    const extra = ORDER.filter((k) => d.knobs[k] && (d.knobs[k].off_by_default || noTowerKeys.includes(k)));
    box.innerHTML = `<h2 id="mc-adjust-h">What you can change</h2>
      <p class="mc-lead">Each adjustment below is measured by slicing this plate with it, on its own. Values marked "needs a test print"
        are measured and shown, but kept out of the recommendation until a test print shows they look right.</p>
      <div class="mc-cards">${main.map((k) => card(app, k, base)).join("")}</div>
      <details class="mc-more" id="mc-more" ${ui.moreOpen || extra.some((k) => ui.include.has(k)) ? "open" : ""}>
        <summary>More adjustments, measured only if you ask (${extra.length})</summary>
        <div class="mc-cards">${extra.map((k) => card(app, k, base)).join("")}</div></details>`;
    // opened by hand, it stays open when a finished slice redraws this part
    $("mc-more").ontoggle = () => { ui.moreOpen = $("mc-more").open; };
    for (const b of box.querySelectorAll("[data-compare]")) b.onclick = () => withButton(b, () => compare(app, b.dataset.compare));
    for (const b of box.querySelectorAll("[data-save]")) b.onclick = () => withButton(b, async () => {
      await app.poll();
      const run = app.runById(b.dataset.save);
      if (run) await app.saveRun(run);
    });
    for (const cb of box.querySelectorAll("input[data-include]")) cb.onchange = () => {
      cb.checked ? ui.include.add(cb.dataset.include) : ui.include.delete(cb.dataset.include);
      ui.sigs = {};
      refresh(app);
    };
  })) return;
  drawThumbs(app, base);
}

function card(app, key, base) {
  const k = ui.data.knobs[key], ctx = ui.data.context;
  const now = ctx.current[key];
  const effects = effectsOf(key);
  const skipped = skippedOf(key);
  const nowText = key === CORE ? (ctx.base ? filamentLabel(app, ctx.base, true) : "differs between objects")
    : now == null ? (ctx.per_object.includes(key) ? "differs between objects" : "–") : valueLabel(app, key, now);
  let body;
  if (effects.length) body = optionsTable(app, key, effects, base);
  else if (skipped.length && !skipped.some((s) => s.value != null)) body = `<p class="muted small">Not measured: ${esc(skipped[0].why)}.</p>`;
  else body = `<p class="small">${tries(app, key)}</p>`;
  const valueSkips = skipped.filter((s) => s.value != null);
  if (valueSkips.length) body += `<p class="muted small">${valueSkips.map((s) => `${valueLabel(app, key, s.value)} left out: ${esc(s.why)}.`).join(" ")}</p>`;
  const include = k.off_by_default ? `<label class="check mc-include"><input type="checkbox" data-include="${esc(key)}" ${ui.include.has(key) ? "checked" : ""}> Measure it too
    <span class="muted small">${esc(k.off_by_default)}</span></label>` : "";
  return `<article class="mc-card" id="mc-card-${key.replace(/[^\w]/g, "")}">
    <figure class="mc-pic" aria-hidden="true">${picture(app, key, effects, base)}</figure>
    <div class="mc-body">
      <h3>${esc(k.label)} <span class="mc-now">now ${nowText}</span></h3>
      <p>${explainHtml(key, k)}</p>
      ${body}
      <p class="muted small mc-risk"><strong>Watch for:</strong> ${esc(k.risk || "")}</p>
      <p class="muted small">In the slicer: ${esc(k.where || "")}${k.slicer_label && !String(k.where || "").includes(k.slicer_label) ? ` › ${esc(k.slicer_label)}` : ""}.</p>
      ${include}
    </div></article>`;
}

function explainHtml(key, k) {
  const text = esc(k.explain || "");
  const words = { [DEPTH]: ["color depth"], [CORE]: ["core filament"], [PRIME]: ["prime tower", "tool change"], [WALLS]: ["prime tower"], [TOWER]: ["prime tower"] }[key] || [];
  let out = text;
  for (const w of words) {
    const at = out.toLowerCase().indexOf(w);
    if (at >= 0 && !out.slice(0, at).includes("<span")) out = out.slice(0, at) + term(w, out.slice(at, at + w.length)) + out.slice(at + w.length);
  }
  return out;
}

function tries(app, key) {
  const k = ui.data.knobs[key], ctx = ui.data.context;
  if (key === CORE) {
    const cands = (ctx.base_candidates || []).filter((s) => s !== ctx.base);
    if (!ctx.base) return "The objects on this plate are made of different filaments, so there's no single core to change.";
    return cands.length ? `It will try ${filamentLabel(app, cands[0], true)} as the core, at a 2 mm color depth (the core only matters once the depth has a limit).`
      : "The current core already covers the most surface.";
  }
  const out = new Set(skippedOf(key).map((s) => s.value));
  const vals = Array.isArray(k.values) ? k.values.filter((v) => v !== ctx.current[key] && !out.has(v)) : [];
  if (key === DEPTH && ctx.current[key] !== "0") vals.push("0");
  return vals.length ? `It will try ${vals.map((v) => valueLabel(app, key, v)).join(", ")}.` : "";
}

function testState(e) {
  // the reason is text in the cell: which test, at which value, is what the reader needs here
  // no limit needs no test (the color runs all the way through); anything else proven was printed and recorded
  if (e.proven && e.key === DEPTH && String(e.value) === "0") return `<span class="mc-ok">no test needed: the color runs all the way through</span>`;
  if (e.proven) return `<span class="mc-ok">✓ tested: looked right on this printer</span>`;
  return `<span class="mc-need">${esc(e.why || "needs a test print")}</span>`;
}

function optionsTable(app, key, effects, base) {
  const bm = base && base.metrics;
  const noTower = towerless();
  const rows = effects.map((e) => {
    let cells;
    if (e.measured) {
      const small = e.small || {};
      cells = `<td>${fmtTime(e.goals.time_s)} ${deltaHtml(e.deltas.time_s, "time", small.time_s)}</td>
        <td>${g2(e.goals.grams)} ${deltaHtml(e.deltas.grams, "g", small.grams)}</td>
        ${noTower ? "" : `<td>${g2(e.goals.tower_g)} ${deltaHtml(e.deltas.tower_g, "g")}</td>`}
        <td>${(e.goals.tool_changes ?? 0).toLocaleString()} ${deltaHtml(e.deltas.tool_changes, "count")}</td>`;
    } else {
      const st = { queued: "waiting to slice", slicing: "slicing…", analysing: "reading the G-code…", error: `failed: ${e.error || ""}`, cancelled: "stopped" }[e.status] || e.status;
      cells = `<td colspan="${noTower ? 3 : 4}" class="muted">${esc(st)}</td>`;
    }
    // any measured value can be looked at and taken, not only the recommended one
    const label = `${ui.data.knobs[key] ? ui.data.knobs[key].label : key} ${valueText(key, e.value)}`;
    const take = e.measured && e.run_id ? `<button type="button" class="link" data-compare="${esc(e.run_id)}" aria-label="Compare ${esc(label)} with the current settings, layer by layer">Compare</button>
      <button type="button" class="link" data-save="${esc(e.run_id)}" aria-label="Save ${esc(label)} as a .3mf">Save as .3mf</button>` : "";
    const depth = esc((e.with || {})[DEPTH]);
    const at = key === CORE ? ` <span class="muted small">at ${depth} mm</span>` : key === INTERLOCK ? ` <span class="muted small">with ${depth} mm depth</span>` : "";
    return `<tr class="${e.measured && !e.helps ? "mc-costs" : ""}"><td class="mc-v">${valueLabel(app, key, e.value)}${at}${take ? `<div class="mc-take">${take}</div>` : ""}</td>${cells}<td class="mc-t">${testState(e)}</td></tr>`;
  }).join("");
  const now = bm ? `<tr class="mc-nowrow"><td class="mc-v">now</td><td>${fmtTime(bm.total_s)}</td><td>${g2(bm.grams)}</td>${noTower ? "" : `<td>${g2(bm.tower_g)}</td>`}<td>${(bm.tool_changes ?? 0).toLocaleString()}</td><td></td></tr>` : "";
  const anySmall = effects.some((e) => e.measured && e.small && (e.small.time_s || e.small.grams));
  return `<div class="chart"><table class="table mc-opts"><tr><th>Value</th><th>Print time</th><th>Plastic</th>${noTower ? "" : "<th>Prime tower</th>"}<th>${cap("tool change")}s</th><th>Test print</th></tr>${now}${rows}</table></div>
    ${anySmall ? `<p class="muted small">* Smaller than the slicer's repeat noise: no real change.</p>` : ""}`;
}

// The value as plain text, for button names
function valueText(key, v) {
  if (key === DEPTH) return v === "0" ? "no limit" : `${v} mm`;
  if (key === PRIME) return `${v} mm³`;
  if (key === CORE) return `filament ${v}`;
  return String(v);
}

// A print that stops for a manual filament change: where, the note the file gives, and what it means here
function pauseNote(app, pauses) {
  if (!pauses.length) return "";
  const plate = (app.state.project.plates || []).find((p) => p.index === app.state.plate) || {};
  const notes = (plate.pause_notes || []).map((n) => n.note).filter(Boolean);
  const where = pauses.map((p) => `${esc(Number(p.z).toFixed(2))} mm (layer ${esc(p.layer)})`).join(", ");
  return `<p class="mc-note">This print stops ${pauses.length === 1 ? "once" : `${pauses.length} times`}, at ${where}, for a manual filament change${
    notes.length ? `: <q>${notes.map(esc).join("; ")}</q>` : ""}. A head loaded with another spool there prints a second filament under the
    same number, so each filament's grams below count both, and are split before and after the pause. The colors and names shown are the
    ones the project lists, and test results are recorded under them too.</p>`;
}

// ---- pictures ---------------------------------------------------------------------------

// A slot's color, checked: what the pictures and the canvases draw with
function colourOf(slot) {
  const f = (ui.an && ui.an.filament && ui.an.filament.filaments || []).find((x) => x.slot === slot);
  if (f && f.colour) return safeColor(f.colour);
  const p = (window.slicerApp.state.project.filaments || []).find((x) => x.slot === slot);
  return safeColor(p && p.colour);
}

function picture(app, key, effects, base) {
  const ctx = ui.data.context;
  const core = colourOf(ctx.base || 1);
  const surf = (ctx.surfaces.length ? ctx.surfaces : ctx.painted).slice(0, 4).map(colourOf);
  if (key === DEPTH) {
    // the recommended depth when there is one, else the 2 mm the core is measured at, else the first measured
    const rec = ui.data.plan && ui.data.plan.recommendation;
    const recDepth = rec && (rec.changes.find((c) => c.key === DEPTH) || {}).value;
    const ok = effects.filter((e) => e.measured && e.value !== "0");
    const measured = ok.find((e) => e.value === String(recDepth)) || ok.find((e) => e.value === "2") || ok[0];
    if (measured && ui.an) {
      return `<div class="mc-thumbs" data-thumbs="${esc(measured.run_id)}" data-value="${esc(measured.value)}">
        <div><canvas width="150" height="120"></canvas><figcaption>now</figcaption></div>
        <div><canvas width="150" height="120"></canvas><figcaption>${esc(measured.value)} mm</figcaption></div></div>
        <figcaption class="mc-cap"></figcaption>`;
    }
    return `${depthSvg(surf, core, 0)}${depthSvg(surf, core, 2)}<figcaption class="mc-cap">One layer, seen from above: colors running to the middle, and a 2 mm skin over the core</figcaption>`;
  }
  if (key === CORE) {
    if (!ctx.base) return `<figcaption class="mc-cap">Each object here has its own core filament (or is made of colored parts), so there is no single core to change</figcaption>`;
    const pr = ui.data.paint.result;
    const cands = [ctx.base, ...(ctx.base_candidates || []).filter((s) => s !== ctx.base)].filter(Boolean).slice(0, 2);
    const share = Object.fromEntries(((pr && pr.by_filament) || []).map((x) => [x.slot, x.share]));
    return cands.map((s) => `<div class="mc-pic-col">${depthSvg(surf.filter((c) => c !== colourOf(s)), colourOf(s), 2)}
      <figcaption>core ${esc(s)}${share[s] != null ? `, ${Math.round(100 * share[s])}% of the surface` : ""}</figcaption></div>`).join("") +
      `<figcaption class="mc-cap">Paint in the core's own color merges with the core</figcaption>`;
  }
  if (key === PRIME) {
    const bm = base && base.metrics;
    const best = effects.filter((e) => e.measured).sort((a, b) => a.goals.grams - b.goals.grams)[0];
    if (bm && best) return towerBars([["now", bm.part_g, bm.tower_g], [`${best.value} mm³`, best.goals.part_g, best.goals.tower_g]], core);
    return `${towerSvg(surf.concat([core]))}<figcaption class="mc-cap">Each tool change primes the new filament on the tower</figcaption>`;
  }
  if (key === INTERLOCK) return `${interlockSvg(surf[0] || "#eee", core)}<figcaption class="mc-cap">A cut through the wall: the skin alternates between two depths</figcaption>`;
  if (key === WALLS) return `${wallsSvg(core)}<figcaption class="mc-cap">The tower from above: ribbed and plain</figcaption>`;
  if (key === TOWER) return `${towerSvg(surf.concat([core]), true)}<figcaption class="mc-cap">Without a tower, each color starts on the part</figcaption>`;
  return "";
}

function plateRect(w, h) {
  return `<rect x="0" y="0" width="${w}" height="${h}" rx="6" fill="${LIGHT_PLATE}"/>`;
}

// An elliptical layer seen from above. depth 0: colored wedges to the middle; else a skin of that depth over the core.
function depthSvg(colors, core, depth) {
  const n = Math.max(1, colors.length);
  const W = 110, H = 84, cx = 55, cy = 40, rx = 48, ry = 32;
  const wedges = colors.map((c, i) => {
    const a0 = (2 * Math.PI * i) / n - Math.PI / 2, a1 = (2 * Math.PI * (i + 1)) / n - Math.PI / 2;
    const p = (a) => `${(cx + rx * Math.cos(a)).toFixed(1)} ${(cy + ry * Math.sin(a)).toFixed(1)}`;
    return `<path d="M${cx} ${cy} L${p(a0)} A${rx} ${ry} 0 ${a1 - a0 > Math.PI ? 1 : 0} 1 ${p(a1)} Z" fill="${safeColor(c)}"/>`;
  }).join("");
  const skin = depth ? `<ellipse cx="${cx}" cy="${cy}" rx="${rx - 12}" ry="${ry - 12}" fill="${safeColor(core)}"/>` : "";
  const label = depth ? `${Number(depth)} mm skin` : "no limit";
  return `<svg class="mc-svg" viewBox="0 0 ${W} ${H + 14}" width="${W}" height="${H + 14}">${plateRect(W, H)}${wedges}${skin}
    <ellipse cx="${cx}" cy="${cy}" rx="${rx}" ry="${ry}" fill="none" stroke="currentColor" stroke-opacity=".35"/>
    <text x="${cx}" y="${H + 10}" text-anchor="middle">${label}</text></svg>`;
}

function towerSvg(colors, crossed = false) {
  const stripes = colors.map((c, i) => `<rect x="62" y="${10 + i * 12}" width="34" height="12" fill="${safeColor(c)}"/>`).join("");
  const part = `<path d="M8 76 Q14 22 34 16 Q54 22 54 76 Z" fill="${safeColor(colors[colors.length - 1])}" opacity=".9"/>`;
  const cross = crossed ? `<line x1="56" y1="6" x2="102" y2="80" stroke="var(--bad)" stroke-width="3"/>` : "";
  return `<svg class="mc-svg" viewBox="0 0 110 98" width="110" height="98">${plateRect(110, 84)}${part}${stripes}
    <rect x="62" y="10" width="34" height="${colors.length * 12}" fill="none" stroke="currentColor" stroke-opacity=".35"/>${cross}
    <text x="31" y="92" text-anchor="middle">part</text><text x="79" y="92" text-anchor="middle">tower</text></svg>`;
}

function towerBars(rows, core) {
  const max = Math.max(...rows.map(([, p, t]) => (p || 0) + (t || 0)), 1);
  const w = (v) => `${(100 * (v || 0)) / max}%`;
  return `<div class="mc-tb">${rows.map(([label, p, t]) => `<div class="mc-tb-row"><span class="small">${esc(label)}</span>
    <span class="mc-bar"><span class="mc-seg part" style="width:${w(p)};--c:${safeColor(core)}"></span><span class="mc-seg tower" style="width:${w(t)};--c:${safeColor(core)}"></span></span>
    <span class="small muted">tower ${g2(t)}</span></div>`).join("")}</div>
    <figcaption class="mc-cap">Plastic in the part and on the tower, as sliced</figcaption>`;
}

function interlockSvg(skin, core) {
  const rows = Array.from({ length: 6 }, (_, i) => {
    const d = i % 2 ? 18 : 34;
    return `<rect x="10" y="${8 + i * 11}" width="${d}" height="10" fill="${safeColor(skin)}"/><rect x="${10 + d}" y="${8 + i * 11}" width="${80 - d}" height="10" fill="${safeColor(core)}"/>`;
  }).join("");
  return `<svg class="mc-svg" viewBox="0 0 110 90" width="110" height="90">${plateRect(110, 76)}${rows}<text x="12" y="86">surface</text><text x="98" y="86" text-anchor="end">inside</text></svg>`;
}

function wallsSvg(core) {
  const ribs = [0, 1, 2, 3].map((i) => `<rect x="${6 + i * 12}" y="22" width="4" height="36" fill="${safeColor(core)}"/>`).join("");
  return `<svg class="mc-svg" viewBox="0 0 110 90" width="110" height="90">${plateRect(110, 70)}
    <rect x="6" y="22" width="40" height="36" fill="none" stroke="${safeColor(core)}" stroke-width="3"/>${ribs}
    <rect x="62" y="22" width="40" height="36" fill="none" stroke="${safeColor(core)}" stroke-width="3"/>
    <text x="26" y="78" text-anchor="middle">ribbed</text><text x="82" y="78" text-anchor="middle">plain</text></svg>`;
}

// The real layer, as sliced now and with a color depth: drawn by filament color.
async function drawThumbs(app, base) {
  try {
    await paintThumbs(app, base);
  } catch (e) {
    // the pictures stay blank; the numbers beside them don't depend on them
  }
}

async function paintThumbs(app, base) {
  const box = document.querySelector("[data-thumbs]");
  if (!box || !ui.an) return;
  const run = app.runById(box.dataset.thumbs);
  if (!usable(run) || !usable(base)) return;
  const an = ui.an;
  const ab = await app.analysisOf(run);
  // the layer printing the most filaments, nearest the middle of the model
  let best = 1, score = -1;
  const mid = an.layers.length / 2;
  for (const l of an.layers) {
    const n = (l.visits || []).length;
    const s = n * 10000 - Math.abs(l.index - mid);
    if (l.index > 0 && s > score) { score = s; best = l.index; }
  }
  ui.thumbLayer = best;
  const [la, lb] = await Promise.all([app.layerOf(base, best), app.layerOf(run, best)]);
  if (!box.isConnected) return;  // this part was redrawn while the layers loaded: the new one paints its own
  const canv = box.querySelectorAll("canvas");
  const bb = partBox([[la, an], [lb, ab]]) || an.layers[best].bbox || an.bbox;
  paintLayer(canv[0], la, bb, an);
  paintLayer(canv[1], lb, bb, ab);
  const cap = box.parentElement.querySelector(".mc-cap");
  if (cap) cap.textContent = `Layer ${best} (z ${an.layers[best].z.toFixed(2)} mm), as sliced, in the filaments' colors`;
}

// The part's extent on the layer, without the prime tower (it would shrink the part to a speck).
function partBox(pairs) {
  let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
  for (const [d, an] of pairs) {
    const tower = new Set((an.features || []).map((f, i) => (/tower/i.test(f) ? i : -1)).filter((i) => i >= 0));
    for (let i = 0; i < d.nExt; i++) {
      const o = i * d.stride;
      if (tower.has(d.ext[o + 9])) continue;
      x0 = Math.min(x0, d.ext[o], d.ext[o + 2]); x1 = Math.max(x1, d.ext[o], d.ext[o + 2]);
      y0 = Math.min(y0, d.ext[o + 1], d.ext[o + 3]); y1 = Math.max(y1, d.ext[o + 1], d.ext[o + 3]);
    }
  }
  return isFinite(x0) ? [x0, y0, x1, y1] : null;
}

function paintLayer(canvas, d, bb, an) {
  const dpr = window.devicePixelRatio || 1;
  const w = canvas.clientWidth || 150, h = canvas.clientHeight || 120;
  canvas.width = w * dpr; canvas.height = h * dpr;
  const g = canvas.getContext("2d");
  g.setTransform(dpr, 0, 0, dpr, 0, 0);
  g.fillStyle = LIGHT_PLATE;
  g.fillRect(0, 0, w, h);
  const [x0, y0, x1, y1] = bb;
  const s = Math.min(w / ((x1 - x0) * 1.08 || 1), h / ((y1 - y0) * 1.08 || 1));
  const ox = w / 2 - ((x0 + x1) / 2) * s, oy = h / 2 + ((y0 + y1) / 2) * s;
  const colours = {};
  for (const f of (an.filament && an.filament.filaments) || []) colours[f.slot - 1] = safeColor(f.colour);
  g.lineCap = "round";
  for (let i = 0; i < d.nExt; i++) {
    const o = i * d.stride;
    g.strokeStyle = colours[d.ext[o + 10]] || safeColor(null);
    g.lineWidth = Math.max(0.6, d.ext[o + 4] * s);
    g.beginPath();
    g.moveTo(d.ext[o] * s + ox, oy - d.ext[o + 1] * s);
    g.lineTo(d.ext[o + 2] * s + ox, oy - d.ext[o + 3] * s);
    g.stroke();
  }
}

// ---- 3. measure and recommend ---------------------------------------------------------------

function drawMeasure(app, base) {
  const d = ui.data, plan = d.plan;
  const sig = JSON.stringify([plan, d.preview, ui.msg, ui.busy, base && base.metrics && base.metrics.total_s]);
  once("measure", sig, () => {
    const box = $("mc-measure");
    let html = "";
    if (!plan) {
      const p = d.preview || {};
      // why nothing can be measured yet, in the plate's own terms: an empty plate or a failed
      // slice isn't "still being sliced"
      const waiting = !base ? "This plate is empty: there is nothing to measure."
        : base.status === "error" ? "The plate couldn't be sliced with its current settings, so there is nothing to compare an adjustment with. Use Try again in the Runs list."
        : esc(p.message || "");
      const plan_ = !p.ready ? waiting :
        p.candidates ? `It will slice this plate ${Number(p.candidates)} times, one adjustment value at a time, then once or twice more with the best values together` +
          (p.per_slice_s ? `: about ${fmtTime(p.per_slice_s)} per ${term("slice")}, ${fmtTime(p.estimate_s)} at most in all` : "") +
          `. Slices it has already made cost nothing, and it carries on in the background.`
          : "None of the adjustments applies to this plate.";
      html = `<div class="mc-go">
        <div><h2>Measure and recommend</h2><p class="small">${plan_}</p></div>
        <button type="button" class="primary" id="mc-go" ${!p.ready || !p.candidates || ui.busy ? "disabled" : ""}>Measure these adjustments</button></div>`;
    } else {
      html = progress(plan) + recommendation(app, plan, base);
    }
    if (ui.msg) html += `<p class="error" role="alert">${esc(ui.msg)}</p>`;
    box.innerHTML = html;
    if ($("mc-go")) $("mc-go").onclick = () => act(app, "colors", "POST", { plate: app.state.plate, include: [...ui.include] });
    for (const b of box.querySelectorAll("[data-act]")) b.onclick = () => {
      const a = b.dataset.act;
      if (a === "delete" && !window.confirm("Delete this measuring plan? Its slices stay in the cache, so measuring again is quick.")) return;
      act(app, a === "delete" ? `colors/${seg(plan.id)}` : `colors/${seg(plan.id)}/${seg(a)}`, a === "delete" ? "DELETE" : "POST");
    };
    for (const b of box.querySelectorAll("[data-compare]")) b.onclick = () => withButton(b, () => compare(app, b.dataset.compare));
    for (const b of box.querySelectorAll("[data-save]")) b.onclick = () => withButton(b, async () => {
      await app.poll();
      const run = app.runById(b.dataset.save);
      if (run) await app.saveRun(run);
    });
    for (const b of box.querySelectorAll("[data-goto]")) b.onclick = () => {
      $("mc-tests").scrollIntoView({ behavior: "smooth", block: "start" });
      const first = $("mc-make").querySelector("select, input, button");
      if (first) first.focus({ preventScroll: true });
    };
  });
}

async function act(app, path, method, body) {
  ui.busy = true;
  ui.msg = "";
  if (ui.data) drawMeasure(app, baseline(app));  // the button is off while the request is out
  try {
    await app.api(path, { method, body });
  } catch (e) {
    ui.msg = e.message;
  } finally {
    ui.busy = false;
  }
  ui.sigs.measure = null;
  ui.sigs.adjust = null;
  await refresh(app);
}

function progress(plan) {
  const [md, mt] = plan.progress.measure.map(Number), [cd, ct] = plan.progress.combine.map(Number);
  const order = ["baseline", "measure", "combine", "done"];
  const at = order.indexOf(plan.stage);
  const step = (label, i, done, total, detail) => {
    const st = plan.stage === "done" || at > i ? "done" : at === i ? "now" : "later";
    const w = total ? Math.round((100 * done) / total) : st === "done" ? 100 : 0;
    return `<li class="opt-step ${st}"><span>${label}</span><span class="bar"><span style="width:${w}%"></span></span><span class="muted small">${detail}</span></li>`;
  };
  const left = plan.progress.left_s;
  const running = plan.stage !== "done" && !plan.stopped && !plan.error;
  const eta = running && left ? `, about ${fmtTime(left)} to go` : "";
  const mDetail = plan.stage === "baseline" ? "waiting for the current settings to be sliced" : `${md} of ${mt} sliced${plan.stage === "measure" ? eta : ""}`;
  const cDetail = !ct && at >= 2 ? "not needed: fewer than two adjustments helped" : ct ? `${cd} of ${ct} sliced${plan.stage === "combine" ? eta : ""}` : "";
  const actions = running ? `<button type="button" class="link" data-act="stop">Stop</button>`
    : plan.stopped ? `<button type="button" class="link" data-act="resume">Continue</button>` : "";
  return `<h2>Measure and recommend</h2><div class="opt-progress"><ol>
    ${step("Measure each value alone", 1, md, mt, mDetail)}
    ${step("Slice the best values together", 2, cd, ct, cDetail)}</ol>
    <div class="run-actions">${actions}<button type="button" class="link" data-act="delete">Delete</button></div>
    ${plan.error ? `<p class="error">${esc(plan.error)}</p>` : ""}
    ${plan.stopped ? `<p class="muted small">Stopped. Slices already made are kept; Continue picks up where it left off.</p>` : ""}</div>`;
}

function recommendation(app, plan, base) {
  if (plan.stage !== "combine" && plan.stage !== "done") return "";
  const bm = base && base.metrics;
  const rec = plan.recommendation, alt = plan.alternative;
  let html = "";
  if (rec) html += resultCard(app, rec, bm, plan.stage === "done" ? "Recommended" : "Measuring the recommendation", true);
  else if (plan.stage === "done") {
    html += `<section class="opt-card mc-none"><h2>Nothing to recommend yet</h2>
      <p>None of the values that save plastic has been shown to look right on this printer with these filaments. The table above
        shows what each would save; a test print settles which you can use.</p>
      <div class="d-actions"><button type="button" class="ghost" data-goto="tests">Make a test plate</button></div></section>`;
  }
  if (alt && (!rec || alt.run_id !== rec.run_id)) {
    const needs = plan.effects.filter((e) => !e.proven && alt.changes.some((c) => c.key === e.key && String(c.value) === String(e.value)));
    const list = needs.map((e) => `${esc(ui.data.knobs[e.key].label.toLowerCase())} ${valueLabel(app, e.key, e.value)}` +
      (e.key === CORE ? ` at ${esc((e.with || {})[DEPTH])} mm` : ""));
    html += resultCard(app, alt, bm, "Possible after test prints", false,
      list.length ? `Needs a ${term("test print")} of ${list.join(" and ")}.` : "");
  }
  return html;
}

function resultCard(app, r, bm, title, primary, note = "") {
  const g = r.goals;
  const stats = g && bm ? [
    ["Print time", fmtTime(bm.total_s), fmtTime(g.time_s), deltaHtml(g.time_s - bm.total_s, "time")],
    ["Plastic", g2(bm.grams), g2(g.grams), deltaHtml(g.grams - bm.grams, "g")],
    ...(towerless() ? [] : [["Prime tower", g2(bm.tower_g), g2(g.tower_g), deltaHtml((g.tower_g || 0) - (bm.tower_g || 0), "g")]]),
    [`${cap("tool change")}s`, (bm.tool_changes ?? 0).toLocaleString(), (g.tool_changes ?? 0).toLocaleString(), deltaHtml((g.tool_changes || 0) - (bm.tool_changes || 0), "count")],
  ].map(([l, a, b, dd]) => `<div class="opt-stat"><div class="label">${l}</div><div class="value"><span class="muted">${a}</span> → ${b}</div><div class="delta">${dd}</div></div>`).join("")
    : `<p class="muted">${esc({ queued: "Waiting to slice", slicing: "Slicing…", analysing: "Reading the G-code…" }[r.status] || r.error || r.status)}</p>`;
  const seen = new Set();
  const changes = r.changes.filter((c) => { const k = `${c.key}|${c.value}`; if (seen.has(k)) return false; seen.add(k); return true; })
    .map((c) => `<li><strong>${esc(ui.data.knobs[c.key] ? ui.data.knobs[c.key].label : c.label)}</strong>: ${valueLabel(app, c.key, String(c.value))}</li>`).join("");
  const done = r.status === "done" && g;
  return `<section class="opt-card ${primary ? "" : "mc-alt"}"><h2>${esc(title)}</h2>
    <div class="opt-stats">${stats}</div>
    <ul class="opt-changes">${changes}</ul>
    ${note ? `<p class="small">${note}</p>` : ""}
    ${done ? `<div class="d-actions">
      <button type="button" class="${primary ? "primary" : "ghost"}" data-compare="${esc(r.run_id)}">Compare with current, layer by layer</button>
      <button type="button" class="ghost" data-save="${esc(r.run_id)}">Save as .3mf</button></div>` : ""}
    <p class="muted small">Measured by slicing. The saved file is byte for byte the one that was sliced.</p></section>`;
}

// The comparison opens colored by filament, on the layer the color depth picture shows.
function compare(app, runId) {
  return compareWithCurrent(app, runId, () => {
    app.state.colorBy = "filament";
    if (ui.thumbLayer) app.state.layer = ui.thumbLayer;
    const mode = document.getElementById("color-mode");
    if (mode) mode.value = "filament";
  });
}

// ---- 4. test prints ---------------------------------------------------------------------

function drawTests(app) {
  const cal = ui.cal;
  if (!cal) return;
  // the forms start from the plate's core and painted colors; rebuilt when those are known, until you touch them
  const fsig = JSON.stringify([cal.test_plate, ui.data.context && ui.data.context.current[PRIME]]);
  if (!$("mc-make").innerHTML || (fsig !== ui.formSig && !ui.formDirty)) {
    buildForms(app);
    ui.formSig = fsig;
  }
  const sig = JSON.stringify(cal.records);
  once("records", sig, () => {
    const box = $("mc-records");
    if (!cal.records.length) { box.innerHTML = `<p class="muted small">No test results recorded for ${esc(cal.printer)} yet.</p>`; return; }
    const what = (r) => (r.kind === "color_depth" ? "Color depth" : "Prime volume");
    const result = (r) => ({ good: "looks right", shows_core: "core shows through", bad: r.kind === "prime_volume" ? "smears or gaps" : "doesn't look right" }[r.verdict] || esc(r.verdict));
    const fil = (lab, slot) => (slot ? filamentLabel(app, slot, true) : lab ? `${swatch(lab.colour)}<span class="muted">${esc(lab.name || "")}</span>` : "?");
    box.innerHTML = `<h3>Recorded on ${esc(cal.printer)}</h3><div class="chart"><table class="table mc-recs">
      <tr><th>Date</th><th>Test</th><th>Color</th><th>Over core</th><th>Value</th><th>Result</th><th>Note</th><th><span class="visually-hidden">Delete</span></th></tr>
      ${cal.records.map((r) => `<tr><td>${esc(r.date)}</td><td>${what(r)}</td>
        <td>${fil(r.labels && r.labels.surface, r.surface_slot)}</td>
        <td>${r.kind === "color_depth" ? fil(r.labels && r.labels.base, r.base_slot) : "–"}</td>
        <td>${esc(r.value)} ${r.kind === "color_depth" ? "mm" : "mm³"}</td>
        <td class="${r.verdict === "good" ? "good" : "bad"}">${result(r)}</td><td>${esc(r.note || "")}</td>
        <td><button type="button" class="link" data-del="${esc(r.id)}" aria-label="Delete this result">Delete</button></td></tr>`).join("")}
      </table></div>
      <p class="muted small">Colors from other projects show their filament's name: a filament counts as the same when its preset and color match.</p>`;
    for (const b of box.querySelectorAll("[data-del]")) b.onclick = () => {
      if (!window.confirm("Delete this test result? Recommendations that rely on it will be measured again without it.")) return;
      withButton(b, async () => {
        await app.api(`calibration/${seg(b.dataset.del)}`, { method: "DELETE" });
        ui.sigs = {};
        await refresh(app);
      });
    };
  });
}

function slotOptions(app, selected, exclude = []) {
  return filaments(app).filter((f) => !exclude.includes(f.slot)).map((f) =>
    `<option value="${esc(f.slot)}" ${f.slot === selected ? "selected" : ""}>${esc(f.slot)} · ${esc(f.name || "")} ${esc(f.colour || "")}</option>`).join("");
}

function buildForms(app) {
  const t = ui.cal.test_plate;
  const core = t.core || 1;
  const surfaces = new Set(t.surfaces);
  const fils = filaments(app);
  const make = $("mc-make");
  make.innerHTML = `<h3>1. Make a test plate</h3>
    <div class="mc-make-grid">
      <figure class="mc-pic mc-plate-pic" id="mc-plate-pic" aria-hidden="true"></figure>
      <div class="mc-fields">
        <label class="field"><span>Core filament</span><select id="mc-core">${slotOptions(app, core)}</select></label>
        <fieldset class="field"><legend>Colors to test over it (one height zone each, up to 4)</legend>
          <div class="mc-checks" id="mc-surfaces">${fils.map((f) => `<label class="check"><input type="checkbox" value="${esc(f.slot)}" aria-label="Filament ${esc(f.slot)}" ${surfaces.has(f.slot) ? "checked" : ""}>${swatch(f.colour)}${esc(f.slot)}</label>`).join("")}</div></fieldset>
        <fieldset class="field"><legend>Columns: one per color depth</legend>
          <div class="mc-checks" id="mc-depths">${t.depths.map((d) => `<label class="check"><input type="checkbox" value="${esc(d)}" checked>${d ? `${esc(d)} mm` : "no limit"}</label>`).join("")}</div></fieldset>
        <label class="field"><span>${cap("prime volume")} for this print</span><select id="mc-prime">
          <option value="">As in the project${ui.data.context && ui.data.context.current[PRIME] ? ` (${esc(ui.data.context.current[PRIME])} mm³)` : ""}</option>
          ${["30", "20", "15", "10"].map((v) => `<option value="${v}">${v} mm³</option>`).join("")}</select></label>
      </div>
    </div>
    <p class="muted small">Upright columns, ${esc(t.column_mm[0])} × ${esc(t.column_mm[1])} mm, ${esc(t.zone_mm)} mm tall per color, with bands 8, 2 and 1 mm wide.
      Thin lines at one end count each column's millimeters. Built from this project's printer, process and filaments.</p>
    <div class="d-actions"><button type="submit" class="primary" id="mc-make-go">Make the test plate…</button></div>
    <p id="mc-make-out" class="small" role="status"></p>`;
  const pic = () => {
    const c = +$("mc-core").value;
    const surf = [...$("mc-surfaces").querySelectorAll("input:checked")].map((i) => +i.value).filter((s) => s !== c);
    const depths = [...$("mc-depths").querySelectorAll("input:checked")].map((i) => +i.value);
    $("mc-plate-pic").innerHTML = plateSvg(surf.map(colourOf), colourOf(c), depths);
    for (const i of $("mc-surfaces").querySelectorAll("input")) i.disabled = +i.value === c;
  };
  // one handler each, replaced when the forms are built again (listeners would pile up)
  make.onchange = () => { pic(); ui.formDirty = true; };
  make.oninput = () => { ui.formDirty = true; };
  pic();
  make.onsubmit = async (e) => {
    e.preventDefault();
    const out = $("mc-make-out");
    const c = +$("mc-core").value;
    const surf = [...$("mc-surfaces").querySelectorAll("input:checked")].map((i) => +i.value).filter((s) => s !== c);
    const depths = [...$("mc-depths").querySelectorAll("input:checked")].map((i) => +i.value);
    if (!surf.length) { out.innerHTML = `<span class="error">Pick at least one color to test over the core.</span>`; return; }
    if (surf.length > 4) { out.innerHTML = `<span class="error">A test plate tests at most 4 colors.</span>`; return; }
    if (!depths.length) { out.innerHTML = `<span class="error">Pick at least one color depth.</span>`; return; }
    const body = { plate: app.state.plate, core: c, surfaces: surf, depths, prime_volume: $("mc-prime").value || null };
    $("mc-make-go").disabled = true;
    try {
      let res;
      if (app.state.project.dialogs) res = await app.api("testplate", { method: "POST", body: { ...body, dialog: true } });
      else {
        // Without a native dialog (Windows, Linux): a path typed here. An existing file is
        // replaced only after asking, as saving a run does.
        const dir = app.state.project.save_dir.replace(/[\\/]*$/, "/");
        const dest = window.prompt("Save the test plate as", `${dir}${app.state.project.name.replace(/\.3mf$/i, "")} - color test.3mf`);
        if (!dest) return;
        try {
          res = await app.api("testplate", { method: "POST", body: { ...body, path: dest } });
        } catch (ex) {
          if (!String(ex.message).includes("already exists")) throw ex;
          if (!window.confirm(`${dest} already exists. Replace it?`)) return;
          res = await app.api("testplate", { method: "POST", body: { ...body, path: dest, overwrite: true } });
        }
      }
      if (res.cancelled) return;
      out.innerHTML = `Saved <code>${esc(res.saved)}</code>. Open it in the slicer, print it, and look at each column's bands:
        the shallowest column where no core shows through is the color depth for those colors. Then record it below.`;
    } catch (ex) {
      out.innerHTML = `<span class="error">${esc(ex.message)}</span>`;
    } finally {
      $("mc-make-go").disabled = false;
    }
  };

  const rec = $("mc-record");
  rec.innerHTML = `<h3>2. Record what you saw</h3>
    <fieldset class="field"><legend>What was tested</legend><div class="seg mc-seg2" role="radiogroup" aria-label="What was tested">
      <button type="button" role="radio" aria-checked="true" data-kind="color_depth">${cap("color depth")}</button>
      <button type="button" role="radio" aria-checked="false" data-kind="prime_volume">${cap("prime volume")}</button></div></fieldset>
    <fieldset class="field"><legend>Color (tick every color that showed the same)</legend>
      <div class="mc-checks" id="mc-rec-surf">${fils.map((f) => `<label class="check"><input type="checkbox" value="${esc(f.slot)}" aria-label="Filament ${esc(f.slot)}" ${surfaces.has(f.slot) ? "checked" : ""}>${swatch(f.colour)}${esc(f.slot)}</label>`).join("")}</div></fieldset>
    <label class="field" id="mc-rec-base-l"><span>Over the core</span><select id="mc-rec-base">${slotOptions(app, core)}</select></label>
    <label class="field"><span id="mc-rec-v-l">Shallowest depth that looked right</span><select id="mc-rec-v"></select></label>
    <fieldset class="field"><legend>Result</legend><div class="mc-checks" id="mc-rec-verdict"></div></fieldset>
    <label class="field"><span>Note (optional)</span><input type="text" id="mc-rec-note" maxlength="300" placeholder="e.g. white over brown, 0.4 mm nozzle"></label>
    <div class="d-actions"><button type="submit" class="primary" id="mc-rec-go">Record</button></div>
    <p id="mc-rec-out" class="small" role="status"></p>`;
  let kind = "color_depth";
  const setKind = (k) => {
    kind = k;
    for (const b of rec.querySelectorAll("[data-kind]")) b.setAttribute("aria-checked", String(b.dataset.kind === k));
    setRoving(rec.querySelectorAll("[data-kind]"), rec.querySelector(`[data-kind="${k}"]`));
    $("mc-rec-base-l").hidden = k !== "color_depth";
    $("mc-rec-v-l").textContent = k === "color_depth" ? "Color depth tested" : "Prime volume tested";
    $("mc-rec-v").innerHTML = (k === "color_depth" ? ["1", "2", "3"] : ["30", "20", "15", "10"])
      .map((v) => `<option value="${v}">${v} ${k === "color_depth" ? "mm" : "mm³"}</option>`).join("");
    $("mc-rec-verdict").innerHTML = (k === "color_depth"
      ? [["good", "Looks right: no core shows through"], ["shows_core", "The core shows through"]]
      : [["good", "Every color started cleanly"], ["bad", "Smears or gaps where a color starts"]])
      .map(([v, l], i) => `<label class="check"><input type="radio" name="mc-verdict" value="${v}" ${i === 0 ? "checked" : ""}>${l}</label>`).join("");
  };
  for (const b of rec.querySelectorAll("[data-kind]")) b.onclick = () => { setKind(b.dataset.kind); ui.formDirty = true; };
  rec.oninput = () => { ui.formDirty = true; };
  rec.onchange = () => { ui.formDirty = true; };
  setKind(kind);
  rec.onsubmit = async (e) => {
    e.preventDefault();
    const out = $("mc-rec-out");
    const baseSlot = +$("mc-rec-base").value;
    const surf = [...$("mc-rec-surf").querySelectorAll("input:checked")].map((i) => +i.value).filter((s) => kind !== "color_depth" || s !== baseSlot);
    if (!surf.length) { out.innerHTML = `<span class="error">Tick the color${kind === "color_depth" ? " (other than the core)" : ""} the test was about.</span>`; return; }
    const verdict = rec.querySelector("input[name=mc-verdict]:checked").value;
    $("mc-rec-go").disabled = true;
    try {
      for (const s of surf) {
        await app.api("calibration", { method: "POST", body: { plate: app.state.plate, kind, surface: s, base: kind === "color_depth" ? baseSlot : null,
          value: $("mc-rec-v").value, verdict, note: $("mc-rec-note").value } });
      }
      out.textContent = `Recorded ${surf.length} result${surf.length === 1 ? "" : "s"}. A finished measuring plan updates its recommendation by itself.`;
      $("mc-rec-note").value = "";
      ui.sigs = {};
      await refresh(app);
    } catch (ex) {
      out.innerHTML = `<span class="error">${esc(ex.message)}</span>`;
    } finally {
      $("mc-rec-go").disabled = false;
    }
  };
}

// The test plate from above (columns, lines counting millimeters) and one column from the side (a zone per color).
function plateSvg(colors, core, depths) {
  const W = 230, cols = depths.length || 1;
  const top = depths.map((d, i) => {
    const y = 14 + i * 26;
    const lines = Array.from({ length: d }, (_, k) => `<rect x="${22 + k * 6}" y="${y - 9}" width="3" height="18" fill="${safeColor(colors[0], "#eeeeee")}"/>`).join("");
    return `<ellipse cx="50" cy="${y}" rx="36" ry="10" fill="${safeColor(core)}"/>${lines}
      <rect x="58" y="${y - 9}" width="12" height="18" fill="${safeColor(colors[0], "#eeeeee")}" opacity=".95"/>
      <text x="94" y="${y + 4}">${d ? `${Number(d)} mm` : "no limit"}</text>`;
  }).join("");
  const zones = colors.slice(0, 4);
  const zh = 64 / Math.max(1, zones.length);
  const side = zones.map((c, i) => {
    const y = 78 - (i + 1) * zh;
    return `<rect x="150" y="${y}" width="64" height="${zh}" fill="${safeColor(core)}"/>
      <rect x="172" y="${y}" width="16" height="${zh}" fill="${safeColor(c)}"/><rect x="194" y="${y}" width="5" height="${zh}" fill="${safeColor(c)}"/><rect x="204" y="${y}" width="3" height="${zh}" fill="${safeColor(c)}"/>`;
  }).join("");
  const h = Math.max(96, 14 + cols * 26);
  return `<svg class="mc-svg" viewBox="0 0 ${W} ${h}" width="${W}" height="${h}">${plateRect(W, h - 12)}${top}${side}
    <rect x="150" y="14" width="64" height="64" fill="none" stroke="currentColor" stroke-opacity=".35"/>
    <text x="182" y="92" text-anchor="middle">one column, side</text></svg>`;
}

if (window.slicerApp) start(window.slicerApp);
else window.addEventListener("slicer:ready", (e) => start(e.detail), { once: true });
