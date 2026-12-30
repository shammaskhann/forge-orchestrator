// The parts every screen is made of.
import { $, el, svg, words, day, ago, engineName } from "./dom.js";

/* ---- icons: 20 x 20 line drawings ---- */
const ICONS = {
  home: "M3 9.5 10 4l7 5.500V16a1 1 0 0 1-1 1h-4v-5H8v5H4a1 1 0 0 1-1-1z", flow: "M4 5h4v4H4zM12 11h4v4h-4zM8 7h3a3 3 0 0 1 3 3v1", tasks: "M4 5h3v3H4zM4 12h3v3H4zM10 6.500h7M10 13.500h7",
  hand: "M10 3v7M10 13.500v.5M3.500 10a6.500 6.500 0 1 0 13 0 6.500 6.500 0 0 0-13 0", pulse: "M3 10h3l2-5 4 10 2-5h3", agents: "M7 9a2.500 2.500 0 1 0 0-5 2.500 2.500 0 0 0 0 5M2.500 16c0-3 2-4.500 4.500-4.500s4.500 1.500 4.500 4.500M13 9a2 2 0 1 0 0-4M14 11.500c2 .3 3.500 1.700 3.500 4.500",
  book: "M4 4h5a1.500 1.500 0 0 1 1.500 1.500V16A2 2 0 0 0 9 15H4zM16 4h-4a1.500 1.500 0 0 0-1.500 1.500", key: "M7 13a3.500 3.500 0 1 0 0-7 3.500 3.500 0 0 0 0 7M10.500 9.500H17v3M14 9.500V12", runs: "M6 4.500v11l9-5.500z", folder: "M3 6a1 1 0 0 1 1-1h4l2 2h6a1 1 0 0 1 1 1v7a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1z",
  check: "M4 10.500 8 14.500 16 6", plug: "M7 3v4M13 3v4M5 7h10v3a5 5 0 0 1-10 0zM10 15v3", calls: "M3 6h11l-3-3M17 14H6l3 3", chart: "M4 16V9M8.500 16V5M13 16v-4M17 16V7", route: "M4 15a2 2 0 1 0 0-.1M16 5a2 2 0 1 0 0-.1M6 15h4a3 3 0 0 0 3-3V8a3 3 0 0 1 1-2.500",
  shield: "M10 3l6 2v5c0 4-2.500 6-6 7.500C6.500 16 4 14 4 10V5z", heart: "M10 16S3.500 12 3.500 7.500A3.300 3.300 0 0 1 10 6a3.300 3.300 0 0 1 6.500 1.500C16.500 12 10 16 10 16", gear: "M10 12.500a2.500 2.500 0 1 0 0-5 2.500 2.500 0 0 0 0 5M10 3v2M10 15v2M3 10h2M15 10h2M5 5l1.500 1.500M13.500 13.500 15 15M5 15l1.500-1.500M13.500 6.500 15 5",
  search: "M9 14a5 5 0 1 0 0-10 5 5 0 0 0 0 10M13 13l4 4", x: "M5 5l10 10M15 5 5 15", menu: "M3 6h14M3 10h14M3 14h14", warn: "M10 4l7 12H3zM10 9v3M10 14v.2", clock: "M10 17a7 7 0 1 0 0-14 7 7 0 0 0 0 14M10 6v4l3 2", play: "M7 5v10l8-5z", pause: "M7 5v10M13 5v10", fit: "M4 8V4h4M16 8V4h-4M4 12v4h4M16 12v4h-4", plus: "M10 4v12M4 10h12", minus: "M4 10h12", again: "M15.500 8A6 6 0 1 0 16 11M16 4v4h-4", dash: "M5 10h10", dot: "M10 12.500a2.500 2.500 0 1 0 0-5 2.500 2.500 0 0 0 0 5", chat: "M4 5h12v8H9l-4 3v-3H4z",
};
export const icon = (name, size = 18) => svg("svg", { viewBox: "0 0 20 20", width: size, height: size, class: "icon", "aria-hidden": "true" }, svg("path", { d: ICONS[name] || ICONS.dot }));

