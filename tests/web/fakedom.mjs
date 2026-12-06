// A small stand-in for the browser, enough to run the page's real modules under node: elements
// that remember what was written to them, a fetch the test answers, and timers the test fires.
// No layout, no parsing: tests read innerHTML / textContent back as strings.

export function fakeElement(tag = "div") {
  const e = {
    tag, _html: "", hidden: false, disabled: false, dataset: {}, style: {}, children: [], attrs: {}, value: "", max: "0", textContent: "",
    checked: false, offsetParent: null, clientWidth: 600, clientHeight: 400, tabIndex: 0, isConnected: true, resets: 0, options: [],
    classList: { contains: () => false, toggle() {}, add() {}, remove() {} },
    set innerHTML(v) { this._html = String(v); if (v === "") { this.children = []; this.resets++; } },
    get innerHTML() { return this._html; },
    querySelector(sel) { return (this._q ||= new Map()).get(sel) || (this._q.set(sel, fakeElement()), this._q.get(sel)); },
    querySelectorAll: () => [],
    addEventListener(type, fn) { (this._on ||= {})[type] = fn; },
    setAttribute(k, v) { this.attrs[k] = String(v); }, getAttribute(k) { return this.attrs[k]; },
    hasAttribute(k) { return k in this.attrs; }, removeAttribute(k) { delete this.attrs[k]; },
    appendChild(c) { this.children.push(c); return c; }, prepend(c) { this.children.unshift(c); }, after() {}, remove() {},
    focus() {}, matches: () => false, closest: () => null, contains: () => false, scrollIntoView() {},
    getContext: () => new Proxy({}, { get: () => () => {} }), setPointerCapture() {}, getBoundingClientRect: () => ({ left: 0, top: 0 }),
  };
  return e;
}

// Installs the globals. `fetch(path, opts)` answers the app's requests (path without the /api/p/<id>/ prefix).
export function install({ fetch: answer = null, pathname = "/p/0123456789abcdef/" } = {}) {
  const els = new Map();
  const el = (id) => { if (!els.has(id)) els.set(id, fakeElement()); return els.get(id); };
  const timers = [];
  const listeners = {};
  globalThis.location = { pathname, replace() {}, reload() {} };
  globalThis.window = { addEventListener: (t, fn) => { listeners[t] = fn; }, dispatchEvent() {}, devicePixelRatio: 1, alert() {}, confirm: () => true, scrollTo() {}, slicerApp: undefined };
  globalThis.document = { getElementById: el, querySelector: () => fakeElement(), querySelectorAll: () => [], createElement: (t) => fakeElement(t), createElementNS: (ns, t) => fakeElement(t),
    addEventListener() {}, body: fakeElement("body"), documentElement: fakeElement("html"), title: "", activeElement: null, hidden: false };
  globalThis.CustomEvent = class { constructor(t, o) { this.type = t; Object.assign(this, o); } };
  globalThis.ResizeObserver = class { observe() {} };
  globalThis.getComputedStyle = () => ({ getPropertyValue: () => "" });
  globalThis.requestAnimationFrame = (fn) => setTimeout(fn, 0);
  globalThis.CSS = { escape: (s) => String(s) };
  globalThis.setInterval = (fn) => { timers.push(fn); return timers.length; };
  if (answer) {
    globalThis.fetch = async (url, opts = {}) => answer(String(url).replace(/^\/api\/p\/[0-9a-f]+\//, ""), opts);
  }
  return { el, els, timers, listeners };
}

export const json = (body, status = 200) => ({ ok: status < 400, status, headers: { get: () => "application/json" }, json: async () => body });
export const bytes = (n = 8) => ({ ok: true, status: 200, headers: { get: () => "application/octet-stream" }, arrayBuffer: async () => new ArrayBuffer(n) });
export const tick = (ms = 15) => new Promise((r) => setTimeout(r, ms));

// Markup is inert when nothing in it can run or load: no element that isn't expected, no on*
// handler, no javascript: address, and no style value that does more than name a color or a size.
const ALLOWED = new Set(["p", "span", "strong", "br", "div", "button", "h2", "h3", "h4", "table", "thead", "tbody", "tr", "th", "td", "caption", "figure", "figcaption",
  "canvas", "details", "summary", "label", "input", "select", "option", "ul", "ol", "li", "section", "article", "fieldset", "legend", "form", "code", "dl", "dt", "dd",
  "svg", "path", "rect", "ellipse", "text", "line"]);
export function inert(html) {
  const problems = [];
  for (const m of String(html).matchAll(/<\s*([a-zA-Z][\w-]*)((?:"[^"]*"|'[^']*'|[^>"'])*)>/g)) {
    const [, name, attrs] = m;
    if (!ALLOWED.has(name.toLowerCase())) problems.push(`element <${name}>`);
    // a handler is an attribute NAME starting with "on": quoted values (escaped text) are set aside first
    if (/\son[a-z]+\s*=/i.test(attrs.replace(/"[^"]*"|'[^']*'/g, '""'))) problems.push(`handler in <${name}${attrs}>`);
    if (/javascript:/i.test(attrs)) problems.push(`javascript: in <${name}>`);
    const style = attrs.match(/\sstyle\s*=\s*"([^"]*)"/i);
    if (style && /url\(|position|expression|@import/i.test(style[1])) problems.push(`style "${style[1]}"`);
  }
  return problems;
}

export function check(name, ok, detail = "") {
  if (!ok) { console.error(`FAIL ${name}${detail ? `: ${detail}` : ""}`); process.exitCode = 1; }
  else console.log(`ok   ${name}`);
}
