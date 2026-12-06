// A regression for each route by which text from a project file reached the page as markup.
// Each payload must come out inert. argv[2]: a folder with the web modules.
import { check, inert, tick, install } from "./fakedom.mjs";
import { startApp, run, analysis } from "./apphost.mjs";
import fs from "node:fs";
const web = process.argv[2];
const IMG = "<img src=x onerror=alert(1)>";
const COLOR = `#FFFFFF" onmouseover=window.x=1 x="`;
const quiet = (html) => { const p = inert(html); return [p.length === 0 && !html.includes("<img") && !/onmouseover=/.test(html.replace(/&quot;[^<]*/g, "")), p.join("; ")]; };

// 1. a failed run's error text, in the summary and in the runs list
{
  const server = { runs: [run("b1", 1, { status: "error", metrics: null, error: `ValueError: could not convert string to float: ' ${IMG}'` }), run("b2", 2)] };
  const h = await startApp(web, server, "error");
  const summary = h.el("summary").innerHTML;
  check("error text is inert in the summary", ...quiet(summary));
  check("error text is still shown", summary.includes("&lt;img src=x onerror=alert(1)&gt;"));
  const row = h.el("runs").children[0].innerHTML;
  check("error text is inert in the runs list", ...quiet(row));
}

// 2. a filament color and a filament name, in the Layers legend (the color broke out of style="…")
{
  const server = { runs: [run("b1", 1), run("b2", 2)],
    analysisOf: (r) => analysis(r.plate, { filament: { filaments: [{ slot: 1, name: IMG, colour: COLOR }] } }) };
  const h = await startApp(web, server, "color");
  await tick(40);
  h.app.state.colorBy = "filament";
  await h.app.refreshView(); await tick(40);
  const legend = h.el("legend").innerHTML;
  check("the legend was drawn by filament", legend.includes("Filament 1"));
  check("a hostile color and name are inert in the legend", ...quiet(legend));
  check("the color became the neutral gray", legend.includes("background:#b9bdc3"));
}

// 3. a G-code feature name in the role lists (roles are limited by the app today; escaped anyway)
{
  const server = { runs: [run("b1", 1), run("b2", 2)],
    analysisOf: (r) => { const a = analysis(r.plate); a.layers[1].time_by_role = { [IMG]: 5 }; return a; } };
  const h = await startApp(web, server, "feature");
  await tick(40);
  check("a hostile role name is inert in the legend", ...quiet(h.el("legend").innerHTML));
}

