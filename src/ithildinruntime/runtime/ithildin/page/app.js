// The page `ithildin dashboard` serves: it draws what health.json read, and works nothing out
// a stage stores. What needs a person, each decision's worst state and the run's counts of them,
// and which orders the broker still owes, come from health.py, where tests hold them. Which
// decisions show their stages, and how a time is labelled, are the page's own. Every stored
// string is escaped before it reaches the page, and no element carries an inline style or
// script, so the server's Content-Security-Policy holds.
'use strict';

const TOKEN = new URLSearchParams(location.search).get('t') || '';
const ICON = {ok: '✓', halt: '■', warn: '▲', wait: '…', unread: '?'};
const WORD = {ok: 'Healthy', warn: 'Needs a look', halt: 'Halted', off: 'No account'};
// How long a refresh may take before it is given up, and after how many missed refreshes the
// reading on screen is marked stale.
const TIMEOUT = 50 * 1000;
const STALE = 2;
let DATA = null;
// Set while the reading on screen is older than STALE refreshes, so no verdict reads as current.
let OLD = false;
let NOW = new Date();

const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
const utc = iso => iso.replace('T', ' ').replace('Z', ' UTC');
function local(iso) {
  const d = new Date(iso);
  const o = {hour: 'numeric', minute: '2-digit', second: '2-digit'};
  if (d.toDateString() !== NOW.toDateString()) { o.month = 'short'; o.day = 'numeric'; }
  return d.toLocaleString(undefined, o);
}
function ago(iso) {
  const s = Math.round((NOW - new Date(iso)) / 1000);
  if (s < 60) return 'under a minute ago';
  const m = Math.floor(s / 60), h = Math.floor(m / 60), d = Math.floor(h / 24);
  return d ? `${d} d ${h % 24} h ago` : h ? `${h} h ${m % 60} min ago` : `${m} min ago`;
}
const time = iso => iso ? `<time datetime="${esc(iso)}" data-tip="${esc(utc(iso))}" tabindex="0">${esc(local(iso))}</time>` : '<span class="empty">unknown</span>';
const state = (s, t) => `<span class="state ${esc(s)}"><span class="dot ${esc(s)}"></span>${esc(ICON[s] || '')} ${esc(t)}</span>`;
const gap = '<span class="gap">not stored yet</span>';
const outside = '<span class="outside">outside the tool\'s reach</span>';
const copy = cmd => `<div class="cmd"><code>${esc(cmd)}</code><button type="button" data-copy="${esc(cmd)}">Copy</button></div>`;
const table = (heads, rows) => `<div class="scroll"><table class="stack"><thead><tr>${heads.map(h => `<th>${esc(h)}</th>`).join('')}</tr></thead><tbody>${rows.map(r => `<tr>${r.map((c, i) => `<td data-l="${esc(heads[i])}">${c}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`;

// The verdict as the page shows it. A stale reading keeps a halt as a halt and turns any other
// state into a warning, so an old "Healthy" never reads as current.
function shown(a) {
  if (!OLD) return a.verdict;
  const words = `${a.verdict.words}, as read at ${a.read_at}. Nothing has been read since`;
  return {state: a.verdict.state === 'halt' ? 'halt' : 'warn', words};
}
// The worst of the accounts' verdicts as shown, where an account not reached needs a look and
// a tab with no account reads as off.
function worst(accounts) {
  const s = accounts.map(a => a.verdict ? shown(a).state : a.unopened ? 'warn' : 'off');
  return s.includes('halt') ? 'halt' : s.includes('warn') ? 'warn' : s.includes('ok') ? 'ok' : 'off';
}
function tabs(current) {
  document.getElementById('tabs').innerHTML = DATA.environments.map(e => `<a href="#${esc(e.environment)}" class="${worst(e.accounts)}"${e.environment === current ? ' aria-current="page"' : ''}><span class="dot"></span>${esc(e.environment)}</a>`).join('');
}
// The browser tab's icon carries a dot in the colour of the worst verdict across every
// environment, so a person sees it from another tab. Until a reading arrives, and where the
// tool's table names no account in any environment, it is the board's icon unchanged. An
// icon is a file the server sends, so once the server stops the page cannot load another and
// the icon may stay as last drawn, while the title, which needs no server, carries the verdict
// too.
const ICONS = {ok: 'icon-ok.ico', warn: 'icon-warn.ico', halt: 'icon-halt.ico', off: 'icon.ico'};
const TITLE = 'Ithildin Environment Health';
function mark() {
  const s = worst(DATA.environments.flatMap(e => e.accounts));
  const link = document.getElementById('icon');
  const href = `${ICONS[s]}?t=${encodeURIComponent(TOKEN)}`;
  if (link.getAttribute('href') !== href) link.setAttribute('href', href);
  document.title = s === 'off' ? TITLE : `${WORD[s]} · ${TITLE}`;
}

function verdict(a) {
  const run = a.run;
  const v = shown(a);
  const pin = a.pin.digest;
  const pinned = !run || run.on_pin === null ? 'not known' : run.on_pin ? 'matches the pin' : 'differs from the pin';
  const meta = [
    ['Account', esc(a.account)],
    ['Deployment', esc(a.deployment)],
    ['Newest run', run ? `${esc(run.name)}, ${esc(run.ended)}` : 'none in the last 7 days'],
    ['Release', run && run.releases.length ? `<code>${esc(run.releases.join(', '))}</code>, ${pinned}` : 'not known'],
    ['Pin', a.pin.state === 'stored' ? (pin ? `<code>${esc(pin)}</code>` : 'stored, and names no digest') : a.pin.state === 'unread' ? 'not read' : 'none stored'],
    ['Strategies', run && run.strategies ? esc(run.strategies) : 'not known'],
    ['Strategies\' pin', a.strategies_pin.state === 'stored' ? esc(a.strategies_pin.said || 'stored, and names no choice') : a.strategies_pin.state === 'unread' ? 'not read' : 'none stored'],
    ['Journal', a.journal == null ? 'not read' : `through entry ${esc(a.journal)}`],
    ['Read', time(a.read_at)],
  ];
  return `<section class="verdict ${esc(v.state)}" aria-label="Verdict"><div>${state(v.state, WORD[v.state])}<p class="big">${esc(v.words)}</p><p class="lead">${esc(a.account)} in ${esc(a.environment)}, bucket <code>${esc(a.bucket)}</code></p></div><dl class="meta">${meta.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${v}</dd>`).join('')}</dl></section>`;
}

function needs(a) {
  const items = a.needs;
  const body = items.length ? items.map(x => `<div class="need"><span class="sev ${esc(x.sev)}">${ICON[x.sev]} ${x.sev === 'halt' ? 'Halted' : 'Look'}</span><div><div>${esc(x.what)}</div>${x.at ? `<div class="src">${time(x.at)}, ${esc(ago(x.at))}</div>` : ''}</div>${x.command ? copy(x.command) : ''}</div>`).join('') : `<p class="empty">Nothing needs you: ${esc(shown(a).words)}.</p>`;
  return `<div class="panel"><h2>Needs you${items.length ? ` (${items.length})` : ''}</h2>${body}<p class="src">From the kill switch, the loss stop and each strategy's off switch, each read as pulled, fired or halting where it could not be read, the open halts and the run's halt, the newest decision, the supervisor's heartbeat and monitoring's ping, the release pin, the newest run's orders and every read that failed, worst first. Each command only reads, and none is a clear, because each clear checks what this page cannot see. <code>ithildin status</code> names a fired stop's clear and each entry of a pulled switch.</p></div>`;
}

function tiles(a) {
  const held = a.tiles.drills_held;
  const halts = a.tiles.halts;
  const stop = a.stop.state === 'not fired' && !a.stop.known ? 'not known, the journal was not read' : 'the day\'s loss itself is not stored before the close';
  const t = [
    {l: 'Orders in the newest run', v: a.orders.known ? a.orders.items.length : '?', s: a.orders.known ? `${a.tiles.working} waiting on the broker` : 'journal not read'},
    {l: 'Open halts', v: halts, sev: halts ? 'halt' : 'ok', s: a.halts.missed.length ? 'a halts folder was not listed' : halts ? 'see Needs you' : 'none stand'},
    {l: 'Loss stop', v: a.stop.state === 'fired' ? 'Fired' : a.stop.state === 'unread' ? 'Not read' : 'Not fired', sev: a.tiles.stop, s: stop},
    {l: 'Drills held on the pin', v: a.drills.known && held !== null ? `${held} of ${a.tiles.drills_total}` : '?', s: held !== null ? `of the drills with a record here${a.tiles.drills_other ? `, and ${a.tiles.drills_other} more held on another release, which a gate does not count` : ''}` : a.pin.state === 'unread' ? 'the pin was not read' : a.pin.state === 'none' ? 'no pin is stored' : 'the pin names no digest'},
  ];
  return `<div class="panel"><h2>Key figures</h2><div class="tiles">${t.map(x => `<div class="tile"><div class="l">${esc(x.l)}</div><div class="fig-n">${esc(x.v)}</div><div class="s">${x.sev ? `<span class="sev ${x.sev}">${ICON[x.sev]}</span> ` : ''}${esc(x.s)}</div></div>`).join('')}</div></div>`;
}

// A decision's rows for its stage grid, each stage's stored result and then monitoring's status
// of it. A stage with no result shows as not finished, and a state outside the four health.py's
// `_worst` ranks, stored, not finished, not read and halted, shows as not read, as `_worst` reads it.
function cells(run, d) {
  const known = s => SAID[s] ? s : 'unread';
  const out = run.stages.map(stage => {
    const c = d.cells[stage];
    const s = !c ? 'wait' : known(c.state);
    const tip = !c ? 'No result stored' : c.state === 'ok' ? 'Stored, no halt' : c.state === 'halt' ? `Halted: ${c.reason}. ${c.command}` : 'Its result could not be read';
    return {row: stage, s, tip};
  });
  const st = d.status.state;
  const tip = st === 'none' ? 'Monitoring has stored no status yet' : st === 'ok' ? 'Succeeded' : st === 'halt' ? `Halted at ${d.status.halted.join(', ') || 'a stage it does not name'}` : 'Its status could not be read';
  out.push({row: 'monitoring status', s: st === 'none' ? 'wait' : known(st), tip});
  return out;
}
const SAID = {ok: 'stored at every stage', halt: 'halted', unread: 'not read', wait: 'not finished'};
// Which decisions a person opened or closed, by account, run and time, so a refresh keeps them.
// A decision that is not stored at every stage opens on its own. A person's choice holds only
// while the decision reads as it did when they chose, so a halt that arrives after a person
// closed the decision opens it again.
const CHOSEN = new Map();
function opened(key, worst) {
  const c = CHOSEN.get(key);
  return c && c.worst === worst ? c.open : worst !== 'ok';
}
// Past this many decisions the strip draws each as a small square with its time in its tip, so a
// day of decisions a minute apart takes a few lines.
const DENSE = 60;
// A decision's time without seconds, which a decision's time does not use, in the reader's zone.
// A time shows its date only where, in the reader's zone, it falls on another day than the run's
// first decision, so a run whose decisions share one day there shows no date.
function short(iso, first) {
  const d = new Date(iso);
  const o = {hour: '2-digit', minute: '2-digit', hourCycle: 'h23'};
  if (d.toDateString() !== new Date(first).toDateString()) { o.month = 'short'; o.day = 'numeric'; }
  return d.toLocaleString(undefined, o);
}
// A decision's date and time in the reader's zone, then its UTC instant, for a tip.
const full = iso => `${new Date(iso).toLocaleString(undefined, {dateStyle: 'medium', timeStyle: 'short', hourCycle: 'h23'})}, ${utc(iso)}`;
// A decision at a whole hour carries a marker, so a decision can be found by its time.
const hour = iso => new Date(iso).getMinutes() === 0 ? ' hr' : '';

function grid(a) {
  const run = a.run;
  if (!run) return '<div class="panel"><h2>The newest run</h2><p class="empty">No run of this deployment in the last 7 days.</p></div>';
  const n = run.decisions.length;
  const plan = run.plan ? 'its plan is stored' : 'no plan is stored';
  // How the run ended reads "open", "stopped cleanly" or "halted: <reason>".
  const how = run.ended === 'open' ? 'is open' : run.ended;
  if (!n) return `<div class="panel"><h2>Run ${esc(run.name)}</h2><p class="empty">No decision's result is stored in this run. The run ${esc(how)}, and ${plan}. The page does not tell a holiday, or a session's morning before its first decision, from a decision that never ran, which the dead-man check pages.</p></div>`;
  const first = run.decisions[0].at;
  // Each decision's worst state, and the run's counts of them, come from health.py.
  const ds = run.decisions.map(d => {
    const key = `${a.account}|${run.name}|${d.at}`;
    return {d, cs: cells(run, d), worst: d.worst, key, open: opened(key, d.worst)};
  });
  const counts = run.counts.map(c => `${c.count} ${SAID[c.state] || c.state}`);
  const sum = run.counts.length === 1 && run.counts[0].state === 'ok'
    ? (n === 1 ? "The one decision is stored at every stage, with monitoring's status of it." : `All ${n} decisions stored at every stage, and monitoring's status of each.`)
    : `${n} decision${n === 1 ? '' : 's'}: ${counts.join(', ')}.`;
  const dense = n > DENSE ? ' dense' : '';
  let h = `<p class="lead">${esc(sum)}</p><div class="strip${dense}">`;
  for (const x of ds) {
    const said = SAID[x.worst] || x.worst;
    // A halted square names each halted row's reason and command, so its tip says why.
    const why = x.worst === 'halt' ? ` ${x.cs.filter(c => c.s === 'halt').map(c => `${c.row}: ${c.tip}`).join(' ')}` : '';
    const tip = `${full(x.d.at)}, ${said}.${why} ${x.open ? 'Click to hide its stages.' : 'Click to show its stages.'}`;
    h += `<button type="button" class="cell c-${esc(x.worst)}${hour(x.d.at)}" data-dec="${esc(x.key)}" data-worst="${esc(x.worst)}" aria-expanded="${x.open}" aria-label="${esc(`${short(x.d.at, first)}, ${said}`)}" data-tip="${esc(tip)}">${dense ? '' : `<span>${esc(short(x.d.at, first))}</span>`}${x.worst === 'ok' ? '' : esc(ICON[x.worst] || '')}</button>`;
  }
  h += '</div>';
  const shown = ds.filter(x => x.open);
  if (shown.length) {
    h += `<div class="grid" data-cols="${shown.length}"><div></div>${shown.map(x => `<div class="h${hour(x.d.at)}" data-tip="${esc(full(x.d.at))}" tabindex="0">${esc(short(x.d.at, first))}</div>`).join('')}`;
    for (const [i, row] of shown[0].cs.map(c => c.row).entries()) {
      h += `<div class="status-row">${esc(row)}</div>`;
      for (const x of shown) {
        const c = x.cs[i];
        h += `<div class="cell c-${esc(c.s)}" data-tip="${esc(c.tip)}" tabindex="0">${esc(ICON[c.s] || '')}</div>`;
      }
    }
    h += '</div>';
  }
  const key = r => `<span><b class="c-${r}">${r === 'ok' ? '' : esc(ICON[r])}</b>${esc(SAID[r][0].toUpperCase() + SAID[r].slice(1))}</span>`;
  return `<div class="panel"><h2>Run ${esc(run.name)}, decision by stage</h2>${h}<div class="key">${['ok', 'wait', 'unread', 'halt'].map(key).join('')}</div><p class="src">Each square is one decision, coloured by the worst of its stages' stored results and monitoring's stored status of it. A decision not stored at every stage shows its stages below, and a click shows or hides any decision's. The run ${esc(how)}, and ${plan}.</p></div>`;
}

