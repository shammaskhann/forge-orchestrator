// The forge floor: one workflow as work moving from left to right.
//
// Work that is being done is large and hot. Finished work cools and shrinks, so the whole graph stays readable.
// The gates between stages open only when FORGE's checks or the user let work through. Every tool call goes down
// to the gateway: allowed ones pass to a tool, refused ones stop there.
import { el, svg, mark, agentName, engineName, clock, seconds } from "./dom.js";
import { icon, tone, say } from "./kit.js";

const BIG = [286, 124], SMALL = [104, 104], GATE = [92, 140], END = [84, 92], GAP_X = 46, GAP_Y = 22;
const LIVE = new Set(["queued", "running", "validating", "retry_wait"]);
const calm = () => matchMedia("(prefers-reduced-motion: reduce)").matches || document.documentElement.dataset.motion === "off";
const VERB = { read: "Reading", search: "Searching for", edit: "Editing", tool: "Using", denied: "Was refused", say: "" };
export const doing = (a) => (a?.now ? `${VERB[a.now.kind] ?? ""} ${a.now.text}`.trim() : "Thinking");

/** The graph to draw: the request, planning, the user's gates and every task, with what feeds what. */
export function model(flow) {
  const nodes = [], links = [], byKey = {}, last = (rows) => rows.at(-1);
  const add = (n) => { nodes.push(n); byKey[n.key] = n; return n; };
  const link = (from, to) => links.push({ from, to, key: `${from}>${to}` });
  const planning = flow.attempts.filter((a) => a.task_id == null && a.stage === "plan"), planLive = planning.some((a) => a.status === "running"), planned = flow.tasks.length > 0 || !!flow.plan;
  add({ key: "@you", type: "end", title: "Your request", state: "done", icon: "chat" });
  add({ key: "@plan", type: "task", kind: "plan", title: "Plan the work", agent: planning[0]?.agent || "cto", attempts: planning, state: planLive ? "live" : planning.length && last(planning).status !== "succeeded" && !planned ? "bad" : planned ? "done" : flow.card.status === "running" ? "live" : "wait", status: planLive ? "running" : planned ? "succeeded" : "pending" });
  link("@you", "@plan");
  const asks = flow.approvals.filter((a) => a.kind === "plan" || a.kind === "questions"), ask = last(asks);
  add({ key: "@ok-plan", type: "gate", title: ask?.kind === "questions" && ask.status === "pending" ? "Answer questions" : "You approve the plan", state: ask?.status === "pending" ? "ask" : flow.tasks.length ? "open" : "shut", approval: ask });
  link("@plan", "@ok-plan");
  const tasks = flow.tasks.filter((t) => t.status !== "skipped"), used = new Set(tasks.flatMap((t) => t.depends_on.map((d) => d.task)));
  for (const t of tasks) {
    const attempts = flow.attempts.filter((a) => a.task_id === t.id), gates = flow.gates.filter((g) => g.task_id === t.id);
    const failed = t.status === "succeeded" && gates.length && gates.some((g) => g.passed === false) && !gates.every((g) => g.passed);
    const ask = flow.approvals.find((a) => a.task_id === t.id && a.status === "pending" && a.kind !== "tool");
    add({ key: t.key, type: "task", kind: t.kind, id: t.id, title: t.title, agent: t.agent, status: t.status, reason: t.reason, attempts, gates, task: t, approval: ask,
      state: LIVE.has(t.status) ? "live" : t.status === "waiting_approval" ? "ask" : t.status === "failed" || t.status === "blocked" || failed ? "bad" : t.status === "succeeded" ? "done" : t.status === "cancelled" ? "off" : t.status === "ready" ? "ready" : "wait" });
  }
  for (const t of tasks) { const from = t.depends_on.filter((d) => byKey[d.task]); if (from.length) from.forEach((d) => link(d.task, t.key)); else link("@ok-plan", t.key); }
  const done = last(flow.approvals.filter((a) => a.kind === "delivery")), delivered = flow.card.status === "delivered";
  add({ key: "@ok-end", type: "gate", title: "You accept the work", state: done?.status === "pending" ? "ask" : delivered ? "open" : "shut", approval: done });
  add({ key: "@end", type: "end", title: delivered ? "Delivered" : "Delivery", state: delivered ? "done" : "wait", icon: "check" });
  const loose = tasks.filter((t) => !used.has(t.key));
  if (loose.length) loose.forEach((t) => link(t.key, "@ok-end")); else link("@ok-plan", "@ok-end");
  link("@ok-end", "@end");
  // Columns by the longest way there; rows near what feeds them.
  const feeds = {}, col = {}; links.forEach((l) => (feeds[l.to] ||= []).push(l.from));
  const depth = (k, seen = new Set()) => { if (k in col) return col[k]; if (seen.has(k)) return 0; seen.add(k); return (col[k] = (feeds[k] || []).length ? 1 + Math.max(...feeds[k].map((f) => depth(f, seen))) : 0); };
  nodes.forEach((n) => { n.col = depth(n.key); n.feeds = feeds[n.key] || []; });
  return { nodes, links, byKey };
}

