// What every page and tab shares. Text that comes from a project file (names, setting values,
// G-code tags, slicer messages) goes into the page through escapeHtml, and a color through
// safeColor: nothing from a file is ever markup, a style declaration, a handler or a URL.

const ENTITIES = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;", "`": "&#96;" };

// Text for an element's content or a quoted attribute value. null and undefined give "".
export function escapeHtml(s) {
  return String(s ?? "").replace(/[&<>"'`]/g, (c) => ENTITIES[c]);
}

// A filament's color as the slicer stores it (#RRGGBB or #RRGGBBAA), or a neutral gray: used for
// every style value, SVG fill and canvas color that comes from a file.
export const NEUTRAL_COLOR = "#b9bdc3";
const HEX_COLOR = /^#(?:[0-9a-f]{6}|[0-9a-f]{8})$/i;
export function safeColor(c, fallback = NEUTRAL_COLOR) {
  if (typeof c !== "string") return fallback;
  const t = c.trim();
  return HEX_COLOR.test(t) ? t : fallback;
}

// An id or index as one path segment of an API address.
export const seg = (v) => encodeURIComponent(String(v ?? ""));

// True once Quit has replaced the page: timers that are still running stop asking.
export const appStopped = () => typeof document !== "undefined" && !!(document.body && document.body.dataset && document.body.dataset.stopped);

// A run sliced without bringing its presets up to date (the slicer doesn't have them): what to
// say next to its numbers, as plain text. "" when every preset was found.
export function rebaseNote(run) {
  const list = run && run.metrics && Array.isArray(run.metrics.rebase_missing) ? run.metrics.rebase_missing.filter(Boolean) : [];
  if (!list.length) return "";
  return `Sliced with the file's own values for: ${list.join(", ")}, because the slicer doesn't have ` +
    `${list.length === 1 ? "that preset" : "those presets"}. The slicer's window may slice it differently.`;
}

// Runs a button's action: the button is off while it runs and on again afterwards, and a failure
// is reported (an alert unless the caller shows it elsewhere) instead of being lost.
export async function withButton(button, action, report = (message) => window.alert(message)) {
  if (button) button.disabled = true;
  try {
    return await action();
  } catch (e) {
    report((e && e.message) || String(e));
    return undefined;
  } finally {
    if (button) button.disabled = false;
  }
}

// Only the newest of a view's requests may draw: next() starts one and gives its token, and the
// answer is used only while current(token) still holds. A slow answer for the plate, layer or run that was
// showing before is dropped instead of drawn over the one showing now.
export function latest() {
  let n = 0;
  return { next: () => ++n, current: (token) => token === n };
}

// Redraws part of the page without losing the keyboard's place: the control that had focus
// inside `container` is found again after `draw` (by its id or data-* attributes) and focused.
export function keepFocus(container, draw) {
  const active = document.activeElement;
  let again = null;
  if (active && container && container !== active && container.contains && container.contains(active)) {
    const attrs = [...active.attributes].filter((a) => a.name === "id" || a.name.startsWith("data-"));
    if (attrs.length) again = active.tagName.toLowerCase() + attrs.map((a) => `[${a.name}="${CSS.escape(a.value)}"]`).join("");
  }
  draw();
  if (again && !container.contains(document.activeElement)) {
    const found = container.querySelector(again);
    if (found) found.focus({ preventScroll: true });
  }
}

// A timer's poll that never overlaps itself: a tick is skipped while the last one is still out
// (so a slow answer isn't asked for again and again), when `when()` is false, and after Quit.
export function pollEvery(ms, when, poll) {
  let out = false;
  return setInterval(async () => {
    if (out || appStopped() || !when()) return;
    out = true;
    try { await poll(); } catch (e) { /* the next tick asks again */ } finally { out = false; }
  }, ms);
}

// ---- keyboard patterns -------------------------------------------------------------------

// One tab stop for a group (a tab list, a radio group): the chosen item, or the first one.
export function setRoving(items, chosen) {
  const list = [...items];
  const at = list.includes(chosen) ? chosen : list.find((b) => !b.disabled) || list[0];
  for (const b of list) b.tabIndex = b === at ? 0 : -1;
}

