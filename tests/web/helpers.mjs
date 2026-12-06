// The pure helpers every tab shares, run from the real modules. argv[2]: a folder with the web modules.
import { install, check } from "./fakedom.mjs";
install();
const web = process.argv[2];
const s = await import(`${web}/shared.js`);
const lv = await import(`${web}/layerview.js`);
const sec = await import(`${web}/section.js`);

check("escapeHtml escapes markup and both quotes", s.escapeHtml(`<a href="x" onclick='y'>&\``) === "&lt;a href=&quot;x&quot; onclick=&#39;y&#39;&gt;&amp;&#96;");
check("escapeHtml gives '' for null and undefined", s.escapeHtml(null) === "" && s.escapeHtml(undefined) === "" && s.escapeHtml(0) === "0");
check("safeColor keeps #RRGGBB and #RRGGBBAA", s.safeColor("#12abEF") === "#12abEF" && s.safeColor(" #12abef80 ") === "#12abef80");
for (const bad of [`#FFFFFF" onmouseover=window.x=1 x="`, "#fff;position:fixed", "red", "url(https://x)", "#12345", null, 7, "#ffffff\\\""]) {
  check(`safeColor refuses ${JSON.stringify(bad)}`, s.safeColor(bad) === s.NEUTRAL_COLOR);
}
check("seg encodes a path segment", s.seg("a/b?c") === "a%2Fb%3Fc");
check("fmtTime", s.fmtTime(3909) === "1h05m09s" && s.fmtTime(75) === "1m15s" && s.fmtTime(9.4) === "9s" && s.fmtTime(null) === "–");
check("fmtDelta", s.fmtDelta(-61) === "−1m01s" && s.fmtDelta(0.3) === "same");
check("delta: below what is shown is 'same' with no color", JSON.stringify([s.delta("grams", 0.004), s.delta("time", -0.4), s.delta("count", 0.2)].map((d) => [d.text, d.cls])) === '[["same",""],["same",""],["same",""]]');
check("delta: sign and color", s.delta("grams", -1.5).text === "−1.50 g" && s.delta("grams", -1.5).cls === "good" && s.delta("grams", 1.5).cls === "bad" && s.delta("points", 2, "higher").cls === "good");
check("goalLabel: Strength, and what the cost is in", s.goalLabel("stiffness", { label: "Stiffness (flat-part proxy)" }) === "Strength (flat-part proxy)" && /price per kg/.test(s.goalLabel("cost", { label: "Filament cost" })));
check("parseHM", s.parseHM("2h30m") === 9000 && s.parseHM("2:05") === 7500 && s.parseHM("45m") === 2700 && s.parseHM("soon") === null);
check("rebaseNote", s.rebaseNote({ metrics: {} }) === "" && /file's own values for: process X, because the slicer doesn't have that preset/.test(s.rebaseNote({ metrics: { rebase_missing: ["process X"] } })));
const l = s.latest(); const a = l.next(); const b = l.next();
check("latest: only the newest request is current", !l.current(a) && l.current(b));
check("term without an explanation is plain escaped text", s.term("<b>", "") === "&lt;b&gt;" && /role="tooltip"/.test(s.term("word", "what it is")));
const hit = { run: 0, feature: "<img src=x onerror=alert(1)>", slot: 2, speed: 50, flow: 4, width: 0.42, height: 0.2, length: 3, time: 0.5, x: 1, y: 2 };
check("segmentTip escapes the feature", lv.segmentTip(hit).includes("&lt;img") && !lv.segmentTip(hit).includes("<img"));
const cut = { features: ["Outer wall", "<img src=x onerror=alert(1)>"] };
const layer = { index: 3, z: 0.6, h: 0.2, spans: [[0, 0.45, 0], [0.45, 0.9, 1], [2, 2.5, 0]] };
check("sectionTip escapes the feature", sec.sectionTip(cut, layer, 0.6).includes("&lt;img") && !sec.sectionTip(cut, layer, 0.6).includes("<img"));
check("sectionTip measures a gap", /Gap 1\.10 mm/.test(sec.sectionTip(cut, layer, 1.5)));
const st = sec.stretches(cut, layer);
check("stretches: touching beads join, gaps are measured", st.length === 2 && Math.abs(st[0].width - 0.9) < 1e-9 && Math.abs(st[0].gapAfter - 1.1) < 1e-9 && st[1].gapAfter === null);
process.exit(process.exitCode || 0);  // timers the modules started must not keep node alive
