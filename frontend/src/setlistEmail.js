// The setlist as an email: numbered songs with their lengths, section headings, and each "choose a song" folder with
// its choices under one number. Sections that are switched off are left out.
import { playOrder, sequence } from "./setlistTree";

const esc = s => String(s || "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
const clock = s => { const t = Math.max(0, Math.floor(s || 0)); return `${Math.floor(t / 60)}:${String(t % 60).padStart(2, "0")}`; };

export function buildSetlistEmail(name, items, getLiveItem) {
  const order = playOrder(items);
  const numberOf = item => { const i = order.findIndex(p => p.id === item.id); return i >= 0 ? String(i + 1) : ""; };
  const isChooser = item => item.isFolder && item.keycommand && (item.children || []).length > 0;
  const length = item => { const r = getLiveItem(item); return (r.end || 0) - (r.start || 0); };
  const rows = [], lines = [name, ""];
  const cell = "padding:3px 10px;";
  const small = `${cell}color:#888;font-size:12px;white-space:nowrap;text-align:right;`;

  function song(item, depth, number) {
    const title = getLiveItem(item).name || item.name;
    const time = item.infiniteLoop ? "∞" : clock(length(item));
    rows.push(`<tr><td style="${small}">${number}</td><td style="${cell}padding-left:${10 + depth * 20}px;">${esc(title)}</td><td style="${small}">${time}</td></tr>`);
    lines.push(`${"    ".repeat(depth)}${number ? `${number}. ` : "- "}${title}  (${time})`);
  }
  function heading(title, depth, background, edge) {
    rows.push(`<tr><td colspan="3" style="${cell}padding-left:${10 + depth * 20}px;background:${background};border-left:3px solid ${edge};font-weight:bold;">${esc(title)}</td></tr>`);
    lines.push(`${"    ".repeat(depth)}[ ${title} ]`);
  }
  function walk(list, depth) {
    for (const item of list || []) {
      if (item.isContainer) {
        if (item.disabled) continue;
        heading(item.isSoundcheck ? `${item.name} (soundcheck)` : item.name, depth,
          item.isSoundcheck ? "#fffae6" : "#f0f4ff", item.isSoundcheck ? "#f0c040" : "#4a9eff");
        walk(item.children, depth + 1);
      } else if (isChooser(item)) {
        heading(`${numberOf(item)}${numberOf(item) ? ". " : ""}${getLiveItem(item).name || item.name} - pick one`, depth, "#fff8e6", "#f0c040");
        for (const choice of item.children) for (const s of sequence(choice)) song(s, depth + 1, "");
      } else {
        song(item, depth, numberOf(item));
      }
    }
  }
  walk(items, 0);

  // (the running time counts a folder's first choice, or the one set for timing; looping songs are not counted)
  const total = order.filter(i => !i.infiniteLoop).reduce((sum, item) => {
    if (!isChooser(item)) return sum + length(item);
    const choice = item.children[Math.min(item.selectedChildIdx ?? 0, item.children.length - 1)];
    return sum + sequence(choice).reduce((t, s) => t + length(s), 0);
  }, 0);
  lines.push("", `Running time about ${clock(total)}`);
  const html = `<div style="font-family:Arial,sans-serif;font-size:14px;color:#333;max-width:600px;">`
    + `<h2 style="margin:0 0 16px;">${esc(name)}</h2><table style="border-collapse:collapse;width:100%;">${rows.join("")}</table>`
    + `<p style="margin:16px 0 0;padding-top:8px;border-top:1px solid #ddd;color:#666;">Running time about ${clock(total)}</p></div>`;
  return { subject: `SETLIST - ${name}`, html, text: lines.join("\n"), songs: order.length };
}