// 4. setting values, a color and a run label in the Colors tab
{
  const els = install();
  const catalog = JSON.parse(fs.readFileSync(new URL("../../slicer_optimizer/catalog.json", import.meta.url), "utf8"));
  const knobs = Object.fromEntries(catalog.color_knobs.map((k) => [k.key, k]));
  const DEPTH = "mmu_segmented_region_max_width";
  const base = run("b1", 1, { metrics: { grams: 10, total_s: 100, tool_changes: 5, tower_g: 1, part_g: 9 } });
  const cand = run("c1", 1, { kind: "search", label: `Color depth: ${IMG}`, metrics: { grams: 9, total_s: 90, tool_changes: 5, tower_g: 1 } });
  const effect = { key: "@base_filament", value: "2", with: { [DEPTH]: IMG }, run_id: "c1", status: "done", proven: false, why: `needs ${IMG}`, measured: true,
    goals: { time_s: 90, grams: 9, tower_g: 1, tool_changes: 5 }, deltas: { time_s: -10, grams: -1, tower_g: 0, tool_changes: 0 }, small: {}, helps: true };
  const plan = { id: "p1", plate: 1, stage: "done", stopped: false, error: IMG, progress: { measure: [1, 1], combine: [1, 1], left_s: null }, effects: [effect], skipped: [],
    recommendation: null, alternative: { run_id: "c1", status: "done", changes: [{ key: DEPTH, label: "Color depth", value: IMG }], goals: effect.goals } };
  const context = { plate: 1, printer: IMG, objects: ["1"], base: 1, painted: [1, 2], surfaces: [2], filament_ids: {}, unpainted_mm2: 0, base_candidates: [2, 1],
    per_object: [], current: { [DEPTH]: IMG, prime_volume: `45${IMG}`, mmu_segmented_region_interlocking_depth: IMG } };
  let render;
  const an = { layers: [], filament: { filaments: [{ slot: 1, colour: COLOR }] },
    filaments: { tower_g: 1, part_g: 9, support_g: 0, flush_g: 0.5, tool_changes: 5, by_filament: [{ slot: 1, grams: 10, part_g: 8.5, tower_g: 1, flush_g: 0.5, support_g: 0, layers: 3, first_layer: 1, last_layer: 3, colour: COLOR, slicer_g: 10.4 }] } };
  const app = { state: { plate: 1, tab: "colors", runs: [base, cand], project: { filaments: [{ slot: 1, name: IMG, colour: COLOR }, { slot: 2, name: "B", colour: "#fff;position:fixed;background:url(https://x)" }] } },
    registerTab: (n, l, fn) => { render = fn; return els.el("tab-colors"); }, switchTab() {}, runById: (id) => app.state.runs.find((r) => r.id === id), runKey: (r) => r.id,
    poll: async () => {}, renderRuns() {}, analysisOf: async () => an, layerOf: async () => null,
    api: async (path) => (path.startsWith("colors") ? { knobs, paint: { status: "done", result: { by_filament: [{ slot: 1, share: 0.6 }, { slot: 2, share: 0.4 }], version: 1 } }, plan, preview: null, context }
      : { printer: IMG, records: [{ id: "r1", kind: "color_depth", date: IMG, value: IMG, verdict: IMG, note: IMG, labels: { surface: { name: IMG, colour: COLOR } } }],
          test_plate: { core: 1, surfaces: [2], depths: [0, 1, 2, 3], zone_mm: 8, column_mm: [20, 10] } }) };
  window.slicerApp = app;
  await import(`${web}/multicolor.js?inj`);
  await render().catch((e) => check("the Colors tab drew", false, e.message));
  await tick(30);
  for (const id of ["mc-state", "mc-plastic", "mc-adjust", "mc-measure", "mc-records", "mc-make", "mc-record"]) {
    check(`Colors: hostile values, colors and labels are inert in #${id}`, ...quiet(els.el(id).innerHTML));
  }
  check("Colors: the setting value is shown as text", els.el("mc-adjust").innerHTML.includes("now &lt;img src=x onerror=alert(1)&gt; mm"));
  check("Colors: purge has its own figure", els.el("mc-plastic").innerHTML.includes("0.50 g purged"));
  check("Colors: says by how much the grams differ from the slicer's", /differ from the slicer's own figures: filament 1 by −0\.40 g/.test(els.el("mc-plastic").innerHTML));
  check("Colors: which test a value needs is text, not a title", els.el("mc-adjust").innerHTML.includes("needs &lt;img") && !/title="needs/.test(els.el("mc-adjust").innerHTML));
}

// 5. a run's label in the Section tab's caption
{
  const els = install();
  let render;
  const r = run("b1", 1, { label: `Color depth: ${IMG} (whole project)` });
  const cut = { features: [IMG], layers: [{ index: 1, z: 0.2, h: 0.2, spans: [[0, 1, 0], [2, 3, 0]] }], area_mm2: 1, centroid_z: 0.1, i_mm4: 1 };
  const app = { state: { plate: 1, A: "b1", B: null, runs: [r] }, registerTab: (n, l, fn) => { render = fn; return els.el("tab-section"); },
    runById: (id) => app.state.runs.find((x) => x.id === id), runKey: (x) => x.id,
    analysisOf: async () => ({ bbox: [0, 0, 10, 10], features: [IMG], layers: [{ index: 1, bbox: [0, 0, 10, 10] }] }),
    layerOf: async () => ({ nExt: 0, stride: 11, ext: [] }), api: async () => cut };
  window.slicerApp = app;
  await import(`${web}/section.js?inj`);
  await render(); await tick(20);
  check("Section: a hostile run label is inert in the caption", ...quiet(els.el("s-panes").innerHTML));
  check("Section: the label is shown as text", els.el("s-panes").innerHTML.includes("&lt;img"));
  check("Section: the text view lists widths and gaps, inert", els.el("s-text-rows").innerHTML.includes("1.00 mm") && quiet(els.el("s-text-rows").innerHTML)[0]);
}
process.exit(process.exitCode || 0);  // timers the modules started must not keep node alive
