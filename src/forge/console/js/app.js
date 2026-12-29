// The shell: navigation, search, routes, and the states every screen shares.
import { $, el, when, time } from "./dom.js";
import { button, closeDrawer, empty, errorBox, icon, refreshStamps, toast } from "./kit.js";
import { conn, demo, get, onConnection, remember } from "./data.js";

const NAV = [
  ["Work", [["overview", "Home", "home"], ["workflows", "Workflows", "flow"], ["tasks", "Tasks", "tasks"], ["approvals", "Approvals", "hand"], ["activity", "Activity", "pulse"]]],
  ["Team", [["agents", "Agents", "agents"], ["skills", "Skills", "book"], ["capabilities", "Capabilities", "key"], ["runs", "Runs", "runs"]]],
  ["Code", [["projects", "Projects", "folder"], ["qa", "Quality", "check"]]],
  ["Connections", [["integrations", "Integrations", "plug"], ["calls", "Tool calls", "calls"], ["routing", "Routing", "route"]]],
  ["Insight", [["analytics", "Analytics", "chart"], ["security", "Security", "shield"]]],
  ["System", [["system", "Health", "heart"], ["settings", "Settings", "gear"]]],
];
const TITLES = Object.fromEntries(NAV.flatMap(([, items]) => items.map(([id, label]) => [id, label])));
const VIEWS = import.meta.url.replace(/app\.js.*/, "views/");
const FILES = { overview: "overview", workflows: "workflows", tasks: "tasks", approvals: "approvals", activity: "activity", agents: "agents", skills: "skills", capabilities: "skills", runs: "runs", projects: "projects", qa: "quality", integrations: "integrations", calls: "calls", routing: "routing", analytics: "analytics", security: "security", system: "system", settings: "system" };

/* ---- where we are ---- */
export function route() {
  const [path, query] = (location.hash.slice(1) || "/overview").split("?"), parts = path.split("/").filter(Boolean).map((p) => { try { return decodeURIComponent(p); } catch { return p; } });
  return { name: parts[0] || "overview", args: parts.slice(1), query: Object.fromEntries(new URLSearchParams(query)) };
}
export const go = (to) => { location.hash = to; };

/* ---- the screen ---- */
let current = null, timer = 0, turn = 0;
async function open() {
  const r = route(), mine = ++turn, main = $("main"), same = current && current.name === r.name && current.key === r.args.join("/");
  document.body.classList.remove("menu");
  markNav(r.name);
  if (same) { current.ctx.query = r.query; current.view.navigate?.(r.query); return; }
  clearTimeout(timer); current?.live?.destroy?.(); closeDrawer(); if ($("modal").open) $("modal").close();
  current = null;
  document.title = `${TITLES[r.name] || "FORGE"} · FORGE`;
  if (!FILES[r.name]) { main.replaceChildren(empty("There is no such page", "The address may be old.", button("Go home", () => go("/overview")))); return; }
  main.replaceChildren(el("div", { class: "loading", role: "status" }, el("i"), "Loading"));
  let view;
  try { view = (await import(`${VIEWS}${FILES[r.name]}.js`)).default; view = view[r.name] || view; } catch (e) { console.error(e); if (mine === turn) main.replaceChildren(errorBox({ message: "This screen did not load.", remediation: "Reload the window." }, () => location.reload())); return; }
  if (mine !== turn) return;
  if (r.args.length && view.detail) view = view.detail;
  const box = el("div", { class: `screen v-${r.name}${r.args.length ? " deep" : ""}` }), ctx = { args: r.args, query: r.query, refresh: () => tick(true), go };
  current = { name: r.name, key: r.args.join("/"), view, box, ctx, live: null, ok: false };
  await tick(true); if (mine === turn) { main.scrollTop = 0; scrollTo(0, 0); }
}
async function tick(now) {
  const c = current; if (!c) return; clearTimeout(timer);
  const busy = $("main").contains(document.activeElement) && /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement.tagName) && document.activeElement.type !== "range" && !c.view.typing;
  if (now || (!document.hidden && !busy && !conn.paused)) {
    try {
      const data = await c.view.load(c.ctx, get);
      if (c !== current) return;
      if (!c.ok) { $("main").replaceChildren(c.box); c.ok = true; }
      c.box.classList.remove("stale"); c.box.querySelector(":scope > .stalebar")?.remove();
      if (c.view.mount) { c.live ||= c.view.mount(c.box, c.ctx, data); c.live.update(data); } else when(c.box, c.view.key ? c.view.key(data, c.ctx) : [data, c.ctx.query], () => c.view.draw(data, c.ctx));
    } catch (e) {
      if (c !== current) return; if (!(e.code || e.status)) console.error(e);
      if (!c.ok) $("main").replaceChildren(errorBox(e, () => tick(true)));
      else if (!c.box.querySelector(":scope > .stalebar")) { c.box.classList.add("stale"); c.box.prepend(el("p", { class: "stalebar", role: "status" }, icon("warn", 15), `${e.message}. This is what was known at ${time(new Date(conn.updated || Date.now()).toISOString())}.`)); }
    }
    refreshStamps(demo ? Date.parse(window.forgeNow || new Date().toISOString()) : Date.now());
  }
  const every = c.view.every ?? 5000; timer = setTimeout(tick, document.hidden ? Math.max(every * 5, 15000) : conn.online ? every : 4000);
}
document.addEventListener("visibilitychange", () => { if (!document.hidden) tick(true); });

