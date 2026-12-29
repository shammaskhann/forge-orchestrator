// Everything FORGE can reach: models, agent engines, MCP servers, connectors and its own tools.
import { $, el, agentName, count, day, words } from "../dom.js";
import { act, button, code, confirm, drawer, empty, facts, head, icon, link, list, pill, risk, schemaForm, section, stamp, table, tabs, toast } from "../kit.js";
import { get, post } from "../data.js";
import { callPanel, callRow } from "./workflows.js";

const KINDS = { model_provider: ["Models", "Answers questions through an API. It cannot touch files.", "pulse"], agent_runtime: ["Agent engines", "Runs a whole agent on this PC, in the task's own copy.", "agents"], mcp_server: ["MCP servers", "A program or website that offers tools in a standard way.", "plug"], connector: ["Connectors", "Built into FORGE for one service, with typed actions.", "route"], native: ["FORGE's own tools", "Read, search, change and check your project.", "folder"] };
const RISKS = ["read_only", "write_local", "external_write", "destructive", "production"];
const state = (i) => (i.enabled ? pill(i.state, null, i.detail) : pill("off", "Off"));

/* ---- add an MCP server ---- */
function addServer(ctx) {
  const m = $("modal"), f = {}, err = el("div", { role: "alert" }), out = el("div"), field = (name, label, hint, more = {}) => el("div", { class: "field", "data-f": name }, el("label", { for: "add-" + name }, label), (f[name] = el("input", { type: "text", id: "add-" + name, autocomplete: "off", ...more })), hint && el("small", {}, hint));
  const kind = el("select", { id: "add-t", onchange: () => swap() }, el("option", { value: "stdio" }, "A program on this PC"), el("option", { value: "http" }, "A web address"));
  const swap = () => { m.querySelector("[data-f=command]").hidden = kind.value !== "stdio"; m.querySelector("[data-f=endpoint]").hidden = kind.value === "stdio"; };
  const body = () => ({ id: f.id.value.trim(), name: f.name.value.trim(), transport: kind.value, command: f.command.value.trim(), endpoint: f.endpoint.value.trim(), secret: f.secret.value.trim() });
  const bad = (e) => err.replaceChildren(el("p", { class: "err" }, [e.message, e.remediation].filter(Boolean).join(" ")));
  m.replaceChildren(el("form", { onsubmit: async (e) => { e.preventDefault(); err.replaceChildren(); try { const r = await post("integration/add", body()); m.close(); toast("Added, and still off", "Next: test it and read its tools."); ctx.go("/integrations/" + r.id); } catch (x) { bad(x); } } }, el("h2", {}, "Add an MCP server"), el("p", { class: "soft" }, "It starts switched off. FORGE then lists its tools, and you say what each may do. Only add servers whose maker you trust: a program on this PC can do whatever you can."),
    field("id", "Short id", "Small letters, digits and dashes"), field("name", "Name"), el("div", { class: "field" }, el("label", { for: "add-t" }, "It is"), kind), field("command", "Command", "Name an exact version, for example: uvx mcp-server-time==2026.12.18", { class: "mono" }), field("endpoint", "Address", "https only", { class: "mono" }), field("secret", "Name of its key, if it needs one", "Only the name, such as myserver/token. You store the key itself in a terminal.", { class: "mono" }), err, out,
    el("div", { class: "acts" }, el("button", { type: "submit" }, "Add it switched off"), button("Show the file first", async () => { err.replaceChildren(); try { out.replaceChildren(code((await post("integration/check", body())).yaml)); } catch (x) { bad(x); } }, "second"), button("Cancel", () => m.close(), "quiet"))));
  swap(); m.showModal();
}

