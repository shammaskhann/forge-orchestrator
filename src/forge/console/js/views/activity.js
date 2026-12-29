// Everything that happened, newest first.
import { el, agentName } from "../dom.js";
import { button, empty, head, link } from "../kit.js";
import { conn, demo } from "../data.js";
import { eventName, timeline } from "./workflows.js";

const KINDS = { "": ["All", () => true], agents: ["Agents", (e) => /run_|task_|retry/.test(e.type)], checks: ["Checks", (e) => /gate/.test(e.type)], you: ["Your decisions", (e) => /approval/.test(e.type) || e.actor === "user"], trouble: ["Trouble", (e) => /fail|block|retry|cancel|recover/.test(e.type)] };
let words = "";
export default {
  every: demo ? 1200 : 2500, load: (_, get) => get("activity"), key: (rows, ctx) => [rows[0]?.id, rows.length, ctx.query.kind, conn.paused],
  draw(rows, ctx) {
    const kind = ctx.query.kind || "", out = el("div"), find = el("input", { type: "search", placeholder: "Find in what happened", "aria-label": "Find", value: words, "data-key": "find", oninput: () => { words = find.value; draw(); } });
    const draw = () => { const w = words.toLowerCase(), shown = rows.filter((e) => KINDS[kind][1](e) && (!w || `${eventName(e)} ${e.message} ${e.run_id}`.toLowerCase().includes(w))).slice(0, 300); out.replaceChildren(shown.length ? timeline(shown, (e) => el("span", {}, e.message, " ", e.data.agent && el("span", { class: "soft" }, agentName(e.data.agent), " "), e.run_id && link(`/workflows/${e.run_id}${e.task_id ? "?task=" + e.task_id : ""}`, "Open"))) : el("p", { class: "soft pad" }, "Nothing matches.")); };
    if (!rows.length) return [head("Activity"), empty("Nothing has happened yet", "Every step FORGE takes is written here.")];
    draw();
    return [head("Activity", conn.paused ? "Updates are paused." : "Newest first. This page follows along.", button(conn.paused ? "Follow again" : "Pause updates", () => { conn.paused = !conn.paused; ctx.refresh(); }, "second")), el("div", { class: "chips-nav" }, Object.entries(KINDS).map(([id, [label]]) => el("a", { href: "#/activity" + (id ? "?kind=" + id : ""), "aria-current": id === kind ? "true" : null }, label))), el("div", { class: "filters" }, find), out];
  },
};
