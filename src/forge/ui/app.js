"use strict";
// Text from agents and files is untrusted, so it only ever enters the page as text nodes.
const $ = (id) => document.getElementById(id);
const TOKEN = document.querySelector("meta[name=forge-token]").content;
const S = { state: null, run: null, runId: null, project: null, files: [], tab: "activity", filter: null, busy: false, seen: {}, open: new Set() };

function el(tag, props = {}, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (v == null || v === false) continue;
    if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
    else if (k === "class") n.className = v;
    else n.setAttribute(k, v === true ? "" : v);
  }
  n.append(...kids.flat().filter((k) => k != null && k !== false));
  return n;
}
function svg(tag, props = {}, ...kids) {
  const n = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(props)) if (v != null) n.setAttribute(k, v);
  n.append(...kids.flat().filter((k) => k != null));
  return n;
}
async function api(path, body) {
  const options = { headers: { "X-Forge-Token": TOKEN } };
  if (body !== undefined) Object.assign(options, { method: "POST", body: JSON.stringify(body) });
  let res;
  try { res = await fetch("/api/" + path, options); } catch { $("offline").hidden = false; throw new Error("FORGE is not responding"); }
  // A restarted FORGE has a new token; reloading picks it up.
  if (res.status === 403) { if (!sessionStorage.reloaded) { sessionStorage.reloaded = 1; location.reload(); } }
  else delete sessionStorage.reloaded;
  $("offline").hidden = true;
  const data = await res.json();
  if (!res.ok) throw new Error(data.error);
  return data;
}
let toastTimer;
function toast(message) {
  $("toast").textContent = message; $("toast").hidden = false;
  clearTimeout(toastTimer); toastTimer = setTimeout(() => ($("toast").hidden = true), 7000);
}
const attempt = (fn) => async (...a) => { try { return await fn(...a); } catch (e) { toast(e.message); } };
/** Run `draw` only when its data changed, which keeps scroll positions and animations. */
function when(name, data, draw) {
  const key = JSON.stringify(data);
  if (S.seen[name] !== key) { S.seen[name] = key; draw(); }
}
const clock = (s) => (s < 60 ? `${s}s` : `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, "0")}s`);

