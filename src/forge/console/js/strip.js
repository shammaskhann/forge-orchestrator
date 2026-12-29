// Who worked when, on one line per agent, with a handle to look back in time.
// Long waits are shortened, so a night between two steps does not squeeze the work together.
import { el, svg, agentName, clock, time } from "./dom.js";
import { icon } from "./kit.js";

const T = Date.parse, LONGEST = 45e3;

function warp(flow) {
  const start = T(flow.card.created_at), end = Math.max(T(flow.server_time), start + 1000), busy = flow.attempts.map((a) => [T(a.started_at), a.ended_at ? T(a.ended_at) : end]).concat(flow.events.map((e) => [T(e.at), T(e.at)])).filter(([a]) => a <= end).sort((a, b) => a[0] - b[0]);
  const marks = [[start, 0]]; let at = start, len = 0;
  for (const [a, b] of busy) { if (a > at) { const gap = a - at; len += Math.min(gap, LONGEST); marks.push([a, len]); at = a; } if (b > at) { len += b - at; marks.push([b, len]); at = b; } }
  if (end > at) { len += Math.min(end - at, LONGEST); marks.push([end, len]); }
  const go = (v, i, o) => { for (let n = 1; n < marks.length; n++) if (v <= marks[n][i] || n === marks.length - 1) { const a = marks[n - 1], b = marks[n], part = b[i] === a[i] ? 1 : (v - a[i]) / (b[i] - a[i]); return a[o] + (b[o] - a[o]) * Math.min(1, Math.max(0, part)); } return marks[0][o]; };
  return { x: (t) => go(t, 0, 1) / (len || 1), t: (x) => go(x * len, 1, 0), start, end };
}

export function createStrip({ onseek }) {
  const lanes = el("div", { class: "lanes" }), range = el("input", { type: "range", min: 0, max: 1000, value: 1000, "aria-label": "Look back in time" }), head = el("i", { class: "head" });
  const play = el("button", { type: "button", class: "quiet", "aria-label": "Replay" }), now = el("button", { type: "button", class: "quiet live" }, "Live"), label = el("span", { class: "num" }), track = el("div", { class: "strack" }, lanes, head, range);
  const root = el("div", { class: "strip" }, el("div", { class: "sbar" }, play, label, now), track); let w = null, at = null, timer = 0, flow = null;
  const face = () => { play.replaceChildren(icon(timer ? "pause" : "play", 16)); play.setAttribute("aria-label", timer ? "Stop the replay" : "Replay from the start"); now.classList.toggle("on", at == null); now.setAttribute("aria-pressed", at == null); };
  const put = () => { if (!w) return; const x = at == null ? 1 : w.x(at); head.style.left = `${x * 100}%`; if (document.activeElement !== range || at == null) range.value = x * 1000; const t = at ?? w.end; label.textContent = at == null ? `${clock((w.end - w.start) / 1000)} so far` : `${clock((t - w.start) / 1000)} in`; range.setAttribute("aria-valuetext", time(t)); face(); };
  const seek = (t) => { at = t; put(); onseek(t); }, stop = () => { clearInterval(timer); timer = 0; };
  range.addEventListener("input", () => { stop(); seek(range.value >= 1000 ? null : w.t(range.value / 1000)); });
  now.addEventListener("click", () => { stop(); seek(null); });
  play.addEventListener("click", () => {
    if (timer) { stop(); return put(); }
    let x = at == null ? 0 : w.x(at); timer = setInterval(() => { x += 1 / 240; if (x >= 1) { stop(); return seek(null); } seek(w.t(x)); }, 125); seek(w.t(x));
  });
  return { root, destroy: stop, update(full) {
    flow = full; w = warp(flow); const agents = [...new Set(flow.attempts.map((a) => a.agent))], pc = (v) => `${v * 100}%`;
    const block = (from, to, cls, title) => el("i", { class: cls, title, style: { left: pc(w.x(from)), width: `max(3px, ${pc(Math.max(0, w.x(to) - w.x(from)))})` } });
    const checks = flow.tasks.filter((t) => !t.agent).map((t) => { const e = flow.events.filter((x) => x.task_id === t.id), a = e.find((x) => x.type === "run_started"), b = e.filter((x) => x.type === "run_finished").at(-1); return a && { from: T(a.at), to: b ? T(b.at) : w.end, bad: flow.gates.some((g) => g.task_id === t.id && g.passed === false), title: t.title, live: !b }; }).filter(Boolean);
    lanes.replaceChildren(...agents.map((id) => el("div", { class: "lane" }, el("span", {}, agentName(id)), el("div", {}, flow.attempts.filter((a) => a.agent === id).map((a) => block(T(a.started_at), a.ended_at ? T(a.ended_at) : w.end, a.status === "running" ? "hot" : a.status === "succeeded" ? "good" : "bad", `${agentName(id)}, ${a.outcome}`)), flow.calls.filter((c) => c.agent_id === id && c.decision === "denied").map((c) => el("b", { title: `${c.operation} was refused`, style: { left: pc(w.x(T(c.at))) } }))))),
      checks.length ? el("div", { class: "lane" }, el("span", {}, "Checks"), el("div", {}, checks.map((c) => block(c.from, c.to, c.live ? "hot" : c.bad ? "bad" : "good", c.title)))) : "",
      el("div", { class: "waits" }, el("span"), el("div", {}, flow.approvals.filter((a) => a.kind !== "tool").map((a) => block(T(a.created_at), a.decided_at ? T(a.decided_at) : w.end, "ask", "Waiting for you")))));
    put();
  }, get at() { return at; } };
}
