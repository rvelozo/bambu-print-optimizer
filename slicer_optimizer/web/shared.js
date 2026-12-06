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