/* ---- small, safe markdown ---- */
function inline(text) {
  return text.split(/(`[^`]+`|\*\*[^*]+\*\*)/).map((p) =>
    p.startsWith("`") && p.length > 2 ? el("code", {}, p.slice(1, -1)) : p.startsWith("**") && p.length > 4 ? el("strong", {}, p.slice(2, -2)) : p);
}
function markdown(src) {
  const out = [], lines = String(src || "").split("\n");
  for (let i = 0; i < lines.length; i++) {
    const l = lines[i]; let m;
    if (l.startsWith("```")) {
      const code = []; while (++i < lines.length && !lines[i].startsWith("```")) code.push(lines[i]);
      out.push(el("pre", {}, code.join("\n")));
    } else if ((m = l.match(/^(#{1,4}) (.*)/))) out.push(el("h" + Math.min(5, m[1].length + 2), {}, inline(m[2])));
    else if (/^\s*([-*]|\d+\.) /.test(l)) {
      const items = []; for (; i < lines.length && /^\s*([-*]|\d+\.) /.test(lines[i]); i++) items.push(el("li", {}, inline(lines[i].replace(/^\s*([-*]|\d+\.) /, ""))));
      i--; out.push(el("ul", {}, items));
    } else if (l.startsWith("|")) {
      const rows = []; for (; i < lines.length && lines[i].startsWith("|"); i++) if (!/^\|[-| ]+\|$/.test(lines[i])) rows.push(lines[i].slice(1, -1).split("|"));
      i--; out.push(el("table", {}, rows.map((r, n) => el("tr", {}, r.map((c) => el(n ? "td" : "th", {}, inline(c.trim())))))));
    } else if (l.trim()) out.push(el("p", {}, inline(l)));
  }
  return out;
}

/* ---- sidebar and header ---- */
function drawSide() {
  const { projects, runs } = S.state;
  $("projects").replaceChildren(...projects.map((p) => {
    const on = p.id === S.project;
    return el("div", {},
      el("button", { class: "project" + (on ? " on" : ""), title: p.path, onclick: () => pick(p.id) }, p.name, p.exists ? "" : " (missing)"),
      on && el("button", { class: "run newrun", onclick: () => pick(p.id) }, "New request"),
      on && runs.filter((r) => r.project === p.id).map((r) =>
        el("button", { class: "run" + (r.id === S.runId ? " on" : ""), title: `${r.status}: ${r.request}`, onclick: () => show(r.id) },
          el("span", { class: "dot " + r.status }), el("span", {}, r.request))));
  }));
}
function drawMeters() {
  const { free_mb, need_mb, plan_usage } = S.state, low = free_mb < need_mb;
  const pct = (v) => Math.round(v * 100) + "%";
  $("meters").replaceChildren(
    plan_usage?.five_hour != null ? el("span", { title: `At the last Claude step. This week: ${pct(plan_usage.seven_day || 0)}` }, `Claude limit ${pct(plan_usage.five_hour)} used`) : "",
    el("span", { class: low ? "low" : "", title: `An agent needs ${need_mb} MB free to start` }, `${(free_mb / 1024).toFixed(1)} GB free`));
}
async function drawEngines() {
  const engines = await api("engines");
  $("engines").replaceChildren(...engines.map((e) => el("span", { class: e.ready ? "" : "off", title: `${e.detail}; model ${e.model}` }, engineName(e.name))));
}
const project = () => S.state?.projects.find((p) => p.id === S.project);
function pick(id) { S.project = id; S.runId = S.run = S.filter = null; localStorage.project = id; draw(); $("text").focus(); }
async function show(id) {
  S.runId = id; S.run = null; S.filter = null; S.open.clear(); S.seen = {};
  await refresh(); $("thread").scrollTop = $("thread").scrollHeight;
}

/* ---- conversation ---- */
const act = (action, extra = {}) => attempt(async () => {
  if (S.busy) return;
  S.busy = true; draw();
  try {
    // Only a decision takes what is in the box; other buttons leave a half-written message alone.
    const takes = ["approve", "reject", "merge", "accept"].includes(action);
    await api(`run/${S.runId}/${action}`, takes ? { text: $("text").value, files: await payload(), ...extra } : extra);
    if (takes) clearComposer();
  } finally { S.busy = false; }
  await refresh();
});
const button = (label, action, extra, cls) => el("button", { type: "button", class: cls, disabled: S.busy, onclick: act(action, extra) }, label);
function fold(key, title, ...body) {
  const d = el("details", { open: S.open.has(key) }, el("summary", {}, title), ...body);
  d.addEventListener("toggle", () => (d.open ? S.open.add(key) : S.open.delete(key)));
  return d;
}
const agentName = (id) => S.state.agents.find((a) => a.id === id)?.name || id;

function planCard(live) {
  const r = S.run, p = r.plan, asking = r.waiting_for === "questions" && live;
  return el("div", { class: "card" + (live ? " ask" : "") },
    el("h2", {}, asking ? "Questions before I plan further" : "Plan"),
    asking ? [el("ol", {}, p.open_questions.map((q) => el("li", {}, inline(q)))), el("p", {}, "Answer in the box below.")] : [
      el("p", {}, inline(p.summary)),
      el("ul", { class: "steps" }, p.tasks.map((t) => el("li", {}, el("em", {}, agentName(t.agent)), el("span", {}, inline(t.title))))),
      p.new_dependencies.length ? el("p", {}, el("strong", {}, "Adds packages: "), p.new_dependencies.join(", ")) : "",
      fold("req", `Requirements (${p.requirements.length})`, el("ul", {}, p.requirements.map((x) => el("li", {}, inline(x))))),
      fold("crit", `How it will be judged (${p.acceptance_criteria.length})`, el("ul", {}, p.acceptance_criteria.map((x) => el("li", {}, inline(x))))),
      live && el("p", { class: "line" }, "Check the requirements first: every later step builds on them."),
      live && el("div", { class: "acts" }, button("Approve plan", "approve"), button("Cancel run", "cancel", {}, "second")),
    ]);
}
function deliveryCard(live) {
  const r = S.run, minor = r.review?.findings || [];
  return el("div", { class: "card" + (live ? " ask" : "") },
    el("h2", {}, live ? "Ready for you" : "Delivery"),
    r.review && el("p", {}, inline(r.review.summary)),
    r.review && !r.review.independent && el("p", {}, "The reviewer used the same engine as the author, so this review was not independent."),
    el("p", {}, r.checks.map((c) => `${c.name} ${c.passed ? "passed" : "failed"}`).join(", ")),
    minor.length ? fold("minor", `Minor findings left (${minor.length})`, el("ul", {}, minor.map((f) => el("li", {}, el("code", {}, f.file), " ", inline(f.issue))))) : "",
    r.report && fold("report", "Full report", ...markdown(r.report)),
    live && el("div", { class: "acts" }, button("Merge into my project", "merge"), button("Accept without merging", "accept", {}, "second"),
      el("button", { type: "button", class: "quiet", onclick: () => setTab("changes") }, "See changes")));
}
function refuse(task) {
  if ($("text").value.trim()) return act("reject", { task })();
  toast("Write why in the box below, then press Refuse."); $("text").focus();
}
function approvalCard(t) {
  const q = t.request, files = q.files || [];
  return el("div", { class: "card ask" },
    el("h2", {}, "Approve this task?"),
    el("p", {}, el("strong", {}, q.action || t.title)),
    q.reason && el("p", {}, el("strong", {}, "Why you are asked: "), inline(q.reason)),
    q.risk && el("p", {}, el("strong", {}, "Risk: "), q.risk),
    files.length ? el("p", {}, el("strong", {}, "Files: "), files.flatMap((f, i) => [i ? ", " : "", el("code", {}, f)])) : "",
    q.details && fold("task" + t.approval, "What it will do", ...markdown(q.details)),
    el("div", { class: "acts" }, button("Approve", "approve", { task: t.task }),
      el("button", { type: "button", class: "second", disabled: S.busy, onclick: () => refuse(t.task) }, "Refuse")));
}
const retryButton = (t) => button(`Try again: ${t.title}`, "retry", { task: t.key }, "second");
const STUCK = { blocked: "Stopped, and needs you", interrupted: "Interrupted", paused: "Paused", failed: "FORGE hit an error" };
function stuckCard(r) {
  const why = { interrupted: "FORGE was closed or crashed during this run. Finished work is safe.", paused: "You paused this run. Finished work is safe." }[r.status] || r.reason;
  return el("div", { class: "card" + (r.status === "paused" ? "" : " bad") },
    el("h2", {}, STUCK[r.status]),
    el("p", {}, why),
    el("div", { class: "acts" }, button("Resume", "resume"),
      r.tasks.filter((t) => t.can_retry).map(retryButton),
      r.status === "blocked" && /check/i.test(r.reason) && el("button", { type: "button", class: "second", onclick: attempt(async () => setup(await api("project/inspect", { path: project().path }), true)) }, "Edit check commands"),
      /fix rounds/.test(r.reason) && button("Resume with more fix rounds", "resume", { more_fixes: true }, "second"),
      button("Cancel run", "cancel", {}, "second")));
}
const LINES = { task: "Task", check: "Checks", review: "Review", fix: "Fixing", retry: "Retrying", queue: "Waiting", recover: "Recovered", run: "Run" };
function drawThread() {
  const box = $("thread"), r = S.run, atEnd = box.scrollHeight - box.scrollTop - box.clientHeight < 90;
  if (!S.state.projects.length) return box.replaceChildren(el("div", { class: "welcome" },
    el("h1", {}, "Open a project to start"),
    el("p", {}, "Pick any folder. FORGE finds its test commands, then plans, builds, tests and reviews what you ask for."),
    el("div", { class: "ideas" }, el("button", { onclick: openProject }, "Open a project"))));
  if (!r) return box.replaceChildren(S.runId ? "" : el("div", { class: "welcome" },
    el("h1", {}, `What should we build in ${project()?.name || "your project"}?`),
    el("p", {}, "Say what it should do and what must not change. You approve the plan before any code is written, and nothing reaches your main branch until you merge it."),
    el("div", { class: "ideas" }, ["Add tests for the parts that have none", "Find and fix a bug: ", "Add a new feature: "].map((t) =>
      el("button", { class: "second", onclick: () => { $("text").value = t; $("text").focus(); size(); } }, t.replace(/: $/, "…"))))));
  const out = [el("div", { class: "me" }, r.request, r.attachments.length ? el("span", { class: "files" }, r.attachments.map((n) => n.replace(/^\d+-/, "")).join(", ")) : "")];
  const slot = (ask) => (ask === "delivery" ? "delivery" : "plan");
  const last = {}; r.timeline.forEach((t) => { if (t.ask && t.ask !== "task") last[slot(t.ask)] = t.id; });
  for (const t of r.timeline) {
    if (t.kind === "approval" && t.ask === "task") {
      if (t.decision === "pending") out.push(approvalCard(t));
      else out.push(el("div", { class: "line" }, `Asked to approve: ${t.title}`));
      const said = { approved: "Approved", rejected: "Refused" }[t.decision];
      if (said) out.push(el("div", { class: "me" }, [said, t.comment].filter(Boolean).join(": ")));
    } else if (t.kind === "approval") {
      if (!t.ask) continue;
      const live = t.decision === "pending", delivery = t.ask === "delivery";
      if (last[slot(t.ask)] === t.id) out.push(delivery ? deliveryCard(live) : r.plan ? planCard(live) : "");
      else out.push(el("div", { class: "line" }, delivery ? "An earlier delivery" : t.ask === "questions" ? "The plan had questions" : "An earlier plan"));
      const said = { approved: delivery ? "Accepted" : t.ask === "questions" ? "" : "Approved", rejected: "" }[t.decision];
      if (said != null && (said || t.comment)) out.push(el("div", { class: "me" }, [said, t.comment].filter(Boolean).join(": ")));
    } else if (["agent", "skills", "blocked", "failed"].includes(t.kind) || / created$/.test(t.message)) continue;
    else {
      const done = t.kind === "task" && t.message.includes(" done (");
      const tone = /FAILED| failed|WARNING/.test(t.message) || t.kind === "retry" ? " bad" : done || /passed|delivered/.test(t.message) ? " good" : "";
      out.push(el("div", { class: "line" + tone }, el("b", {}, done ? "Done" : LINES[t.kind] || t.kind), " ", done ? t.message.replace(" done (", " (") : t.message));
    }
  }
  if (STUCK[r.status]) out.push(stuckCard(r));
  if (r.status === "running") out.push(el("div", { class: "line" },
    r.pausing ? "Pausing. Tasks that are running will finish first. " : "Working. You can close this window; the run continues. ",
    !r.pausing && button("Pause", "pause", {}, "quiet"), button("Stop", "cancel", {}, "quiet")));
  if (r.status === "draft" || r.status === "ready") out.push(el("div", { class: "line" },
    `Not started. Start it with "forge workflow start ${r.id}". `, button("Cancel run", "cancel", {}, "quiet")));
  box.replaceChildren(...out);
  if (atEnd) box.scrollTop = box.scrollHeight;
}

/* ---- composer ---- */
function mode() {
  const r = S.run;
  if (!project()) return { off: "Open a project first" };
  if (S.runId && !r) return { off: "Loading" };
  if (r?.waiting_for === "questions") return { action: "approve", send: "Send answers", label: "Answering the plan's questions", ask: "Your answers" };
  if (r?.waiting_for === "plan") return { action: "reject", send: "Send feedback", label: "Changing the plan", ask: "What should be different in the plan?" };
  if (r?.waiting_for === "task") return { action: "reject", task: r.ask.task, send: "Refuse", label: `Refusing the task "${r.ask.title}"`, ask: "Why should it not be done? To allow it, press Approve above." };
  if (r?.waiting_for === "delivery") return { action: "reject", send: "Request changes", label: "Asking for changes to this delivery", ask: "What should change?" };
  if (S.state.active || r?.status === "running") return { off: "FORGE is working. It takes one request at a time." };
  return { send: "Build it", ask: "Describe what you want built. Paste or drop images and files here.", label: r ? "Starts a new request" : "" };
}
function drawComposer() {
  const m = mode();
  $("text").placeholder = m.off || m.ask; $("text").disabled = $("attach").disabled = !!m.off;
  $("send").textContent = S.busy ? "Sending" : m.send || "Build it"; $("send").disabled = !!m.off || S.busy;
  $("mode").textContent = m.label || ""; $("hint").textContent = m.off ? "" : "Enter to send, Shift+Enter for a new line";
}
function size() { const t = $("text"); t.style.height = "auto"; t.style.height = t.scrollHeight + "px"; }
function addFiles(list) {
  for (const f of list) {
    if (S.files.length >= 10) { toast("You can attach up to 10 files."); break; }
    if (f.size > 10 * 2 ** 20) { toast(`${f.name} is larger than 10 MB.`); continue; }
    S.files.push(f);
  }
  drawChips();
}
function drawChips() {
  $("chips").replaceChildren(...S.files.map((f, i) => {
    let img = null;
    if (f.type.startsWith("image/")) { const url = URL.createObjectURL(f); img = el("img", { src: url, alt: "" }); img.onload = () => URL.revokeObjectURL(url); }
    return el("span", { class: "chip" }, img, f.name, el("button", { type: "button", class: "quiet", "aria-label": `Remove ${f.name}`, onclick: () => { S.files.splice(i, 1); drawChips(); } }, "×"));
  }));
}
const payload = () => Promise.all(S.files.map((f) => new Promise((ok, no) => {
  const r = new FileReader(); r.onerror = () => no(new Error(`could not read ${f.name}`));
  r.onload = () => ok({ name: f.name, data: r.result.split(",")[1] || "" }); r.readAsDataURL(f);
})));
function clearComposer() { $("text").value = ""; S.files = []; drawChips(); size(); }
const send = attempt(async () => {
  const m = mode();
  if (m.off || S.busy) return;
  if (!$("text").value.trim()) return toast("Write a message first.");
  if (m.action) return act(m.action, { task: m.task })();
  S.busy = true; draw();
  let made;
  try {
    made = await api("run", { project: S.project, text: $("text").value, files: await payload() });
    if (made.id) clearComposer();
  } finally { S.busy = false; draw(); }
  if (made.uncommitted) return askCommit(made.uncommitted);
  await show(made.id);
});
function askCommit(changes) {
  const d = $("setup"), id = S.project;
  d.replaceChildren(el("h2", { id: "setup-title" }, "Save your work first"),
    el("p", {}, "Agents start from your last commit, and these files have changes that are not committed:"),
    el("pre", {}, changes.join("\n")),
    el("div", { class: "acts" },
      el("button", { onclick: attempt(async () => { await api(`project/${id}/commit`, {}); d.close(); await send(); }) }, "Commit these and start"),
      el("button", { class: "second", onclick: () => d.close() }, "I'll do it myself")));
  d.showModal();
}

/* ---- open a project ---- */
const openProject = attempt(async () => {
  $("open").disabled = true; $("open").textContent = "Choose a folder…";
  try {
    const { path } = await api("project/pick", {});
    if (path) await setup(await api("project/inspect", { path }));
  } finally { $("open").disabled = false; $("open").textContent = "Open a project"; }
});
function setup(info, stay) {
  const d = $("setup"), lists = {};
  const row = (list, c = { name: "", command: [] }) => {
    const r = el("div", { class: "cmd" }, el("input", { type: "text", value: c.name, placeholder: "tests", "aria-label": "Name" }),
      el("input", { type: "text", value: c.command.map((a) => (/[\s"]/.test(a) || !a ? JSON.stringify(a) : a)).join(" "), placeholder: "npm test", "aria-label": "Command" }),
      el("button", { type: "button", class: "quiet", "aria-label": "Remove command", onclick: () => r.remove() }, "×"));
    r.base = c; list.append(r);
  };
  const group = (key, title, note) => {
    const box = (lists[key] = el("div")); info[key].forEach((c) => row(box, c));
    if (key === "checks" && !info[key].length) row(box);
    return [el("label", {}, el("strong", {}, title), " ", note), box, el("button", { type: "button", class: "quiet", onclick: () => row(box) }, "Add a command")];
  };
  const read = (key) => [...lists[key].children].map((r) => {
    const [name, command] = r.querySelectorAll("input");
    const words = command.value.match(/"(?:[^"\\]|\\.)*"|\S+/g) || [];
    return { ...r.base, name: name.value.trim() || words[0] || "", command: words.map((w) => (w[0] === '"' ? JSON.parse(w) : w)) };
  }).filter((c) => c.command.length);
  const name = el("input", { type: "text", value: info.name, "aria-label": "Project name" });
  const git = el("input", { type: "checkbox" }), err = el("p", { class: "err", role: "alert" });
  const save = async () => {
    err.textContent = "";
    try {
      const checks = read("checks");
      if (!checks.length) throw new Error("Add at least one command that proves the project works, such as its tests.");
      if (!info.git && !git.checked) throw new Error("FORGE needs a git repository. Tick the box to create one.");
      const { id } = await api("project/save", { path: info.path, name: name.value, setup: read("setup"), checks, create_git: git.checked });
      d.close(); await loadState(); if (stay) toast("Saved. Resume uses the new commands."); else pick(id);
    } catch (e) { err.textContent = e.message; }
  };
  d.replaceChildren(el("div", {}, el("h2", { id: "setup-title" }, info.configured ? "Project settings" : "Set up this project"), el("p", {}, info.path),
    el("label", {}, "Name", name),
    group("checks", "Checks", "must pass before you get the work"), group("setup", "Setup", "runs before the checks, for example an install"),
    !info.git && el("label", { class: "check" }, git, el("span", {}, `Create a git repository here and commit what is in the folder${info.files ? ` (${info.files} items)` : ""}. Secrets in .env files and dependency folders are left out if there is no .gitignore yet.`)),
    el("p", {}, "Saving writes forge.yaml to the project and commits that file."), err,
    el("div", { class: "acts" }, el("button", { type: "button", onclick: save }, "Save project"), el("button", { type: "button", class: "second", onclick: () => d.close() }, "Cancel"))));
  d.showModal();
}

/* ---- mission control ---- */
const STAGES = [["plan", "Plan"], ["design", "Design"], ["build", "Build"], ["check", "Check"], ["review", "Review"], ["delivery", "Deliver"]];
function drawRail() {
  const r = S.run, stage = r && ({ report: "delivery", revise: "build" }[r.stage] || r.stage), at = STAGES.findIndex(([k]) => k === stage);
  $("rail").replaceChildren(...STAGES.map(([, label], i) => {
    const here = i === at && r.status !== "delivered";
    const cls = !r ? "" : i < at || r.status === "delivered" ? "past" : !here ? "" : r.status === "waiting" || r.status === "paused" ? "ask" : r.status === "running" ? "here" : "stuck";
    return el("li", { class: cls, "aria-current": here ? "step" : null }, label);
  }));
}
const NODES = { cto: ["CTO", 340, 52], architect: ["ARC", 520, 84], "backend-dev": ["BE", 618, 176], "frontend-dev": ["FE", 588, 296], "database-engineer": ["DB", 430, 346],
  "test-engineer": ["QA", 250, 346], checks: ["RUN", 92, 296], "code-reviewer": ["REV", 62, 176], "technical-writer": ["DOC", 160, 84] };
const SHORT = { cto: "CTO", architect: "Architect", "backend-dev": "Backend", "frontend-dev": "Frontend", "database-engineer": "Database", "test-engineer": "Tests", checks: "Check runner", "code-reviewer": "Reviewer", "technical-writer": "Writer" };
const SPARE = [[340, 346], [510, 346], [170, 346]];
// Agents added in agents/*.yaml get a free place on the map.
const mapNodes = () => ({ ...NODES, ...Object.fromEntries((S.state?.agents || []).filter((a) => !NODES[a.id]).slice(0, SPARE.length)
  .map((a, i) => [a.id, [a.id.slice(0, 3).toUpperCase(), ...SPARE[i]]])) });
const shortName = (id) => SHORT[id] || agentName(id);
const VERB = { read: "Reading", search: "Searching", edit: "Editing", denied: "Blocked:", say: "" };
/** Whether FORGE is running the project's commands: in the check step, or before the plan is made. */
const checking = (r) => r.status === "running" && (r.tasks.some((t) => t.kind === "check" && ["running", "validating"].includes(t.status))
  || (r.stage === "plan" && !r.attempts.some((a) => a.status === "running")));
function nodeStates() {
  const r = S.run, out = {};
  if (!r) return out;
  for (const t of r.tasks) if (t.agent && ["pending", "ready", "waiting_approval", "queued", "retry_wait"].includes(t.status)) out[t.agent] = "queued";
  for (const a of r.attempts) out[a.agent] = a.status === "running" ? "live" : a.status === "succeeded" ? (out[a.agent] === "queued" ? "queued" : "done") : a.status === "failed" ? "failed" : out[a.agent] || "failed";
  if (r.checks.length) out.checks = r.checks.every((c) => c.passed) ? "done" : "failed";
  if (checking(r)) out.checks = "live";
  if (r.status !== "running") for (const k in out) if (out[k] === "live") out[k] = "failed";
  return out;
}
function drawMap(states) {
  const cx = 340, cy = 200, r = S.run, links = [], nodes = [], going = Object.values(states).includes("live");
  for (const [id, [mark, x, y]] of Object.entries(mapNodes())) {
    const st = states[id] || "idle";
    links.push(svg("line", { class: "link " + st, x1: cx, y1: cy, x2: x, y2: id === "cto" ? y + 52 : y }));
    const choose = () => { S.filter = S.filter === id || id === "checks" ? null : id; setTab(id === "checks" ? "tasks" : "activity"); };
    const g = svg("g", { class: `node ${st}${S.filter === id ? " picked" : ""}`, tabindex: 0, role: "button", "aria-label": `${shortName(id)}: ${st === "live" ? "working" : st}` },
      svg("circle", { class: "disc", cx: x, cy: y, r: 27 }), st === "live" ? svg("circle", { class: "ring", cx: x, cy: y, r: 32 }) : null,
      svg("text", { class: "mark", x, y: y + 5 }, mark), svg("text", { x, y: y + 45 }, shortName(id)));
    g.addEventListener("click", choose);
    g.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); choose(); } });
    nodes.push(g);
  }
  const words = { running: "Working", waiting: "Needs you", blocked: "Stopped", interrupted: "Interrupted", paused: "Paused", failed: "Error", draft: "Not started", ready: "Not started", delivered: "Delivered", cancelled: "Cancelled" };
  $("map").replaceChildren(...links, svg("circle", { class: "core" + (going ? "" : " rest"), cx, cy, r: 46 }),
    svg("text", { class: "corelabel", x: cx, y: cy + 1 }, r ? words[r.status] || r.status : "Ready"),
    svg("text", { class: "coresub", x: cx, y: cy + 18 }, r?.fix_round ? `fix round ${r.fix_round}` : ""), ...nodes);
}
function drawNow() {
  const live = S.run?.status === "running" ? S.run.attempts.filter((a) => a.status === "running") : [];
  const rows = live.map((a) => [shortName(a.agent), a.now ? `${VERB[a.now.kind] ?? ""} ${a.now.text}`.trim() : "Thinking", clock(a.seconds), a.engine]);
  if (!rows.length && S.run && checking(S.run)) rows.push(["Check runner", "Running the project's checks", "", ""]);
  $("now").replaceChildren(...rows.map(([who, what, time, engine]) => el("div", {}, el("b", {}, who), el("span", { title: what }, what), el("time", {}, [engine, time].filter(Boolean).join(" · ")))));
}
const NAMES = { claude: "Claude", antigravity: "Antigravity", opencode: "OpenCode" };
const engineName = (id) => NAMES[id] || id;
const count = (n) => (n == null ? "not reported" : n.toLocaleString("en-US"));
const percent = (v) => (v == null ? "no data" : Math.round(v * 100) + "%");
const spent = (s) => (s == null ? "no data" : clock(Math.round(s)));
const total = (t) => count(t.total) + (t.total != null && t.unreported ? ` (${t.unreported} not reported)` : "");

function skillList(s) {
  if (!s) return null;
  const names = s.sent.map((k) => k.id.split(".")[1]).join(", ") || "none";
  const line = (k) => el("li", {}, el("b", {}, `${k.id} ${k.version}`), ` ${k.why}`);
  return el("details", { class: "skills" }, el("summary", {}, `Skills: ${names}`), el("ul", {}, s.sent.map(line)),
    s.left_out.length ? [el("span", {}, "Left out"), el("ul", {}, s.left_out.map(line))] : null);
}
function attemptLine(a, who) {
  const t = a.tokens;
  const facts = [a.outcome, clock(a.seconds), t && `${count(t.in)} tokens in, ${count(t.out)} out${t.estimated ? " (estimated)" : ""}`,
    a.files.length && `${a.files.length} ${a.files.length === 1 ? "file" : "files"}`].filter(Boolean).join(" · ");
  return el("small", {}, `${who ? who + " on " : ""}${engineName(a.engine)}: ${facts}`,
    a.error && el("span", { class: "why" }, a.error), a.next && el("span", { class: "why" }, "Next: " + a.next), skillList(a.skills));
}

const STATES = { pending: "not started", ready: "ready to start", waiting_approval: "needs your approval", queued: "about to start",
  running: "working", validating: "being checked", retry_wait: "waiting to try again", blocked: "blocked", succeeded: "done",
  failed: "failed", cancelled: "cancelled", skipped: "skipped" };
const DOTS = { succeeded: "delivered", failed: "blocked", blocked: "blocked", running: "running", validating: "running", waiting_approval: "waiting" };
function taskRow(t) {
  const tries = S.run.attempts.filter((a) => a.task === t.id);
  const who = t.agent && `${agentName(t.agent)}${t.why_agent ? ` (${t.why_agent})` : ""}`;
  const why = !["running", "validating", "succeeded"].includes(t.status) && t.reason;
  const retry = t.can_retry && STUCK[S.run.status];
  return el("div", { class: "task" + (t.status === "skipped" ? " muted" : "") },
    el("div", {}, el("span", { class: "dot " + (DOTS[t.status] || "") }), el("span", {}, t.title), t.step && el("span", { class: "tag" }, "FORGE step")),
    el("small", {}, [who, STATES[t.status] || t.status, t.optional && "optional", t.risk !== "low" && `${t.risk} risk`].filter(Boolean).join(", ")),
    why && el("small", {}, why),
    tries.map((a) => attemptLine(a)),
    retry && el("div", { class: "acts" }, retryButton(t)));
}

function metricsTable({ overall, engines }) {
  const names = Object.keys(engines), columns = [overall, ...names.map((n) => engines[n])];
  const row = (label, cell) => el("tr", {}, el("th", { scope: "row" }, label), columns.map((c) => el("td", {}, cell(c))));
  return el("table", { class: "metrics" },
    el("tr", {}, el("th"), ["All", ...names.map(engineName)].map((n) => el("th", { scope: "col" }, n))),
    row("Attempts", (c) => String(c.attempts)),
    row("Succeeded", (c) => String(c.succeeded)),
    row("Accepted first try", (c) => percent(c.first_attempt_acceptance)),
    row("Tokens in", (c) => total(c.tokens.input_tokens)),
    row("Tokens out", (c) => total(c.tokens.output_tokens)),
    row("Tokens cached", (c) => total(c.tokens.cached_tokens)),
    row("Time", (c) => spent(c.wall_seconds)),
    Object.keys(overall.lost).map((p) => row("Lost: " + p, (c) => (p in c.lost ? spent(c.lost[p]) : "-"))));
}
const routeList = (routes) => [el("h3", {}, "Who does what"), ...routes.map((r) => el("div", { class: "task" },
  el("div", {}, el("span", {}, r.work)), el("small", {}, r.agents.join(", ")),
  r.engines.map((e) => el("small", { class: e.eligible ? "" : "skipped" }, `${engineName(e.engine)}: ${e.eligible ? e.reason : "skipped, " + e.reason}`))))];

async function drawEnginesTab(box, id) {
  const [data, routes] = await Promise.all([id ? api(`run/${id}/metrics`) : null, api("routing")]);
  if (S.runId !== id || S.tab !== "engines") return;
  when("panel", ["engines", id, data, routes], () => box.replaceChildren(
    !data || !data.overall.attempts ? el("p", { class: "empty" }, id ? "No agent has run yet." : "Choose a run to see what each engine did.") : metricsTable(data),
    ...routeList(routes)));
}
function setTab(tab) { S.tab = tab; draw(); drawPanel(); }
const drawPanel = attempt(async () => {
  const box = $("panel"), id = S.runId, tab = S.tab, empty = (t) => el("p", { class: "empty" }, t);
  for (const b of document.querySelectorAll("[role=tab]")) b.setAttribute("aria-selected", b.dataset.tab === tab);
  box.setAttribute("aria-labelledby", "tab-" + tab);
  $("filter").hidden = !S.filter || tab !== "activity"; $("filter").textContent = `Only ${S.filter ? shortName(S.filter) : ""} ×`;
  if (tab === "engines") return drawEnginesTab(box, id);
  if (!S.run) return when("panel", [tab, id], () => box.replaceChildren(empty({ activity: "Each agent's steps appear here while it works.", tasks: "The plan's tasks appear here.", changes: "Changed files appear here." }[tab])));
  if (tab === "activity") {
    const steps = (await api(`run/${id}/activity`)).filter((s) => !S.filter || s.agent === S.filter);
    if (S.runId !== id || S.tab !== tab) return;
    when("panel", [tab, id, S.filter, steps], () => {
      const end = box.scrollHeight - box.scrollTop - box.clientHeight < 60;
      box.replaceChildren(...(steps.length ? steps.map((s) => el("div", { class: "step " + s.kind }, el("span", { title: `${agentName(s.agent)} on ${s.engine}` }, shortName(s.agent)), el("span", {}, { read: "reads", search: "searches", edit: "edits", denied: "blocked", say: "says" }[s.kind]), el("span", {}, s.kind === "say" ? inline(s.text) : s.text))) : [empty("No steps yet.")]));
      if (end) box.scrollTop = box.scrollHeight;
    });
  } else if (tab === "tasks") when("panel", [tab, id, S.busy, S.run.status, S.run.tasks, S.run.checks, S.run.attempts.map((a) => [a.id, a.status])], () => {
    const { tasks, attempts, checks } = S.run, other = attempts.filter((a) => a.task == null);
    const shown = tasks.filter((t) => t.status !== "skipped"), skipped = tasks.filter((t) => t.status === "skipped");
    box.replaceChildren(...(shown.length ? shown.map(taskRow) : [empty("The plan's tasks appear here once you approve it.")]),
    ...(skipped.length ? [fold("skipped", `Skipped or replaced (${skipped.length})`, ...skipped.map(taskRow))] : []),
    ...(other.length ? [el("div", { class: "task" }, el("div", {}, el("span", {}, "Planning and review")), other.map((a) => attemptLine(a, agentName(a.agent))))] : []),
    ...checks.map((c) => el("div", { class: "task" }, el("div", {}, el("span", { class: "dot " + (c.passed ? "delivered" : "blocked") }), el("span", {}, `Check: ${c.name}`)), !c.passed && el("pre", {}, c.detail))));
  });
  else {
    const { diff } = await api(`run/${id}/diff`);
    if (S.runId !== id || S.tab !== tab) return;
    when("panel", [tab, id, diff], () => box.replaceChildren(...(diff ? diff.split(/^(?=diff --git )/m).map((part) => {
      const at = part.indexOf("\n@@"), name = part.match(/^\+\+\+ b\/(.*)$/m)?.[1] || part.match(/^diff --git a\/(.*?) b\//)?.[1] || "";
      return el("div", { class: "file" }, el("h3", {}, name), el("pre", {}, (at < 0 ? "No text changes" : part.slice(at + 1)).split("\n").map((l) => el("i", { class: { "+": "add", "-": "del", "@": "hunk" }[l[0]] || "" }, l || " "))));
    }) : [empty("Finished tasks add their changes here.")])));
  }
});

/* ---- main loop ---- */
function draw() {
  if (!S.state) return;
  const r = S.run, steady = r && { ...r, attempts: r.attempts.map(({ now, seconds, ...a }) => a), server_time: 0 };
  $("where").textContent = project()?.path || "";
  when("side", [S.state.projects, S.state.runs, S.project, S.runId], drawSide);
  when("meters", [S.state.free_mb >> 6, S.state.need_mb, S.state.plan_usage], drawMeters);
  when("thread", [steady, S.project, S.state.projects.length, S.busy, S.runId], drawThread);
  when("composer", [mode(), S.busy], drawComposer);
  when("rail", [r?.stage, r?.status], drawRail);
  const states = nodeStates();
  when("map", [states, r?.status, r?.fix_round, S.filter], () => drawMap(states));
  drawNow();
}
async function loadState() {
  S.state = await api("state");
  if (!project()) S.project = S.state.projects.find((p) => p.id === +localStorage.project)?.id ?? S.state.projects[0]?.id ?? null;
}
async function refresh() {
  await loadState();
  const id = S.runId;
  if (id) { const run = await api("run/" + id); if (S.runId === id) S.run = run; }
  draw(); await drawPanel();
}
async function loop() {
  try { await refresh(); } catch (e) { if ($("offline").hidden) toast(e.message); }
  setTimeout(loop, document.hidden ? 15000 : S.run?.status === "running" ? 1200 : 4000);
}

$("open").onclick = openProject;
$("composer").onsubmit = (e) => { e.preventDefault(); send(); };
$("text").oninput = size;
$("text").onkeydown = (e) => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); send(); } };
$("text").onpaste = (e) => { if (e.clipboardData.files.length) { e.preventDefault(); addFiles(e.clipboardData.files); } };
$("attach").onclick = () => $("file").click();
$("file").onchange = (e) => { addFiles(e.target.files); e.target.value = ""; };
$("filter").onclick = () => { S.filter = null; setTab("activity"); };
document.querySelectorAll("[role=tab]").forEach((b) => (b.onclick = () => setTab(b.dataset.tab)));
addEventListener("dragover", (e) => { e.preventDefault(); $("composer").classList.add("drop"); });
addEventListener("dragleave", (e) => { if (!e.relatedTarget) $("composer").classList.remove("drop"); });
addEventListener("drop", (e) => { e.preventDefault(); $("composer").classList.remove("drop"); if (!mode().off) addFiles(e.dataTransfer.files); });
loop(); drawEngines().catch(() => {});
