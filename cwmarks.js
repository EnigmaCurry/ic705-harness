// CW as HTML: prosigns and Q codes marked, with what they mean, CQ and call signs standing out. In a page,
// the line "// {{cwmarks.js}}" is replaced by this file (qso.page): the rig page, the archive, an exported contact.
const esc = s => String(s).replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
const CALL = /^(?:[A-Z0-9]{1,3}\/)?(?:[A-Z]{1,2}|[0-9][A-Z]|[A-Z][0-9])[0-9]{1,2}[A-Z]{1,4}(?:\/[A-Z0-9]{1,4})?$/;
// Prosigns and Q codes in the log, with what they mean from the reference (reference.json).
const SIGNS = {K: "go ahead, anyone", R: "all received", "R~": "a proper Roger: all received, with a very long dash", CL: "closing down, going off the air"};
const QCODES = {};
function readCodes(doc) {
  const walk = p => { (p.pages || []).forEach(walk); for (const b of p.blocks || []) for (const r of b.rows || []) {
    if (b.title === "Prosigns") SIGNS[r[0]] = r[2]; else if ((b.columns || [])[0] === "Code" && /^Q[A-Z]{2}$/.test(r[0])) QCODES[r[0]] = {tell: r[1], ask: r[2]};
  } };
  walk(doc);
}
// `wrong`: the positions that the decoder missed. `own`: a call sign not to mark. <BK> is the prosign keyed as one character,
// BK its letters. From position `soft` on it is a guess that may still change. AR and AS as letters are Arkansas and a word, but AR at the very end is the prosign.
function cwHtml(text, wrong = new Set(), soft = Infinity, own = "") {
  const parts = [...text.matchAll(/<(?:AR|AS|BK|BT|HH|KN|SK)>|R~|[+=<]|\s+|[^\s+=<]+/g)];
  return parts.map((m, n) => {
    const t = m[0], name = t.length > 1 && t[0] === "<" ? t.slice(1, -1) : t, from = m.index + (name === t ? 0 : 1);
    const plain = [...name].map((ch, i) => wrong.has(from + i) ? `<u>${esc(ch)}</u>` : esc(ch)), firm = Math.max(0, soft - from);
    const inner = plain.slice(0, firm).join("") + (firm < plain.length ? `<span class="soft">${plain.slice(firm).join("")}</span>` : "");
    const mark = (kind, title) => `<span class="${kind}" title="${esc(title)}">${inner}</span>`;
    if (name !== t) return mark("prosign one", `${name}: ${SIGNS[name] || "prosign"}`);
    if (t === "+") return mark("prosign", "AR: end of message. Or a plus sign: they are the same in Morse.");
    if (t === "=") return mark("prosign", "BT: new thought, pause. Or an equals sign: they are the same in Morse.");
    if (t !== "AS" && t !== "HH" && Object.hasOwn(SIGNS, t) && (t !== "AR" || !text.slice(m.index + 2).trim())) return mark("prosign", `${t}: ${SIGNS[t]}`);
    const q = /^(Q[A-Z]{2})([?.,]*)$/.exec(t), code = q && QCODES[q[1]];
    if (code) {
      const asks = code.ask && (q[2].includes("?") || (parts[n + 2] || [""])[0] === "?");
      return mark("qcode", `${q[1]}${asks ? "?" : ""}: ${asks ? code.ask : code.tell}`);
    }
    return t === "CQ" ? `<span class="cq">${inner}</span>` : CALL.test(t) && t !== own ? `<span class="station">${inner}</span>` : inner;
  }).join("");
}
