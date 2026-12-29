// Every time an engine was started, and one of them in full.
import { el, agentName, clock, engineName, seconds, words } from "../dom.js";
import { empty, head, link, pill, section, stamp, table } from "../kit.js";
import { demo, get } from "../data.js";
import { doing } from "../floor.js";
import { attemptView, usage } from "./workflows.js";

const cols = [["Work", (r) => el("span", {}, el("b", {}, words(r.stage)), el("small", {}, r.status === "running" ? doing(r) : r.outcome))], ["Agent", (r) => agentName(r.agent)], ["Engine", (r) => engineName(r.engine)], ["State", (r) => pill(r.status)], ["Took", (r) => (r.ended_at ? clock(seconds(r.started_at, r.ended_at)) : "Working"), { num: true, sort: (r) => (r.ended_at ? seconds(r.started_at, r.ended_at) : 1e9) }], ["Tokens", (r) => usage(r.tokens), { sort: (r) => r.tokens.output }], ["Started", (r) => stamp(r.started_at), { sort: (r) => r.started_at }]];
export default {
  every: demo ? 1200 : 2500, load: (_, get) => get("runs"),
  draw: (rows, ctx) => [head("Runs", "One line for each time FORGE started an engine. Every try is kept, also the ones that failed."), rows.length ? table("runs", cols, rows, { onrow: (r) => ctx.go("/runs/" + r.id), search: (r) => `${r.stage} ${r.agent} ${r.run_id} ${r.outcome}`, filters: [["State", (r) => r.status], ["Engine", (r) => r.engine], ["Agent", (r) => r.agent]] }) : empty("No engine has run yet", "The first one starts when you ask for something.")],
  detail: {
    every: demo ? 1000 : 2000, load: async (ctx) => { const r = (await get("runs")).find((x) => x.id === +ctx.args[0]); return { r, log: r && !demo ? await get(`log/${r.id}`).catch(() => null) : null }; },
    key: (d) => [d.r?.status, d.r?.now?.text, d.r?.steps.length, d.log?.length],
    draw({ r, log }) {
      if (!r) return empty("This run is not in the recent list", "Older ones are in their workflow.", link("/runs", "All runs"));
      const now = r.ended_at || new Date(window.forgeNow || Date.now()).toISOString();
      return [head(`${agentName(r.agent)}: ${words(r.stage)}`, r.status === "running" ? doing(r) : r.outcome, link(`/workflows/${r.run_id}${r.task_id ? "?task=" + r.task_id : ""}`, "Open its workflow")), el("div", { class: "twocol" }, el("div", {}, attemptView(r, now)), el("div", {},
        r.steps.length > 0 && section("What it did", el("ul", { class: "log" }, r.steps.map((s) => el("li", { class: s.kind }, el("b", {}, words(s.kind)), " ", s.text)))),
        log?.length > 0 && section("What it did", el("ul", { class: "log" }, log.map((s) => el("li", { class: s.kind }, el("b", {}, words(s.kind)), " ", s.text)))),
        r.pid && r.status === "running" && section("On this PC", el("p", {}, `Process ${r.pid}`, r.timeout_minutes ? `, stopped after ${r.timeout_minutes} minutes` : ""), link("/system", "See the processes"))))];
    },
  },
};
