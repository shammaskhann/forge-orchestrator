// Every task as lanes, and one task as a page with each try kept.
import { el, agentName, words } from "../dom.js";
import { empty, facts, head, link, list, pill, section, table } from "../kit.js";
import { demo } from "../data.js";
import { attemptView, callRow, callPanel, timeline } from "./workflows.js";

const LANES = [["Waiting", ["pending", "paused"]], ["Ready", ["ready", "queued", "leased"]], ["Working", ["running", "validating", "retry_wait"]], ["Needs you", ["waiting_approval", "waiting"]], ["Stopped", ["blocked", "failed", "cancelled", "skipped"]], ["Done", ["succeeded"]]];
const card = (t) => el("a", { class: "tile", href: `#/tasks/${t.run_id}/${t.id}`, "data-key": "t" + t.id }, el("b", {}, t.title), el("span", { class: "soft" }, agentName(t.agent)), t.reason && el("small", { class: /fail|block/.test(t.status) ? "err" : "soft" }, t.reason), el("span", { class: "row" }, pill(t.status), t.attempts > 1 && el("small", {}, `${t.attempts} tries`)));

export default {
  every: demo ? 1500 : 3000, load: (_, get) => get("tasks"),
  draw(tasks, ctx) {
    if (!tasks.length) return [head("Tasks"), empty("No tasks yet", "FORGE makes tasks when it plans a request.")];
    const view = ctx.query.view || "board", runs = [...new Set(tasks.map((t) => t.run_id))];
    return [head("Tasks", runs.length > 1 ? "The tasks of your recent workflows." : "The tasks of the current workflow."),
      el("div", { class: "chips-nav" }, [["board", "Board"], ["list", "List"]].map(([id, label]) => el("a", { href: "#/tasks?view=" + id, "aria-current": id === view ? "true" : null }, label))),
      view === "board" ? el("div", { class: "board" }, LANES.map(([name, states]) => { const mine = tasks.filter((t) => states.includes(t.status)); return el("section", { class: "lane-col" + (mine.length ? "" : " none") }, el("h2", {}, name, " ", el("span", { class: "soft" }, String(mine.length))), mine.slice(0, 40).map(card), mine.length > 40 && el("p", { class: "soft" }, `${mine.length - 40} more in the list`)); }))
        : table("tasks", [["Task", (t) => link(`/tasks/${t.run_id}/${t.id}`, t.title)], ["Agent", (t) => agentName(t.agent)], ["State", (t) => pill(t.status)], ["Why", (t) => t.reason], ["Risk", (t) => words(t.risk)], ["Tries", (t) => t.attempts, { num: true }], ["Workflow", (t) => link("/workflows/" + t.run_id, t.run_id)]], tasks, { search: (t) => `${t.title} ${t.key} ${t.reason}`, filters: [["State", (t) => t.status], ["Agent", (t) => t.agent], ["Workflow", (t) => t.run_id]] })];
  },
  detail: {
    every: demo ? 1200 : 2500, load: (ctx, get) => get("workflow/" + encodeURIComponent(ctx.args[0])), key: (f, ctx) => [f.tasks.find((t) => t.id === +ctx.args[1]), f.attempts.filter((a) => a.task_id === +ctx.args[1]), f.calls.length, f.events.length],
    draw(flow, ctx) {
      const t = flow.tasks.find((x) => x.id === +ctx.args[1]); if (!t) return empty("This task is not in the plan any more", "A new version of the plan replaced it.", link("/workflows/" + ctx.args[0], "Open the workflow"));
      const mine = (rows) => rows.filter((r) => r.task_id === t.id), tries = mine(flow.attempts), calls = mine(flow.calls), gates = mine(flow.gates), name = (k) => flow.tasks.find((x) => x.key === k);
      return [head(t.title, t.description, link(`/workflows/${flow.card.id}?task=${t.id}`, "Show in the workflow")), el("div", { class: "twocol" }, el("div", {},
        t.reason && el("p", { class: "note" }, t.reason), section("Tries", tries.length ? tries.map((a) => attemptView(a, flow.server_time)).reverse() : el("p", { class: "soft" }, "Not started yet.")),
        calls.length > 0 && section("Tool calls", table("task-page-calls", callRow, calls, { onrow: callPanel })), section("What happened", timeline(mine(flow.events)))),
        el("div", {}, facts([["State", pill(t.status)], ["Agent", t.agent ? link("/agents/" + t.agent, agentName(t.agent)) : "FORGE"], ["Why this agent", t.agent_reason], ["Done when", t.acceptance.length ? el("ul", { class: "plain" }, t.acceptance.map((x) => el("li", {}, x))) : null], ["Comes after", t.depends_on.length ? t.depends_on.map((d) => { const x = name(d.task); return el("div", {}, x ? link(`/tasks/${t.run_id}/${x.id}`, x.title) : d.task); }) : "Nothing"], ["Needs", t.capabilities.length ? list(t.capabilities) : null], ["May change", t.files.length ? list(t.files.map((f) => el("code", {}, f))) : null], ["Risk", words(t.risk)], ["Tries allowed", t.max_attempts], ["Workflow", link("/workflows/" + t.run_id, flow.card.title)]]),
          gates.length > 0 && section("Checks", el("ul", { class: "gates" }, gates.map((g) => el("li", {}, pill(g.passed == null ? "pending" : g.passed ? "passed" : "failed", g.passed == null ? "Not decided" : g.passed ? "Passed" : "Failed"), " ", g.name, g.detail && el("small", {}, g.detail), g.evidence && el("small", {}, el("code", {}, g.evidence)))))))) ];
    },
  },
};
