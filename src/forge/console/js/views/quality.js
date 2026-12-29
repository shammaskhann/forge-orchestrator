// Did it pass, and where is the proof.
import { el, percent } from "../dom.js";
import { empty, head, link, pill, section, stamp, table } from "../kit.js";

const mark = (v) => pill(v == null ? "pending" : v ? "passed" : "failed", v == null ? "Not decided" : v ? "Passed" : "Failed");
export default {
  every: 6000, load: (_, get) => get("quality"),
  draw(q, ctx) {
    if (!q.runs.length) return [head("Quality"), empty("Nothing has been checked yet", "FORGE runs your project's own checks on finished work and keeps the output here.")];
    const gates = q.runs.flatMap((r) => r.gates.map((g) => ({ ...g, run: r, id: `${r.run_id}${g.task_id}${g.name}${g.at}` }))), finds = q.runs.flatMap((r) => r.findings.map((f, i) => ({ ...f, run: r, id: r.run_id + i })));
    return [head("Quality", "FORGE runs these checks itself. An agent's word that something works does not count."), el("div", { class: "stats big" }, [[q.passed, "passed"], [q.failed, "failed"], [q.undecided, "not decided"]].map(([n, t]) => el("div", {}, el("b", {}, String(n)), t))),
      section("Checks", table("gates", [["Check", (g) => el("span", {}, el("b", {}, g.name), el("small", {}, g.detail))], ["Result", (g) => mark(g.passed)], ["Proof", (g) => (g.evidence ? el("code", {}, g.evidence) : el("span", { class: "soft" }, "None kept"))], ["Workflow", (g) => link(`/workflows/${g.run.run_id}${g.task_id ? "?task=" + g.task_id : ""}`, g.run.title)], ["When", (g) => g.at && stamp(g.at), { sort: (g) => g.at }]], gates, { search: (g) => `${g.name} ${g.detail} ${g.run.title}`, filters: [["Result", (g) => (g.passed == null ? "pending" : g.passed ? "passed" : "failed")], ["Project", (g) => g.run.project]] })),
      section("What the reviewer found", table("findings", [["Finding", (f) => el("span", {}, f.issue, f.suggestion && el("small", {}, f.suggestion))], ["How bad", (f) => pill({ blocker: "bad", major: "bad", critical: "bad" }[f.severity] || "warn", f.severity)], ["File", (f) => el("code", {}, f.file || "")], ["Workflow", (f) => link("/workflows/" + f.run.run_id, f.run.title)]], finds, { none: "Nothing open.", filters: [["How bad", (f) => f.severity]] })),
      section("Test coverage", table("cover", [["Workflow", (r) => link("/workflows/" + r.run_id, r.title)], ["Tests", (r) => (r.tests ? `${r.tests.passed ?? "?"} passed, ${r.tests.failed ?? "?"} failed` : "No report")], ["Covered", (r) => (r.coverage == null ? "No report" : percent(r.coverage)), { num: true, sort: (r) => r.coverage }]], q.runs, { size: 10 }), el("p", { class: "soft" }, "Coverage shows only when the project's checks write a report FORGE can read (coverage.xml, lcov or coverage-summary.json)."))];
  },
};
