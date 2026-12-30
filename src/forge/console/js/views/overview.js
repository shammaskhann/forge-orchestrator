// Home: say what to build, see what FORGE is doing, and what it needs from you.
import { el, when, agentName, short } from "../dom.js";
import { button, empty, icon, link, pill, stamp, table, confirm, meter } from "../kit.js";
import { get as fetchNow, post, remember, demo } from "../data.js";
import { createFloor, doing } from "../floor.js";
import { composer } from "../talk.js";
import { openProject } from "../project.js";

const headline = (f) => {
  const live = f.attempts.filter((a) => a.status === "running"), c = f.card;
  if (c.status === "waiting") return ["FORGE needs you", { plan: "The plan is ready. Read it and decide.", questions: "The Lead has questions before the work starts.", delivery: "The work is ready. Look at it and decide.", budget: "The limit is reached. Decide whether to go on." }[f.waiting_for] || c.current || "Look and decide"];
  if (live.length) return [live.map((a) => agentName(a.agent)).join(live.length > 2 ? ", " : " and ") + (live.length > 1 ? " are working" : " is working"), live.map(doing).join(" · ")];
  return { running: ["FORGE is working", c.current], delivered: ["Delivered", c.title], blocked: ["Stopped", c.reason], paused: ["Paused", c.current], interrupted: ["Interrupted", "Resume to go on"], cancelled: ["Cancelled", c.title], failed: ["FORGE hit an error", c.reason] }[c.status] || ["Ready", c.title];
};
export { headline };

export default {
  every: demo ? 700 : 1500, typing: true,
  async load(ctx, get) {
    // Projects and integrations change seldom, so they are not asked for with every beat.
    if (!ctx.slow || Date.now() - ctx.slow.at > 10000) { const [projects, integrations] = await Promise.all([get("projects"), get("integrations")]); ctx.slow = { at: Date.now(), projects, integrations }; }
    const o = await get("overview"), { projects, integrations } = ctx.slow;
    return { o, projects, integrations, flow: o.featured ? await get("workflow/" + o.featured) : null };
  },
  mount(box, ctx) {
    let data = null; const chosen = () => data.projects.find((p) => p.id === +remember("project")) || data.projects[0];
    const pick = el("select", { "aria-label": "Project", onchange: () => remember("project", +pick.value) }), kind = el("select", { "aria-label": "Kind of work" }, el("option", { value: "" }, "FORGE picks the kind of work")), sub = el("div", { class: "ask-bar" }, pick, kind, button("Open another project", () => openProject(ctx), "quiet"));
    const box2 = composer({ rows: 2, placeholder: "What should FORGE build? Paste or drop images and files here.", before: sub, send: async (text, files) => {
      const p = chosen(); if (!p) { openProject(ctx); return false; }
      const made = await post("run", { project: p.id, text, files, template: kind.value });
      if (made.uncommitted) { confirm({ title: "Save your work first", operation: "Commit these files", target: p.name, riskClass: "write_local", effect: "Agents start from your last commit, and these files are not in it yet.", preview: made.uncommitted.join("\n"), label: "Commit and start", run: async () => { await post(`project/${p.id}/commit`, {}); const again = await post("run", { project: p.id, text, files, template: kind.value }); box2.clear(); ctx.go("/workflows/" + again.id); } }); return false; }
      ctx.go("/workflows/" + made.id);
    } });
    const title = el("h1"), line = el("p"), floor = createFloor({ compact: true, onpick: (n) => ctx.go(`/workflows/${data.flow.card.id}${n.id ? "?task=" + n.id : ""}`) }), stats = el("div", { class: "stats" });
    const hero = el("section", { class: "hero" }, el("header", {}, el("div", { class: "say", "aria-live": "polite" }, title, line), stats), floor.root), start = el("section", { class: "start" }), side = el("div", { class: "homegrid" });
    box.append(hero, start, side);
    fetchNow("templates").then((all) => kind.append(...all.map((t) => el("option", { value: t.id, title: t.description }, t.name + (t.writes.length < 3 ? ` (changes only ${t.writes.join(" and ")})` : ""))))).catch(() => (kind.hidden = true));
    if (ctx.query.new) setTimeout(() => box2.text.focus(), 50);
    return { update(d) {
      data = d; const { o, flow } = d;
      when(pick, [d.projects.map((p) => [p.id, p.name]), chosen()?.id], () => d.projects.map((p) => el("option", { value: p.id, selected: p.id === chosen()?.id }, p.name + (p.exists ? "" : " (missing)")))); pick.hidden = !d.projects.length;
      hero.hidden = !flow;
      if (flow) { const [a, b] = headline(flow); title.textContent = a; line.textContent = b; floor.update(flow, d.integrations); }
      when(stats, [o.counts, o.agents_working.length, o.approvals_pending, o.tokens, flow?.card.done, flow?.card.total], () => [[o.counts.active || 0, "active", "/workflows?status=active"], [o.agents_working.length, o.agents_working.length === 1 ? "agent working" : "agents working", "/runs"], [o.approvals_pending, o.approvals_pending === 1 ? "decision" : "decisions", "/approvals"], [short(o.tokens.output), "tokens written", "/analytics"]].map(([n, t, to]) => el("a", { href: "#" + to }, el("b", {}, String(n)), t)));
      const mode = !d.projects.length ? "none" : o.active && !demo ? "busy" : "free";
      when(start, [mode, o.active], () => mode === "none" ? empty("Open a project to start", "Pick any folder. FORGE finds its test commands, then plans, builds, tests and reviews what you ask for.", button("Open a project", () => openProject(ctx)), button("See a demo first", () => (location.href = "/?demo"), "second"))
        : mode === "busy" ? el("p", { class: "soft" }, "FORGE takes one request at a time. You can write the next one when this is done. ", link("/workflows/" + o.active, "Open the current one")) : box2.form);
      when(side, [o.attention, o.workflows.slice(0, 8), o.agents_working.map((a) => [a.id, a.now]), Math.round(o.pulse.memory_free_mb / 100), o.pulse.cpu_percent, o.pulse.database], () => [
        el("section", { class: "block needsyou" }, el("h2", {}, "Needs you"), o.attention.length ? el("ul", { class: "attention" }, o.attention.map((a) => el("li", {}, el("a", { href: "#" + a.link, class: "a-" + a.severity }, icon({ ask: "hand", bad: "x", warn: "warn" }[a.severity], 16), el("span", {}, el("b", {}, a.title), el("small", {}, a.detail)))))) : el("p", { class: "soft" }, "Nothing. FORGE will tell you here.")),
        el("section", { class: "block" }, el("h2", {}, "Recent work"), table("home", [["Request", (w) => el("a", { href: "#/workflows/" + w.id }, w.title)], ["Project", (w) => w.project], ["State", (w) => pill(w.status)], ["Started", (w) => stamp(w.created_at)]], o.workflows.slice(0, 8), { onrow: (w) => ctx.go("/workflows/" + w.id), none: "Your requests appear here." })),
        el("section", { class: "block" }, el("h2", {}, "This PC"), meter("Memory in use", o.pulse.memory_total_mb - o.pulse.memory_free_mb, o.pulse.memory_total_mb, `${(o.pulse.memory_free_mb / 1024).toFixed(1)} GB free`), o.pulse.cpu_percent != null && meter("Processor", o.pulse.cpu_percent, 100, `${Math.round(o.pulse.cpu_percent)}%`), el("p", { class: "soft" }, o.pulse.database === "ok" ? "The database is healthy. " : `Database: ${o.pulse.database}. `, link("/system", "More")))]);
    }, destroy: () => floor.destroy() };
  },
};