function checks(a) {
  const b = a.beats;
  const ping = !b.ping ? 'none in the last 24 hours' : b.ping.unread ? 'not read' : `${b.ping.at ? `${time(b.ping.at)}, ${esc(ago(b.ping.at))}` : esc(`at ${b.ping.as_stored}, which names no zone`)}${b.ping.withheld ? ', ping withheld' : ''}`;
  const load = !a.load.known ? 'not listed' : a.load.items.length ? esc(a.load.items.map(c => `${c.parameter} reached its ${c.level} level`).join('; ')) : 'no level claimed';
  const rows = [
    ['Supervisor\'s last heartbeat', !b.supervisor ? 'none in the last 24 hours' : b.supervisor.unread ? 'not read' : `${time(b.supervisor.at)}, ${esc(ago(b.supervisor.at))}`],
    ['Monitoring\'s newest ping record', ping],
    ['The newest run\'s plan', a.run ? (a.run.plan ? 'stored' : 'not stored') : 'no run'],
    ['Load levels monitoring claimed', load],
  ];
  const out = a.outside.map(o => `<li>${esc(o)} ${outside}</li>`).join('');
  return `<div class="panel"><h2>Health checks</h2><div class="list">${rows.map(([k, v]) => `<span>${esc(k)}</span><span class="v">${v}</span>`).join('')}</div><details><summary>What this page cannot read</summary><ul>${out}</ul></details><p class="src">From the heartbeats folder and the run's plan. The owner's confirmations of the push and the email are in the drills panel.</p></div>`;
}

