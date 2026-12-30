// Who may use what, which keys exist, and what FORGE refused.
import { el, agentName, day } from "../dom.js";
import { confirm, button, head, link, pill, risk, section, stamp, table, tabs, toast } from "../kit.js";
import { post } from "../data.js";
import { callPanel, callRow } from "./workflows.js";

const SIGN = { allowed: ["Yes", "good"], approval_required: ["Asks you", "ask"], denied: ["No", "idle"], not_offered: ["FORGE only", "idle"] };
export default {
  every: 8000, load: (_, get) => get("security"),
  draw(s, ctx) {
    const revoke = (k) => confirm({ title: "Delete this key from this PC?", target: k.ref, operation: "Forget the key", riskClass: "destructive", effect: "Everything that uses it stops working until you store a new one. Also delete it at the service.", confirm: k.ref.split("//")[1], label: "Delete the key", run: async () => { await post("secret/revoke", { ref: k.ref }); await ctx.refresh(); toast("The key is gone from this PC"); } });
    return [head("Security", "What FORGE does not know, it refuses."), tabs("security", [
      ["who", "Who may use what", () => el("div", {}, el("p", { class: "soft" }, "Yes: allowed inside its limits. Asks you: one call at a time, after you approve it. No: refused. FORGE only: agents are not given it."), table("matrix", [["Tool", (r) => el("span", {}, el("b", {}, r.operation), el("small", {}, link("/integrations/" + r.integration, r.integration)))], ["Can do", (r) => risk(r.risk), { sort: (r) => r.risk }], ...s.agents.map((a) => [agentName(a), (r) => { const [t, tone] = SIGN[r.access[a]] || SIGN.denied; return el("span", { class: "may m-" + tone }, t); }, { sort: false }])], s.rows.map((r) => ({ ...r, id: r.integration + r.operation })), { none: "No tools are connected.", search: (r) => `${r.integration} ${r.operation}`, filters: [["Integration", (r) => r.integration], ["Can do", (r) => r.risk]] }))],
      ["keys", "Keys", () => [el("p", {}, "Windows keeps your keys, locked to your user account. This page never shows one and never asks for one. To store a key, run the command in a terminal; it asks for the value there without showing it."), table("keys", [["Key", (k) => el("code", {}, k.ref)], ["State", (k) => pill(k.status)], ["Used by", (k) => k.used_by.join(", ")], ["May", (k) => k.scopes.join(", ") || "not known"], ["Ends", (k) => (k.expires_at ? day(k.expires_at) : "not known")], ["Last used", (k) => stamp(k.used_at)], ["To store it", (k) => el("code", {}, k.command)], ["", (k) => k.status !== "missing" && k.status !== "revoked" && button("Delete", () => revoke(k), "second"), { sort: false }]], s.secrets.map((k) => ({ ...k, id: k.ref })), { none: "Nothing you use needs a key." })]],
      ["blocked", `Refused (${s.blocked.length})`, () => table("blocked", [...callRow.slice(0, 3), ["Why", (c) => c.reason], callRow.at(-1)], s.blocked, { onrow: callPanel, none: "FORGE has refused nothing." })],
      ["rules", "Rules", () => [section("What happens by default", table("rules", [["When an agent wants to", (r) => r.rule], ["FORGE", (r) => r.effect]], s.policies)), section("Addresses FORGE may reach", table("where", [["Integration", (e) => link("/integrations/" + e.integration, e.integration)], ["Address", (e) => el("code", {}, e.address)]], s.endpoints, { none: "None. Everything runs on this PC." }))]],
    ])];
  },
};