/* ---- states: a colour, a mark and a word, never colour alone ---- */
const TONES = {
  hot: ["running", "working", "validating", "starting"], good: ["succeeded", "delivered", "approved", "healthy", "ok", "allowed", "connected", "used", "supported", "passed", "yes"],
  bad: ["failed", "blocked", "denied", "rejected", "error", "disconnected", "timed_out", "expired", "revoked", "interrupted", "bad"], ask: ["waiting", "pending_approval", "waiting_approval", "approval_required", "auth_required", "missing", "ask"],
  warn: ["degraded", "retry_wait", "warn", "refresh_needed", "stale", "running_late"],
};
const TONE = Object.fromEntries(Object.entries(TONES).flatMap(([t, names]) => names.map((n) => [n, t])));
const GLYPH = { hot: "play", good: "check", bad: "x", ask: "hand", warn: "warn", idle: "dash" };
export const tone = (s) => TONE[s] || "idle";
const SAY = { waiting: "Needs you", waiting_approval: "Needs you", approval_required: "Asks you first", retry_wait: "Trying again", pending: "Waiting", auth_required: "Needs a key", allowed: "Allowed", denied: "Refused", ok: "Good", missing: "Not stored", used: "Approved and done", validating: "Being checked" };
export const say = (s) => SAY[s] || words(s || "not known");
export const pill = (s, text, title) => el("span", { class: "pill " + tone(s), title }, icon(GLYPH[tone(s)], 13), text || say(s));
const RISK = { read_only: ["Reads", "Only looks at things"], write_local: ["Changes files", "Only inside the task's own copy"], external_write: ["Others see it", "Changes something outside this PC"], destructive: ["Hard to undo", "Deletes or overwrites"], production: ["Production", "Affects a live system"] };
export const risk = (r) => (r ? el("span", { class: "risk r-" + r, title: RISK[r]?.[1] }, RISK[r]?.[0] || words(r)) : el("span", { class: "risk r-none", title: "Nobody has said what this can do, so it cannot be called" }, "Not reviewed"));

/* ---- times that keep themselves current ---- */
export const stamp = (at) => (at ? el("time", { datetime: at, "data-ago": at, title: day(at) }, ago(at, Date.now())) : el("span", { class: "soft" }, "never"));
export const refreshStamps = (now) => document.querySelectorAll("[data-ago]").forEach((n) => { n.textContent = ago(n.dataset.ago, now); });

/* ---- building blocks ---- */
export const button = (label, onclick, cls = "", more = {}) => el("button", { type: "button", class: cls, "data-key": label, onclick, ...more }, label);
export const link = (to, ...kids) => el("a", { href: "#" + to }, ...kids);
export const facts = (rows, cls = "") => el("dl", { class: "facts " + cls }, rows.filter((r) => r && r[1] != null && r[1] !== "").map(([k, v]) => [el("dt", {}, k), el("dd", {}, v)]));
export const list = (items, none = "None") => (items?.length ? el("ul", { class: "tags" }, items.map((x) => el("li", {}, x))) : el("span", { class: "soft" }, none));
export const section = (title, ...kids) => el("section", { class: "block" }, title && el("h2", {}, title), ...kids);
export const empty = (title, text, ...actions) => el("div", { class: "empty" }, el("h2", {}, title), text && el("p", {}, text), actions.length ? el("div", { class: "acts" }, actions) : null);
export const head = (title, text, ...right) => el("header", { class: "head" }, el("div", {}, el("h1", {}, title), text && el("p", {}, text)), right.length ? el("div", { class: "acts" }, right) : null);
export const code = (text) => el("pre", { class: "code" }, typeof text === "string" ? text : JSON.stringify(text, null, 2));
export const meter = (label, value, limit, text) => el("div", { class: "meter" }, el("span", {}, label), el("span", { class: "num" }, text), el("div", { class: "track" }, el("i", { style: { width: `${Math.min(100, Math.max(0, limit ? (100 * value) / limit : 0))}%` } })));

export function errorBox(e, retry) {
  const kind = e.status === 403 || e.code === "denied" ? "You cannot open this" : e.code === "disconnected" ? "FORGE is not responding" : e.code === "not_found" || e.status === 404 ? "Nothing here" : "This could not be loaded";
  return el("div", { class: "empty bad", role: "alert" }, el("h2", {}, kind), el("p", {}, e.message), e.remediation && el("p", {}, e.remediation), e.correlation && el("p", { class: "soft mono" }, e.correlation), retry && el("div", { class: "acts" }, button("Try again", retry)));
}