function notes(a) {
  const p = a.pages;
  const rows = p.items.map(n => [time(n.claimed_at), esc(n.reason), esc(n.section), state(n.sent ? 'ok' : 'warn', n.sent ? 'Sent' : 'Claimed, no sent record')]);
  const body = !p.known ? '<p class="empty">The page claims could not be listed.</p>' : rows.length ? table(['Claimed', 'What it said', 'Section', 'Sent'], rows) : '<p class="empty">Monitoring claimed no page in the newest run.</p>';
  return `<div class="panel"><h2>Notifications sent</h2>${body}<p class="src">Monitoring's page claims in the newest run. Every other process's alarm goes through the forwarder on the host and leaves nothing in the store ${outside}. Whether a page was delivered or opened ${gap}</p></div>`;
}

function orders(a) {
  const o = a.orders;
  if (!o.known) return '<div class="panel"><h2>Orders in the newest run</h2><p class="empty">The journal could not be read.</p></div>';
  const rows = o.items.map(x => [time(x.sent_at), esc(x.strategy), esc(x.instrument), `<span class="nowrap">${esc(x.qty)}</span>`, esc(`${x.type} ${x.time_in_force}`), state(x.state === 'Filled' ? 'ok' : x.working ? 'warn' : x.state === 'Intended' || x.state === 'Approved' ? 'wait' : 'off', x.state), esc(x.filled)]);
  const by = a.tiles.by_state.map(([k, n]) => `${n} ${k}`).join(', ');
  return `<div class="panel"><h2>Orders in the newest run</h2>${rows.length ? `<p>${esc(by)}</p>` + table(['Sent', 'Strategy', 'Instrument', 'Qty', 'Type', 'State', 'Filled'], rows) : '<p class="empty">No order in the newest run.</p>'}<p class="src">From the journal, in the order their intents were journaled. Slippage against the decision's quote ${gap}</p></div>`;
}

