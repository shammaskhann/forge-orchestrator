// The conversation about a run: what was asked, what FORGE answers, and the box to reply in.
import { el, inline, markdown, when, agentName } from "./dom.js";
import { act, button, icon, toast, confirm } from "./kit.js";
import { post } from "./data.js";

const LINES = { task: "Done", check: "Checks", review: "Review", fix: "Fixing", retry: "Retrying", queue: "Waiting", recover: "Recovered", run: "Run", pause: "Paused", revise: "Plan changed" };
const HIDDEN = new Set(["agent", "skills", "blocked", "audit"]), open = new Set();
function fold(key, title, ...body) { const d = el("details", { open: open.has(key) }, el("summary", {}, title), ...body); d.addEventListener("toggle", () => (d.open ? open.add(key) : open.delete(key))); return d; }

/* ---- files to send along ---- */
export function composer({ send, label = "Build it", placeholder, rows = 2, before }) {
  let files = [];
  const chips = el("div", { class: "chips" }), text = el("textarea", { rows, "aria-label": placeholder, placeholder }), pick = el("input", { type: "file", multiple: true, hidden: true }), go = el("button", { type: "submit" }, label), note = el("span", { class: "hint" }, "Enter to send, Shift+Enter for a new line");
  const size = () => { text.style.height = "auto"; text.style.height = Math.min(text.scrollHeight, 260) + "px"; };
  const draw = () => chips.replaceChildren(...files.map((f, i) => { let img = null; if (f.type.startsWith("image/")) { const url = URL.createObjectURL(f); img = el("img", { src: url, alt: "" }); img.onload = () => URL.revokeObjectURL(url); } return el("span", { class: "chip" }, img, f.name, el("button", { type: "button", class: "quiet", "aria-label": `Remove ${f.name}`, onclick: () => { files.splice(i, 1); draw(); } }, icon("x", 12))); }));
  const add = (list) => { for (const f of list) { if (files.length >= 10) { toast("You can attach up to 10 files.", "", true); break; } if (f.size > 10 * 2 ** 20) { toast(`${f.name} is larger than 10 MB.`, "", true); continue; } files.push(f); } draw(); };
  const read = () => Promise.all(files.map((f) => new Promise((ok, no) => { const r = new FileReader(); r.onerror = () => no(new Error(`could not read ${f.name}`)); r.onload = () => ok({ name: f.name, data: r.result.split(",")[1] || "" }); r.readAsDataURL(f); })));
  const clear = () => { text.value = ""; files = []; draw(); size(); };
  const submit = async () => { if (go.disabled) return; if (!text.value.trim()) return toast("Write a message first.", "", true); go.disabled = true; go.classList.add("busy"); try { if ((await send(text.value.trim(), await read())) !== false) clear(); } catch (e) { toast(e.message, e.remediation, true); } finally { go.disabled = false; go.classList.remove("busy"); } };
  const form = el("form", { class: "composer", onsubmit: (e) => { e.preventDefault(); submit(); } }, before, chips, text, el("div", { class: "bar" }, button("Attach files", () => pick.click(), "quiet"), pick, note, go));
  text.addEventListener("input", size); text.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); submit(); } });
  text.addEventListener("paste", (e) => { if (e.clipboardData.files.length) { e.preventDefault(); add(e.clipboardData.files); } });
  pick.addEventListener("change", () => { add(pick.files); pick.value = ""; });
  form.addEventListener("dragover", (e) => { e.preventDefault(); form.classList.add("drop"); }); form.addEventListener("dragleave", () => form.classList.remove("drop")); form.addEventListener("drop", (e) => { e.preventDefault(); form.classList.remove("drop"); add(e.dataTransfer.files); });
  return { form, text, read, clear, set(t) { text.value = t; size(); text.focus(); }, label(send, ask) { go.textContent = send; text.placeholder = ask; text.setAttribute("aria-label", ask); } };
}

