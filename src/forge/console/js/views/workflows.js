// Every workflow, and one workflow as a live floor with its conversation and evidence.
import { el, when, agentName, engineName, clock, seconds, count, day, percent, words } from "../dom.js";
import { act, button, code, diff, drawer, empty, facts, head, icon, link, list, pill, risk, section, stamp, table, tabs } from "../kit.js";
import { get, post, demo } from "../data.js";
import { createFloor, model, doing } from "../floor.js";
import { createStrip } from "../strip.js";
import { at as stateAt } from "../replay.js";
import { talk } from "../talk.js";
import { headline } from "./overview.js";

const took = (a, now) => clock(seconds(a.started_at, a.ended_at || now));
const usage = (t) => (t.input == null && t.output == null ? "Not reported" : `${count(t.input)} in, ${count(t.output)} out${t.source === "estimated" ? " (estimated)" : ""}`);
const SOURCE = { provider: "reported by the provider", cli_report: "reported by the engine", estimated: "an estimate", unavailable: "not reported" };

/* ---- list ---- */
const SAVED = [["", "All"], ["active", "Active"], ["waiting", "Needs you"], ["blocked", "Failed"], ["delivered", "Delivered"]];
const LIVE = ["running", "waiting", "paused", "draft", "ready"];
const listing = {
  every: 4000, load: (_, get) => get("workflows"),
  draw(rows, ctx) {
    const want = ctx.query.status || "", fits = (w) => !want || (want === "active" ? LIVE.includes(w.status) : want === "blocked" ? ["blocked", "failed", "interrupted"].includes(w.status) : w.status === want), shown = rows.filter(fits);
    return [head("Workflows", "One workflow is one request, from your words to the delivery.", button("New request", () => ctx.go("/overview?new=1"))),
      el("div", { class: "chips-nav", role: "group", "aria-label": "Saved views" }, SAVED.map(([id, label]) => el("a", { href: "#/workflows" + (id ? "?status=" + id : ""), "aria-current": id === want ? "true" : null }, label))),
      rows.length ? table("workflows", [["Request", (w) => el("a", { href: "#/workflows/" + w.id }, w.title)], ["Project", (w) => w.project], ["State", (w) => pill(w.status)], ["Now", (w) => w.current || words(w.stage)], ["Progress", (w) => (w.total ? el("span", { class: "bar", title: `${w.done} of ${w.total} tasks` }, el("i", { style: { width: `${(100 * w.done) / w.total}%` } }), el("small", {}, `${w.done}/${w.total}`)) : "Not planned yet"), { sort: (w) => (w.total ? w.done / w.total : -1) }], ["Agents", (w) => el("span", { class: "soft" }, w.agents.map(agentName).join(", "))], ["Took", (w) => clock(seconds(w.created_at, w.updated_at)), { num: true, sort: (w) => seconds(w.created_at, w.updated_at) }], ["Started", (w) => stamp(w.created_at), { sort: (w) => w.created_at }]],
        shown, { onrow: (w) => ctx.go("/workflows/" + w.id), search: (w) => `${w.id} ${w.title} ${w.project}`, filters: [["Project", (w) => w.project], ["Template", (w) => w.template]], none: "No workflow is in this state." }) : empty("No workflows yet", "Say what you want built and FORGE plans it with you.", button("New request", () => ctx.go("/overview?new=1")))];
  },
};

