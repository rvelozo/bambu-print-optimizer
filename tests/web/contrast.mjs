// Contrast of the page's color tokens, read from app.css, against WCAG 2.1 AA: 4.5:1 for text,
// 3:1 for lines and focus rings. Prints the table; exits 1 if a pair is below its need. argv[2]: the web folder.
import fs from "node:fs";
const css = fs.readFileSync(`${process.argv[2]}/app.css`, "utf8");
const block = (re) => Object.fromEntries([...(css.match(re)?.[1] || "").matchAll(/--([\w-]+):\s*(#[0-9a-fA-F]{6})/g)].map((m) => [m[1], m[2]]));
const light = block(/:root\s*\{([^}]*)\}/);
const dark = { ...light, ...block(/prefers-color-scheme:\s*dark\)\s*\{\s*:root\s*\{([^}]*)\}/) };
const lin = (c) => { c /= 255; return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4; };
const L = (h) => { const [r, g, b] = [1, 3, 5].map((i) => lin(parseInt(h.slice(i, i + 2), 16))); return 0.2126 * r + 0.7152 * g + 0.0722 * b; };
const ratio = (a, b) => { const x = L(a), y = L(b); return (Math.max(x, y) + 0.05) / (Math.min(x, y) + 0.05); };
const pairs = (t) => [
  ["text: --muted on panel", t.muted, t.panel, 4.5], ["text: --muted on page", t.muted, t.bg, 4.5],
  ["text: --good on panel", t.good, t.panel, 4.5], ["text: --good on page", t.good, t.bg, 4.5],
  ["text: --bad on panel", t.bad, t.panel, 4.5], ["text: --bad on page", t.bad, t.bg, 4.5],
  ["text: links (--accent-ink) on panel", t["accent-ink"], t.panel, 4.5], ["text: links on page", t["accent-ink"], t.bg, 4.5],
  ["text: white on the A button (--a-fill)", "#ffffff", t["a-fill"], 4.5], ["text: #2b1600 on the B button (--b)", "#2b1600", t.b, 4.5],
  ["text: #241a00 on --accent buttons", "#241a00", t.accent, 4.5],
  ["line: focus ring on panel", t.focus, t.panel, 3], ["line: focus ring on page", t.focus, t.bg, 3],
  ["line: input border on panel", t["field-line"], t.panel, 3], ["line: input border on its fill (page)", t["field-line"], t.bg, 3],
  ["line: A (--a-line) on page", t["a-line"], t.bg, 3], ["line: A row border on panel", t["a-line"], t.panel, 3],
  ["line: B (--b-line) on page", t["b-line"], t.bg, 3], ["line: B row border on panel", t["b-line"], t.panel, 3],
];
let bad = 0;
for (const [name, t] of [["light", light], ["dark", dark]]) {
  console.log(`== ${name}`);
  for (const [what, fg, bg, need] of pairs(t)) {
    const r = ratio(fg, bg);
    if (r < need) bad++;
    console.log(`${what.padEnd(42)} ${r.toFixed(2).padStart(6)}  (needs ${need})${r < need ? "  BELOW" : ""}`);
  }
}
console.log("== fixed (both themes)");
for (const [what, fg, bg, need] of [["text: caption #e9e1cf on its dark chip", "#e9e1cf", "#2a2722", 4.5], ["text: scale #1e1b16 on the gray Filament plate", "#1e1b16", "#8f949b", 4.5],
  ["text: scale #e9e1cf on the dark plate", "#e9e1cf", "#1e1b16", 4.5]]) {
  const r = ratio(fg, bg);
  if (r < need) bad++;
  console.log(`${what.padEnd(42)} ${r.toFixed(2).padStart(6)}  (needs ${need})${r < need ? "  BELOW" : ""}`);
}
process.exitCode = bad ? 1 : 0;