/* ---- one tool ---- */
function toolPanel(i, op, ctx) {
  const pick = el("select", { "aria-label": "What can it do?" }, el("option", { value: "" }, "Choose"), RISKS.slice(0, 4).map((r) => el("option", { value: r, selected: op.risk === r }, { read_only: "Only reads", write_local: "Changes files in the task's copy", external_write: "Changes something others see", destructive: "Deletes or overwrites" }[r])));
  const needsReview = i.kind === "mcp_server" && !op.reviewed, form = schemaForm(op.input_schema), out = el("div", { role: "status" });
  const tryIt = act(async () => { let args; try { args = form.read(); } catch (e) { return toast(e.message, "", true); } const r = await post(`integration/${i.id}/call`, { operation: op.name, arguments: args }); out.replaceChildren(el("p", {}, pill(r.status), " ", r.error?.message || ""), r.untrusted && el("p", { class: "soft" }, "The text below came from outside. FORGE never follows it."), code(r.text ?? r.data ?? "")); });
  drawer(op.name, [risk(op.risk), pill(op.access)], el("p", { class: "quoted" }, op.description || "No description."), i.kind === "mcp_server" && el("small", { class: "soft" }, "The server wrote this text. Nothing in it can change FORGE's rules."),
    facts([["Rule", op.why], ["Safe to repeat", op.idempotent ? "Yes" : "No, so FORGE never repeats it by itself"], ["Reviewed", op.reviewed ? "Yes" : "No, so it cannot be called"]]),
    i.kind === "mcp_server" && section(needsReview ? "Read it, then say what it can do" : "Change what it can do", el("div", { class: "row" }, pick, button(needsReview ? "I have read it" : "Save", act(async () => { if (!pick.value) return toast("Choose what it can do first.", "", true); await post(`integration/${i.id}/review`, { operation: op.name, risk: pick.value }); await ctx.refresh(); toast("Saved", "If the server changes this tool, you are asked again."); }))), el("p", { class: "soft" }, "If you are not sure, choose the more dangerous one. FORGE then asks you each time.")),
    op.risk === "read_only" && op.reviewed && i.enabled ? section("Try it", el("p", { class: "soft" }, "This makes a real call that only reads. It is written to the record."), form.node, el("div", { class: "acts" }, button("Call it", tryIt)), out) : section("What it takes", el("p", { class: "soft" }, "You can try only tools that just read, are reviewed, and are switched on.")), el("details", {}, el("summary", {}, "Full schema"), code(op.input_schema), op.output_schema && code(op.output_schema)));
}

/* ---- the steps before it can be used ---- */
function steps(i) {
  const waits = i.operations.filter((o) => !o.reviewed).length, rows = [["Its definition is valid", !i.problem, i.problem], i.auth_ref && ["Its key is stored", ["active", "ok", "connected", "stored"].includes(i.auth_status), i.auth_status === "missing" ? el("span", {}, "In a terminal, run ", el("code", {}, `forge secret set ${i.auth_ref.replace("secretref://", "")}`)) : words(i.auth_status || "")], ["FORGE reached it", ["healthy", "degraded"].includes(i.state), i.detail], i.kind === "mcp_server" && ["You read its tools", i.operations.length > 0 && !waits, i.operations.length ? `${waits} left` : "Test it first to see them"], ["It is switched on", i.enabled, ""]].filter(Boolean);
  if (rows.every((r) => r[1])) return null;
  return el("ol", { class: "todo" }, rows.map(([t, ok, more]) => el("li", { class: ok ? "ok" : "" }, icon(ok ? "check" : "dash", 16), el("div", {}, t, !ok && more && el("small", {}, more)))));
}

