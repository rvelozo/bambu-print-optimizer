// The other tabs (Overview, Optimize, Designer, Prints) drawn once with plausible answers: they
// must draw without an error, and keep what the tests below ask of them. argv[2]: the web modules.
import { check, tick, install, inert } from "./fakedom.mjs";
import { run } from "./apphost.mjs";
const web = process.argv[2];
const IMG = "<img src=x onerror=alert(1)>";
const goals = { time_s: { label: "Print time", want: "Faster", better: "lower", source: "slicer", explain: "e" }, grams: { label: "Weight", want: "Lighter", better: "lower", source: "slicer" },
  cost: { label: "Filament cost", want: "Cheaper", better: "lower", source: "slicer" }, stiffness: { label: "Stiffness (flat-part proxy)", want: "Stronger", better: "higher", source: "proxy", explain: IMG },
  quality: { label: "Quality (proxy)", want: "Better quality", better: "higher", source: "proxy" } };
const g = (t, w) => ({ time_s: t, grams: w, cost: 1.5, stiffness: 80, quality: 100 });
const quality = { aspects: { walls: { weight: 0.6, score: 104, now: { speed: 200 }, then: { speed: 150 } }, top: { weight: 0.4, score: 100, now: { speed: 100, solid_layers: 5 }, then: { speed: 100, solid_layers: 5 } } } };

function fakeApp(els, answers) {
  const base = run("b1", 1, { goals: g(100, 10) });
  const renders = {};
  const app = { state: { plate: 1, tab: "", A: "b1", B: null, runs: [base], project: { slicer: { id: "bambu", name: "Bambu Studio" }, plates: [{ index: 1, objects: [{}], thumbnail: false }], filaments: [] } },
    registerTab: (name, label, fn) => { renders[name] = fn; return els.el(`tab-${name}`); }, switchTab() {}, refreshView: async () => {}, poll: async () => {}, renderRuns() {},
    runById: (id) => app.state.runs.find((r) => r.id === id), runKey: (r) => r.id, analysisOf: async () => null, saveRun: async () => {}, summaryHooks: [], thumbnailUrl: () => "/x",
    api: async (path, opts = {}) => { app.calls.push(`${opts.method || "GET"} ${path}`); for (const [re, fn] of answers) if (re.test(path)) return fn(path, opts); return {}; }, calls: [] };
  window.slicerApp = app;
  return { app, renders };
}

// Overview
{
  const els = install();
  let fail = false;
  const view = { found: true, tuning_changes: 2, reference: "0.20mm Standard", process: "P", unrecorded: [], per_slice_s: 30,
    characteristics: { printer: IMG, bed: "PEI", process: "P", default_process: "D", filaments: [{ slot: 1, name: IMG, colour: `#fff" onx="` }], objects: [{ name: IMG, copies: 2, modifiers: 1 }], settings: { layer_height: IMG } },
    rows: [{ key: "k", name: IMG, tuning: true, scope: "print-wide", now: IMG, default: "1", tab: "Process", page: "Speed", section: IMG }, { key: "j", name: "Brim", tuning: false, scope: "object", where: IMG, now: "x" }],
    groups: [{ key: "k", name: "n", status: null, effect: null }], base: { status: "done", goals: g(100, 10) }, ref: { status: "done", goals: g(120, 11) },
    comparison: { ref_run: "r1", quality, verdict: { time_s: { is: "better", change: -17, now: 100, default: 120 }, grams: { is: "same", change: 0, now: 10, default: 10 },
      cost: { is: "same", change: 0, now: 1.5, default: 1.5 }, stiffness: { is: "worse", change: -3, now: 80, default: 83 } } } };
  const { app, renders } = fakeApp(els, [[/^overview\?/, () => { if (fail) throw new Error("boom"); return view; }]]);
  await import(`${web}/overview.js?t`);
  app.state.tab = "overview";
  await renders.overview(); await tick();
  const html = els.el("ov").innerHTML;
  check("Overview draws", html.includes("Tuned for speed"));
  check("Overview: file text is inert", inert(html).length === 0 && !html.includes("<img"), inert(html).join("; "));
  check("Overview: says Strength, and what the cost is in", html.includes("Strength (flat-part proxy)") && html.includes("price per kg"));
  fail = true; await renders.overview(); await tick();
  check("Overview: a failed request is said", els.el("ov").innerHTML.includes("boom"));
  fail = false; await renders.overview(); await tick();
  check("Overview: the next good answer replaces the error", els.el("ov").innerHTML.includes("Tuned for speed"));
}

