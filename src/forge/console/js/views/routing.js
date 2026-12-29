// Who would get which work, and why the others would not.
import { el, agentName, count, engineName, words } from "../dom.js";
import { act, button, empty, facts, head, pill, section, table } from "../kit.js";
import { post } from "../data.js";

const line = (c, chosen) => el("li", { class: c.id === chosen ? "won" : "" }, pill(c.id === chosen ? "ok" : c.eligible ? "idle" : "off", c.id === chosen ? "Chosen" : c.eligible ? "Could do it" : "Left out"), el("b", {}, engineName(c.id)), c.model && el("code", {}, c.model), el("span", { class: "soft" }, c.reason));
function preview() {
  const tick = (label, name) => el("label", { class: "tick" }, el("input", { type: "checkbox", name }), label), size = el("input", { type: "number", min: 0, step: 1000, placeholder: "Not known", "aria-label": "Tokens to read" }), pin = el("input", { type: "text", placeholder: "Let FORGE choose", "aria-label": "Always use" }), work = el("select", { "aria-label": "Kind of work" }, ["planning", "coding", "review", "classification"].map((w) => el("option", { value: w }, words(w)))), out = el("div", { role: "status" });
  const form = el("form", { class: "card ask-route", onsubmit: act(async () => {}) }, el("h3", {}, "Try a task"), el("p", { class: "soft" }, "This only shows the choice. Nothing is started and no tokens are used."), el("div", { class: "fields" }, el("label", {}, "Kind of work", work), el("label", {}, "Tokens to read", size), el("label", {}, "Always use", pin)), tick("Must change files", "edit"), tick("Must call tools", "tools"), tick("Must see images", "images"), tick("Must answer in a fixed format", "structured"), tick("The project is private: only approved services", "sensitive"), el("div", { class: "acts" }, button("Show the choice", act(async () => { const on = (n) => form.querySelector(`[name=${n}]`).checked, r = await post("routing/preview", { work: work.value, edit: on("edit"), tools: on("tools"), images: on("images"), structured: on("structured"), sensitive: on("sensitive"), context_tokens: size.value ? +size.value : null, pin: pin.value.trim() || null }); out.replaceChildren(facts([["Chosen", r.chosen ? engineName(r.chosen) : "Nobody can take this"], ["Reading", r.context_tokens != null && `${count(r.context_tokens)} tokens, an estimate`]]), el("ul", { class: "route" }, r.candidates.map((c) => line(c, r.chosen)))); }))), out);
  form.addEventListener("submit", (e) => e.preventDefault()); return form;
}
let made = null;
export default {
  every: 10000, load: async (_, get) => ({ routes: await get("routing"), integrations: await get("integrations") }), key: (d) => [d.routes, d.integrations.map((i) => [i.id, i.enabled, i.state])],
  draw({ routes, integrations }) {
    const who = integrations.filter((i) => ["model_provider", "agent_runtime"].includes(i.kind));
    return [head("Routing", "FORGE sends each kind of work to the best service that can do it. A service whose abilities are unknown is left out, never guessed."), el("div", { class: "twocol" }, el("div", {}, routes.length ? routes.map((r) => el("section", { class: "block" }, el("h2", {}, r.work), el("p", { class: "soft" }, `For ${r.agents.map(agentName).join(", ") || "any agent"}. Needs: ${r.needs.join(", ") || "nothing special"}.`), el("ul", { class: "route" }, r.candidates.map((c) => line(c, r.chosen))))) : empty("No routes yet")), el("div", {}, (made ||= preview()))),
      section("What each one is known to do", table("can", [["Service", (i) => i.name], ["Kind", (i) => words(i.kind)], ["State", (i) => pill(i.state)], ["Abilities", (i) => { const all = Object.entries({ ...i.capabilities, ...(i.models[0] || {}) }).filter(([, v]) => ["supported", "unsupported", "unknown"].includes(v)); return all.length ? el("ul", { class: "tags" }, all.map(([k, v]) => el("li", { class: v }, `${words(k)}: ${v}`))) : el("span", { class: "soft" }, "Not known"); }], ["Sees your code", (i) => (i.receives_code ? "Yes" : "No")]], who))];
  },
};