/** A table with a filter box, sorting and pages. `cols`: [title, value(row), {num, sort(row)}]. */
const memory = {};
export function table(key, cols, rows, { onrow, search, none = "Nothing to show yet.", filters = [], size = 25 } = {}) {
  const m = (memory[key] ||= { text: "", sort: null, down: false, page: 0, pick: {} }), box = el("div", { class: "tablebox" });
  const draw = (focus) => {
    const text = m.text.toLowerCase();
    let shown = rows.filter((r) => (!text || !search || search(r).toLowerCase().includes(text)) && filters.every(([name, get]) => !m.pick[name] || get(r) === m.pick[name]));
    if (m.sort != null) { const get = cols[m.sort][2]?.sort || ((r) => { const v = cols[m.sort][1](r); return typeof v === "object" ? v?.textContent ?? "" : v; }); shown = shown.slice().sort((a, b) => { const x = get(a), y = get(b); return (x == null ? 1 : y == null ? -1 : x < y ? -1 : x > y ? 1 : 0) * (m.down ? -1 : 1); }); }
    const pages = Math.max(1, Math.ceil(shown.length / size)); m.page = Math.min(m.page, pages - 1);
    const input = search && rows.length > 5 ? el("input", { type: "search", "data-key": key + "-find", placeholder: "Filter", "aria-label": "Filter the table", value: m.text, oninput: (e) => { m.text = e.target.value; m.page = 0; draw(true); } }) : null;
    const picks = filters.map(([name, get]) => { const all = [...new Set(rows.map(get).filter(Boolean))].sort(); return all.length < 2 && !m.pick[name] ? null : el("select", { "aria-label": name, onchange: (e) => { m.pick[name] = e.target.value; m.page = 0; draw(); } }, el("option", { value: "" }, `${name}: all`), all.map((v) => el("option", { value: v, selected: m.pick[name] === v }, say(v)))); });
    const bar = input || picks.some(Boolean) ? el("div", { class: "filters" }, input, picks) : null;
    const body = shown.slice(m.page * size, (m.page + 1) * size).map((r) => {
      const open = onrow && (() => onrow(r));
      return el("tr", onrow ? { tabindex: 0, class: "go", "data-key": key + (r.id ?? r.name ?? ""), onclick: (e) => { if (!e.target.closest("a,button")) open(); }, onkeydown: (e) => { if (e.key === "Enter" && e.target === e.currentTarget) open(); } } : {}, cols.map(([title, get, o]) => el("td", { class: o?.num ? "num" : null, "data-l": title }, get(r))));
    });
    const top = cols.map(([title, , o], i) => el("th", { class: o?.num ? "num" : null, scope: "col", "aria-sort": m.sort === i ? (m.down ? "descending" : "ascending") : null }, title && o?.sort !== false ? el("button", { type: "button", onclick: () => { m.down = m.sort === i && !m.down; m.sort = i; draw(); } }, title) : title));
    box.replaceChildren(...[bar, shown.length ? el("div", { class: "scroll" }, el("table", { class: "stack" }, el("thead", {}, el("tr", {}, top)), el("tbody", {}, body))) : el("p", { class: "soft pad" }, rows.length ? "Nothing matches the filter." : none),
      pages > 1 && el("div", { class: "pages" }, button("Previous", () => { m.page--; draw(); }, "quiet", { disabled: !m.page }), el("span", {}, `${m.page + 1} of ${pages}`), button("Next", () => { m.page++; draw(); }, "quiet", { disabled: m.page >= pages - 1 }))].filter(Boolean));
    if (focus) { const n = box.querySelector("input[type=search]"); n?.focus(); n?.setSelectionRange(m.text.length, m.text.length); }
  };
  draw();
  return box;
}

/** Tabs whose panels are drawn when opened. `tabs`: [id, label, draw]. */
const opened = {};
export function tabs(key, items, start) {
  items = items.filter(Boolean);
  const panel = el("div", { class: "tabpanel", role: "tabpanel", tabindex: 0 }), bar = el("div", { class: "tabs", role: "tablist" });
  const show = (id) => {
    opened[key] = id;
    for (const b of bar.children) { const on = b.dataset.tab === id; b.setAttribute("aria-selected", on); b.tabIndex = on ? 0 : -1; }
    panel.replaceChildren(...[items.find((i) => i[0] === id)[2]()].flat(9).filter(Boolean));
  };
  bar.append(...items.map(([id, label]) => el("button", { type: "button", role: "tab", "data-tab": id, "data-key": `${key}-${id}`, onclick: () => show(id) }, label)));
  bar.addEventListener("keydown", (e) => { const step = { ArrowRight: 1, ArrowLeft: -1 }[e.key]; if (!step) return; const all = [...bar.children], next = all[(all.indexOf(document.activeElement) + step + all.length) % all.length]; next.focus(); next.click(); });
  show(items.some((i) => i[0] === opened[key]) ? opened[key] : start || items[0][0]);
  return el("div", { class: "tabbed" }, bar, panel);
}

