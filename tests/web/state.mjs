// Late answers, stale state and polling, on the real app.js and multicolor.js. argv[2]: the web modules.
import { check, tick, install } from "./fakedom.mjs";
import { startApp, run, analysis } from "./apphost.mjs";
import fs from "node:fs";
const web = process.argv[2];

// the project is still opening: start() waits for it
{
  const h = await startApp(web, { runs: [run("b1", 1), run("b2", 2)], project503: 2 }, "opening");
  check("start() retries while the project is opening (503)", !!h.app && h.calls.filter((c) => c === "GET project").length === 3);
}

// a late analysis for the plate that was showing before is not drawn over the current plate
{
  const server = { runs: [run("b1", 1), run("b2", 2)], hold: new Set(["b1", "b2"]) };
  const h = await startApp(web, server, "late");
  await tick();
  h.plateButton(1).onclick(); await tick();          // plate 2 chosen while plate 1's analysis is still loading
  h.release("b2"); await tick(50);
  const shown = h.el("cap-a").textContent;
  h.release("b1"); await tick(50);                   // plate 1's answer arrives last
  check("plate 2's layer stays on screen after plate 1's late answer", shown.includes("33m27s") && h.el("cap-a").textContent === shown, h.el("cap-a").textContent);
  check("one analysis request per run while it loads", h.calls.filter((c) => c === "GET runs/b1/analysis").length === 1);
  for (let i = 0; i < 3; i++) await h.app.poll();
  check("polls don't ask for a loaded analysis again", h.calls.filter((c) => c === "GET runs/b2/analysis").length === 1);

  // a view with nothing sliced says so instead of keeping the last chart
  server.runs = [run("b1", 1), run("b2", 2), run("b3", 1)];
  h.app.switchTab("time"); await tick(30);
  server.runs = [run("b1", 1, { status: "slicing", metrics: null }), run("b2", 2)];
  await h.app.poll(); h.plateButton(0).onclick(); await tick(30);
  check("Time per layer says the plate isn't sliced yet", /Appears when this plate has been sliced/.test(h.el("time-chart").innerHTML) && h.el("time-slowest").innerHTML === "");

  // a run measured again: what was cached for it is dropped and asked for anew
  server.runs = [run("b1", 1), run("b2", 2, { started: 2 })];
  const before = h.calls.filter((c) => c === "GET runs/b2/analysis").length;
  await h.app.poll(); h.plateButton(1).onclick(); await tick(40);
  check("a re-measured run's analysis is requested again", h.calls.filter((c) => c === "GET runs/b2/analysis").length === before + 1);
}

// Unpin redraws the runs list; a run sliced without a preset says so
{
  const server = { runs: [run("b1", 1), run("b2", 2, { metrics: { v: 1, total_s: 200, grams: 20, support_s: 0, feature_s: {}, rebase_missing: ["process 0.20mm Standard"] } }),
    run("s1", 2, { kind: "search", pinned: true, label: "Wall loops: 3", created: 9, changes: [{ key: "wall_loops", value: "3" }] })] };
  const h = await startApp(web, server, "unpin");
  h.plateButton(1).onclick(); await tick(40);
  const list = h.el("runs");
  check("the pinned search run is listed", list.children.length === 2);
  check("the runs row says which preset was missing", /own values for: process 0\.20mm Standard/.test(list.children[0].innerHTML));
  check("the summary says it too", /summary-note[^>]*>[^<]*own values for: process 0\.20mm Standard/.test(h.el("summary").innerHTML));
  check("A and B are pressed buttons", /aria-pressed="true"[^>]*data-pick="A"/.test(list.children[0].innerHTML) && /aria-pressed="false"[^>]*data-pick="B"/.test(list.children[0].innerHTML));
  const unpin = list.children[1].querySelector(".run-actions").children.find((b) => b.textContent === "Unpin");
  await unpin.onclick(); await tick(30);
  check("after Unpin the run leaves the list", list.children.length === 1);
}

// Colors: a failed poll's message goes away again; a late analysis doesn't put plate 1's table under plate 2
{
  const els = install();
  const catalog = JSON.parse(fs.readFileSync(new URL("../../slicer_optimizer/catalog.json", import.meta.url), "utf8"));
  const knobs = Object.fromEntries(catalog.color_knobs.map((k) => [k.key, k]));
  const base1 = run("b1", 1, { metrics: { grams: 10, total_s: 100, tool_changes: 5 } }), base2 = run("b2", 2, { metrics: { grams: 20, total_s: 200, tool_changes: 7 } });
  const table = (g) => ({ layers: [], filament: { filaments: [] }, filaments: { tower_g: 1, part_g: g - 1, support_g: 0, tool_changes: 5,
    by_filament: [{ slot: 1, grams: g, part_g: g - 1, tower_g: 1, support_g: 0, layers: 3, first_layer: 1, last_layer: 3, colour: "#ffffff", slicer_g: g }] } });
  const pending = {};
  let fail = false, render;
  const app = { state: { plate: 1, tab: "colors", runs: [base1, base2], project: { filaments: [{ slot: 1, colour: "#ffffff" }, { slot: 2, colour: "#000000" }] } },
    registerTab: (n, l, fn, where) => { render = fn; app.where = where; return els.el("tab-colors"); }, switchTab() {}, runById: (id) => app.state.runs.find((r) => r.id === id),
    runKey: (r) => r.id, poll: async () => {}, renderRuns() {}, analysisOf: (r) => new Promise((res) => { pending[r.id] = res; }),
    api: async (path) => { if (fail) throw new Error("Failed to fetch");
      return path.startsWith("colors") ? { knobs, paint: { status: "done", result: { by_filament: [{ slot: 1, share: 0.6 }, { slot: 2, share: 0.4 }], version: 1 } }, plan: null,
        preview: { ready: true, candidates: 3, skipped: [] }, context: null } : { printer: "P", records: [], test_plate: { core: 1, surfaces: [2], depths: [0, 1], zone_mm: 8, column_mm: [20, 10] } }; } };
  window.slicerApp = app;
  await import(`${web}/multicolor.js?state`);
  const ra = render(); await tick();
  app.state.plate = 2;
  const rb = render(); await tick();
  pending.b1(table(111.11)); await ra; await tick();
  pending.b2(table(222.22)); await rb; await tick();
  const plastic = els.el("mc-plastic").innerHTML;
  check("Colors: plate 2 shows its own grams, not plate 1's late ones", plastic.includes("222.22") && !plastic.includes("111.11"));
  check("Colors: the slicer check is stated when the totals match", plastic.includes("matches the slicer's own figure"));
  fail = true; const r1 = render(); await tick(); pending.b2 && pending.b2(table(222.22)); await r1; await tick();
  check("Colors: a failed request is said", /didn't answer/.test(els.el("mc-state").innerHTML));
  fail = false; const r2 = render(); await tick(); pending.b2(table(222.22)); await r2; await tick();
  check("Colors: the message is gone after the next good answer", !/didn't answer/.test(els.el("mc-state").innerHTML));
  check("Colors: registered first when the project opens on it (no Overview tab)", JSON.stringify(app.where) === '{"first":true}' || JSON.stringify(app.where) === '{"after":"features"}');
}
process.exit(process.exitCode || 0);  // timers the modules started must not keep node alive
