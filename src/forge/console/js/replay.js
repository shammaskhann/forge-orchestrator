// The state of a workflow at any moment, worked out from its own record. The live view, the time slider and the
// demo all use it, so what a replay shows is what FORGE wrote down.
const T = Date.parse;
const SPEED = 9; // how much faster than real time the demo runs
const opened = Date.now();

/** `now` for the demo: it loops through one workflow, and `?t=300` holds it still for a screenshot. */
export function demoClock(sample) {
  const start = T(sample.start), length = (T(sample.end) - start) / 1000, fixed = new URLSearchParams(location.search).get("t");
  if (fixed != null) return start + fixed * 1000;
  return start + ((200 + ((Date.now() - opened) / 1000) * SPEED) % (length + 120)) * 1000;
}

const STAGE = { design: "design", build: "build", fix: "build", triage: "build", revise: "build", check: "check", review: "review", report: "report" };

/** `flow` as it was at `now` (ms). At or after the last record this is `flow` itself. */
export function at(flow, now) {
  const past = (stamp) => stamp != null && T(stamp) <= now, end = T(flow.server_time);
  if (now >= end) return flow;
  const events = flow.events.filter((e) => past(e.at)), status = {}, since = {};
  for (const e of events) if (e.task_id != null && e.data.after && /^(task_|run_|retry_)/.test(e.type)) { status[e.task_id] = e.data.after; since[e.task_id] = e.at; }
  const known = events.some((e) => e.task_id != null && e.data.after);
  const attempts = flow.attempts.filter((a) => past(a.started_at)).map((a) => {
    if (a.ended_at && past(a.ended_at)) return a;
    const step = a.steps.filter((s) => past(s.at)).at(-1) || null;
    return { ...a, status: "running", outcome: "working", ended_at: null, error: "", next: "", exit_code: null, gates: [], files: [], tokens: { input: null, output: null, cached: null, source: "unavailable" }, now: step || a.now };
  });
  const revision = flow.revisions.filter((r) => past(r.created_at)).at(-1);
  const tasks = flow.tasks.filter((t) => (known ? status[t.id] : true)).map((t) => ({ ...t, status: status[t.id] || "pending", attempts: attempts.filter((a) => a.task_id === t.id).length,
    failure: attempts.some((a) => a.task_id === t.id && a.status === "failed") ? t.failure : null, summary: status[t.id] === "succeeded" ? t.summary : "" }));
  const done = Object.fromEntries(tasks.map((t) => [t.key, t.status]));
  for (const t of tasks) if (t.status === "pending" && t.depends_on.every((d) => ["succeeded", "skipped"].includes(done[d.task]))) t.status = "ready";
  const approvals = flow.approvals.filter((a) => past(a.created_at)).map((a) => (a.decided_at && !past(a.decided_at) ? { ...a, status: "pending", decided_at: null, comment: "" } : a));
  const calls = flow.calls.filter((c) => past(c.at)).map((c) => (c.finished_at && !past(c.finished_at) ? { ...c, status: "running", finished_at: null, latency_ms: null, error: null } : c));
  const gates = flow.gates.filter((g) => !g.at || past(g.at)), ask = approvals.find((a) => a.status === "pending" && a.kind !== "tool");
  const busy = tasks.filter((t) => ["running", "validating", "queued", "retry_wait"].includes(t.status)), finished = tasks.filter((t) => t.status === "succeeded").length;
  const stage = ask ? (ask.kind === "delivery" ? "delivery" : "plan") : busy.length ? STAGE[busy[0].kind] || "build" : tasks.length ? "build" : "plan";
  const state = ask ? "waiting" : events.length ? "running" : "draft";
  const planned = revision != null;
  return {
    ...flow, events, tasks, attempts, approvals, calls, gates, server_time: new Date(now).toISOString(), replay: true,
    revisions: flow.revisions.filter((r) => past(r.created_at)), artifacts: flow.artifacts.filter((a) => past(a.created_at)),
    conversation: flow.conversation.filter((m) => past(m.at)).map((m) => { const a = approvals.find((x) => x.kind === m.ask && T(x.created_at) === T(m.at)); return a ? { ...m, decision: a.status } : m; }),
    plan: planned ? flow.plan : null, design: tasks.some((t) => t.kind === "design" && t.status === "succeeded") ? flow.design : null,
    review: tasks.some((t) => t.kind === "review" && t.status === "succeeded") ? flow.review : null, checks: gates.some((g) => flow.checks.some((c) => c.name === g.name)) ? flow.checks.map((c) => ({ ...c, passed: gates.filter((g) => g.name === c.name).at(-1)?.passed ?? c.passed })) : [],
    report: ask?.kind === "delivery" ? flow.report : null, waiting_for: ask?.kind || null, can: ask ? (ask.kind === "delivery" ? ["accept", "merge", "reject", "cancel"] : ["approve", "reject", "cancel"]) : ["pause", "cancel"],
    card: { ...flow.card, status: state, stage, done: finished, total: tasks.length, needs_you: !!ask, attempts: attempts.length, retries: attempts.filter((a) => a.attempt > 1).length, revision: revision?.revision || 0,
      current: ask ? ask.title : busy[0]?.title || (tasks.length ? "Between tasks" : "Planning"), updated_at: events.at(-1)?.at || flow.card.created_at },
  };
}

/** The moments worth stopping at, for the slider. */
export const moments = (flow) => flow.events.filter((e) => /approval|gate_|retry|revised|failed/.test(e.type));
