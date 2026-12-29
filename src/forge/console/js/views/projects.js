// Projects and what their repository looks like now.
import { el, words } from "../dom.js";
import { button, confirm, diff, empty, facts, head, link, list, pill, section, stamp, table, tabs, toast } from "../kit.js";
import { get, post, remember, demo } from "../data.js";
import { editProject, openProject } from "../project.js";

const health = (p) => pill(p.health === "ok" ? "ok" : p.exists ? p.health : "missing", p.health === "ok" ? "Good" : p.problem || (p.exists ? words(p.health) : "Folder is gone"));
export default {
  every: 8000, load: (_, get) => get("projects"),
  draw: (rows, ctx) => [head("Projects", "The folders FORGE may work in. Agents always work in their own copy.", button("Open a project", () => openProject(ctx))), rows.length ? table("projects", [["Project", (p) => el("span", {}, link("/projects/" + p.id, p.name), el("small", { class: "mono" }, p.path))], ["Made with", (p) => p.stack.join(", ")], ["Branch", (p) => el("span", { class: "mono" }, p.branch || "")], ["Your unsaved files", (p) => (p.changed == null ? "not known" : p.changed), { num: true }], ["Copies", (p) => p.worktrees, { num: true }], ["Workflows", (p) => p.workflows, { num: true }], ["State", health]], rows, { onrow: (p) => ctx.go("/projects/" + p.id), search: (p) => p.name + p.path }) : empty("No projects yet", "Pick a folder and FORGE finds out how to test it.", button("Open a project", () => openProject(ctx)))],
  detail: {
    every: 8000, load: (ctx) => get(demo ? "repository" : "repository/" + ctx.args[0]),
    draw(r, ctx) {
      const p = r.project, remove = (w) => confirm({ title: "Remove this copy?", target: w.path, operation: "Delete the working copy", riskClass: "write_local", effect: `The branch ${w.branch} stays.`, label: "Remove the copy", run: async () => { await post("worktree/remove", { project: p.id, run: w.run_id, task: w.task }); await ctx.refresh(); toast("Removed"); } });
      const commands = (rows) => (rows.length ? el("ul", { class: "plain" }, rows.map((c) => el("li", {}, el("b", {}, c.name), " ", el("code", {}, c.command.join(" "))))) : el("span", { class: "soft" }, "None"));
      return [head(p.name, p.path, button("Ask for work here", () => { remember("project", p.id); ctx.go("/overview?new=1"); }), button("Change its commands", () => editProject(p.path, ctx), "second")), tabs("project", [
        ["overview", "Overview", () => el("div", { class: "twocol" }, facts([["State", health(p)], ["Made with", list(p.stack, "Not known")], ["Branch", el("code", {}, p.branch || "none")], ["At commit", el("code", {}, p.head || "none")], ["Your unsaved files", p.changed == null ? "Not known" : String(p.changed)], ["Remote", p.remotes.length ? list(p.remotes) : "None. FORGE never pushes."], ["Checks", commands(r.checks)], ["Setup", commands(r.setup)], ["Never changed by agents", list(r.protected)]]), el("div", {}, r.architecture && section("How it is built", el("p", {}, r.architecture)), r.conventions.length > 0 && section("House rules", el("ul", {}, r.conventions.map((c) => el("li", {}, c)))), r.skills.length > 0 && section("Its own skills", list(r.skills))))],
        ["commits", "Recent commits", () => table("commits", [["Commit", (c) => el("code", {}, c.sha.slice(0, 9))], ["What", (c) => c.subject], ["When", (c) => stamp(c.at)]], r.commits, { none: "No commits yet." })],
        ["copies", `Working copies (${r.worktrees.length})`, () => table("copies", [["For", (w) => el("span", {}, words(w.task), el("small", { class: "mono" }, w.path))], ["Branch", (w) => el("code", {}, w.branch)], ["State", (w) => words(w.state)], ["Changed files", (w) => (w.changed == null ? "not known" : w.changed), { num: true }], ["Workflow", (w) => w.run_id && link("/workflows/" + w.run_id, w.run_id)], ["", (w) => (w.removable ? button("Remove", () => remove(w), "second") : el("small", { class: "soft" }, w.why)), { sort: false }]], r.worktrees, { none: "No agent is working here, so there are no copies." })],
        ["changes", "Last changes", () => { const run = r.worktrees.find((w) => w.run_id)?.run_id, n = el("div", {}, el("p", { class: "soft pad" }, run ? "Loading" : "No open work here.")); if (run) get(demo ? "diff" : `run/${run}/diff`).then((d) => n.replaceChildren(diff(d.diff)), (e) => n.replaceChildren(el("p", { class: "err" }, e.message))); return n; }],
      ])];
    },
  },
};