// Arrow keys, Home and End move between a group's items, as the WAI-ARIA tab and radio patterns
// ask. `vertical` also takes Up and Down (radio groups); `onMove` runs for the item moved to
// (radios are chosen as they are reached; tabs are only focused, Enter or Space opens one).
export function roving(container, selector, { vertical = false, onMove = null } = {}) {
  container.addEventListener("keydown", (e) => {
    if (e.altKey || e.ctrlKey || e.metaKey) return;
    const here = e.target.closest ? e.target.closest(selector) : null;
    if (!here || !container.contains(here)) return;
    const items = [...container.querySelectorAll(selector)].filter((b) => !b.disabled && !b.hidden);
    const at = items.indexOf(here);
    let to = null;
    if (e.key === "ArrowRight" || (vertical && e.key === "ArrowDown")) to = (at + 1) % items.length;
    else if (e.key === "ArrowLeft" || (vertical && e.key === "ArrowUp")) to = (at - 1 + items.length) % items.length;
    else if (e.key === "Home") to = 0;
    else if (e.key === "End") to = items.length - 1;
    if (to == null || at < 0) return;
    e.preventDefault();
    items[to].focus();
    if (onMove) onMove(items[to]);
  });
}

// ---- words with an explanation -------------------------------------------------------------

// A word or phrase whose explanation opens on hover and on keyboard focus (not a title, which a
// keyboard can't open). Escape closes it; it stays while the pointer moves onto it.
let tips = 0;
export function term(shown, explanation) {
  if (!explanation) return escapeHtml(shown);
  const id = `tip-${++tips}`;
  return `<span class="term" tabindex="0" aria-describedby="${id}">${escapeHtml(shown)}<span class="term-tip" role="tooltip" id="${id}">${escapeHtml(explanation)}</span></span>`;
}

if (typeof document !== "undefined" && document.addEventListener) {
  // Escape closes an open explanation, whether hover or focus opened it; it can open again
  // once the pointer and the focus have both left it.
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || !document.querySelectorAll) return;
    for (const t of document.querySelectorAll(".term:hover, .term:focus")) t.classList.add("off");
  });
  const rearm = (e) => {
    const t = e.target && e.target.closest ? e.target.closest(".term.off") : null;
    if (t) setTimeout(() => { if (!t.matches(":hover") && !t.matches(":focus")) t.classList.remove("off"); }, 0);
  };
  document.addEventListener("mouseout", rearm);
  document.addEventListener("focusout", rearm);
}

// ---- numbers as the page writes them -------------------------------------------------------

export function fmtTime(s) {
  if (s == null || !isFinite(s)) return "–";
  const t = Math.round(s);
  const h = Math.floor(t / 3600), m = Math.floor((t % 3600) / 60), sec = t % 60;
  if (h) return `${h}h${String(m).padStart(2, "0")}m${String(sec).padStart(2, "0")}s`;
  if (m) return `${m}m${String(sec).padStart(2, "0")}s`;
  return `${sec}s`;
}

export function fmtDelta(s) {
  if (Math.abs(s) < 0.5) return "same";
  return (s < 0 ? "−" : "+") + fmtTime(Math.abs(s));
}

export const fmtGrams = (v) => (v == null || !isFinite(v) ? "–" : `${v.toFixed(2)} g`);
export const signed = (v, unit = "", digits = 2) => `${v < 0 ? "−" : "+"}${Math.abs(v).toFixed(digits)}${unit}`;

// A difference as text and as good or bad. One rule everywhere: a difference smaller than what
// is displayed reads "same" and has no color (never "+0.00 g" in red).
// kind: time (s), grams, count, points (percentage points), cost.
const SHOWN = { time: 0.5, grams: 0.005, count: 0.5, points: 0.05, cost: 0.005 };
export function delta(kind, d, better = "lower") {
  if (d == null || !isFinite(d) || Math.abs(d) < (SHOWN[kind] ?? 0.005)) return { text: "same", cls: "", same: true };
  const text = kind === "time" ? fmtDelta(d) : kind === "grams" ? signed(d, " g") : kind === "count" ? signed(d, "", 0)
    : kind === "points" ? signed(d, " pt", 1) : signed(d);
  return { text, cls: (better === "higher" ? d > 0 : d < 0) ? "good" : "bad", same: false };
}

// ---- goals -------------------------------------------------------------------------------

const GOAL_KIND = { time_s: "time", near_cap_s: "time", grams: "grams", stiffness: "points", quality: "points", cost: "cost" };

// Filament cost has no currency of its own: it is the weight times the price per kg set for the
// filament in the slicer, so it is in whatever currency that price was typed in.
export const COST_UNIT = "in the currency of the filament's price per kg in the slicer";

