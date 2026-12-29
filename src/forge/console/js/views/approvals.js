// What waits for the user, with exactly what would happen, and what was decided before.
import { el, agentName, day } from "../dom.js";
import { button, code, confirm, empty, head, facts, link, pill, risk, section, stamp, table, toast } from "../kit.js";
import { post } from "../data.js";

const WHAT = { plan: "Start building this plan", questions: "Answer the plan's questions", delivery: "Accept the finished work", task: "Let this task go on", budget: "Allow more work", tool: "Call this tool once" };
export default {
  every: 2000, load: (_, get) => get("approvals"),
  draw(rows, ctx) {
    const open = rows.filter((a) => a.status === "pending"), past = rows.filter((a) => a.status !== "pending").sort((a, b) => (a.decided_at || a.created_at) < (b.decided_at || b.created_at) ? 1 : -1);
    const decide = (a, yes) => confirm({ title: yes ? (a.kind === "tool" ? "Allow this one call?" : "Approve this?") : "Refuse this?", target: a.target, operation: a.title, riskClass: a.risk, effect: yes ? (a.kind === "tool" ? "FORGE makes exactly this call, once. It is not a standing permission." : "FORGE goes on with this workflow.") : "Nothing is done. The agent is told no.", preview: a.preview, confirm: yes ? a.confirm : "", label: yes ? "Approve once" : "Refuse", field: yes ? "Note (optional)" : "Why not? The agent reads this.", run: async (comment, typed) => { await post(`approval/${encodeURIComponent(a.id)}/${yes ? "approve" : "reject"}`, { comment, confirm: typed }); await ctx.refresh(); toast(yes ? "Approved" : "Refused"); } });
    const card = (a) => el("article", { class: "card ask" + (ctx.query.id === a.id ? " picked" : "") }, el("h3", {}, a.title), facts([["What", WHAT[a.kind] || a.kind], ["Target", a.target && el("code", {}, a.target)], ["Can do", risk(a.risk)], ["Asked by", a.agent ? link("/agents/" + a.agent, agentName(a.agent)) : "FORGE"], ["Why", a.reason], ["Workflow", a.run_id && link(`/workflows/${a.run_id}${a.task_id ? "?task=" + a.task_id : ""}`, a.project || a.run_id)], ["Asked", stamp(a.created_at)], ["Ends", a.expires_at && day(a.expires_at)]]), a.preview != null && [el("p", { class: "soft" }, "This is what would be sent:"), code(a.preview)],
      el("div", { class: "acts" }, a.kind === "tool" || a.kind === "task" || a.kind === "budget" ? [button("Approve once", () => decide(a, true)), button("Refuse", () => decide(a, false), "second")] : button("Read and decide", () => ctx.go("/workflows/" + a.run_id))));
    return [head("Approvals", "FORGE stops here until you decide. Nothing is approved by waiting."), open.length ? el("div", { class: "asks" }, open.map(card)) : empty("Nothing waits for you", "Plans, deliveries and tool calls that change something outside show up here."),
      section("Decided before", table("approvals", [["Request", (a) => a.title], ["Target", (a) => el("span", { class: "mono" }, a.target)], ["Can do", (a) => risk(a.risk)], ["Decision", (a) => pill(a.status)], ["Your note", (a) => a.comment], ["Workflow", (a) => a.run_id && link("/workflows/" + a.run_id, a.run_id)], ["When", (a) => stamp(a.decided_at || a.created_at), { sort: (a) => a.decided_at || a.created_at }]], past, { none: "No decisions yet.", search: (a) => `${a.title} ${a.target}`, filters: [["Decision", (a) => a.status], ["Kind", (a) => a.kind]] }))];
  },
};