function place({ nodes, byKey }) {
  const cols = []; nodes.forEach((n) => { [n.w, n.h] = n.type === "gate" ? (n.state === "ask" ? [156, 172] : GATE) : n.type === "end" ? END : n.state === "live" || n.state === "ask" ? BIG : SMALL; (cols[n.col] ||= []).push(n); });
  let x = 0;
  for (const c of cols.filter(Boolean)) {
    const at = (n) => { const f = n.feeds.map((k) => byKey[k]).filter((p) => p.y != null); return f.length ? f.reduce((s, p) => s + p.y, 0) / f.length : 0; };
    c.forEach((n, i) => (n.want = at(n) + i * 0.01)); c.sort((a, b) => a.want - b.want);
    const w = Math.max(...c.map((n) => n.w)), h = c.reduce((s, n) => s + n.h, 0) + GAP_Y * (c.length - 1); let y = -h / 2;
    for (const n of c) { n.x = x + w / 2; n.y = y + n.h / 2; y += n.h + GAP_Y; }
    x += w + GAP_X;
  }
  return { left: 0, right: x - GAP_X, top: Math.min(...nodes.map((n) => n.y - n.h / 2)), bottom: Math.max(...nodes.map((n) => n.y + n.h / 2)) };
}

const RING = 2 * Math.PI * 24;
function disc(n, now) {
  const a = n.attempts?.find((x) => x.status === "running"), part = a ? Math.min(1, seconds(a.started_at, new Date(now).toISOString()) / 60 / (a.timeout_minutes || n.task?.timeout_minutes || 30)) : 0;
  const hex = !n.agent && n.type === "task";
  return el("span", { class: "disc" + (hex ? " hex" : "") }, svg("svg", { viewBox: "0 0 56 56", "aria-hidden": "true" }, hex ? svg("path", { class: "base", d: "M28 5l20 11.500v23L28 51 8 39.500v-23z" }) : svg("circle", { class: "base", cx: 28, cy: 28, r: 24 }),
    n.state === "live" ? [svg(hex ? "path" : "circle", hex ? { class: "spin", d: "M28 5l20 11.500v23L28 51 8 39.500v-23z" } : { class: "spin", cx: 28, cy: 28, r: 24 }), a && !hex ? svg("circle", { class: "used", cx: 28, cy: 28, r: 24, "stroke-dasharray": `${part * RING} ${RING}` }) : null] : null), el("b", {}, n.icon ? icon(n.icon, 22) : mark(n.agent)));
}
const tries = (n) => (n.attempts?.length ? el("span", { class: "tries", title: `${n.attempts.length} ${n.attempts.length === 1 ? "try" : "tries"}` }, n.attempts.map((a) => el("i", { class: a.status === "running" ? "hot" : a.status === "succeeded" ? "good" : "bad" }))) : null);
const badge = (n) => (n.state === "done" ? icon("check", 14) : n.state === "bad" ? icon("x", 14) : null);
function face(n, now) {
  if (n.type === "gate") return [el("span", { class: "plates", "aria-hidden": "true" }, el("i"), el("i")), el("span", { class: "name" }, n.title), n.state === "ask" && el("span", { class: "callout" }, "Look and decide")];
  if (n.state !== "live" && n.state !== "ask") return [disc(n, now), el("span", { class: "badge" }, badge(n)), el("span", { class: "name" }, n.title), tries(n)];
  const a = n.attempts?.find((x) => x.status === "running"), line = a ? doing(a) : n.status === "queued" ? "Waiting for a free place" : n.status === "validating" ? "FORGE is checking the result" : n.status === "retry_wait" ? "Trying again soon" : n.state === "ask" ? n.approval?.reason || "Waiting for you" : n.kind === "check" ? "Running your project's checks" : n.kind === "plan" ? "Reading the project" : say(n.status);
  return [disc(n, now), el("span", { class: "text" }, el("span", { class: "who" }, agentName(n.agent), a && el("small", {}, engineName(a.engine))), el("span", { class: "name" }, n.title)), el("span", { class: "line" }, line), el("span", { class: "foot" }, tries(n), a && el("span", { class: "num", "data-since": a.started_at }, clock(seconds(a.started_at, new Date(now).toISOString())))) ];
}

