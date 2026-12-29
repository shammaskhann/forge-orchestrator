// This PC, FORGE's own health, and its settings.
import { el, clock, words } from "../dom.js";
import { act, button, facts, head, meter, pill, section, table } from "../kit.js";
import { conn, demo, post, remember } from "../data.js";
import { appearance } from "../app.js";

const gb = (mb) => (mb == null ? "not known" : `${(mb / 1024).toFixed(1)} GB`), num = (v) => (Number.isInteger(v) ? v : v.toFixed(1));
const system = {
  every: demo ? 5000 : 3000, load: (_, get) => get("system"),
  draw(s, ctx) {
    const p = s.pulse, low = p.memory_free_mb < p.memory_needed_mb;
    return [head("Health", low ? `Only ${gb(p.memory_free_mb)} of memory is free. An agent needs ${gb(p.memory_needed_mb)} to start, so FORGE waits.` : "There is room to work.", button("Check again", act(() => ctx.refresh()), "second")), el("div", { class: "twocol even" },
      section("This PC", meter("Memory in use", p.memory_total_mb - p.memory_free_mb, p.memory_total_mb, `${gb(p.memory_free_mb)} free of ${gb(p.memory_total_mb)}`), p.cpu_percent != null && meter("Processor", p.cpu_percent, 100, `${Math.round(p.cpu_percent)}%`), facts([["Free on disk", gb(p.disk_free_mb)], ["Last looked", conn.updated && new Date(conn.updated).toLocaleTimeString()]]), p.plan_usage && Object.entries(p.plan_usage).filter(([, v]) => v != null).map(([k, v]) => meter(`Claude plan, ${{ five_hour: "last 5 hours", seven_day: "last 7 days" }[k] || words(k)}`, v, 1, `${Math.round(v * 100)}%`))),
      section("Room for work", s.slots.map((x) => meter(x.label, x.value || 0, x.limit, `${x.value ?? "?"} of ${x.limit ?? "?"}`)), el("p", { class: "soft" }, "FORGE keeps this low on purpose so your PC stays usable."), s.storage.map((x) => facts([[x.label, x.value == null ? "not known" : `${num(x.value)} ${x.unit}`]])))),
      section("Checks", el("ul", { class: "gates wide" }, s.diagnostics.map((d) => el("li", {}, pill({ ok: "ok", warn: "warn", bad: "bad" }[d.state] || "idle", { ok: "Good", warn: "Look", bad: "Broken" }[d.state] || "Not known"), el("b", {}, d.name), el("span", {}, d.detail), d.fix && el("small", {}, d.fix))))),
      section("Programs FORGE started", table("procs", [["Program", (x) => el("span", {}, el("b", {}, x.name), el("small", {}, x.role))], ["Process", (x) => x.pid, { num: true }], ["Memory", (x) => (x.memory_mb == null ? "not known" : `${x.memory_mb} MB`), { num: true, sort: (x) => x.memory_mb }], ["Processor", (x) => (x.cpu_percent == null ? "not known" : `${Math.round(x.cpu_percent)}%`), { num: true }], ["Running for", (x) => clock(x.seconds), { num: true, sort: (x) => x.seconds }], ["Children", (x) => x.children, { num: true }]], s.processes.map((x) => ({ ...x, id: x.pid })), { none: "None right now." }))];
  },
};
const LOOK = [["density", "Spacing", [["normal", "Normal"], ["compact", "Tight"]]], ["motion", "Movement", [["on", "On"], ["off", "Off"]]], ["contrast", "Contrast", [["normal", "Normal"], ["high", "High"]]]];
const settings = {
  every: 20000, load: (_, get) => get("system"), key: (s) => s.settings,
  draw(s, ctx) {
    const groups = [...new Set(s.settings.map((x) => x.group))], look = remember("look") || {};
    const editable = (x) => ["number", "boolean", "string"].includes(typeof x.value) && x.source !== "fixed";
    const row = (x) => {
      const input = typeof x.value === "boolean" ? el("input", { type: "checkbox", checked: x.value, id: "s-" + x.key }) : el("input", { type: typeof x.value === "number" ? "number" : "text", value: String(x.value), id: "s-" + x.key }), save = act(async () => { await post("settings", { key: x.key, value: input.type === "checkbox" ? input.checked : input.type === "number" ? Number(input.value) : input.value }); await ctx.refresh(); }, "Saved. New work uses it.");
      return el("div", { class: "setting" }, el("div", {}, el("label", { for: "s-" + x.key }, x.help || words(x.key)), el("small", { class: "soft" }, el("code", {}, x.key), ` · ${{ default: "FORGE's default", global: "set by you", project: "set by the project", fixed: "fixed for safety" }[x.source] || x.source}`, x.default != null && JSON.stringify(x.default) !== JSON.stringify(x.value) ? ` · default ${JSON.stringify(x.default)}` : "")), editable(x) ? el("div", { class: "row" }, input, button("Save", save, "second")) : el("code", {}, x.value == null ? "not set" : typeof x.value === "string" ? x.value : JSON.stringify(x.value)));
    };
    return [head("Settings", s.config_path ? `Kept in ${s.config_path}` : ""), section("Look of this window", LOOK.map(([key, label, items]) => el("div", { class: "setting" }, el("div", {}, label, key === "motion" && el("small", { class: "soft" }, "Windows' own setting for less movement is always followed")), el("select", { "aria-label": label, onchange: (e) => { remember("look", { ...(remember("look") || {}), [key]: e.target.value }); appearance(); } }, items.map(([v, t]) => el("option", { value: v, selected: (look[key] || items[0][0]) === v }, t))))))
      , groups.map((g) => section(g, s.settings.filter((x) => x.group === g).map(row))), section("Your browser", el("p", { class: "soft" }, "This window keeps only its look and your last project in the browser. It never keeps keys, code or messages there."))];
  },
};
export default { system, settings };