function stops(a) {
  const s = a.switch, st = a.stop, l = a.lease;
  const rows = [
    ['Kill switch', s.state === 'pulled' ? state('halt', 'Pulled') : s.state === 'unread' ? state('unread', 'Not read, read as pulled') : state('ok', 'Not pulled')],
    ...a.strategies.map(x => [`Strategy ${x.strategy}`, (x.idle ? state('warn', 'Off switch stored, stops nothing') : x.state === 'off' && !x.named ? state('warn', 'Off switch stored') : x.state === 'on' ? state('ok', 'On') : x.state === 'off' ? state('halt', 'Switched off') : state('unread', 'Not read, read as halting')) + (x.runs ? ` ${esc(x.runs)}` : '')]),
    ['Loss stop', st.state === 'fired' ? state('halt', 'Fired') : st.state === 'unread' ? state('unread', 'Not read, so no order is sent') : st.known ? state('ok', 'Not fired') : state('warn', 'No blob stored, and whether a firing stands is not known')],
    ['Lease', l.state === 'held' ? esc(`held, run ${l.run}, restart count ${l.restart_count}`) : l.state === 'unread' ? state('unread', 'Not read') : esc(l.state)],
  ];
  const open = a.halts.open.length ? table(['Id', 'Kind', 'Why', 'Stored'], a.halts.open.map(h => [`<code>${esc(h.id)}</code>`, esc(h.kind), esc(h.reason), time(h.at)])) : '<p class="empty">None open.</p>';
  return `<div class="panel"><h2>Halts, stops and switches</h2><div class="list">${rows.map(([k, v]) => `<span>${esc(k)}</span><span class="v">${v}</span>`).join('')}</div><h2 class="next">Open halts</h2>${open}<p class="src">From the kill switch's entries, each strategy's off switch, the loss stop, the lease and the halts folders, read as execution reads them. The last sort's outcome for a strategy switched off ${gap}</p></div>`;
}

