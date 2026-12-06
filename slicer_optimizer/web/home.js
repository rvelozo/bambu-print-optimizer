import { call, enableDrop, openPath, pickProject, projectUrl, quitApp, STALE_NOTICE, tildePath } from "./opener.js";
import { appStopped, escapeHtml, pollEvery, seg } from "./shared.js";

const $ = (id) => document.getElementById(id);
let data = { projects: [], waiting: 0, home: "" };
let signature = "";

const showError = (msg) => { $("open-error").textContent = msg; };

function ago(t) {
  const s = Date.now() / 1000 - t;
  if (s < 90) return "just now";
  if (s < 3600) return `${Math.round(s / 60)} minutes ago`;
  if (s < 2 * 3600) return "an hour ago";
  if (s < 86400) return `${Math.round(s / 3600)} hours ago`;
  if (s < 2 * 86400) return "yesterday";
  return `on ${new Date(t * 1000).toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" })}`;
}

function status(p) {
  if (!p.exists) return `<p class="bad small">The file was moved or deleted. Open it from its new place.</p>`;
  const bits = [];
  if (p.disk === "changed") bits.push(`<p class="small accent">Changed on disk since it was loaded</p>`);
  const waiting = Number(p.waiting) || 0, plates = Number(p.plates) || 0, done = Number(p.done) || 0;
  if (waiting) bits.push(`<p class="small accent">Slicing, ${waiting} waiting</p>`);
  else if (p.open) bits.push(`<p class="small muted">${plates} plate${plates === 1 ? "" : "s"}, ${done} run${done === 1 ? "" : "s"} measured</p>`);
  return bits.join("");
}

function render() {
  const sig = JSON.stringify(data.projects);
  if (sig === signature) return;
  signature = sig;
  const list = $("recent");
  if (!data.projects.length) {
    list.innerHTML = `<li class="recent-empty muted">No projects yet. Choose a .3mf that Bambu Studio or Snapmaker Orca saved; the app slices each plate and lets you compare settings.</li>`;
    return;
  }
  list.innerHTML = "";
  for (const p of data.projects) {
    const li = document.createElement("li");
    li.className = "proj" + (p.exists ? "" : " is-missing");
    const where = p.uploaded ? "A copy of a dropped file" : escapeHtml(tildePath(p.folder, data.home));
    const href = escapeHtml(projectUrl(p.id));
    const plate = p.exists
      ? `<a class="proj-plate" href="${href}" tabindex="-1" aria-hidden="true"><img alt="" src="/api/projects/${seg(p.id)}/thumbnail"></a>`
      : `<div class="proj-plate" aria-hidden="true"></div>`;
    li.innerHTML = `${plate}
      <div class="proj-body">
        ${p.exists ? `<a class="proj-name" href="${href}">${escapeHtml(p.name)}</a>` : `<span class="proj-name">${escapeHtml(p.name)}</span>`}
        <p class="small muted proj-where" title="${escapeHtml(p.path)}">${where}</p>
        <p class="small muted">Opened ${ago(p.opened)}</p>
        ${status(p)}
        <button type="button" class="link proj-forget">Remove from list</button>
      </div>`;
    // a project with no plate picture: drop the broken image (a listener, the page allows no inline handlers)
    const img = li.querySelector(".proj-plate img");
    if (img) img.addEventListener("error", () => img.remove());
    li.querySelector(".proj-forget").onclick = async () => {
      try { data = { ...data, ...(await call(`projects/${seg(p.id)}`, { method: "DELETE" })) }; render(); }
      catch (e) { showError(e.message); }
    };
    list.appendChild(li);
  }
}

let silent = 0;  // refreshes in a row with no answer at all
async function refresh() {
  if (appStopped()) return;
  try {
    data = await call("projects");
    silent = 0;
  } catch (e) {
    if (e.status == null && ++silent >= 3 && !appStopped()) renderBanner(true);
    return;
  }
  const found = (data.slicers || []).filter((x) => x.installed);
  $("app-meta").textContent = found.length
    ? `Measures print settings by slicing them, with ${found.map((x) => `${x.name} ${x.version}`).join(" and ")}.`
    : `Neither Bambu Studio nor Snapmaker Orca was found, so nothing can be sliced: ${(data.slicers || []).map((x) => x.hint).join("; ") || data.setup_hint}.`;
  $("pick").hidden = !data.dialogs;  // the native Open dialog is macOS only; paste or drop elsewhere
  renderBanner();
  render();
}

let bannerKey = "";
function renderBanner(unanswered = false) {
  const box = $("banner");
  const key = `${!!data.stale}|${unanswered}`;
  if (key === bannerKey) return;
  bannerKey = key;
  const quiet = unanswered ? `<div class="banner-row"><span>Slicer optimizer isn't answering: it may have been quit or restarted.
    This page catches up by itself when the app is back.</span></div>` : "";
  box.innerHTML = quiet + (data.stale ? STALE_NOTICE : "");
  box.className = "banner" + (unanswered ? " bad" : "");
  box.hidden = !data.stale && !unanswered;
  if ($("stale-quit")) $("stale-quit").onclick = () => quitApp(data.waiting);
}

$("pick").onclick = async () => {
  showError("");
  const btn = $("pick");
  btn.disabled = true;
  try { await pickProject(); } catch (e) { showError(e.message); } finally { btn.disabled = false; }
};
$("path-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  showError("");
  const path = $("path").value.trim();
  if (!path) { showError("Paste the path of a .3mf file first."); return; }
  try { await openPath(path); } catch (err) { showError(err.message); }
});
$("quit").onclick = () => quitApp(data.waiting);
enableDrop(showError);
refresh();
pollEvery(3000, () => true, refresh);