/* ---- the conversation ---- */
export function talk(ctx) {
  const thread = el("div", { class: "thread", tabindex: 0, role: "log", "aria-label": "Conversation" }); let flow = null, past = false, asked = null;
  const send = (action, body = {}, done) => act(async () => { await post(`run/${flow.card.id}/${action}`, { text: box.text.value.trim(), files: await box.read(), ...body }); box.clear(); await ctx.refresh(); }, done);
  const reply = () => { const w = flow?.waiting_for; return w === "questions" ? ["approve", "Send answers", "Your answers"] : w === "plan" ? ["reject", "Send feedback", "What should be different in the plan?"] : w === "delivery" ? ["reject", "Ask for changes", "What should change?"] : null; };
  const box = composer({ rows: 2, label: "Send", placeholder: "Your message", send: async (text, files) => { const r = reply(); if (!r) return false; await post(`run/${flow.card.id}/${r[0]}`, { text, files }); await ctx.refresh(); } });
  const root = el("section", { class: "talk", "aria-label": "Conversation" }, el("h2", {}, icon("chat", 16), "Conversation"), thread, box.form), may = (a) => !past && flow.can.includes(a);

  function planCard(live) {
    const p = flow.plan; if (!p) return null; const asks = flow.waiting_for === "questions" && live;
    return el("div", { class: "card" + (live ? " ask" : "") }, el("h3", {}, asks ? "Questions before I plan further" : "The plan"), asks ? [el("ol", {}, p.open_questions.map((q) => el("li", {}, inline(q)))), el("p", {}, "Answer in the box below.")] : [
      markdown(p.summary), el("ul", { class: "steps" }, p.tasks.map((t) => el("li", {}, el("em", {}, agentName(t.agent)), el("span", {}, inline(t.title))))), p.new_dependencies.length ? el("p", {}, el("strong", {}, "Adds packages: "), p.new_dependencies.join(", ")) : "",
      fold("req", `What it must do (${p.requirements.length})`, el("ul", {}, p.requirements.map((x) => el("li", {}, inline(x))))), fold("crit", `How it will be judged (${p.acceptance_criteria.length})`, el("ul", {}, p.acceptance_criteria.map((x) => el("li", {}, inline(x))))),
      live && [el("p", { class: "soft" }, "Check what it must do first. Every later step builds on it."), el("div", { class: "acts" }, button("Approve plan", send("approve", {}, "Plan approved"), "", { disabled: !may("approve") }), button("Cancel run", cancel, "second"))]]);
  }
  const cancel = () => confirm({ title: "Stop this run?", target: flow.card.id, operation: "Cancel the run", effect: "Agents stop now. Finished work stays on its own branch.", label: "Stop the run", run: async () => { await post(`run/${flow.card.id}/cancel`, {}); await ctx.refresh(); toast("Asked FORGE to stop"); } });
  const merge = () => confirm({ title: "Merge into your project?", target: flow.card.project, operation: `Merge forge/${flow.card.id}`, riskClass: "write_local", effect: "The finished work becomes part of your main branch.", label: "Merge", run: async () => { await post(`run/${flow.card.id}/merge`, { text: "" }); await ctx.refresh(); toast("Merged into your project"); } });
  function deliveryCard(live) {
    const f = flow.review?.findings || [];
    return el("div", { class: "card" + (live ? " ask" : "") }, el("h3", {}, live ? "Ready for you" : "Delivery"), flow.review && el("p", {}, inline(flow.review.summary)), flow.review && flow.review.independent === false && el("p", {}, "The reviewer used the same engine as the author, so this review was not independent."),
      flow.checks.length ? el("p", {}, flow.checks.map((c) => `${c.name} ${c.passed ? "passed" : "failed"}`).join(", ")) : null, f.length ? fold("minor", `Small findings left (${f.length})`, el("ul", {}, f.map((x) => el("li", {}, el("code", {}, x.file), " ", inline(x.issue))))) : null, flow.report && fold("report", "Full report", ...markdown(flow.report)),
      live && el("div", { class: "acts" }, button("Merge into my project", merge, "", { disabled: !may("merge") }), button("Accept without merging", send("accept", {}, "Accepted"), "second", { disabled: !may("accept") })));
  }
  function lines() {
    const out = [el("div", { class: "me" }, flow.card.request, flow.attachments.length ? el("small", {}, flow.attachments.map((n) => n.replace(/^\d+-/, "")).join(", ")) : null)], last = {}, side = (m) => (m.ask === "delivery" ? "delivery" : "plan");
    flow.conversation.forEach((m) => { if (m.ask) last[side(m)] = m.id; });
    for (const m of flow.conversation) {
      if (m.ask) {
        const live = m.decision === "pending", d = m.ask === "delivery"; out.push(last[side(m)] === m.id && (d || m.ask !== "task") ? (d ? deliveryCard(live) : planCard(live)) : el("p", { class: "line" }, d ? "An earlier delivery" : m.ask === "questions" ? "The plan had questions" : "An earlier plan"));
        const said = { approved: d ? "Accepted" : m.ask === "questions" ? "" : "Approved", rejected: "" }[m.decision]; if (said != null && (said || m.comment)) out.push(el("div", { class: "me" }, [said, m.comment].filter(Boolean).join(": ")));
      } else if (!HIDDEN.has(m.kind) && !/ created$/.test(m.message)) out.push(el("p", { class: "line " + (/FAILED|WARNING/.test(m.message) || m.kind === "retry" ? "bad" : /passed|delivered/.test(m.message) || m.kind === "task" ? "good" : "") }, el("b", {}, LINES[m.kind] || m.kind), " ", m.message));
    }
    const s = flow.card.status;
    if (["blocked", "interrupted", "paused", "failed"].includes(s)) out.push(el("div", { class: "card " + (s === "paused" ? "" : "bad") }, el("h3", {}, { blocked: "Stopped, and needs you", interrupted: "Interrupted", paused: "Paused", failed: "FORGE hit an error" }[s]), el("p", {}, s === "interrupted" ? "FORGE was closed or crashed during this run. Finished work is safe." : flow.card.reason || "Continue when you are ready."),
      el("div", { class: "acts" }, button("Resume", send("resume", {}, "Resumed"), "", { disabled: !may("resume") }), /fix rounds/.test(flow.card.reason) && button("Resume with more fix rounds", send("resume", { more_fixes: true }, "Resumed"), "second"), flow.can.includes("cancel") && button("Cancel run", cancel, "second"))));
    if (s === "running") out.push(el("p", { class: "line" }, "Working. You can close this window; the run goes on."));
    return out;
  }
  return { root, compose: box, cancel, update(next, replay) {
    flow = next; past = !!replay; const end = thread.scrollHeight - thread.scrollTop - thread.clientHeight < 90;
    if (when(thread, [flow.card.status, flow.card.reason, flow.waiting_for, flow.conversation, flow.plan, flow.review, flow.checks, flow.report, flow.can, past], lines) && end) thread.scrollTop = thread.scrollHeight;
    if (!past && asked !== flow.waiting_for) { // a new question comes into view, wherever the reader was
      asked = flow.waiting_for; const card = asked && thread.querySelector(".card.ask"); if (card) thread.scrollTop += card.getBoundingClientRect().top - thread.getBoundingClientRect().top - 8;
    }
    const r = reply(); box.form.hidden = !r || past; if (r) box.label(r[1], r[2]);
  } };
}
