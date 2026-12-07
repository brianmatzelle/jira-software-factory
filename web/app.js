// The factory's web client. One page: connect Jira, add repositories, talk to the orchestrator, watch runs.
// Live progress is read with fetch (so the token goes in a header, not the URL) from the hub's SSE streams.
// A run's stream is resumed after the last seq this page has: `Last-Event-ID`.
// `#share=<token>` is one run for someone without the factory's key: the same card and the same stream, read through
// /v1/shared/<token>, and nothing else of the page.
'use strict';
const $ = (id) => document.getElementById(id);
const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
let token = localStorage.getItem('factory.token') || '';
let shared = null;                                  // a share link's token, when the page was opened from one
const shareHash = () => (/^#share=(shr_[A-Za-z0-9_-]{32})$/.exec(location.hash) || [])[1] || null;
const auth = () => (token && !shared ? { authorization: 'Bearer ' + token } : {});   // a share link never carries the factory's key
const runPath = (run) => (shared ? '/v1/shared/' + shared : '/v1/runs/' + run);
let factory = null, selected = null, runCtl = null, boardCtl = null, lastSeq = 0, deltaEl = null, deltaRole = null, chatting = false;

async function api(method, path, body) {
  const r = await fetch(path, { method, headers: { ...auth(), ...(body ? { 'content-type': 'application/json' } : {}) },
                                body: body ? JSON.stringify(body) : (method === 'GET' ? undefined : '') });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw Object.assign(new Error(d.message || ('HTTP ' + r.status)), { status: r.status, body: d });
  return d;
}

// -- an SSE stream over fetch: calls on(event, data, id) for each event; resolves when the server ends it
async function sse(path, headers, on, signal) {
  const r = await fetch(path, { headers: { ...auth(), ...headers }, signal });
  if (!r.ok) throw Object.assign(new Error('HTTP ' + r.status), { status: r.status });
  const reader = r.body.getReader(), dec = new TextDecoder();
  let buf = '';
  for (;;) {
    const { value, done } = await reader.read();
    if (done) return;
    buf += dec.decode(value, { stream: true });
    let i;
    while ((i = buf.indexOf('\n\n')) >= 0) {
      const block = buf.slice(0, i); buf = buf.slice(i + 2);
      let ev = 'message', data = '', id = null;
      for (const line of block.split('\n')) {
        if (line.startsWith('event: ')) ev = line.slice(7);
        else if (line.startsWith('data: ')) data += line.slice(6);
        else if (line.startsWith('id: ')) id = line.slice(4);
      }
      if (data) on(ev, JSON.parse(data), id);
    }
  }
}

// -- signing in
let signupAsked = false;
function show(signedIn) {
  $('signin').classList.toggle('hidden', signedIn); $('app').classList.toggle('hidden', !signedIn);
  if (!signedIn && !signupAsked) {                  // "Sign up with Jira" appears only when this host has the app's credentials
    signupAsked = true;
    fetch('/health').then((r) => r.json()).then((h) => { if (h && h.jira_signup === true) $('jira-card').classList.remove('hidden'); }).catch(() => {});
  }
}
// -- #welcome=<code>: the end of signing up with Jira. The code is good once; it buys the new factory's key.
const welcomeHash = () => (/^#welcome=([A-Za-z0-9_-]+)$/.exec(location.hash) || [])[1] || null;
async function openWelcome(code) {
  history.replaceState(null, '', '/');
  try {
    const d = await api('POST', '/v1/welcome', { code });
    token = d.token; localStorage.setItem('factory.token', token);
    await open();
    if (d.kind !== 'session') {                      // a sign-in's token is a session, not the key: nothing to keep
      const n = $('token-once'); n.classList.remove('hidden');
      n.textContent = 'This factory\'s key, shown once. Keep it: it opens the factory here and is the Bearer token for its API. ' + d.token;
    }
  } catch (err) { show(false); $('signin-error').textContent = err.message; }
}
async function open() {
  try { factory = await api('GET', '/v1/factory'); }
  // only the hub's own refusal forgets the key: a read cut short (a reload, the network, a restart of the hub) keeps it for the next try
  catch (e) { if (e.status === 401) { token = ''; localStorage.removeItem('factory.token'); } show(false); if (e.status !== 401) $('signin-error').textContent = e.message + ' (the key is kept: reload to try again)'; return; }
  show(true); renderFactory(); loadChat(); loadBoard(); watchBoard(); openHashRun();
}
// -- a run named in the address: #run=<id>
function hashRun() { const m = /^#run=(\d+)$/.exec(location.hash); return m ? m[1] : null; }
async function openHashRun() {
  const id = hashRun();
  if (!id || !factory || (selected && String(selected.run) === id)) return;
  try { const r = await api('GET', '/v1/runs/' + id); select({ key: r.issue, run: r.id }, true); } catch (e) { /* not this factory's, or not there: the page as usual */ }
}
// -- a share link: this one run, read-only
async function openShared(tok) {
  shared = tok;
  let r;
  try { r = await api('GET', runPath()); }
  catch (e) { shared = null; show(false); $('signin-error').textContent = e.status === 404 ? 'This link is no longer shared.' : e.message; return; }
  document.body.classList.add('shared'); show(true);
  $('fac-name').textContent = r.factory; $('capacity').textContent = 'one run, shared read-only';
  select({ key: r.issue, run: r.id }, true);
}
window.addEventListener('hashchange', () => { if (shared || shareHash()) location.reload(); else openHashRun(); });
$('open-form').addEventListener('submit', (e) => { e.preventDefault(); token = $('open-token').value.trim(); localStorage.setItem('factory.token', token); $('signin-error').textContent = ''; open(); });
$('make-form').addEventListener('submit', async (e) => {
  e.preventDefault(); $('signin-error').textContent = '';
  try {
    const d = await api('POST', '/v1/factories', { name: $('make-name').value, invite: $('make-invite').value });
    token = d.token; localStorage.setItem('factory.token', token);
    await open();
    const n = $('token-once'); n.classList.remove('hidden');
    n.textContent = 'This factory\'s key, shown once. Keep it: it opens the factory here and is the Bearer token for its API. ' + d.token;
    history.replaceState(null, '', '/');
  } catch (err) { $('signin-error').textContent = err.message; }
});
$('signout').addEventListener('click', async () => {
  try { await api('DELETE', '/v1/session'); } catch (e) { /* forget the token anyway */ }
  localStorage.removeItem('factory.token'); location.reload();
});

// "Waiting for Deploy: KAN-11 (!4), KAN-12 (!5) and 1 other commit", each ticket and merge request a link when there is one to go to.
function waitingLine(pend, auto, gitUrl) {
  const span = el('span', 'muted'), shown = pend.tickets.slice(0, 8), more = pend.tickets.length - shown.length;
  span.append('  ' + (auto ? 'Deploying: ' : 'Waiting for Deploy: '));
  const link = (text, href) => { if (!href) return document.createTextNode(text); const a = el('a', null, text); a.href = href; a.target = '_blank'; a.rel = 'noopener'; return a; };
  const parts = shown.map((t) => {
    const f = document.createDocumentFragment();
    f.append(link(t.key, t.issue_url));
    if (t.pr_number != null) { f.append(' ('); f.append(link('!' + t.pr_number, gitUrl && t.pr_url ? gitUrl + t.pr_url : null)); f.append(')'); }
    return f;
  });
  if (more > 0) parts.push(`${more} more`);
  if (pend.others) parts.push(pend.tickets.length ? `${pend.others} other commit${pend.others === 1 ? '' : 's'}` : `${pend.others} commit${pend.others === 1 ? '' : 's'}`);
  parts.forEach((p, i) => { if (i) span.append(i === parts.length - 1 ? ' and ' : ', '); span.append(p); });
  return span;
}
let gitPassword = '', gitPassShown = false;
function showGitPass() {
  $('git-pass').textContent = gitPassShown ? gitPassword : '••••••••';
  $('git-pass-toggle').textContent = gitPassShown ? 'Hide' : 'Show';
}
document.addEventListener('click', e => { if (e.target.id === 'git-pass-toggle') { gitPassShown = !gitPassShown; showGitPass(); } });

function renderFactory() {
  $('fac-name').textContent = factory.name;
  $('hook-url').textContent = factory.webhook_url; $('hook-secret').textContent = factory.webhook_secret;
  const c = factory.capacity;
  $('capacity').textContent = `${c.under_way} of ${c.runs_at_once} runs under way on this host` + (c.queued ? `, ${c.queued} queued` : '');
  const ul = $('repos'); ul.replaceChildren();
  for (const r of factory.repos) {
    const li = el('li'); li.append(el('strong', null, r.name), el('span', 'muted', r.description ? '  ' + r.description : ''));
    if (r.app_host) {                                   // a served app: its address, and how its last deploy went
      const line = el('div', 'app'), a = el('a', null, r.app_host); a.href = 'https://' + r.app_host; a.target = '_blank'; a.rel = 'noopener';
      const st = r.app_state === 'live' ? 'live' : r.app_state === 'failed' ? 'failed' : 'deploying';
      line.append(a, el('span', 'badge ' + (st === 'live' ? 'merged' : st === 'failed' ? 'failed' : 'coding'), st + (r.app_live ? ' · ' + r.app_live.slice(0, 7) : '')));
      const pend = r.app_kind === 'self' ? r.app_pending : null;
      const waiting = pend && (pend.tickets.length || pend.others);
      if (r.app_kind === 'self') {
        if (pend && !waiting) line.append(el('span', 'muted', '  this factory: up to date'));
        else if (waiting) line.append(waitingLine(pend, r.app_auto, factory.git_url));
        else line.append(el('span', 'muted', r.app_auto ? '  this factory: a merge restarts it' : '  this factory: a merge waits for Deploy'));
      }
      if (st === 'failed' || (r.app_kind === 'self' && st === 'live' && (!pend || (waiting && !r.app_auto)))) {
        const b = el('button', 'quiet', st === 'failed' ? 'Deploy again' : 'Deploy main');
        b.addEventListener('click', async () => { b.disabled = true; try { await api('POST', `/v1/apps/${encodeURIComponent(r.name)}/deploy`); } catch (e) { $('repo-error').textContent = e.message; } refreshFactory(); });
        line.append(b, el('div', 'muted', r.app_error || ''));
      }
      if (r.app_dns && r.app_dns !== 'ok') line.append(el('div', 'muted', 'its DNS record was not made: ' + r.app_dns));
      li.append(line);
    }
    ul.append(li);
  }
  const sel = $('repo-template');
  if (!sel.options.length) {
    for (const t of factory.templates || []) { const o = new Option(t.name + (t.app ? ' (served)' : ''), t.name); o.title = t.description; sel.append(o); }
  }
  if (!factory.repos.length) ul.append(el('li', 'muted', 'None yet. Add one so tickets have somewhere to go.'));
  const g = factory.git;
  $('git-box').classList.toggle('hidden', !g);
  if (g) { $('git-url').textContent = g.url; $('git-url').href = g.url; $('git-user').textContent = g.user; gitPassword = g.password; showGitPass(); }
  const j = factory.jira || {};
  $('jira-state').textContent = j.connected ? `on, as ${j.email}` + `, merged tickets go to ${j.done_transition || 'done'}` : 'off';
  if (document.activeElement.closest('#jira-form') === null) { $('jira-site').value = j.site || ''; $('jira-email').value = j.email || ''; $('jira-done').value = j.done_transition || ''; }
  renderOauth(j.oauth || {}, j);
  $('not-set-up').classList.toggle('hidden', factory.set_up !== false);
  $('policy').textContent = JSON.stringify(factory.policy, null, 2); $('policy-version').textContent = factory.policy_version;
}
// The "Connect Jira" card's OAuth part: nothing when the hub has no app; a button, or the connection's state.
function renderOauth(oa, j) {
  const box = $('oauth-box'), manual = $('manual');
  box.classList.toggle('hidden', !oa.available);
  manual.classList.toggle('bare', !oa.available);
  if (!oa.available) { manual.open = true; box.replaceChildren(); return; }
  if (box.contains(document.activeElement) && box.dataset.state === (oa.connected && !oa.error ? 'on' : 'off')) return;   // do not rebuild under a person typing
  const err = el('p', 'error');
  const connectBtn = (label) => {
    const b = el('button', null, label);
    b.addEventListener('click', async () => {
      b.disabled = true; err.textContent = '';
      try { const r = await api('POST', '/v1/factory/jira/oauth'); location.assign(r.url); }
      catch (e) { err.textContent = e.message; b.disabled = false; }
    });
    return b;
  };
  const privacy = el('p', 'muted small', null), pl = el('a', null, 'Privacy'); pl.href = '/privacy'; pl.target = '_blank'; pl.rel = 'noopener'; privacy.append(pl);
  const kids = [];
  if (oa.connected && !oa.error) {
    box.dataset.state = 'on';
    kids.push(el('p', null, `Connected to ${oa.site}.`));
    if (oa.events) kids.push(el('p', 'muted', `Tickets from ${(oa.projects || []).join(', ')} arrive here.`));
    else if (oa.webhook_error) kids.push(el('p', 'error', `Tickets are not arriving yet: ${oa.webhook_error}`));
    else kids.push(el('p', 'muted', 'Setting up...'));
    const form = el('form', 'row');
    const done = el('input'); done.placeholder = "move merged tickets to (blank: the site's done status)"; done.autocomplete = 'off'; done.value = j.done_transition || '';
    form.append(done, el('button', null, 'Save'));
    form.addEventListener('submit', async (e) => {
      e.preventDefault(); err.textContent = '';
      try { await api('PUT', '/v1/factory/jira', { done_transition: done.value.trim() }); await refreshFactory(); } catch (x) { err.textContent = x.message; }
    });
    const off = el('button', 'quiet', 'Disconnect');
    off.addEventListener('click', async () => {
      err.textContent = '';
      try { await api('DELETE', '/v1/factory/jira/oauth'); await refreshFactory(); } catch (x) { err.textContent = x.message; }
    });
    kids.push(form, el('div', 'row'), err);
    kids[kids.length - 2].append(off);
    if (!oa.owner) {
      kids.push(el('p', 'muted', 'Signing in with Jira is off for this factory'), connectBtn('Turn on sign-in with Jira'));
    }
    if (manual.dataset.touched !== '1') manual.open = false;
  } else {
    box.dataset.state = 'off';
    if (oa.error) kids.push(el('p', 'error', oa.error));
    kids.push(connectBtn(oa.error ? 'Connect again' : 'Connect Jira'),
      el('p', 'muted', "One click: you approve on Atlassian's page, and tickets start arriving. The factory acts in Jira as the person who approves."), privacy, err);
    if (manual.dataset.touched !== '1') manual.open = false;
  }
  box.replaceChildren(...kids);
}
$('manual').addEventListener('toggle', (e) => { if (!e.target.classList.contains('bare')) e.target.dataset.touched = '1'; });
async function refreshFactory() { try { factory = await api('GET', '/v1/factory'); renderFactory(); } catch (e) { /* the next change tries again */ } }
$('jira-form').addEventListener('submit', async (e) => {
  e.preventDefault(); $('jira-error').textContent = '';
  try {
    await api('PUT', '/v1/factory/jira', { site: $('jira-site').value.trim(), email: $('jira-email').value.trim(), token: $('jira-token').value.trim(), done_transition: $('jira-done').value.trim() });
    $('jira-token').value = ''; await refreshFactory();
  } catch (err) { $('jira-error').textContent = err.message; }
});
$('jira-clear').addEventListener('click', async () => {
  $('jira-error').textContent = '';
  try { await api('PUT', '/v1/factory/jira', {}); await refreshFactory(); } catch (err) { $('jira-error').textContent = err.message; }
});
$('repo-form').addEventListener('submit', async (e) => {
  e.preventDefault(); $('repo-error').textContent = '';
  try { await api('POST', '/v1/repos', { name: $('repo-name').value, description: $('repo-desc').value, template: $('repo-template').value }); $('repo-name').value = $('repo-desc').value = ''; refreshFactory(); }
  catch (err) { $('repo-error').textContent = err.message; }
});

// -- the orchestrator
function chatLine(line) {
  const b = line.body || {}, m = el('div', 'msg ' + line.role);
  m.append(el('span', 'who', line.role === 'you' ? 'you' : line.role === 'orchestrator' ? 'orchestrator' : line.role === 'policy' ? 'policy applied' : 'factory'));
  const md = (t) => window.renderMarkdown ? window.renderMarkdown(t) : document.createTextNode(t);
  const rich = line.role === 'orchestrator'; // the model writes markdown; what people type stays as typed
  if (b.parts && b.parts.length) for (const p of b.parts) m.append(p.text != null ? (rich ? md(p.text.trim()) : document.createTextNode(p.text.trim() + '\n')) : el('span', 'step', '$ ' + p.step));
  else m.append(rich ? md(b.text || '') : document.createTextNode(b.text || ''));
  if (b.error) m.append(el('span', 'step', 'stopped: ' + b.error));
  return m;
}
async function loadChat() {
  const d = await api('GET', '/v1/chat'); const box = $('chat'); box.replaceChildren(...d.lines.map(chatLine)); box.scrollTop = box.scrollHeight;
  $('chat-send').disabled = d.busy;
}
// the box is as tall as its text, up to the stylesheet's max-height; past that it scrolls
function growChat() {
  const t = $('chat-text'); t.style.height = 'auto';
  const h = t.scrollHeight + t.offsetHeight - t.clientHeight; if (!t.scrollHeight) return;
  t.style.height = h + 'px'; t.style.overflowY = h > parseFloat(getComputedStyle(t).maxHeight) ? 'auto' : 'hidden';
}
$('chat-text').addEventListener('input', growChat);
window.addEventListener('resize', growChat);
// Enter sends, as it did in the one-line box; Shift+Enter is a new line
$('chat-text').addEventListener('keydown', (e) => {
  if (e.key !== 'Enter' || e.shiftKey || e.isComposing || e.keyCode === 229) return;
  e.preventDefault();
  if (!$('chat-send').disabled) $('chat-form').requestSubmit();
});
$('chat-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const text = $('chat-text').value.trim(); if (!text) return;
  $('chat-text').value = ''; growChat(); $('chat-send').disabled = true; chatting = true;
  const box = $('chat'); let live = null;
  // streamed text is re-rendered as markdown as it grows, in a node that follows the last step line
  const liveText = (node, t) => {
    let cur = node.lastChild && node.lastChild.dataset && node.lastChild.dataset.raw != null ? node.lastChild : null;
    if (!cur) { cur = el('div'); cur.dataset.raw = ''; node.append(cur); }
    cur.dataset.raw += t; cur.replaceChildren(window.renderMarkdown(cur.dataset.raw));
  };
  const say = (node) => { box.append(node); box.scrollTop = box.scrollHeight; };
  try {
    const r = await fetch('/v1/chat', { method: 'POST', headers: { authorization: 'Bearer ' + token, 'content-type': 'application/json' }, body: JSON.stringify({ text }) });
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).message || 'HTTP ' + r.status);
    const reader = r.body.getReader(), dec = new TextDecoder(); let buf = '';
    for (;;) {
      const { value, done } = await reader.read(); if (done) break;
      buf += dec.decode(value, { stream: true });
      let i;
      while ((i = buf.indexOf('\n')) >= 0) {
        const raw = buf.slice(0, i); buf = buf.slice(i + 1); if (!raw.trim()) continue;
        const ev = JSON.parse(raw);
        if (ev.type === 'line') { if (ev.line.role === 'orchestrator' && live) { live.remove(); live = null; } say(chatLine(ev.line)); }
        else if (ev.type === 'status' && ev.text) { if (!live) { live = el('div', 'msg orchestrator'); say(live); } live.append(el('span', 'step', ev.text)); }
        else if (ev.type === 'delta') { if (!live) { live = el('div', 'msg orchestrator'); say(live); } liveText(live, ev.text); box.scrollTop = box.scrollHeight; }
        else if (ev.type === 'tool') { if (!live) { live = el('div', 'msg orchestrator'); say(live); } live.append(el('span', 'step', '$ ' + (ev.input_summary || ev.name))); }
        else if (ev.type === 'error') { say(el('div', 'msg system', ev.message)); }
      }
    }
  } catch (err) { say(el('div', 'msg system', err.message)); }
  if (live) live.remove();
  chatting = false; $('chat-send').disabled = false; refreshFactory(); loadBoard();
});