function drills(a) {
  const d = a.drills;
  if (!d.known) return '<div class="panel"><h2>Drills</h2><p class="empty">The drill records could not be listed.</p></div>';
  const yn = v => v === true ? 'arrived' : v === false ? 'missing' : 'none sent';
  const rows = d.items.map(x => [esc(x.row), esc(x.gate), esc(x.session), state(x.held ? 'ok' : 'halt', x.held ? 'Held' : 'Failed'), x.on_pin === null ? 'not known' : x.on_pin ? 'the pin\'s' : 'another', esc(x.strategies), esc(yn(x.push)), esc(yn(x.email)), `${time(x.at)}, ${esc(ago(x.at))}`]);
  return `<div class="panel"><h2>Drills</h2>${rows.length ? table(['Drill', 'Gate', 'Session', 'Outcome', 'Digest', 'Strategies', 'Push', 'Email', 'Recorded'], rows) : '<p class="empty">No drill record of this deployment.</p>'}<p class="src">Each drill's newest record of this deployment. A drill with no record here is not listed. Whether a record counts toward a gate is the gate's rule, which no code reads yet, so the page shows the record's age and marks none expired. The next gate's rows with no passing record ${gap}</p></div>`;
}

function render() {
  if (!DATA) return;
  mark();
  const names = DATA.environments.map(e => e.environment);
  const k = names.includes(location.hash.slice(1)) ? location.hash.slice(1) : names[0];
  tabs(k);
  const env = DATA.environments.find(e => e.environment === k);
  let h = '';
  for (const a of env.accounts) {
    if (a.account === null) {
      h += `<section class="verdict off" aria-label="Verdict"><div>${state('off', 'No account')}<p class="big">No ${esc(env.environment)} account</p><p class="lead">The tool's table of accounts names none here, so nothing reaches it.</p></div></section>`;
    } else if (a.unopened) {
      h += `<section class="verdict warn" aria-label="Verdict"><div>${state('warn', 'Not reached')}<p class="big">${esc(a.account)} was not read</p><p class="lead">${esc(a.unopened)}</p></div></section>`;
    } else {
      h += verdict(a) + `<div class="row2">${needs(a)}${tiles(a)}</div>` + grid(a) + `<div class="row2">${checks(a)}${notes(a)}</div>` + orders(a) + `<div class="row2">${stops(a)}${drills(a)}</div><div class="panel"><h2>Not stored yet</h2><p>${esc(a.not_stored)} ${gap}</p></div>`;
    }
  }
  const view = document.getElementById('view');
  view.innerHTML = h;
  // Column widths are set through the DOM, which the content policy allows where an inline
  // style attribute is refused.
  for (const g of view.querySelectorAll('.grid')) g.style.gridTemplateColumns = `max-content repeat(${g.dataset.cols}, minmax(52px, max-content))`;
}