/* ---- side panel, dialogs and messages ---- */
let back = null;
export function drawer(title, sub, ...kids) {
  const d = $("drawer"), fresh = d.hidden;
  if (fresh) back = document.activeElement;
  d.replaceChildren(el("header", {}, el("div", {}, el("h2", { tabindex: -1 }, title), sub && el("div", { class: "sub" }, sub)), el("button", { type: "button", class: "quiet", "aria-label": "Close details", onclick: closeDrawer }, icon("x"))), el("div", { class: "body" }, ...kids.flat(9).filter(Boolean)));
  d.hidden = false; document.body.classList.add("with-drawer");
  if (fresh) d.querySelector("h2").focus({ preventScroll: true });
}
export function closeDrawer() { const d = $("drawer"); if (d.hidden) return; d.hidden = true; d.replaceChildren(); document.body.classList.remove("with-drawer"); if (back?.isConnected) back.focus({ preventScroll: true }); }

export function toast(message, more, bad) {
  const n = el("div", { class: "toast" + (bad ? " bad" : "") }, icon(bad ? "warn" : "check"), el("div", {}, message, more && el("small", {}, more)), el("button", { type: "button", class: "quiet", "aria-label": "Dismiss", onclick: () => n.remove() }, icon("x", 14)));
  $("toasts").append(n); setTimeout(() => n.remove(), bad ? 12000 : 6000);
}
/** Runs an action once: the button waits, and success is reported only after FORGE confirmed it. */
export const act = (fn, done) => async (e) => {
  const b = e?.currentTarget; if (b?.disabled) return;
  if (b) { b.disabled = true; b.classList.add("busy"); }
  try { const r = await fn(); if (done) toast(typeof done === "function" ? done(r) : done); return r; } catch (x) { toast(x.message, x.remediation, true); } finally { if (b?.isConnected) { b.disabled = false; b.classList.remove("busy"); } }
};

/** Say exactly what will happen before it does. `confirm`: text to type first. */
export function confirm({ title, target, operation, riskClass, effect, needs, preview, confirm: typed, label = "Do it", field, run }) {
  const m = $("modal"), go = el("button", { type: "submit", class: riskClass === "destructive" || riskClass === "production" ? "danger" : "" }, label), err = el("p", { class: "err", role: "alert" });
  const type = typed ? el("input", { type: "text", "aria-label": `Type ${typed} to confirm`, autocomplete: "off", spellcheck: "false", oninput: (e) => (go.disabled = e.target.value !== typed) }) : null;
  const note = field ? el("textarea", { rows: 3, "aria-label": field, placeholder: field }) : null;
  if (typed) go.disabled = true;
  m.replaceChildren(el("form", { method: "dialog", onsubmit: async (e) => {
    e.preventDefault(); if (go.disabled) return; go.disabled = true; err.textContent = "";
    try { await run(note?.value.trim() || "", type?.value || ""); m.close(); } catch (x) { err.textContent = [x.message, x.remediation].filter(Boolean).join(" "); go.disabled = false; }
  } }, el("h2", {}, title), facts([["What", operation], ["Target", target && el("code", {}, target)], ["Risk", riskClass && risk(riskClass)], ["Effect", effect], ["Approval", needs]]), preview != null && preview !== "" && code(preview), typed && el("label", {}, "Type ", el("code", {}, typed), " to go on", type), note, err, el("div", { class: "acts" }, go, button("Not now", () => m.close(), "second"))));
  m.showModal();
}

