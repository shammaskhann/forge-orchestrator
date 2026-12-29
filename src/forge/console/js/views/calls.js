// The record of every tool call, also the refused ones.
import { el } from "../dom.js";
import { button, empty, head, table, toast } from "../kit.js";
import { get, demo } from "../data.js";
import { callPanel, callRow } from "./workflows.js";

export default {
  every: demo ? 1200 : 3000, load: (_, get) => get("calls"),
  draw(rows, ctx) {
    const save = async () => { try { const text = demo ? rows : (await get("audit/export")).rows, a = el("a", { href: URL.createObjectURL(new Blob([JSON.stringify(text, null, 2)], { type: "application/json" })), download: "forge-tool-calls.json" }); a.click(); setTimeout(() => URL.revokeObjectURL(a.href), 1000); toast("Saved to your downloads", "Secrets stay hidden in the file."); } catch (e) { toast(e.message, e.remediation, true); } };
    const one = rows.find((c) => String(c.id) === ctx.query.id); if (one) setTimeout(() => callPanel(one));
    return [head("Tool calls", "Agents reach tools only through FORGE's gateway. Each call is written down before it is made.", rows.length > 0 && button("Save as a file", save, "second")), rows.length ? table("calls", callRow, rows, { onrow: callPanel, search: (c) => `${c.integration_id} ${c.operation} ${c.target} ${c.reason}`, filters: [["Integration", (c) => c.integration_id], ["Answer", (c) => (c.decision === "allowed" ? c.status : c.decision)], ["Can do", (c) => c.risk]] }) : empty("No tool has been called yet", "Calls appear here as agents use the tools you allowed.")];
  },
};