export function goalValue(goal, v) {
  if (v == null) return "–";
  if (goal === "time_s" || goal === "near_cap_s") return fmtTime(v);
  if (goal === "grams") return fmtGrams(v);
  if (goal === "stiffness" || goal === "quality") return `${v.toFixed(1)}%`;
  if (goal === "cost") return v.toFixed(2);
  return escapeHtml(v);
}

export const goalDelta = (goal, d, better = "lower") => delta(GOAL_KIND[goal] || "cost", d, better);

// A goal's name as people read it: the flat-part proxy is "Strength" on every tab, and the cost
// says what it is counted in.
export function goalLabel(goal, meta = {}) {
  if (goal === "stiffness") return "Strength (flat-part proxy)";
  if (goal === "cost") return `${meta.label || "Filament cost"} (${COST_UNIT})`;
  return meta.label || goal;
}

// "2h30m", "2:30" or "150m" as seconds; null when it is none of these
export function parseHM(text) {
  const m = String(text).trim().match(/^(\d+)\s*h\s*(\d+)?\s*m?$|^(\d+):(\d{1,2})$|^(\d+)\s*m(in)?$/i);
  if (!m) return null;
  if (m[1] != null) return (+m[1]) * 3600 + (+(m[2] || 0)) * 60;
  if (m[3] != null) return (+m[3]) * 3600 + (+m[4]) * 60;
  return (+m[5]) * 60;
}

// ---- runs --------------------------------------------------------------------------------

// The plate's current-settings run (the one everything is compared with)
export const baselineOf = (app, plate = app.state.plate) => app.state.runs.find((r) => r.plate === plate && r.kind === "baseline");

// "Compare with current, layer by layer": keep the run listed (pin), show the current settings
// as A and the run as B, and open the Layers tab. `also` sets more of the view first.
export async function compareWithCurrent(app, runId, also = null) {
  await app.api(`runs/${seg(runId)}/pin`, { method: "POST", body: { pinned: true } });
  await app.poll();
  const base = baselineOf(app);
  app.state.A = base ? base.id : app.state.A;
  app.state.B = runId;
  if (also) also();
  app.renderRuns();
  app.switchTab("layers");
  window.scrollTo(0, 0);
}

// ---- the quality figure's aspects (quality.py) -----------------------------------------------

export const ASPECTS = {
  slopes: { label: "Steps on slopes", show: (a) => `${a.step_um.toFixed(0)} µm` },
  walls: { label: "Outer walls", show: (a) => `${a.speed.toFixed(0)} mm/s` },
  air: { label: "Over air (overhangs, bridges)", show: (a) => `${a.speed.toFixed(0)} mm/s` },
  top: { label: "Top surface", show: (a) => `${a.speed.toFixed(0)} mm/s` + (a.solid_layers != null ? `, ${a.solid_layers} solid layers` : "") },
};

// Each aspect in two states and its score. `first` and `second` say which state goes in which
// column ("now" / "then" as quality.score names them) and what the columns are called.
export function qualityTable(q, { first, second, score, open = false, note = "" }) {
  if (!q || !q.aspects) return "";
  const rows = Object.entries(q.aspects).filter(([k]) => ASPECTS[k]).sort((a, b) => b[1].weight - a[1].weight).map(([k, a]) => {
    const one = ASPECTS[k].show(a[first.key]), two = ASPECTS[k].show(a[second.key]);
    const d = a.score - 100;
    return `<tr><td>${escapeHtml(ASPECTS[k].label)}</td><td class="num">${(100 * a.weight).toFixed(0)}%</td><td>${escapeHtml(one)}</td>
      <td>${one === two ? '<span class="muted">same</span>' : escapeHtml(two)}</td>
      <td class="num ${Math.abs(d) < 0.5 ? "" : d > 0 ? "good" : "bad"}">${Math.abs(d) < 0.5 ? "same" : `${a.score.toFixed(0)}%`}</td></tr>`;
  }).join("");
  return `<details class="opt-quality" ${open ? "open" : ""}><summary class="small">Quality aspects</summary>
    <table class="table opt-qtable"><tr><th>Aspect</th><th class="num">Counts</th><th>${escapeHtml(first.title)}</th><th>${escapeHtml(second.title)}</th><th class="num">${escapeHtml(score)}</th></tr>${rows}</table>
    <p class="muted small">"Counts" is each aspect's share of the measured surface: how much it weighs in the quality figure.${note ? " " + note : ""}</p></details>`;
}
