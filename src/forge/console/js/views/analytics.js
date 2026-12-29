// What it cost in tokens and time, and whether that work was good.
import { el, agentName, clock, count, engineName, percent, short } from "../dom.js";
import { days, empty, head, section, table } from "../kit.js";
import { SOURCE } from "./workflows.js";

const SPAN = { 1: "Today", 7: "7 days", 30: "30 days" };
export default {
  every: 15000, load: (ctx, get) => get("analytics?days=" + (ctx.query.days || 7)),
  draw(a, ctx) {
    const span = ctx.query.days || "7", names = [...new Set(a.by_day.flatMap((d) => Object.keys(d.values)))], tile = (n, t, more) => el("div", {}, el("b", {}, n), t, more && el("small", {}, more));
    const chips = el("div", { class: "chips-nav" }, Object.entries(SPAN).map(([d, label]) => el("a", { href: "#/analytics?days=" + d, "aria-current": d === span ? "true" : null }, label)));
    if (!a.attempts) return [head("Analytics"), chips, empty("Nothing to measure yet", "Numbers appear after the first agent has run.")];
    const total = a.tokens.input == null ? null : a.tokens.input + (a.tokens.output || 0);
    return [head("Analytics", "The goal is few tokens for work you accept, not few tokens."), chips,
      el("div", { class: "stats big" }, tile(short(total), "tokens", a.unreported ? `${a.unreported} of ${a.attempts} tries did not report` : SOURCE[a.tokens.source]), tile(percent(a.first_pass), "right the first time"), tile(percent(a.accepted), "accepted in the end"), tile(percent(a.retry_rate), "tried again"), tile(`${a.delivered} of ${a.finished}`, "requests delivered"), tile(a.tokens_per_delivery == null ? "no data" : short(Math.round(a.tokens_per_delivery)), "tokens for one delivery"), tile(a.usd == null ? "Not reported" : `$${a.usd.toFixed(2)}`, "cost", a.usd == null ? "Your plans do not report a price" : `reported for ${a.usd_reported} tries`)),
      section("Tokens per day", names.length ? days(a.by_day.map((d) => ({ ...d, label: d.label.slice(5) })), names, "Tokens") : el("p", { class: "soft" }, "No engine reported tokens in this time.")),
      section("By engine", table("an-engine", [["Engine", (e) => engineName(e.id)], ["Tries", (e) => e.attempts, { num: true }], ["Accepted", (e) => percent(e.attempts ? e.accepted / e.attempts : null), { num: true }], ["Tokens in", (e) => count(e.input), { num: true, sort: (e) => e.input }], ["Tokens out", (e) => count(e.output), { num: true, sort: (e) => e.output }], ["Did not report", (e) => e.unreported, { num: true }], ["Time", (e) => clock(e.seconds), { num: true, sort: (e) => e.seconds }]], a.by_engine)),
      el("div", { class: "twocol even" }, section("By agent", table("an-agent", [["Agent", (x) => agentName(x.id)], ["Tries", (x) => x.attempts, { num: true }], ["Accepted", (x) => percent(x.attempts ? x.accepted / x.attempts : null), { num: true }]], a.by_agent)),
        section("Tools", table("an-tools", [["Integration", (x) => x.id], ["Calls", (x) => x.calls, { num: true }], ["Failed", (x) => x.failures, { num: true }], ["Refused", (x) => x.denied, { num: true }], ["Usual time", (x) => (x.latency_ms == null ? "no data" : `${count(Math.round(x.latency_ms))} ms`), { num: true }]], a.by_integration, { none: "No tool was called." }))),
      section("Time lost to tries that failed", table("an-lost", [["Reason", (x) => x[0]], ["Time", (x) => clock(x[1]), { num: true, sort: (x) => x[1] }]], Object.entries(a.lost_seconds), { none: "None." }))];
  },
};