// Optimize
{
  const els = install();
  const point = { run_id: "r9", label: "L", goals: g(90, 9), deltas: { time_s: -10, grams: -1, cost: 0, stiffness: 0.01, quality: 0 }, quality,
    changes: [{ label: IMG, from: "1", to: IMG, scope: "print-wide", explain: IMG, alone: { time_s: -10 } }] };
  const opt = (id) => ({ id, plate: 1, created: 1, status: "done", stage: "done", weights: { time_s: 3, grams: 3, cost: 0, stiffness: 3, quality: 0 }, limits: { strength_pct: 90 }, notes: [IMG],
    stages: [], counts: { done: 4 }, combine_knobs: [], base_goals: g(100, 10), tolerance: { time_s: 1 }, pick: point, best_for: { time_s: point },
    effects: [{ label: IMG, explain: IMG, current: IMG, matters: true, values: [{ value: IMG, measured: true, deltas: { time_s: -10, grams: 0.001 } }] }], skipped: [{ label: IMG, why: IMG }] });
  const { app, renders } = fakeApp(els, [[/^optimize\/preview/, () => ({ ready: true, catalog: [{ key: "k", label: IMG, explain: IMG, current: IMG }], knobs: [{ key: "k" }], skipped: [], notes: [], measure_slices: 2, budget_slices: 9 })],
    [/^optimize\/\w+\/priorities/, () => ({ ...opt("o1"), points: [] })], [/^optimize/, () => ({ goals, optimizations: [opt("o1"), opt("o2")] })]]);
  await import(`${web}/optimize.js?t`);
  app.state.tab = "optimize";
  await renders.optimize(); await tick(40);
  const html = els.el("opt-result").innerHTML;
  check("Optimize draws its recommendation", html.includes("Recommended for plate 1"));
  check("Optimize: file text is inert", inert(html).length === 0 && !html.includes("<img"), inert(html).join("; "));
  check("Optimize: a difference too small to show reads 'same'", />same</.test(html) && !/\+0\.00 g/.test(html));
  check("Optimize: goals drawn, strength named", els.el("opt-goals").innerHTML.includes("Stronger") && inert(els.el("opt-goals").innerHTML).length === 0);
  const history = els.el("opt-history");
  const first = history.innerHTML; history.innerHTML = "kept";
  await renders.optimize(); await tick(40);
  check("Optimize: the history isn't rebuilt when nothing changed (focus stays)", first.includes("Earlier on this plate") && history.innerHTML === "kept");
}

// Designer
{
  const els = install();
  const cand = (id, t, w) => ({ run_id: id, label: `${IMG} ${id}`, status: "done", goals: g(t, w), assignment: { k: IMG } });
  const search = { id: "s1", plate: 1, kind: "grid", knobs: [{ key: "k" }], counts: { done: 2, queued: 0, active: 0, error: 0, cancelled: 0 }, total: 2, candidates: [cand("c1", 90, 11), cand("c2", 110, 9)] };
  const { app, renders } = fakeApp(els, [[/^catalog/, () => ({ goals, knobs: [{ key: "k", label: IMG, explain: IMG, values: ["1", "2"], current: IMG }] })], [/^searches/, () => ({ searches: [search] })]]);
  await import(`${web}/designer.js?t`);
  app.state.tab = "designer";
  await renders.designer(); await tick(30);
  const table = els.el("d-table").innerHTML;
  check("Designer: the candidates are a table that can pick one", (table.match(/data-pick=/g) || []).length === 2 && table.includes("How it stands"));
  for (const [name, h] of [["table", table], ["picked", els.el("d-picked").innerHTML], ["knobs", els.el("d-knobs").innerHTML]]) {
    check(`Designer: file text is inert in the ${name}`, inert(h).length === 0 && !h.includes("<img"), inert(h).join("; "));
  }
  check("Designer: says strength and that quality is a proxy", els.el("d-picked").innerHTML.includes("Strength and quality are proxies") && !/stiffness/i.test(els.el("d-picked").innerHTML));
  els.el("d-picked").innerHTML += "<!--kept-->";
  await renders.designer(); await tick(30);
  check("Designer: nothing is rebuilt when the poll brings the same data", els.el("d-picked").innerHTML.endsWith("<!--kept-->"));
}

// Prints
{
  const els = install();
  const { app, renders } = fakeApp(els, [[/^prints/, () => ({ printer: "P", issues: [IMG], calibration: [{ printer: IMG, filament: IMG, time: { ratio: 1.1, n: 2, lo: 1.0, hi: 1.2 } }],
    prints: [{ id: "p1", date: IMG, plate: 1, label: IMG, kind: "part", outcome: IMG, issues: [IMG], note: IMG, predicted_s: 100, actual_s: 110 }] })]]);
  await import(`${web}/prints.js?t`);
  await renders.prints(); await tick();
  const html = els.el("p-list").innerHTML + els.el("p-cal").innerHTML;
  check("Prints draws its log", html.includes("+10.0%"));
  check("Prints: file text is inert", inert(html).length === 0 && !html.includes("<img"), inert(html).join("; "));
}
process.exit(process.exitCode || 0);  // timers the modules started must not keep node alive
