// Starts the real app.js on the fake DOM with a server the test scripts answer for.
import { install, json, bytes, tick } from "./fakedom.mjs";

export const run = (id, plate, extra = {}) => ({ id, plate, kind: "baseline", label: "Current settings", status: "done", created: plate, changes: [],
  folder: `f-${id}`, sha: id, started: 1, metrics: { v: 1, total_s: 100 * plate, grams: 10 * plate, support_s: 0, feature_s: {}, tolerance_s: 1 }, ...extra });

export const analysis = (plate, extra = {}) => ({
  layers: [{ index: 0, ext_count: 0, z: 0, time_s: 1, time_by_role: {}, seams: [], visits: [] },
    { index: 1, ext_count: 5, z: 0.2, time_s: 1000 * plate + 7, time_by_role: { "Outer wall": 5 }, seams: [], p95_flow: 1, max_flow: 2, near_cap_s: 0,
      visits: [{ tool: 0, part: 5, tower: 1, support: 0 }] }],
  bbox: [0, 0, 10, 10], features: ["Outer wall"], flow: { cap: 16, near_cap_s: 0 }, model_s: 10, total_s: 20, time_by_feature: { "Outer wall": 5 },
  filament: { filaments: [{ slot: 1, name: "PLA", colour: "#ffffff" }] }, ext_fields: new Array(11).fill("f"), ...extra });

// server: { runs, analysisOf(run) -> analysis, hold: Set of run ids whose analysis waits for release(id), project503: n }
export async function startApp(web, server, tag) {
  const calls = [];
  const waiting = {};
  let opening = server.project503 || 0;
  const dom = install({ fetch: async (path, opts) => {
    calls.push(`${opts.method || "GET"} ${path}`);
    if (path === "project") {
      if (opening-- > 0) return json({ error: "the project is still opening" }, 503);
      return json({ name: "x.3mf", printer: "P", process: "Q", dialogs: false, save_dir: "/tmp", filaments: [],
        plates: [{ index: 1, objects: [{ name: "a", copies: 1 }] }, { index: 2, objects: [{ name: "b", copies: 1 }] }],
        slicer: { id: "bambu", name: "Bambu Studio", version: "1", installed: true } });
    }
    if (path === "runs") return json({ runs: server.runs, waiting: 0, disk: "same", stale: false, older: 0, other_version: null });
    let m;
    if ((m = path.match(/^runs\/(\w+)\/analysis$/))) {
      const r = server.runs.find((x) => x.id === m[1]);
      const answer = () => json((server.analysisOf || ((x) => analysis(x.plate)))(r));
      if (server.hold && server.hold.has(m[1])) return new Promise((res) => { waiting[m[1]] = () => res(answer()); });
      return answer();
    }
    if (/\/layer\/\d+$/.test(path)) return bytes();
    if (/\/pin$/.test(path)) { const r = server.runs.find((x) => path.includes(x.id)); r.pinned = JSON.parse(opts.body).pinned; return json(r); }
    return json({});
  } });
  await import(`${web}/app.js?${tag}`);
  for (let i = 0; i < 200 && !window.slicerApp; i++) await tick(10);
  return { ...dom, app: window.slicerApp, calls, release: (id) => waiting[id] && waiting[id](), plateButton: (i) => dom.el("plates").children[i] };
}