// -- the board
async function loadBoard() {
  const d = await api('GET', '/v1/issues'); const tb = $('board').tBodies[0]; tb.replaceChildren();
  $('board-empty').classList.toggle('hidden', d.issues.length > 0);
  for (const i of d.issues) {
    const tr = el('tr'); if (selected && selected.issue === i.key) tr.className = 'sel';
    const st = i.state || 'none';
    tr.append(el('td', null, i.key), el('td', null, i.summary), el('td', null, i.repo || '—'), el('td', null, i.run ? `#${i.run}` + (i.attempt > 1 ? ` (try ${i.attempt})` : '') : '—'));
    // no run yet and no route fits: the orchestrator is deciding where it goes, or set it aside (its reason is the tooltip)
    const asked = !i.state && (i.dispatch === 'wanted' || i.dispatch === 'asking'), held = !i.state && i.dispatch === 'held';
    const badge = el('span', 'badge ' + (asked ? 'queued' : st), i.state ? i.state + (i.rounds ? ` · round ${i.rounds}` : '') : asked ? 'orchestrator deciding' : held ? 'not placed' : (i.status || 'seen'));
    if (held && i.dispatch_note) badge.title = i.dispatch_note;
    const td = el('td'); td.append(badge); tr.append(td);
    tr.addEventListener('click', () => select(i));
    tb.append(tr);
  }
  if (selected) { const cur = d.issues.find((x) => x.key === selected.issue); if (cur && cur.run !== selected.run) select(cur); else if (cur) runMeta(); }
}
async function watchBoard() {
  if (boardCtl) boardCtl.abort(); boardCtl = new AbortController();
  for (;;) {
    // the factory also starts turns with the orchestrator (a ticket no route fits), so the conversation is re-read too
    try { await sse('/v1/stream', {}, (ev) => { if (ev === 'board') { loadBoard(); refreshFactory(); if (!chatting) loadChat().catch(() => {}); } }, boardCtl.signal); }
    catch (e) { if (boardCtl.signal.aborted) return; }
    await new Promise((r) => setTimeout(r, 2000));
  }
}

