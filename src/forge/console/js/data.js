// Everything the page knows comes through here: live from FORGE's local server, or from the demo.
import { at as stateAt, demoClock } from "./replay.js";

const TOKEN = document.querySelector("meta[name=forge-token]").content;
const params = new URLSearchParams(location.search);
export const demo = params.has("demo");
export const conn = { online: true, updated: null, paused: false };
const listeners = new Set();
export const onConnection = (fn) => listeners.add(fn);
const tell = () => listeners.forEach((fn) => fn(conn));

export class ApiError extends Error {
  constructor(body, status) {
    super(body.message || body.error || "Something went wrong");
    Object.assign(this, { code: body.code || String(status), remediation: body.remediation || "", details: body.details || {}, correlation: body.correlation_id || "", status });
  }
}

let sample;
async function request(path, body) {
  const options = { headers: { "X-Forge-Token": TOKEN } };
  if (body !== undefined) Object.assign(options, { method: "POST", body: JSON.stringify(body) });
  let res;
  try { res = await fetch("/api/" + path, options); } catch {
    conn.online = false; tell();
    throw new ApiError({ code: "disconnected", message: "FORGE is not responding", remediation: "Open it again from its shortcut. A run in progress keeps going." }, 0);
  }
  // A restarted FORGE has a new token; reloading picks it up, once.
  let tried = false;
  try { tried = !!sessionStorage.reloaded; if (res.status === 403 && !tried) sessionStorage.reloaded = 1; else if (res.ok) delete sessionStorage.reloaded; } catch { tried = true; }
  if (res.status === 403 && !tried) location.reload();
  const data = await res.json().catch(() => ({ message: "FORGE sent an answer this page cannot read" }));
  if (!conn.online) { conn.online = true; }
  if (!res.ok) { tell(); throw new ApiError(data, res.status); }
  return data;
}

// Fetched once; the demo then replays its one workflow against its own clock.
async function fromDemo(path) {
  sample ||= await request("demo");
  const [name, id] = path.split("?")[0].split("/"), now = demoClock(sample);
  const flow = () => stateAt(sample.workflow, now);
  if (name === "workflow") {
    if (id === sample.workflow.card.id) return flow();
    const card = sample.workflows.find((w) => w.id === id);
    if (!card) throw new ApiError({ code: "not_found", message: "There is no such workflow in the demo" }, 404);
    return { ...sample.workflow, card, waiting_for: null, plan: null, design: null, review: null, checks: [], tasks: [], attempts: [], events: [], approvals: [], calls: [], gates: [], artifacts: [], revisions: [], conversation: [], report: null, can: [], partial: "The demo has details for one workflow only." };
  }
  const f = flow(), live = (rows) => rows.map((w) => (w.id === f.card.id ? f.card : w)), working = f.attempts.filter((a) => a.status === "running"), asks = f.approvals.filter((a) => a.status === "pending");
  switch (name) {
    case "overview": return { ...sample.overview, server_time: f.server_time, workflows: live(sample.overview.workflows), agents_working: working, approvals_pending: asks.length,
      attention: [...asks.map((a) => ({ severity: "ask", title: a.title, detail: a.target, link: "/approvals" })), ...sample.overview.attention.filter((a) => a.severity !== "ask")] };
    case "workflows": return live(sample.workflows);
    case "tasks": return f.tasks;
    case "approvals": return f.approvals;
    case "activity": return f.events.slice().reverse();
    case "calls": return f.calls.slice().reverse();
    case "runs": return f.attempts.slice().reverse();
    case "agents": return sample.agents.map((a) => { const current = working.find((w) => w.agent === a.id) || null; return { ...a, current, status: current ? "working" : "idle" }; });
    case "engines": return [];
    default: if (name in sample) return sample[name];
  }
  throw new ApiError({ code: "not_found", message: "The demo has nothing here" }, 404);
}

export async function get(path) {
  const data = await (demo ? fromDemo(path) : request(path));
  conn.updated = Date.now(); tell();
  return data;
}

/** Ask FORGE to do something. The demo never does anything, whatever button leads here. */
export async function post(path, body = {}) {
  if (demo) throw new ApiError({ code: "demo", message: "This is a demo, so nothing happens", remediation: "Leave the demo to work with your own projects." }, 0);
  return request(path, body);
}

/** Per-viewer conveniences only. */
export const remember = (key, value) => { try { if (value === undefined) return JSON.parse(localStorage["forge." + key] ?? "null"); localStorage["forge." + key] = JSON.stringify(value); } catch { return null; } };
