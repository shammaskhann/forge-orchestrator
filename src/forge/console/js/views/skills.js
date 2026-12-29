// Skills agents are given, and the capabilities that match tasks to agents.
import { el, agentName, count, markdown, words } from "../dom.js";
import { button, drawer, empty, facts, head, link, list, pill, section, table } from "../kit.js";

const show = (s) => drawer(s.id, [pill(s.enabled ? "ok" : "off", s.enabled ? "On" : "Off"), s.policy && el("span", {}, "Always sent")], el("p", {}, s.description), facts([["Version", s.version], ["Belongs to", words(s.scope)], ["Replaces", s.overrides], ["Gives", s.capabilities.length ? list(s.capabilities) : null], ["Needs", s.dependencies.length ? list(s.dependencies) : null], ["For", s.stacks.length ? list(s.stacks) : "Any project"], ["Tags", s.tags.length ? list(s.tags) : null], ["Sent", `${count(s.used)} times`], ["Used by", s.used_by.length ? list(s.used_by.map(agentName)) : null], ["Fingerprint", el("code", {}, s.hash.slice(0, 16))]]), section("What it says", el("div", { class: "prose" }, markdown(s.text))));
const skills = {
  every: 15000, load: (_, get) => get("skills"),
  draw(rows, ctx) {
    const one = rows.find((s) => s.id === ctx.args[0]); if (one) setTimeout(() => show(one));
    return [head("Skills", "Written know-how that FORGE adds to an agent's instructions when the task needs it. The nearest one wins: project, then department, then global."), rows.length ? table("skills", [["Skill", (s) => el("span", {}, el("b", {}, s.id), el("small", {}, s.description))], ["Belongs to", (s) => words(s.scope)], ["Version", (s) => s.version], ["Gives", (s) => el("span", { class: "soft" }, s.capabilities.join(", "))], ["Always sent", (s) => (s.policy ? "Yes" : "")], ["State", (s) => pill(s.enabled ? "ok" : "off", s.enabled ? "On" : "Off")], ["Sent", (s) => s.used, { num: true }]], rows, { onrow: show, search: (s) => `${s.id} ${s.description} ${s.tags.join(" ")}`, filters: [["Belongs to", (s) => s.scope]] }) : empty("No skills found", "Skill files live in the config folder and in each project.")];
  },
};
const capabilities = {
  every: 30000, load: (_, get) => get("capabilities"), key: (rows, ctx) => [rows, ctx.query],
  draw(rows, ctx) {
    const show = (c) => drawer(c.id, null, el("p", {}, c.description), section("Agents that can take it", c.agents.length ? el("ul", { class: "plain" }, c.agents.map((a) => el("li", {}, link("/agents/" + a.id, agentName(a.id)), " ", el("span", { class: "soft" }, a.why)))) : el("p", { class: "soft" }, "None. A task that needs this would stop and tell you.")), facts([["Close enough", c.compatible.length ? list(c.compatible) : null], ["Skills", c.skills.length ? list(c.skills) : null]]));
    const want = rows.find((c) => c.id === ctx.query.find); if (want) setTimeout(() => show(want));
    return [head("Capabilities", "The words that tie a task to an agent. A task names what it needs; FORGE picks an agent that offers it.", button("See the agents", () => ctx.go("/agents"), "second")), table("caps", [["Capability", (c) => el("span", {}, el("b", {}, c.id), el("small", {}, c.description))], ["Agents", (c) => c.agents.map((a) => agentName(a.id)).join(", ") || el("span", { class: "err" }, "Nobody")], ["Skills", (c) => el("span", { class: "soft" }, c.skills.join(", "))]], rows, { onrow: show, search: (c) => `${c.id} ${c.description}`, filters: [["Area", (c) => c.id.split(".")[0]]] })];
  },
};
export default { skills, capabilities };
