// Open a folder and tell FORGE how to check it.
import { $, el } from "./dom.js";
import { button, toast } from "./kit.js";
import { post, remember } from "./data.js";

let picking = false;
export async function openProject(ctx) {
  if (picking) return; picking = true;
  try { const { path } = await post("project/pick"); if (path) setup(await post("project/inspect", { path }), ctx); } catch (e) { toast(e.message, e.remediation, true); } finally { picking = false; }
}
export const editProject = async (path, ctx) => { try { setup(await post("project/inspect", { path }), ctx, true); } catch (e) { toast(e.message, e.remediation, true); } };

function setup(info, ctx, stay) {
  const d = $("modal"), lists = {};
  const row = (list, c = { name: "", command: [] }) => {
    const r = el("div", { class: "cmd" }, el("input", { type: "text", value: c.name, placeholder: "tests", "aria-label": "Name" }), el("input", { type: "text", class: "mono", value: c.command.map((a) => (/[\s"]/.test(a) || !a ? JSON.stringify(a) : a)).join(" "), placeholder: "npm test", "aria-label": "Command" }), button("Remove", () => r.remove(), "quiet"));
    r.base = c; list.append(r);
  };
  const group = (key, title, note) => { const box = (lists[key] = el("div")); info[key].forEach((c) => row(box, c)); if (key === "checks" && !info[key].length) row(box); return el("fieldset", {}, el("legend", {}, el("b", {}, title), " ", note), box, button("Add a command", () => row(box), "quiet")); };
  const read = (key) => [...lists[key].children].map((r) => {
    const [name, command] = r.querySelectorAll("input"), parts = command.value.match(/"(?:[^"\\]|\\.)*"|\S+/g) || [];
    return { ...r.base, name: name.value.trim() || parts[0] || "", command: parts.map((w) => (w[0] === '"' ? JSON.parse(w) : w)) };
  }).filter((c) => c.command.length);
  const name = el("input", { type: "text", value: info.name, "aria-label": "Project name" }), git = el("input", { type: "checkbox" }), err = el("p", { class: "err", role: "alert" });
  const save = async (e) => {
    e.preventDefault(); err.textContent = "";
    try {
      const checks = read("checks"); if (!checks.length) throw new Error("Add at least one command that proves the project works, such as its tests.");
      if (!info.git && !git.checked) throw new Error("FORGE needs a git repository. Tick the box to create one.");
      const { id } = await post("project/save", { path: info.path, name: name.value, setup: read("setup"), checks, create_git: git.checked });
      remember("project", id); d.close(); toast(stay ? "Saved. Resume uses the new commands." : "Project added"); ctx.refresh();
    } catch (x) { err.textContent = x.message; }
  };
  d.replaceChildren(el("form", { onsubmit: save }, el("h2", {}, info.configured ? "Project settings" : "Set up this project"), el("p", { class: "mono soft" }, info.path), el("label", {}, "Name", name), group("checks", "Checks", "must pass before you get the work"), group("setup", "Setup", "runs before the checks, for example an install"),
    !info.git && el("label", { class: "tick" }, git, el("span", {}, `Create a git repository here and commit what is in the folder${info.files ? ` (${info.files} items)` : ""}. Secrets in .env files and dependency folders are left out if there is no .gitignore yet.`)),
    el("p", { class: "soft" }, "Saving writes forge.yaml to the project and commits that file."), err, el("div", { class: "acts" }, el("button", { type: "submit" }, "Save project"), button("Cancel", () => d.close(), "second"))));
  d.showModal();
}