// Whether the reading on screen is older than STALE refreshes, marking the page so if it is.
function age() {
  const old = Boolean(DATA) && Date.now() - new Date(DATA.read_at) > STALE * (DATA.refresh || 60) * 1000;
  document.body.classList.toggle('stale', old);
  if (old !== OLD) {
    OLD = old;
    render();
  }
  return old;
}
setInterval(age, 5000);

async function refresh() {
  const stop = new AbortController();
  const late = setTimeout(() => stop.abort(), TIMEOUT);
  try {
    const answer = await fetch(`health.json?t=${encodeURIComponent(TOKEN)}`, {cache: 'no-store', signal: stop.signal});
    if (!answer.ok) throw new Error(`the server answered ${answer.status}`);
    DATA = await answer.json();
    NOW = new Date();
    document.getElementById('stamp').innerHTML = `Read ${time(DATA.read_at)}, again every ${esc(DATA.refresh)} seconds. Times in ${esc(Intl.DateTimeFormat().resolvedOptions().timeZone)}.`;
    // A fresh reading clears the stale mark, and one older than the bound keeps it.
    age();
    render();
  } catch (error) {
    const why = error.name === 'AbortError' ? `no answer in ${TIMEOUT / 1000} seconds` : error.message;
    const old = age();
    document.getElementById('stamp').textContent = DATA ? `The last refresh failed: ${why}. The page shows the reading of ${DATA.read_at}${old ? ', which is stale' : ''}.` : `The first refresh failed: ${why}.`;
    if (!DATA) document.title = `Not read · ${TITLE}`;
  } finally {
    clearTimeout(late);
    setTimeout(refresh, ((DATA && DATA.refresh) || 60) * 1000);
  }
}