/* ---- one attempt and one task, in the side panel ---- */
export function attemptView(a, now) {
  const skill = (s) => el("li", {}, el("b", {}, s.id), " ", el("span", { class: "soft" }, s.why)), c = a.context;
  return el("details", { class: "try", open: a.status !== "succeeded" }, el("summary", {}, pill(a.status, a.status === "succeeded" ? "Accepted" : a.status === "running" ? "Working" : "Not accepted"), el("span", {}, `${engineName(a.engine)}, ${took(a, now)}`)),
    a.now && a.status === "running" && el("p", {}, doing(a)), a.error && el("p", { class: "err" }, a.error), a.next && el("p", {}, a.next),
    facts([["Result", a.outcome], ["Model", a.model], ["Tokens", usage(a.tokens)], ["Counted by", SOURCE[a.tokens.source] || a.tokens.source], ["Memory at most", a.peak_mb && `${a.peak_mb} MB`], ["Started", day(a.started_at)], ["Exit code", a.exit_code], ["Files changed", a.files.length ? list(a.files.map((f) => el("code", {}, f))) : null]]),
    a.gates.length > 0 && el("ul", { class: "gates" }, a.gates.map((g) => el("li", {}, pill(g.passed == null ? "pending" : g.passed ? "passed" : "failed", g.passed == null ? "Not decided" : g.passed ? "Passed" : "Failed"), " ", g.name, g.detail && el("small", {}, g.detail)))),
    c && el("details", {}, el("summary", {}, `What it was sent${c.tokens ? `, about ${count(c.tokens)} tokens` : ""}`), el("ul", { class: "plain" }, c.skills.map(skill), c.files.map((f) => el("li", {}, el("code", {}, f.id), " ", el("span", { class: "soft" }, f.why)))), c.left_out.length ? [el("b", {}, "Left out"), el("ul", { class: "plain" }, c.left_out.map(skill))] : null),
    el("p", {}, link("/runs/" + a.id, "Open this run")));
}
export const callRow = [["Tool", (c) => el("span", {}, el("b", {}, c.operation), el("small", {}, c.integration_id))], ["Target", (c) => el("span", { class: "mono" }, c.target)], ["Can do", (c) => risk(c.risk)], ["Answer", (c) => pill(c.decision === "allowed" ? c.status : c.decision)], ["Took", (c) => (c.latency_ms == null ? "" : c.latency_ms < 1000 ? `${c.latency_ms} ms` : clock(c.latency_ms / 1000)), { num: true, sort: (c) => c.latency_ms }], ["When", (c) => stamp(c.at), { sort: (c) => c.at }]];
export const callPanel = (c) => drawer(c.operation, [pill(c.decision === "allowed" ? c.status : c.decision), risk(c.risk)], c.reason && el("p", {}, c.reason), c.error && el("p", { class: "err" }, c.error), facts([["Integration", link("/integrations/" + c.integration_id, c.integration_id)], ["Target", el("code", {}, c.target || "none")], ["Asked by", c.actor === "agent" ? agentName(c.agent_id) : c.actor === "user" ? "You" : "FORGE"], ["Workflow", c.run_id && link(`/workflows/${c.run_id}${c.task_id ? "?task=" + c.task_id : ""}`, c.run_id)], ["When", day(c.at)], ["Took", c.latency_ms != null && `${count(c.latency_ms)} ms`], ["Tries", c.attempts], ["Approval", c.approval_id && link("/approvals?id=tool:" + c.approval_id, `Number ${c.approval_id}`)], ["Service's own id", c.provider_request_id], ["Correlation", el("code", {}, c.correlation_id)], ["Full output", c.artifact && el("code", {}, c.artifact)]]), section("What was sent, with secrets hidden", code(c.arguments ?? {})));

function taskPanel(flow, t, now) {
  const tries = flow.attempts.filter((a) => a.task_id === t.id), calls = flow.calls.filter((c) => c.task_id === t.id), gates = flow.gates.filter((g) => g.task_id === t.id);
  drawer(t.title, [pill(t.status), el("span", {}, agentName(t.agent))], t.reason && el("p", { class: t.status === "failed" || t.status === "blocked" ? "err" : "" }, t.reason), t.description && el("p", {}, t.description), t.summary && el("p", {}, t.summary),
    flow.can.includes("retry:" + t.key) && el("div", { class: "acts" }, button("Try this task again", act(() => post(`run/${flow.card.id}/retry`, { task: t.key }), "It starts again"))),
    facts([["Done when", t.acceptance.length ? el("ul", { class: "plain" }, t.acceptance.map((x) => el("li", {}, x))) : null], ["Why this agent", t.agent_reason], ["Needs", t.capabilities.length ? list(t.capabilities) : null], ["Comes after", t.depends_on.length ? list(t.depends_on.map((d) => `${flow.tasks.find((x) => x.key === d.task)?.title || d.task}${d.condition === "finished" ? ", however it ends" : ""}`)) : "Nothing"], ["May change", t.files.length ? list(t.files.map((f) => el("code", {}, f))) : null], ["Risk", words(t.risk)], ["Weight on this PC", words(t.resource)], ["Tries allowed", t.max_attempts], ["Time limit", t.timeout_minutes && `${t.timeout_minutes} minutes`], ["In the plan since", t.revision ? `version ${t.revision}` : null], ["Id", el("code", {}, t.key)]]),
    gates.length > 0 && section("Checks", el("ul", { class: "gates" }, gates.map((g) => el("li", {}, pill(g.passed == null ? "pending" : g.passed ? "passed" : "failed", g.passed == null ? "Not decided" : g.passed ? "Passed" : "Failed"), " ", g.name, g.detail && el("small", {}, g.detail), g.evidence && el("small", {}, "Evidence: ", el("code", {}, g.evidence)))))),
    section("Tries", tries.length ? tries.map((a) => attemptView(a, now)).reverse() : el("p", { class: "soft" }, t.agent ? "Not started yet." : "FORGE does this itself; no agent is used.")), calls.length > 0 && section("Tool calls", table("task-calls", callRow, calls, { onrow: callPanel })), section(null, link("/tasks/" + flow.card.id + "/" + t.id, "Open as a page")));
}
function planPanel(flow, n, now) { const tries = flow.attempts.filter((a) => a.task_id == null); drawer(n.title, [pill(n.status), agentName(n.agent)], el("p", {}, "The lead reads the project and turns your request into tasks. Nothing is built before you approve them."), section("Tries", tries.map((a) => attemptView(a, now)).reverse())); }