// -- one run, live
function select(i, fromHash) {
  if (i.run && !fromHash && hashRun() !== String(i.run)) history.replaceState(null, '', '#run=' + i.run);
  selected = { issue: i.key, run: i.run }; lastSeq = 0; deltaEl = null;
  $('run-card').classList.remove('hidden'); $('trace').replaceChildren();
  $('run-title').textContent = i.run ? `${i.key} · run #${i.run}` : i.key;
  for (const tr of $('board').tBodies[0].rows) tr.classList.toggle('sel', tr.cells[0].textContent === i.key);
  if (runCtl) runCtl.abort();
  runMeta();
  if (i.run) follow(i.run); else $('trace').append(el('p', 'ev status', 'No run yet for this ticket. It starts when the ticket moves to the trigger status with a route, or with "Run again".'));
}
async function runMeta() {
  if (!selected) return;
  $('run-retry').classList.toggle('hidden', false);
  if (!selected.run) { $('run-meta').textContent = ''; $('run-cancel').classList.add('hidden'); $('run-share').classList.add('hidden'); $('share-box').classList.add('hidden'); return; }
  try {
    const r = await api('GET', runPath(selected.run));
    if (shared) $('run-title').textContent = `${r.issue} · run #${r.id} · ${r.summary}`;
    $('run-share').classList.toggle('hidden', !!r.share_token); $('share-box').classList.toggle('hidden', !r.share_token);
    if (r.share_token) $('share-url').value = location.origin + '/#share=' + r.share_token;
    const over = ['merged', 'failed', 'cancelled'].includes(r.state);
    $('run-cancel').classList.toggle('hidden', over); $('run-retry').classList.toggle('hidden', !over);
    $('run-meta').textContent = [`state: ${r.state}`, r.queue_position ? `queue position ${r.queue_position}, waiting for ${r.waiting_for}` : '',
      `repo: ${r.repo}`, `branch: ${r.branch}`, r.box ? `VM: ${r.box}` : '', r.pr_number ? `merge request !${r.pr_number}` : '',
      r.rounds ? `review rounds: ${r.rounds}` : '', Number(r.cost_usd) ? `$${Number(r.cost_usd).toFixed(2)}` : '', r.error ? `error: ${r.error}` : ''].filter(Boolean).join('  ·  ');
    if (r.pr_url && factory && factory.git_url) { const a = el('a', null, ' open merge request !' + r.pr_number); a.href = factory.git_url + r.pr_url; a.target = '_blank'; a.rel = 'noopener'; $('run-meta').append(a); }
  } catch (e) { $('run-meta').textContent = e.message; }
}
function traceEvent(kind, d) {
  const t = $('trace'), stick = t.scrollTop + t.clientHeight >= t.scrollHeight - 30;
  if (kind === 'delta') {
    if (!deltaEl || deltaRole !== d.role) { deltaEl = el('p', 'ev delta ' + d.role); deltaEl.append(el('span', 'role', d.role + ': ')); deltaRole = d.role; t.append(deltaEl); }
    deltaEl.append(document.createTextNode(d.text));
  } else {
    deltaEl = null;
    let text = '', cls = 'ev ' + kind;
    if (kind === 'state') { text = '— ' + d.state + (d.repo ? ` (${d.repo}${d.grouping ? ', one VM per ' + d.grouping : ''})` : '') + (d.error ? ': ' + d.error : ''); runMeta(); }
    else if (kind === 'status') text = d.text;
    else if (kind === 'turn') text = d.phase === 'start' ? `${d.role}'s turn begins in ${d.box}` : `${d.role}'s turn ended${d.ok ? '' : ': ' + d.error}${d.cost_usd ? ` ($${d.cost_usd.toFixed(2)})` : ''}`;
    else if (kind === 'tool') text = `${d.name} ${d.summary}`.trim();
    else if (kind === 'pr') text = `merge request !${d.number} ${d.action}` + (d.title ? `: ${d.title}` : '');
    else if (kind === 'review') { cls += d.verdict === 'approved' ? '' : ' changes'; text = `review by ${d.by}: ${d.verdict === 'approved' ? 'APPROVED' : 'CHANGES REQUESTED'}\n${d.body}` + (d.comments || []).map((c) => `\n  ${c.path}:${c.line || '?'}  ${c.body}`).join(''); }
    else if (kind === 'jira') { if (d.told) text = 'Jira ticket was told: ' + String(d.text || '').split('\n')[0]; else if (d.error) text = "Jira wasn't told (" + d.error + ')'; else return; }
    else if (kind === 'error') text = d.text + (d.retry_in_s ? `  (try ${d.try} of ${d.of}; again in ${d.retry_in_s} s)` : '');
    else text = JSON.stringify(d);
    t.append(el('p', cls, text));
  }
  if (stick) t.scrollTop = t.scrollHeight;
}
async function follow(run) {
  runCtl = new AbortController(); const ctl = runCtl; let ended = false;
  while (!ended && !ctl.signal.aborted) {
    try {
      $('run-conn').textContent = 'live';
      await sse(runPath(run) + '/stream', lastSeq ? { 'last-event-id': String(lastSeq) } : {}, (ev, d, id) => {
        if (ev === 'end') { ended = true; return; }
        if (id && Number(id) <= lastSeq) return;          // never shown twice
        if (id) lastSeq = Number(id);
        traceEvent(ev, d);
      }, ctl.signal);
    } catch (e) { if (ctl.signal.aborted) return; }
    if (!ended) { $('run-conn').textContent = `reconnecting after event ${lastSeq}`; await new Promise((r) => setTimeout(r, 1500)); }
  }
  if (ended) { $('run-conn').textContent = 'ended'; runMeta(); }
}
$('run-cancel').addEventListener('click', async () => { if (selected && selected.run) { try { await api('POST', `/v1/runs/${selected.run}/cancel`); } catch (e) { $('run-meta').textContent = e.message; } } });
$('run-share').addEventListener('click', async () => {
  if (!selected || !selected.run) return;
  try { await api('POST', `/v1/runs/${selected.run}/share`); await runMeta(); $('share-url').select(); } catch (e) { $('run-meta').textContent = e.message; }
});
$('share-stop').addEventListener('click', async () => {
  if (!selected || !selected.run) return;
  try { await api('DELETE', `/v1/runs/${selected.run}/share`); await runMeta(); } catch (e) { $('run-meta').textContent = e.message; }
});
$('share-url').addEventListener('focus', (e) => e.target.select());
$('run-retry').addEventListener('click', async () => {
  if (!selected) return;
  try { const d = await api('POST', `/v1/issues/${encodeURIComponent(selected.issue)}/runs`); await loadBoard(); select({ key: selected.issue, run: d.run }); }
  catch (e) { $('run-meta').textContent = e.message; }
});

const joining = location.pathname === '/join';
if (joining) $('open-card').classList.add('hidden');
if (welcomeHash()) openWelcome(welcomeHash()); else if (shareHash()) openShared(shareHash()); else if (token && !joining) open(); else show(false);

// each column of the page can be minimized or expanded; the choice is kept in this browser
(() => {
  let saved = {};
  try { saved = JSON.parse(localStorage.getItem('factory.cols') || '{}'); } catch (e) { saved = {}; }
  document.querySelectorAll('.col[data-col]').forEach((col) => {
    const btn = col.querySelector('.col-toggle');
    const set = (min) => { col.classList.toggle('min', min); btn.setAttribute('aria-expanded', String(!min)); };
    set(!!saved[col.dataset.col]);
    btn.addEventListener('click', () => {
      const min = !col.classList.contains('min'); set(min); saved[col.dataset.col] = min;
      try { localStorage.setItem('factory.cols', JSON.stringify(saved)); } catch (e) { /* private mode */ }
    });
  });
})();
