// A small markdown renderer for the chat. It builds DOM nodes (never HTML strings), so nothing the model or a
// user writes can inject markup; links are limited to http, https and mailto.
// Supported: headings, paragraphs, **bold**, *italic*, `code`, fenced code, bullet/numbered lists, > quotes,
// --- rules, [text](url).
(function () {
  const h = (tag, text) => { const e = document.createElement(tag); if (text != null) e.textContent = text; return e; };
  const safeUrl = (u) => /^(https?:\/\/|mailto:)/i.test(u.trim());

  function inline(text, into) {
    const re = /`([^`\n]+)`|\*\*([^*\n]+)\*\*|\*([^*\s][^*\n]*)\*|\[([^\]\n]+)\]\(([^)\s]+)\)/g;
    let last = 0, m;
    while ((m = re.exec(text))) {
      if (m.index > last) into.append(text.slice(last, m.index));
      if (m[1] != null) into.append(h('code', m[1]));
      else if (m[2] != null) { const b = h('strong'); inline(m[2], b); into.append(b); }
      else if (m[3] != null) { const i = h('em'); inline(m[3], i); into.append(i); }
      else if (safeUrl(m[5])) { const a = h('a'); a.href = m[5]; a.target = '_blank'; a.rel = 'noopener noreferrer'; inline(m[4], a); into.append(a); }
      else into.append(m[0]);
      last = re.lastIndex;
    }
    if (last < text.length) into.append(text.slice(last));
  }

  function render(src) {
    const root = h('div'); root.className = 'md';
    const lines = String(src == null ? '' : src).replace(/\r\n?/g, '\n').split('\n');
    let i = 0;
    const isBlock = (l) => /^(```|#{1,6}\s|>\s?|\s*[-*+]\s+|\s*\d+[.)]\s+|(-{3,}|\*{3,})\s*$)/.test(l);
    while (i < lines.length) {
      const l = lines[i];
      if (!l.trim()) { i++; continue; }
      let m;
      if (/^```/.test(l)) {
        const buf = []; i++;
        while (i < lines.length && !/^```\s*$/.test(lines[i])) buf.push(lines[i++]);
        i++;
        const pre = h('pre'); pre.append(h('code', buf.join('\n'))); root.append(pre);
      } else if ((m = /^(#{1,6})\s+(.*?)\s*#*\s*$/.exec(l))) {
        const e = h('h' + m[1].length); inline(m[2], e); root.append(e); i++;
      } else if (/^(-{3,}|\*{3,})\s*$/.test(l)) { root.append(h('hr')); i++; }
      else if (/^>\s?/.test(l)) {
        const buf = [];
        while (i < lines.length && /^>\s?/.test(lines[i])) buf.push(lines[i++].replace(/^>\s?/, ''));
        const q = h('blockquote'); q.append(render(buf.join('\n'))); root.append(q);
      } else if ((m = /^\s*([-*+]|\d+[.)])\s+/.exec(l))) {
        const ordered = /\d/.test(m[1]), list = h(ordered ? 'ol' : 'ul');
        while (i < lines.length && (m = /^\s*([-*+]|\d+[.)])\s+(.*)$/.exec(lines[i])) && /\d/.test(m[1]) === ordered) {
          const li = h('li'); inline(m[2], li); list.append(li); i++;
        }
        root.append(list);
      } else {
        const buf = [];
        while (i < lines.length && lines[i].trim() && (!buf.length || !isBlock(lines[i]))) buf.push(lines[i++]);
        const p = h('p'); buf.forEach((t, k) => { if (k) p.append(h('br')); inline(t, p); }); root.append(p);
      }
    }
    return root;
  }
  window.renderMarkdown = render;
})();