document.addEventListener('click', e => {
  const d = e.target.closest('button[data-dec]');
  if (d) {
    const k = d.dataset.dec;
    CHOSEN.set(k, {open: d.getAttribute('aria-expanded') !== 'true', worst: d.dataset.worst});
    render();
    const again = [...document.querySelectorAll('button[data-dec]')].find(x => x.dataset.dec === k);
    if (again) again.focus();
    return;
  }
  const b = e.target.closest('button[data-copy]');
  if (!b) return;
  navigator.clipboard.writeText(b.dataset.copy).then(() => { b.textContent = 'Copied'; setTimeout(() => { b.textContent = 'Copy'; }, 1500); });
});
const tip = () => document.getElementById('tip');
function show(e) {
  const el = e.target.closest('[data-tip]');
  if (!el) return;
  const t = tip(); const r = el.getBoundingClientRect();
  t.textContent = el.dataset.tip; t.style.display = 'block';
  t.style.left = `${Math.min(r.left, innerWidth - 290)}px`; t.style.top = `${r.bottom + 6}px`;
}
const hide = () => { tip().style.display = 'none'; };
document.addEventListener('mouseover', show);
document.addEventListener('focusin', show);
document.addEventListener('mouseout', hide);
document.addEventListener('focusout', hide);
addEventListener('scroll', hide, {passive: true});
addEventListener('hashchange', render);
document.addEventListener('DOMContentLoaded', refresh);