/* ---- text changes ---- */
export function diff(text) {
  if (!text) return empty("No changes yet", "Finished tasks add their changes here.");
  const files = text.split(/^(?=diff --git )/m).filter(Boolean).map((part) => {
    const from = part.indexOf("\n@@"), name = part.match(/^\+\+\+ b\/(.*)$/m)?.[1] || part.match(/^diff --git a\/(.*?) b\//)?.[1] || "file", lines = from < 0 ? [] : part.slice(from + 1).split("\n");
    return { name, lines, add: lines.filter((l) => l[0] === "+").length, del: lines.filter((l) => l[0] === "-").length };
  });
  const body = files.map((f) => {
    let a = 0, b = 0;
    return el("details", { class: "file", open: files.length < 8 }, el("summary", {}, el("span", { class: "mono" }, f.name), el("span", { class: "plus" }, `+${f.add}`), el("span", { class: "minus" }, `-${f.del}`)), f.lines.length ? el("div", { class: "scroll" }, el("table", { class: "diff" }, f.lines.slice(0, 1500).map((l) => {
      const h = l.match(/^@@ -(\d+)(?:,\d+)? \+(\d+)/); if (h) { a = +h[1]; b = +h[2]; return el("tr", { class: "hunk" }, el("td"), el("td"), el("td", {}, l)); }
      const kind = l[0] === "+" ? "add" : l[0] === "-" ? "del" : ""; return el("tr", { class: kind }, el("td", {}, kind === "add" ? "" : String(a++)), el("td", {}, kind === "del" ? "" : String(b++)), el("td", {}, l || " "));
    }), f.lines.length > 1500 && el("tr", {}, el("td"), el("td"), el("td", {}, "Cut here. Open the file to see the rest."))) ) : el("p", { class: "soft pad" }, "No text changes"));
  });
  return el("div", { class: "diffs" }, files.length > 1 && el("p", { class: "soft" }, `${files.length} files changed`), body);
}

/** A form made from a tool's JSON schema. `read()` gives the arguments or throws what is wrong. */
export function schemaForm(schema) {
  const props = schema?.properties || {}, need = new Set(schema?.required || []), fields = [];
  const rows = Object.entries(props).slice(0, 40).map(([name, p]) => {
    const type = Array.isArray(p.type) ? p.type.find((t) => t !== "null") : p.type || (p.anyOf || []).find((x) => x.type && x.type !== "null")?.type, id = "f-" + Math.random().toString(36).slice(2);
    const input = p.enum ? el("select", { id }, !need.has(name) && el("option", { value: "" }, "Not set"), p.enum.map((v) => el("option", { value: String(v) }, String(v)))) : type === "boolean" ? el("input", { id, type: "checkbox" }) : type === "object" || type === "array" ? el("textarea", { id, rows: 3, placeholder: type === "array" ? "[ ]" : "{ }" }) : el("input", { id, type: type === "integer" || type === "number" ? "number" : "text", step: type === "number" ? "any" : null });
    fields.push([name, type, p, input]);
    return el("div", { class: "field" }, el("label", { for: id }, name, need.has(name) && el("small", {}, " needed")), input, p.description && el("small", {}, String(p.description).slice(0, 300)));
  });
  const read = () => {
    const out = {};
    for (const [name, type, p, input] of fields) {
      if (type === "boolean") { if (input.checked || need.has(name)) out[name] = input.checked; continue; }
      const raw = input.value.trim();
      if (!raw) { if (need.has(name)) throw new Error(`${name} is needed`); continue; }
      if (type === "integer" || type === "number") { const n = Number(raw); if (Number.isNaN(n) || (type === "integer" && !Number.isInteger(n))) throw new Error(`${name} must be a number`); out[name] = n; } else if (type === "object" || type === "array") { try { out[name] = JSON.parse(raw); } catch { throw new Error(`${name} is not valid JSON`); } } else out[name] = p.enum ? p.enum.find((v) => String(v) === raw) : raw;
    }
    return out;
  };
  return { node: el("div", { class: "form" }, rows.length ? rows : el("p", { class: "soft" }, "This tool takes no input.")), read };
}

/* ---- charts: one hue per engine, always with a table beside them ---- */
export const ENGINE_COLORS = { claude: "var(--c1)", opencode: "var(--c2)", antigravity: "var(--c3)" };
export function days(points, names, unit) {
  const top = Math.max(1, ...points.map((p) => names.reduce((s, n) => s + (p.values[n] || 0), 0)));
  return el("figure", { class: "days" }, el("div", { class: "legend" }, names.map((n) => el("span", {}, el("i", { style: { background: ENGINE_COLORS[n] || "var(--soft)" } }), engineName(n)))),
    el("div", { class: "cols", role: "img", "aria-label": `${unit} per day; the table below has the numbers` }, points.map((p) => { const sum = names.reduce((s, n) => s + (p.values[n] || 0), 0); return el("div", { class: "col", tabindex: 0, title: `${p.label}\n${names.map((n) => `${n}: ${p.values[n]?.toLocaleString("en-US") ?? "not reported"}`).join("\n")}` }, el("div", { class: "bar" }, names.map((n) => p.values[n] ? el("i", { style: { height: `${(100 * p.values[n]) / top}%`, background: ENGINE_COLORS[n] || "var(--soft)" } }) : null)), el("small", {}, new Date(p.label + "T12:00").toLocaleDateString([], points.length > 10 ? { day: "numeric" } : { weekday: "short" })), el("small", { class: "num" }, sum ? (sum >= 1000 ? Math.round(sum / 1000) + "K" : sum) : "0")); })),
    el("details", {}, el("summary", {}, "Show as a table"), el("div", { class: "scroll" }, el("table", {}, el("tr", {}, el("th", {}, "Day"), names.map((n) => el("th", { class: "num" }, engineName(n)))), points.map((p) => el("tr", {}, el("td", {}, p.label), names.map((n) => el("td", { class: "num" }, p.values[n]?.toLocaleString("en-US") ?? "not reported"))))))));
}

