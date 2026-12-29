// The team: who does what, on which engine, with which tools.
import { el, agentName, engineName, mark, percent, words } from "../dom.js";
import { act, button, code, confirm, empty, facts, head, link, list, pill, section, stamp, table, tabs, toast } from "../kit.js";
import { get, post, demo } from "../data.js";
import { doing } from "../floor.js";
import { usage } from "./workflows.js";

const rate = (a) => (a.attempts ? `${percent(a.accepted / a.attempts)} of ${a.attempts}` : "Not used yet");
const card = (a) => el("a", { class: "card agent" + (a.current ? " busy" : a.enabled ? "" : " off"), href: "#/agents/" + a.id }, el("div", { class: "row" }, el("span", { class: "disc small" }, el("b", {}, mark(a.id))), el("div", {}, el("h3", {}, a.name), el("small", { class: "soft" }, words(a.department))), pill(a.enabled ? a.status : "off", a.current ? "Working" : a.enabled ? "Free" : "Off")), el("p", {}, a.current ? el("span", { class: "mono glow" }, doing(a.current)) : a.purpose), el("small", { class: "soft" }, a.engines.map(engineName).join(", then "), ". Accepted: ", rate(a)));

function editor(a, ctx) {
  const text = el("textarea", { class: "mono", rows: 18, spellcheck: "false", "aria-label": "Agent definition" }), out = el("div", { role: "status" }); text.value = a.yaml;
  const check = async () => { const r = await post(`agent/${a.id}/check`, { yaml: text.value }); out.replaceChildren(r.problems.length ? el("ul", { class: "err" }, r.problems.map((p) => el("li", {}, p))) : el("p", { class: "good" }, "This is valid."), r.diff ? code(r.diff) : ""); return !r.problems.length; };
  return [el("p", { class: "soft" }, "A change makes a new version. Work already started keeps the version it began with."), text, out, el("div", { class: "acts" }, button("Check it", act(check), "second"), button("Save a new version", act(async () => { if (!(await check())) return; confirm({ title: "Save this agent?", target: a.id, operation: "New version", effect: "New work uses it from now on.", label: "Save", run: async () => { await post(`agent/${a.id}/save`, { yaml: text.value }); await ctx.refresh(); toast("Saved"); } }); })))];
}
export default {
  every: demo ? 1000 : 2500, load: (_, get) => get("agents"), key: (rows, ctx) => [rows.map((a) => [a.id, a.status, a.enabled, a.hash, a.attempts, a.current?.now?.text]), ctx.query],
  draw(rows, ctx) {
    const view = ctx.query.view || "cards", sorted = rows.slice().sort((a, b) => !!b.current - !!a.current);
    return [head("Agents", "Each agent is one role with its own rules. FORGE picks one for a task by what the task needs."), el("div", { class: "chips-nav" }, [["cards", "Cards"], ["table", "Table"]].map(([id, label]) => el("a", { href: "#/agents?view=" + id, "aria-current": id === view ? "true" : null }, label))),
      !rows.length ? empty("No agents found", "The agent definition files are missing or broken.") : view === "cards" ? el("div", { class: "grid" }, sorted.map(card)) : table("agents", [["Agent", (a) => link("/agents/" + a.id, a.name)], ["Department", (a) => words(a.department)], ["State", (a) => pill(a.status, a.current ? "Working" : "Free")], ["Engines, best first", (a) => a.engines.map(engineName).join(", ")], ["Can do", (a) => a.capabilities.join(", ")], ["Tries", (a) => a.attempts, { num: true }], ["Accepted", (a) => (a.attempts ? percent(a.accepted / a.attempts) : "Not used yet"), { num: true }]], rows, { onrow: (a) => ctx.go("/agents/" + a.id), search: (a) => `${a.id} ${a.name} ${a.capabilities.join(" ")}`, filters: [["Department", (a) => a.department]] })];
  },
  detail: {
    every: demo ? 1500 : 4000, load: async (ctx) => { const [agents, runs] = await Promise.all([get("agents"), get("runs")]); return { a: agents.find((x) => x.id === ctx.args[0]), runs: runs.filter((r) => r.agent === ctx.args[0]) }; }, key: (d) => [d.a?.hash, d.a?.enabled, d.a?.status, d.a?.current?.now?.text, d.runs.map((r) => [r.id, r.status])],
    draw({ a, runs }, ctx) {
      if (!a) return empty("There is no such agent", "", link("/agents", "All agents"));
      const flip = act(async () => { await post(`agent/${a.id}/${a.enabled ? "disable" : "enable"}`); await ctx.refresh(); }, a.enabled ? "Switched off. Work already started goes on." : "Switched on");
      return [head(a.name, a.purpose, button(a.enabled ? "Switch off" : "Switch on", flip, "second")), a.current && el("p", { class: "note hot" }, doing(a.current), " ", link("/workflows/" + a.current.run_id, "Watch it work")), tabs("agent", [
        ["overview", "Overview", () => facts([["State", pill(a.enabled ? a.status : "off", a.current ? "Working" : a.enabled ? "Free" : "Off")], ["Department", words(a.department)], ["Engines, best first", a.engines.map(engineName).join(", ")], ["Model profile", a.profile], ["Accepted", rate(a)], ["Version", a.version], ["Id", el("code", {}, a.id)]])],
        ["can", "What it can do", () => [section("Capabilities", el("ul", { class: "tags" }, a.capabilities.map((c) => el("li", {}, link("/capabilities?find=" + encodeURIComponent(c), c))))), section("Skills", facts([["Always sent", list(a.required_skills)], ["Sent when they fit", list(a.skills)]]))]],
        ["may", "What it may touch", () => facts([["Files", a.writes ? (a.write_paths.length ? list(a.write_paths) : words(a.writes)) : "Reads only"], ["Shell", "None. FORGE runs checks itself."], ["Tools", list(a.tools, "None")], ["Asks you first", "For anything others can see or that is hard to undo"]])],
        ["limits", "Limits", () => facts([["Time per try", a.timeout_minutes && `${a.timeout_minutes} minutes`], ["Tries per task", a.max_attempts]])],
        ["runs", `Runs (${runs.length})`, () => table("agent-runs", [["Started", (r) => stamp(r.started_at), { sort: (r) => r.started_at }], ["Work", (r) => words(r.stage)], ["Engine", (r) => engineName(r.engine)], ["Result", (r) => pill(r.status)], ["Tokens", (r) => usage(r.tokens)]], runs, { onrow: (r) => ctx.go("/runs/" + r.id), none: `${agentName(a.id)} has not worked yet.` })],
        ["edit", "Edit", () => editor(a, ctx)],
      ])];
    },
  },
};