const PORTS = { native: "folder", mcp_server: "plug", connector: "route" };

export function createFloor({ onpick, compact = false } = {}) {
  const wires = svg("svg", { class: "wires", "aria-hidden": "true" }), layer = el("div", { class: "nodes" }), world = el("div", { class: "world" }, wires, layer);
  const view = el("div", { class: "view" }, world), beams = svg("svg", { class: "beams", "aria-hidden": "true" }), ports = el("div", { class: "ports" }), dock = el("div", { class: "dock" }, el("div", { class: "gateway" }, el("span", {}, "Tool gateway")), ports);
  const tools = el("div", { class: "zoom" }, el("button", { type: "button", "aria-label": "Zoom in", onclick: () => zoom(1.25) }, icon("plus", 16)), el("button", { type: "button", "aria-label": "Zoom out", onclick: () => zoom(0.8) }, icon("minus", 16)), el("button", { type: "button", "aria-label": "Show the whole workflow", onclick: () => { whole = !whole || free; free = false; camera(); } }, icon("fit", 16)));
  const mini = svg("svg", { class: "mini", "aria-hidden": "true" });
  const root = el("div", { class: "floor" + (compact ? " compact" : ""), role: "group", "aria-label": "Workflow" }, view, beams, dock, tools, mini);
  const shown = new Map(), pos = {}; let bounds = { left: 0, right: 1, top: 0, bottom: 1 }, cam = { x: 0, y: 0, k: 1 }, free = false, whole = false, graph = { nodes: [], links: [], byKey: {} }, tween = 0, states = {}, flowNow = null, picked = null, first = true;

  const path = (l) => { const a = pos[l.from], b = pos[l.to]; if (!a || !b) return ""; const x1 = a.x + a.w / 2, x2 = b.x - b.w / 2, c = Math.max(20, (x2 - x1) / 2); return `M${x1} ${a.y}C${x1 + c} ${a.y} ${x2 - c} ${b.y} ${x2} ${b.y}`; };
  const paint = () => {
    for (const n of graph.nodes) { const p = pos[n.key], d = shown.get(n.key); if (d && p) { d.style.transform = `translate(${p.x - p.w / 2}px,${p.y - p.h / 2}px)`; d.style.width = p.w + "px"; d.style.height = p.h + "px"; } }
    for (const g of wires.querySelectorAll("g[data-link]")) { const l = graph.links.find((x) => x.key === g.dataset.link); if (l) for (const q of g.children) q.setAttribute("d", path(l)); }
    world.style.transform = `translate(${cam.x}px,${cam.y}px) scale(${cam.k})`; drawBeams(); drawMini();
  };
  function goal() {
    const w = view.clientWidth || 800, h = view.clientHeight || 400, W = bounds.right - bounds.left, H = bounds.bottom - bounds.top, pad = compact ? 24 : 40;
    let k = Math.min(1.1, (w - 2 * pad) / W, (h - 2 * pad) / H); const least = 0.82;
    if (whole || k >= least) return { k, x: (w - W * k) / 2 - bounds.left * k, y: h / 2 - ((bounds.top + bounds.bottom) / 2) * k };
    k = Math.min(least, Math.max(0.68, (h - 24) / H)); // too long to read at once: follow the work
    const hot = graph.nodes.filter((n) => n.state === "live" || n.state === "ask"), done = graph.nodes.filter((n) => n.state === "done"), f = hot.length ? hot : done.slice(-1), cx = f.reduce((s, n) => s + n.x, 0) / (f.length || 1);
    return { k, x: Math.min(pad, Math.max(w - pad - bounds.right * k, w / 2 - cx * k)), y: h / 2 - ((bounds.top + bounds.bottom) / 2) * k };
  }
  function move(targets, camTo, quick) {
    cancelAnimationFrame(tween); const from = Object.fromEntries(Object.entries(targets).map(([k, t]) => [k, pos[k] || { ...t, w: t.w * 0.6, h: t.h * 0.6 }])), c0 = { ...cam }, began = performance.now(), ms = quick || calm() || document.hidden ? 0 : 520;
    const mix = (a, b, e) => a + (b - a) * e;
    const step = (t) => { const p = ms ? Math.min(1, (t - began) / ms) : 1, e = 1 - (1 - p) ** 3; for (const [k, to] of Object.entries(targets)) pos[k] = { x: mix(from[k].x, to.x, e), y: mix(from[k].y, to.y, e), w: mix(from[k].w, to.w, e), h: mix(from[k].h, to.h, e) }; if (camTo) cam = { x: mix(c0.x, camTo.x, e), y: mix(c0.y, camTo.y, e), k: mix(c0.k, camTo.k, e) }; paint(); if (p < 1) tween = requestAnimationFrame(step); };
    step(began);
  }
  const targets = () => Object.fromEntries(graph.nodes.map((n) => [n.key, { x: n.x, y: n.y, w: n.w, h: n.h }]));
  const camera = () => move(targets(), free ? null : goal());
  function zoom(by, px = view.clientWidth / 2, py = view.clientHeight / 2) { free = true; const k = Math.min(2, Math.max(0.2, cam.k * by)); cam = { k, x: px - ((px - cam.x) * k) / cam.k, y: py - ((py - cam.y) * k) / cam.k }; paint(); }

  /* pointer: drag to pan, ctrl and wheel to zoom, so that the page still scrolls */
  let drag = null;
  view.addEventListener("pointerdown", (e) => { if (e.button || e.target.closest(".node")) return; drag = { x: e.clientX - cam.x, y: e.clientY - cam.y }; view.setPointerCapture(e.pointerId); view.classList.add("drag"); });
  view.addEventListener("pointermove", (e) => { if (!drag) return; free = true; cam.x = e.clientX - drag.x; cam.y = e.clientY - drag.y; paint(); });
  const drop = () => { drag = null; view.classList.remove("drag"); };
  view.addEventListener("pointerup", drop); view.addEventListener("pointercancel", drop);
  view.addEventListener("wheel", (e) => { if (!e.ctrlKey) return; e.preventDefault(); const r = view.getBoundingClientRect(); zoom(e.deltaY < 0 ? 1.12 : 0.9, e.clientX - r.left, e.clientY - r.top); }, { passive: false });

  function packet(l, label) {
    if (calm() || document.hidden || first) return; const d = path(l); if (!d) return;
    const p = el("span", { class: "packet", style: { "offset-path": `path("${d}")` } }, el("i"), label && el("small", {}, label));
    layer.append(p); setTimeout(() => p.remove(), 1700);
  }
  const handed = (n) => { const a = n.attempts?.filter((x) => x.status === "succeeded").at(-1); return a?.files.length ? `${a.files.length} ${a.files.length === 1 ? "file" : "files"}` : { design: "the design", triage: "the cause", check: n.state === "bad" ? "what failed" : "passed", review: "the review", plan: "the plan" }[n.kind] || (n.type === "gate" ? "approved" : n.key === "@you" ? "the request" : ""); };

  function drawBeams() {
    if (!flowNow || dock.hidden) return;
    const box = root.getBoundingClientRect(); if (!box.width) return;
    const now = Date.parse(flowNow.server_time), line = dock.offsetTop + 13, out = [];
    const recent = flowNow.calls.filter((c) => c.status === "running" || now - Date.parse(c.finished_at || c.at) < (flowNow.replay ? 26000 : 9000)).slice(-8);
    const held = flowNow.calls.filter((c) => c.decision === "approval_required" && flowNow.approvals.some((a) => a.id === `tool:${c.approval_id}` && a.status === "pending"));
    for (const c of new Set([...recent, ...held])) {
      const n = graph.nodes.find((x) => (c.task_id == null ? x.key === "@plan" : x.id === c.task_id)), port = ports.querySelector(`[data-port="${CSS.escape(c.integration_id)}"]`); if (!n || !pos[n.key]) continue;
      const p = pos[n.key], x = cam.x + p.x * cam.k, y = cam.y + (p.y + p.h / 2) * cam.k, r = port?.getBoundingClientRect(), px = r ? r.left - box.left + r.width / 2 : x, py = r ? r.top - box.top : line + 20; if (x < 0 || x > box.width || y > line) continue;
      const kind = c.decision === "denied" ? "no" : c.decision === "approval_required" ? "held" : c.status === "running" ? "go" : "yes", gx = x + (px - x) * 0.5;
      out.push(svg("path", { class: "beam " + kind, d: `M${x} ${y}C${x} ${(y + line) / 2} ${gx} ${(y + line) / 2} ${gx} ${line}` }));
      if (kind === "no") out.push(svg("path", { class: "beam no", d: `M${gx - 6} ${line - 6}l12 12M${gx + 6} ${line - 6}l-12 12` })); else if (kind === "held") out.push(svg("circle", { class: "beam held dot", cx: gx, cy: line, r: 6 })); else out.push(svg("path", { class: "beam " + kind, d: `M${gx} ${line}C${gx} ${(line + py) / 2} ${px} ${(line + py) / 2} ${px} ${py}` }));
      const text = `${c.operation}${kind === "no" ? " refused" : kind === "held" ? " waits for you" : ""}`; out.push(svg("text", { class: "beamtext " + kind, x: Math.min(box.width - 8, gx + 12), y: line - 9 }, text));
    }
    beams.replaceChildren(...out);
  }
  function drawMini() {
    const W = bounds.right - bounds.left, H = bounds.bottom - bounds.top, all = cam.x + bounds.left * cam.k >= -2 && cam.x + bounds.right * cam.k <= view.clientWidth + 2;
    mini.style.display = all || compact ? "none" : ""; if (all || compact) return;
    mini.setAttribute("viewBox", `${bounds.left - 20} ${bounds.top - 20} ${W + 40} ${H + 40}`);
    mini.replaceChildren(...graph.nodes.map((n) => svg("rect", { class: "s-" + n.state, x: n.x - n.w / 2, y: n.y - n.h / 2, width: n.w, height: n.h, rx: 14 })), svg("rect", { class: "window", x: -cam.x / cam.k, y: -cam.y / cam.k, width: view.clientWidth / cam.k, height: view.clientHeight / cam.k, rx: 10 }));
  }

  function update(flow, integrations) {
    flowNow = flow; const now = Date.parse(flow.server_time), next = model(flow), had = graph;
    bounds = place(next); graph = next;
    for (const [k, d] of shown) if (!next.byKey[k]) { d.remove(); shown.delete(k); delete pos[k]; }
    for (const n of next.nodes) {
      let d = shown.get(n.key);
      if (!d) { d = el("button", { type: "button", "data-node": n.key, onclick: () => onpick?.(graph.byKey[n.key]) }); shown.set(n.key, d); layer.append(d); }
      d.className = `node n-${n.type} s-${n.state}${n.status === "queued" || n.status === "retry_wait" ? " idle" : ""}${n.kind ? " k-" + n.kind : ""}${picked === n.key ? " picked" : ""}`;
      const run = n.attempts?.find((a) => a.status === "running"), key = JSON.stringify([n.state, n.status, n.title, run?.id, run?.now?.text, n.attempts?.map((a) => a.status), n.approval?.status]);
      if (d.dataset.seen !== key) { d.dataset.seen = key; d.replaceChildren(...face(n, now).flat(3).filter(Boolean)); d.setAttribute("aria-label", `${n.type === "task" ? agentName(n.agent) + ": " : ""}${n.title}. ${n.state === "ask" ? "Needs you" : n.state === "open" ? "Open" : n.state === "shut" ? "Closed" : say(n.status || n.state)}${run ? ". " + doing(run) : ""}`); }
      const since = d.querySelector("[data-since]"); if (since) since.textContent = clock((now - Date.parse(since.dataset.since)) / 1000);
      const used = d.querySelector(".used"); if (used && run) used.setAttribute("stroke-dasharray", `${Math.min(1, (now - Date.parse(run.started_at)) / 6e4 / (run.timeout_minutes || 30)) * RING} ${RING}`);
    }
    const kind = (l) => { const a = next.byKey[l.from], b = next.byKey[l.to], past = a.state === "done" || a.state === "open" || (a.state === "bad" && b.state !== "wait"); return !past ? "cold" : b.state === "live" || b.state === "ask" ? "hot" : b.state === "wait" || b.state === "ready" || b.state === "shut" ? "warm" : "cool"; };
    const key = next.links.map((l) => l.key + kind(l)).join();
    if (wires.dataset.seen !== key) { wires.dataset.seen = key; wires.replaceChildren(...next.links.map((l) => svg("g", { "data-link": l.key, class: "wire " + kind(l) }, svg("path", { class: "groove" }), svg("path", { class: "metal" })))); }
    const before = states; states = Object.fromEntries(next.nodes.map((n) => [n.key, n.state]));
    const same = had.nodes.length === next.nodes.length && next.nodes.every((n) => before[n.key] === n.state);
    if (!same) camera(); else paint();
    if (!first) for (const l of next.links) if (before[l.to] && before[l.to] !== states[l.to] && ["live", "ask"].includes(states[l.to]) && ["done", "open", "bad"].includes(states[l.from])) packet(l, handed(next.byKey[l.from]));
    drawPorts(integrations); first = false;
  }
  function drawPorts(integrations = []) {
    const used = new Set(flowNow.calls.map((c) => c.integration_id)), rows = integrations.filter((i) => i.kind in PORTS && (i.enabled || used.has(i.id)));
    dock.hidden = !rows.length; beams.style.display = rows.length ? "" : "none";
    const data = rows.map((i) => { const mine = flowNow.calls.filter((c) => c.integration_id === i.id); return [i.id, i.name, i.kind, i.state, mine.filter((c) => c.decision === "allowed").length, mine.filter((c) => c.decision === "denied").length]; }), key = JSON.stringify(data);
    if (ports.dataset.seen === key) return; ports.dataset.seen = key;
    ports.replaceChildren(...data.map(([id, name, kind, state, ok, no]) => el("a", { class: "port t-" + tone(state), "data-port": id, href: `#/integrations/${id}`, title: `${name}: ${say(state)}` }, icon(PORTS[kind], 16), el("span", {}, name), el("small", {}, ok ? `${ok} ${ok === 1 ? "call" : "calls"}` : "not used yet", no ? el("em", {}, ` · ${no} refused`) : ""))));
  }
  const watch = new ResizeObserver(() => { if (graph.nodes.length) move(targets(), free ? null : goal(), true); }); watch.observe(root);
  return { root, update, pick(key) { picked = key; for (const [k, d] of shown) d.classList.toggle("picked", k === key); }, destroy() { watch.disconnect(); cancelAnimationFrame(tween); } };
}