/* ---- what happened, in order ---- */
const EVENT = { workflow_started: "Started", workflow_resumed: "Resumed", workflow_completed: "Delivered", workflow_waiting: "Waiting for you", workflow_paused: "Paused", workflow_blocked: "Stopped", workflow_cancelled: "Cancelled", workflow_failed: "FORGE hit an error", task_created: "Planned", task_ready: "Ready", task_dispatched: "Next in line", run_started: "Started", run_finished: "Finished, now being checked", task_succeeded: "Accepted", task_failed: "Failed", task_blocked: "Cannot start", task_cancelled: "Cancelled", task_skipped: "Replaced", retry_scheduled: "Will try again", approval_requested: "Asked you", approval_decided: "You decided", gate_passed: "Check passed", gate_failed: "Check failed", gate_undecided: "Check not decided", graph_revised: "Plan changed" };
export const eventName = (e) => EVENT[e.type] || words(e.type);
const eventTone = (e) => (/failed|blocked|cancelled/.test(e.type) ? "bad" : /approval_requested|waiting/.test(e.type) ? "ask" : /succeeded|passed|completed|decided/.test(e.type) ? "good" : /run_started/.test(e.type) ? "hot" : /retry|revised/.test(e.type) ? "warn" : "idle");
export const timeline = (events, name) => el("ol", { class: "timeline" }, events.map((e) => el("li", { class: "t-" + eventTone(e) }, el("time", { datetime: e.at }, new Date(e.at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" })), el("i", { "aria-hidden": "true" }), el("div", {}, el("b", {}, eventName(e)), " ", name?.(e) || e.message, e.actor === "user" && el("small", {}, "by you"), e.data.reason && el("small", {}, String(e.data.reason)), e.data.files && el("small", {}, `${e.data.files} files`)))));

function versions(revisions) {
  if (!revisions.length) return empty("No plan yet", "Each version of the plan is kept here.");
  return el("div", { class: "versions" }, revisions.map((r, i) => {
    const old = new Map((revisions[i - 1]?.tasks || []).map((t) => [t.key, t])), now = new Set(r.tasks.map((t) => t.key)), gone = [...old.values()].filter((t) => !now.has(t.key));
    return el("article", { class: "card" }, el("h3", {}, `Version ${r.revision}`), el("p", {}, r.reason), el("p", { class: "soft" }, r.approved_at ? `Approved ${day(r.approved_at)}` : "Not approved", ` · by ${agentName(r.author)}`), el("ul", { class: "plain" }, r.tasks.map((t) => { const o = old.get(t.key), was = i && o && JSON.stringify(o.depends_on) !== JSON.stringify(t.depends_on), mark = !i ? "" : !o ? "New" : was ? "Order changed" : ""; return el("li", { class: mark ? "changed" : "" }, t.title, mark && el("em", {}, mark)); }), gone.map((t) => el("li", { class: "gone" }, t.title, el("em", {}, "Removed")))));
  }).reverse());
}
function usageTab(flow) {
  const by = {}; for (const a of flow.attempts) { const b = (by[a.engine] ||= { id: a.engine, n: 0, ok: 0, input: null, output: null, hidden: 0, sec: 0 }); b.n++; b.ok += a.status === "succeeded"; b.sec += seconds(a.started_at, a.ended_at || flow.server_time); if (a.tokens.input == null) b.hidden += a.status !== "running"; else { b.input = (b.input || 0) + a.tokens.input; b.output = (b.output || 0) + (a.tokens.output || 0); } }
  return Object.keys(by).length ? [table("usage", [["Engine", (b) => engineName(b.id)], ["Tries", (b) => b.n, { num: true }], ["Accepted", (b) => percent(b.ok / b.n), { num: true }], ["Tokens in", (b) => count(b.input), { num: true, sort: (b) => b.input }], ["Tokens out", (b) => count(b.output), { num: true, sort: (b) => b.output }], ["Did not report", (b) => b.hidden, { num: true }], ["Time", (b) => clock(b.sec), { num: true, sort: (b) => b.sec }]], Object.values(by)), el("p", { class: "soft" }, "Counts are the engines' own. A try that reported nothing is left out, not counted as zero.")] : empty("No agent has run yet");
}

/* ---- one workflow ---- */
const detail = {
  every: demo ? 600 : 1400, typing: true,
  async load(ctx, get) { const [flow, integrations] = await Promise.all([get("workflow/" + encodeURIComponent(ctx.args[0])), get("integrations")]); return { flow, integrations }; },
  mount(box, ctx) {
    let full = null, flow = null, integrations = [], changes = { key: "", text: null }, picked = null; const chat = talk(ctx), title = el("h1"), line = el("p", { "aria-live": "polite" }), meta = el("div", { class: "meta" }), acts = el("div", { class: "acts" });
    const floor = createFloor({ onpick: (n) => pick(n) }), strip = createStrip({ onseek: () => show() }), past = el("p", { class: "pastbar", hidden: true }), below = el("div", { class: "below" }), notice = el("p", { class: "stalebar", hidden: true });
    box.append(el("div", { class: "stage" }, el("header", { class: "saybar" }, el("div", { class: "say" }, title, line), el("div", { class: "right" }, meta, acts)), notice, past, floor.root, strip.root), chat.root, below);
    const now = () => flow.server_time, nameOf = (e) => (e.task_id ? flow.tasks.find((t) => t.id === e.task_id)?.title : null);
    function pick(n) {
      if (n.type === "gate") { if (n.state === "ask" || n.approval) { floor.pick(n.key); return chat.root.scrollIntoView({ block: "nearest", behavior: "smooth" }) || chat.root.querySelector(".card.ask button")?.focus(); } return drawer(n.title, null, el("p", {}, "This opens when the work before it is ready for you.")); }
      if (n.key === "@you") return drawer("Your request", null, el("p", { class: "pre" }, flow.card.request)); if (n.key === "@end") return drawer(n.title, null, el("p", {}, flow.card.status === "delivered" ? "You accepted this work." : "The work gets here when you accept it."));
      picked = n.id || "plan"; floor.pick(n.key); n.task ? taskPanel(flow, n.task, now()) : planPanel(flow, n, now());
    }
    const open = (id) => { const t = flow.tasks.find((x) => x.id === +id); if (t) pick(model(flow).byKey[t.key]); };
    const loadChanges = async () => { const key = `${full.card.id}${full.card.done}${full.card.status}`; if (changes.key !== key) { changes = { key, text: changes.text }; changes.text = (await get(`run/${full.card.id}/diff`).catch((e) => { if (demo) return get("diff"); throw e; })).diff; } return changes.text; };
    function drawTabs() {
      when(below, [flow.card.id, flow.card.status, flow.tasks, flow.attempts.map((a) => [a.id, a.status]), flow.events.length, flow.calls.map((c) => [c.id, c.status]), flow.gates.length, flow.artifacts.length, flow.revisions.length], () => tabs("workflow", [
        ["tasks", `Tasks (${flow.tasks.length})`, () => table("wf-tasks", [["Task", (t) => t.title], ["Agent", (t) => agentName(t.agent)], ["State", (t) => pill(t.status)], ["After", (t) => el("span", { class: "soft" }, t.depends_on.map((d) => flow.tasks.find((x) => x.key === d.task)?.title || d.task).join(", ") || "The plan")], ["Tries", (t) => t.attempts, { num: true }]], flow.tasks, { onrow: (t) => open(t.id), none: "The plan's tasks appear here." })],
        ["events", "What happened", () => (flow.events.length ? timeline(flow.events.slice(-250).reverse(), nameOf) : empty("Nothing yet"))],
        ["changes", "Changes", () => { const n = el("div", {}, el("p", { class: "soft pad" }, "Loading")); loadChanges().then((t) => n.replaceChildren(diff(t)), (e) => n.replaceChildren(el("p", { class: "err" }, e.message))); return n; }],
        ["evidence", "Evidence", () => [flow.gates.length ? el("ul", { class: "gates wide" }, flow.gates.map((g) => el("li", {}, pill(g.passed == null ? "pending" : g.passed ? "passed" : "failed", g.passed == null ? "Not decided" : g.passed ? "Passed" : "Failed"), el("b", {}, g.name), el("span", {}, g.detail), g.evidence && el("code", {}, g.evidence)))) : empty("No check has run yet", "Every pass and fail is listed here with its proof."), flow.artifacts.length ? section("Files FORGE kept", table("wf-files", [["Name", (a) => el("code", {}, a.name)], ["Kind", (a) => words(a.kind)], ["Task", (a) => flow.tasks.find((t) => t.id === a.task_id)?.title || ""], ["When", (a) => stamp(a.created_at)]], flow.artifacts)) : null]],
        ["calls", `Tool calls (${flow.calls.length})`, () => table("wf-calls", callRow, flow.calls.slice().reverse(), { onrow: callPanel, none: "No tool has been called in this workflow." })],
        ["usage", "Usage", () => usageTab(flow)], ["versions", "Plan versions", () => versions(flow.revisions)],
      ]));
    }
    function show() {
      flow = strip.at == null ? full : stateAt(full, strip.at); const back = strip.at != null, [a, b] = headline(flow);
      title.textContent = a; line.textContent = b; past.hidden = !back; past.textContent = `You are looking at ${day(flow.server_time)}. Nothing here can be changed.`; notice.hidden = !full.partial; notice.textContent = full.partial || "";
      when(meta, [flow.card.status, flow.card.done, flow.card.total, flow.card.attempts, flow.card.revision, flow.card.project], () => [pill(flow.card.status), link("/projects/" + flow.card.project_id, flow.card.project), el("span", {}, flow.card.total ? `${flow.card.done} of ${flow.card.total} tasks` : "Not planned yet"), flow.card.retries ? el("span", {}, `${flow.card.retries} tried again`) : null]);
      const may = back ? [] : full.can, run = (action, done) => act(async () => { await post(`run/${full.card.id}/${action}`); await ctx.refresh(); }, done);
      when(acts, [may], () => [may.includes("pause") && el("button", { type: "button", class: "second", onclick: run("pause", "FORGE pauses after the current step") }, icon("pause", 15), "Pause"), may.includes("resume") && el("button", { type: "button", onclick: run("resume", "Resumed") }, icon("play", 15), "Resume"), may.includes("cancel") && button("Cancel", chat.cancel, "second")]);
      floor.update(flow, integrations); drawTabs(); chat.update(flow, back);
      const n = picked && document.querySelector("#drawer:not([hidden])") && (picked === "plan" ? model(flow).byKey["@plan"] : flow.tasks.find((t) => t.id === picked)); if (!n) { if (picked) { picked = null; floor.pick(null); } } else { const key = JSON.stringify([n.status, flow.attempts.filter((x) => (x.task_id || "plan") === picked).map((x) => [x.id, x.status, x.now?.text])]); if (show.key !== picked + key) { show.key = picked + key; const y = document.querySelector("#drawer .body")?.scrollTop; picked === "plan" ? planPanel(flow, n, now()) : taskPanel(flow, n, now()); const d = document.querySelector("#drawer .body"); if (d) d.scrollTop = y; } }
    }
    let first = true;
    return { update(d) { full = d.flow; integrations = d.integrations; document.title = `${full.card.title} · FORGE`; strip.update(full); show(); if (first && ctx.query.task) open(ctx.query.task); first = false; }, destroy() { floor.destroy(); strip.destroy(); } };
  },
  navigate() {},
};

listing.detail = detail;
export default listing;
export { usage, took, SOURCE };