/* ---- navigation ---- */
function drawRail() {
  $("rail").replaceChildren(el("div", { class: "groups" }, NAV.map(([group, items]) => el("div", { class: "group" }, el("h2", {}, group), items.map(([id, label, i]) => el("a", { href: "#/" + id, "data-nav": id, title: label }, icon(i), el("span", {}, label), id === "approvals" ? el("b", { class: "count", hidden: true }) : null))))),
    el("button", { type: "button", class: "quiet fold", "aria-label": "Make the menu narrow or wide", onclick: () => { const on = document.body.classList.toggle("narrow"); remember("narrow", on); } }, icon("menu"), el("span", {}, "Narrow menu")));
  document.body.classList.toggle("narrow", !!remember("narrow"));
}
const markNav = (name) => document.querySelectorAll("[data-nav]").forEach((a) => { if (a.dataset.nav === name) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current"); });

/* ---- top bar ---- */
let pulse = null;
function drawTop() {
  $("top").replaceChildren(el("button", { type: "button", class: "quiet only-small", "aria-label": "Menu", onclick: () => document.body.classList.toggle("menu") }, icon("menu")),
    el("a", { class: "brand", href: "#/overview", "aria-label": "FORGE, home" }, el("img", { src: "/icon.svg", alt: "", width: 24, height: 24 }), el("span", {}, "FORGE")),
    el("button", { type: "button", class: "find", onclick: openPalette }, icon("search", 16), el("span", {}, "Search or run a command"), el("kbd", {}, "Ctrl K")),
    demo ? el("a", { class: "demo", href: location.pathname, title: "Everything here is made up" }, "Demo: sample data", el("span", {}, "Leave")) : null,
    el("a", { class: "needs", href: "#/approvals", hidden: true }, icon("hand", 16), el("span")), el("div", { class: "vitals" }), el("div", { class: "link", role: "status" }));
}
const drawLink = () => { const n = document.querySelector("#top .link"); if (!n) return; document.body.classList.toggle("offline", !conn.online); n.className = "link " + (conn.online ? "" : "bad"); n.replaceChildren(el("i"), el("span", {}, conn.online ? "Connected" : "Not responding")); n.title = conn.updated ? `Last update ${time(new Date(conn.updated).toISOString())}` : ""; };
onConnection(drawLink);
async function beat() {
  try {
    pulse = await get("overview"); window.forgeNow = pulse.server_time;
    const n = pulse.approvals_pending, need = document.querySelector("#top .needs"), badge = document.querySelector("[data-nav=approvals] .count");
    need.hidden = badge.hidden = !n; need.lastChild.textContent = n === 1 ? "1 decision for you" : `${n} decisions for you`; badge.textContent = n;
    const p = pulse.pulse, low = p.memory_free_mb < p.memory_needed_mb;
    when(document.querySelector("#top .vitals"), [Math.round(p.memory_free_mb / 100), low, p.plan_usage], () => [p.plan_usage?.five_hour != null && el("span", { title: "Of Claude's 5-hour limit, at its last step" }, `Claude ${Math.round(p.plan_usage.five_hour * 100)}%`), el("a", { href: "#/system", class: low ? "low" : "", title: `An agent needs ${p.memory_needed_mb} MB free to start` }, `${(p.memory_free_mb / 1024).toFixed(1)} GB free`)]);
  } catch { /* the link light shows it */ }
  setTimeout(beat, document.hidden ? 20000 : 5000);
}

/* ---- search and commands ---- */
let index = null;
async function openPalette() {
  const p = $("palette"), box = el("div", { class: "found", role: "listbox", id: "found" }); if (p.open) return;
  const input = el("input", { type: "text", placeholder: "Search pages, workflows, agents, integrations", "aria-label": "Search", role: "combobox", "aria-expanded": "true", "aria-controls": "found", autocomplete: "off" });
  const pages = NAV.flatMap(([g, items]) => items.map(([id, label, i]) => ({ label, sub: g, to: "/" + id, icon: i })));
  const safe = [{ label: "New request", sub: "Command", to: "/overview?new=1", icon: "plus" }, { label: demo ? "Leave the demo" : "Open the demo", sub: "Command", run: () => (location.href = demo ? "/" : "/?demo"), icon: "play" }, { label: "Refresh this page", sub: "Command", run: () => tick(true), icon: "again" }];
  let at = 0, shown = [];
  const pick = (i) => { p.close(); if (i.run) i.run(); else go(i.to); };
  const draw = () => {
    const words = input.value.toLowerCase().split(/\s+/).filter(Boolean); shown = [...pages, ...safe, ...(index || [])].filter((i) => words.every((w) => `${i.label} ${i.sub}`.toLowerCase().includes(w))).slice(0, 12); at = Math.min(at, Math.max(0, shown.length - 1));
    box.replaceChildren(...(shown.length ? shown.map((i, n) => el("button", { type: "button", role: "option", id: "opt" + n, "aria-selected": n === at, tabindex: -1, onclick: () => pick(i), onpointermove: () => { if (at !== n) { at = n; [...box.children].forEach((c, k) => c.setAttribute("aria-selected", k === at)); } } }, icon(i.icon, 16), el("span", {}, i.label), el("small", {}, i.sub))) : [el("p", { class: "soft pad" }, "Nothing found")])); input.setAttribute("aria-activedescendant", "opt" + at);
  };
  input.addEventListener("input", () => { at = 0; draw(); });
  input.addEventListener("keydown", (e) => { if (e.key === "ArrowDown" || e.key === "ArrowUp") { e.preventDefault(); at = (at + (e.key === "ArrowDown" ? 1 : -1) + shown.length) % (shown.length || 1); draw(); } else if (e.key === "Enter" && shown[at]) { e.preventDefault(); pick(shown[at]); } });
  p.replaceChildren(input, box); p.showModal(); draw();
  const rows = await Promise.allSettled([get("workflows"), get("agents"), get("integrations"), get("projects")]), ok = (n) => (rows[n].status === "fulfilled" ? rows[n].value : []);
  index = [...ok(0).map((w) => ({ label: w.title, sub: `Workflow in ${w.project}`, to: "/workflows/" + w.id, icon: "flow" })), ...ok(1).map((a) => ({ label: a.name, sub: "Agent", to: "/agents/" + a.id, icon: "agents" })), ...ok(2).map((i) => ({ label: i.name, sub: "Integration", to: "/integrations/" + i.id, icon: "plug" })), ...ok(3).map((x) => ({ label: x.name, sub: "Project", to: "/projects/" + x.id, icon: "folder" }))];
  if (p.open) draw();
}
$("palette").addEventListener("click", (e) => { if (e.target === e.currentTarget) e.currentTarget.close(); });
$("modal").addEventListener("click", (e) => { if (e.target === e.currentTarget) e.currentTarget.close(); });
addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") { e.preventDefault(); openPalette(); }
  if (e.key === "Escape" && !document.querySelector("dialog[open]")) { closeDrawer(); document.body.classList.remove("menu"); }
});

/* ---- start ---- */
export function appearance() { const a = remember("look") || {}; document.documentElement.dataset.density = a.density || "normal"; document.documentElement.dataset.motion = a.motion || "on"; document.documentElement.dataset.contrast = a.contrast || "normal"; }
appearance(); drawTop(); drawRail(); drawLink();
addEventListener("hashchange", open);
addEventListener("unhandledrejection", (e) => { console.error(e.reason); toast("Something in this window went wrong", String(e.reason?.message || e.reason).slice(0, 200), true); });
open(); beat();