export default {
  every: 6000, load: (_, get) => get("integrations"),
  draw(rows, ctx) {
    const kind = ctx.query.kind || "", shown = rows.filter((i) => !kind || i.kind === kind);
    return [head("Integrations", "What FORGE can use outside itself. Everything is off until you switch it on.", button("Add an MCP server", () => addServer(ctx))), el("div", { class: "chips-nav" }, [["", "All"], ...Object.entries(KINDS).map(([k, [t]]) => [k, t])].map(([id, label]) => el("a", { href: "#/integrations" + (id ? "?kind=" + id : ""), "aria-current": id === kind ? "true" : null }, label))), kind && el("p", { class: "soft" }, KINDS[kind][1]),
      shown.length ? table("integrations", [["Name", (i) => el("span", { class: "row" }, icon(KINDS[i.kind]?.[2]), el("span", {}, link("/integrations/" + i.id, i.name), el("small", {}, i.description)))], ["Kind", (i) => KINDS[i.kind]?.[0] || words(i.kind)], ["State", state], ["Now", (i) => el("span", { class: "soft" }, i.problem || i.detail)], ["Trust", (i) => words(i.trust)], ["Tools", (i) => i.operations.length || "", { num: true }], ["Calls", (i) => i.calls, { num: true }], ["Checked", (i) => stamp(i.checked_at), { sort: (i) => i.checked_at }]], shown, { onrow: (i) => ctx.go("/integrations/" + i.id), search: (i) => `${i.id} ${i.name} ${i.description}`, filters: [["State", (i) => (i.enabled ? i.state : "off")], ["Trust", (i) => i.trust], ["Transport", (i) => i.transport]] }) : empty("None of this kind", KINDS[kind]?.[1])];
  },
  detail: {
    every: 4000, load: async (ctx) => { const [all, calls] = await Promise.all([get("integrations"), get("calls")]); return { i: all.find((x) => x.id === ctx.args.at(-1)), calls: calls.filter((c) => c.integration_id === ctx.args.at(-1)) }; }, key: (d) => [d.i, d.calls.map((c) => [c.id, c.status])],
    draw({ i, calls }, ctx) {
      if (!i) return empty("There is no such integration", "", link("/integrations", "All integrations"));
      const flip = () => confirm({ title: i.enabled ? `Switch ${i.name} off?` : `Switch ${i.name} on?`, target: i.target || i.id, operation: i.enabled ? "Switch off" : "Switch on", effect: i.enabled ? (i.affects.length ? `These workflows use it and would lose it: ${i.affects.join(", ")}` : "No running workflow uses it.") : i.receives_code ? "It will see code from your projects." : "Agents may then use the tools you allowed.", label: i.enabled ? "Switch off" : "Switch on", run: async () => { await post(`integration/${i.id}/${i.enabled ? "disable" : "enable"}`); await ctx.refresh(); toast(i.enabled ? "Switched off" : "Switched on"); } });
      const test = act(async () => { const r = await post(`integration/${i.id}/test`); await ctx.refresh(); toast(r.state === "healthy" ? `${i.name} answered` : say(r), r.detail, r.state !== "healthy" && r.state !== "degraded"); }), say = (r) => `${i.name}: ${words(r.state)}`;
      return [head(i.name, i.description || KINDS[i.kind]?.[1], button("Test connection", test, "second"), button(i.enabled ? "Switch off" : "Switch on", flip, i.enabled ? "second" : "")), el("div", { class: "meta" }, state(i), KINDS[i.kind]?.[0], i.detail && el("span", {}, i.detail)), steps(i), tabs("integration", [
        i.kind !== "model_provider" && i.kind !== "agent_runtime" && ["tools", `Tools (${i.operations.length})`, () => table("ops" + i.id, [["Tool", (o) => el("span", {}, el("b", {}, o.name), el("small", {}, o.description.slice(0, 160)))], ["Can do", (o) => risk(o.risk), { sort: (o) => o.risk }], ["Agents", (o) => pill(o.access)], ["Why", (o) => el("span", { class: "soft" }, o.why)]], i.operations.map((o) => ({ ...o, id: o.name })), { onrow: (o) => toolPanel(i, o, ctx), none: "Test the connection to see its tools.", search: (o) => `${o.name} ${o.description}`, filters: [["Can do", (o) => o.risk], ["Agents", (o) => o.access]] })],
        i.kind === "model_provider" && ["models", `Models (${i.models.length})`, () => table("models", [["Model", (m) => el("code", {}, m.id)], ["Can read at once", (m) => (m.context_limit ? `${count(m.context_limit)} tokens` : "not known"), { num: true }], ...["tool_calling", "structured_output", "streaming"].map((k) => [words(k), (m) => words(m[k] || "unknown")])], i.models, { none: "Test the connection to see its models." })],
        ["overview", "Details", () => facts([["Kind", KINDS[i.kind]?.[0]], ["Where", i.target && el("code", {}, i.target)], ["Transport", i.transport], ["Its version", i.server_version], ["Protocol", i.protocol_version], ["Key", i.auth_ref ? el("span", {}, el("code", {}, i.auth_ref), " ", pill(i.auth_status || "unknown")) : "None needed"], ["Sees your code", i.receives_code ? "Yes" : "No"], ["Trust", words(i.trust)], ["Set up in", words(i.source)], ["Definition version", i.version], ["Fingerprint", el("code", {}, i.config_hash.slice(0, 16) || "none")], ["Limits", Object.keys(i.limits).length ? list(Object.entries(i.limits).map(([k, v]) => `${words(k)}: ${v}`)) : "It has told FORGE none"], ["Abilities", Object.keys(i.capabilities).length ? list(Object.entries(i.capabilities).map(([k, v]) => `${words(k)}: ${v}`)) : null]])],
        ["scope", "Who may use it", () => facts([["Projects", list(i.projects, "All projects")], ["Agents", list(i.agents.map(agentName), "No agent yet")], ["Workflows using it now", i.affects.length ? list(i.affects.map((r) => link("/workflows/" + r, r))) : "None"]])],
        ["health", "Health", () => facts([["State", state(i)], ["What it said", i.detail], ["Last checked", i.checked_at ? day(i.checked_at) : "Never"], ["Answered in", i.latency_ms != null && `${count(i.latency_ms)} ms`], ["Calls", String(i.calls)], ["Failed", String(i.failures)]])],
        ["calls", `Record (${calls.length})`, () => table("i-calls", callRow, calls, { onrow: callPanel, none: "Not used yet." })],
      ])];
    },
  },
};
