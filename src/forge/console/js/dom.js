// Building the page. Text from agents, files and services is untrusted, so it only ever enters as text nodes.
const fill = (node, props, kids) => {
  for (const [k, v] of Object.entries(props || {})) {
    if (v == null || v === false) continue;
    if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else if (k === "style") for (const [name, value] of Object.entries(v)) node.style.setProperty(name, value);
    else node.setAttribute(k, v === true ? "" : v);
  }
  node.append(...kids.flat(9).filter((k) => k != null && k !== false && k !== ""));
  return node;
};
export const el = (tag, props, ...kids) => fill(document.createElement(tag), props, kids);
export const svg = (tag, props, ...kids) => fill(document.createElementNS("http://www.w3.org/2000/svg", tag), props, kids);
export const $ = (id) => document.getElementById(id);

const drawn = new WeakMap();
/** Redraw a box only when its data changed, which keeps scroll positions, focus and animations. */
export function when(box, data, draw) {
  const key = JSON.stringify(data);
  if (drawn.get(box) === key) return false;
  drawn.set(box, key);
  const again = document.activeElement && box.contains(document.activeElement) ? document.activeElement.dataset.key : null;
  box.replaceChildren(...[draw()].flat(9).filter((k) => k != null && k !== false && k !== ""));
  if (again) [...box.querySelectorAll("[data-key]")].find((n) => n.dataset.key === again)?.focus();
  return true;
}

/* ---- words and numbers ---- */
export const clock = (s) => {
  if (s == null || Number.isNaN(s)) return "not known";
  s = Math.max(0, Math.round(s));
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, "0")}s`;
  return s < 86400 ? `${Math.floor(s / 3600)}h ${String(Math.floor((s % 3600) / 60)).padStart(2, "0")}m` : `${Math.floor(s / 86400)}d ${Math.floor((s % 86400) / 3600)}h`;
};
export const seconds = (from, to) => (Date.parse(to) - Date.parse(from)) / 1000;
export const ago = (at, now) => { const s = seconds(at, new Date(now).toISOString()); return s < 5 ? "just now" : s < 60 ? `${Math.round(s)}s ago` : s < 3600 ? `${Math.floor(s / 60)}m ago` : s < 86400 ? `${Math.floor(s / 3600)}h ago` : `${Math.floor(s / 86400)}d ago`; };
export const time = (at) => new Date(at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
export const day = (at) => new Date(at).toLocaleString([], { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
export const count = (n) => (n == null ? "not reported" : n.toLocaleString("en-US"));
export const short = (n) => (n == null ? "not reported" : n >= 1e6 ? `${(n / 1e6).toFixed(1)}M` : n >= 1e4 ? `${Math.round(n / 1e3)}K` : n >= 1e3 ? `${(n / 1e3).toFixed(1)}K` : String(n));
export const percent = (v) => (v == null ? "no data" : `${Math.round(v * 100)}%`);
export const words = (s) => { const t = String(s ?? "").replaceAll("_", " ").replaceAll("-", " "); return t.charAt(0).toUpperCase() + t.slice(1); };

const MARKS = { cto: "LD", architect: "AR", "backend-dev": "BE", "frontend-dev": "FE", "database-engineer": "DB", "test-engineer": "QA", "code-reviewer": "RV", "technical-writer": "DO" };
const NAMES = { cto: "Lead", architect: "Architect", "backend-dev": "Backend", "frontend-dev": "Frontend", "database-engineer": "Database", "test-engineer": "Tests", "code-reviewer": "Reviewer", "technical-writer": "Writer" };
export const mark = (agent) => (agent ? MARKS[agent] || agent.slice(0, 2).toUpperCase() : "FG");
export const agentName = (agent) => (agent ? NAMES[agent] || words(agent) : "FORGE");
const ENGINES = { claude: "Claude Code", antigravity: "Antigravity", opencode: "OpenCode", native: "FORGE" };
export const engineName = (id) => ENGINES[id] || id;

/* ---- small, safe markdown ---- */
export const inline = (text) => String(text ?? "").split(/(`[^`]+`|\*\*[^*]+\*\*)/).map((p) =>
  p.startsWith("`") && p.length > 2 ? el("code", {}, p.slice(1, -1)) : p.startsWith("**") && p.length > 4 ? el("strong", {}, p.slice(2, -2)) : p);
export function markdown(src) {
  const out = [], lines = String(src || "").split("\n"), item = /^\s*([-*]|\d+\.) /;
  for (let i = 0; i < lines.length; i++) {
    const l = lines[i]; let m;
    if (l.startsWith("```")) {
      const code = []; while (++i < lines.length && !lines[i].startsWith("```")) code.push(lines[i]);
      out.push(el("pre", {}, code.join("\n")));
    } else if ((m = l.match(/^(#{1,4}) (.*)/))) out.push(el("h" + Math.min(5, m[1].length + 2), {}, inline(m[2])));
    else if (item.test(l)) {
      const items = []; for (; i < lines.length && item.test(lines[i]); i++) items.push(el("li", {}, inline(lines[i].replace(item, ""))));
      i--; out.push(el("ul", {}, items));
    } else if (l.startsWith("|")) {
      const rows = []; for (; i < lines.length && lines[i].startsWith("|"); i++) if (!/^\|[-:| ]+\|$/.test(lines[i])) rows.push(lines[i].slice(1, -1).split("|"));
      i--; out.push(el("div", { class: "scroll" }, el("table", {}, rows.map((r, n) => el("tr", {}, r.map((c) => el(n ? "td" : "th", {}, inline(c.trim()))))))));
    } else if (l.trim()) out.push(el("p", {}, inline(l)));
  }
  return out;
}
