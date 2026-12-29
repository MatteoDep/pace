// The page's data and what it sends, on top of outbox.js. `window.dash`:
//   data(id) -> {status: 'loading' | 'ok' | 'missing' | 'error', data}: a dataset of the bundle, a calc, or one of
//     settings_current, settings_pending, requests_pending (rows with state phone, memory, computer or applied) and
//     requests_refused
//   rows(id): the bundle's dataset of that name, whatever the page itself calls so (a recipe picks its ids freely)
//   calc(id, {inputs, optional, fn}): a dataset worked out from others; an `optional` one that is missing is null
//   draw(name, fn): fills the elements with data-draw="<name>", again whenever something it read changes;
//     draw(name) fills them now
//   onData(fn): called after every change, before the drawings
//   params(), setParams(obj): the page's choices, kept in this browser
//   send(requests), saveSettings(change), refresh(): what goes to the computer
//   discard(id): removes a change that waits on this phone
//   unsaved(fn): fn() tells whether a form holds input that a reload would lose
//   state(): the server's state and how the page is doing; without an answer of the computer only what stays true
// The bundle and every message are untrusted text: they reach the page through textContent only.
(() => {
  'use strict';

  const POLL_FAST_MS = 3000, POLL_SLOW_MS = 60000;
  const TIMEOUT_MS = 10000, BUNDLE_TIMEOUT_MS = 20000;
  const FRONT_TIMEOUT_MS = 3000; // the first question after the page opens: then it says it is offline
  const LATE_MS = 60000; // after opening, ask again soon: a phone can take seconds to reach the computer
  const SYNC_MS = 500, OPEN_MS = 1500; // the longest a press waits for the sync tag, and the first draw for the copies
  const NUDGE_MS = 1000, MAX_NUDGES = 5; // for a new worker to take over by itself
  const STUCK_KEY = 'pace.reloaded';
  const BUSY_MS = 10000; // keep polling fast this long after a job was seen: `running` is null between two steps
  const REFRESH_AGE_S = 900;
  const PARAMS_KEY = 'pace.params';
  // The section that shows an applied request.
  const SECTION = { 'effort.set': 'activity_effort', 'shoe.set': 'shoe_activities', 'weight.add': 'weight' };
  const LOADING = { status: 'loading' }, MISSING = { status: 'missing' };

  const isObject = (v) => typeof v === 'object' && v !== null && !Array.isArray(v);
  const objects = (v) => (Array.isArray(v) ? v.filter(isObject) : []);
  const sleep = (ms) => new Promise((resolve) => { setTimeout(resolve, ms); });
  const time = (v) => { const t = typeof v === 'string' ? Date.parse(v) : NaN; return Number.isNaN(t) ? null : t; };

  let server = null;      // the last good /api/state
  let reachable = null;   // whether the last poll got one; null before the first, with `server` perhaps an old copy
  let sections = null;    // dataset id -> {entry, meta} of the last good bundle
  let layout = null;
  let loadedTag = null;   // the state's `bundle` that `sections` belongs to
  let silent = false;     // whether it failed without any answer
  let note = null;        // why the last poll failed
  let bundleNote = null;  // why the newest bundle is not on the page
  const sendNotes = { settings: null, request: null }; // why they stay on this phone
  let refreshNote = null; // why the refresh button did nothing
  let discardNote = null; // why a change could not be discarded

  // --- the server's answers -------------------------------------------------------------------

  let posts = 0; // answered POSTs: a state asked for before one is out of date
  let answeredAt = 0, quick = false;
  let savedState = null; // the text of the copy

  const tidy = (doc) => ({ ...doc, settings: isObject(doc.settings) ? doc.settings : {}, waiting: objects(doc.waiting),
                           outcomes: objects(doc.outcomes), errors: objects(doc.errors) });

  // Whether the computer answered at all.
  async function loadState() {
    const before = posts, settled = [...limbo].filter(([, l]) => l.ready).map(([id]) => id);
    const answer = await outbox.call('/api/state', undefined, quick ? FRONT_TIMEOUT_MS : TIMEOUT_MS);
    quick = false;
    const doc = answer.status === 200 && isObject(answer.doc) ? answer.doc : null;
    if (doc && posts !== before) { again = true; return true; }
    reachable = doc !== null;
    silent = answer.status === 0;
    note = doc ? null : outbox.why(answer);
    if (!doc) return answer.status > 0;
    answeredAt = Date.now();
    server = tidy(doc);
    settled.forEach((id) => limbo.delete(id));
    if (server.running) { refreshNote = null; busyUntil = Date.now() + BUSY_MS; asked = false; }
    if (answer.body !== savedState) { savedState = answer.body; outbox.keepCopy('/api/state', answer.body); }
    return true;
  }

  function openBundle(doc, tag) {
    sections = new Map();
    for (const [id, s] of Object.entries(isObject(doc.datasets) ? doc.datasets : {})) {
      if (isObject(s) && Array.isArray(s.rows)) {
        sections.set(id, { entry: { status: 'ok', data: objects(s.rows) }, meta: isObject(s.meta) ? s.meta : {} });
      }
    }
    layout = Array.isArray(doc.layout) ? doc.layout : null;
    loadedTag = tag;
  }

  async function loadBundle() {
    const tag = server && server.bundle;
    if (tag && tag === loadedTag) bundleNote = null;
    if (!tag || tag === loadedTag) return;
    const answer = await outbox.call('/api/bundle', undefined, BUNDLE_TIMEOUT_MS);
    if (answer.status !== 200 || !isObject(answer.doc)) { bundleNote = 'New data not loaded. ' + outbox.why(answer); return; }
    openBundle(answer.doc, tag);
    bundleNote = null;
    outbox.keepCopy('/api/bundle', answer.body, tag);
  }

  // The last answers, drawn before the computer is asked. They may come from another version of this page.
  async function openCopies() {
    const [state, bundle] = await Promise.all([outbox.copy('/api/state'), outbox.copy('/api/bundle'), readHeld()]);
    if (state && isObject(state.doc) && !server) server = tidy(state.doc);
    if (bundle && isObject(bundle.doc) && !sections) openBundle(bundle.doc, bundle.tag);
    changed();
    if (held.length) askSync(); // Chrome may have given up on them
  }

  // --- what waits on this phone ---------------------------------------------------------------

  let held = [];             // the outbox's rows as of the last read
  let sure = false;          // whether that read worked: if not, a row that is missing says nothing
  let reads = 0, lastRead = 0, outOfDate = 0; // reads begun, the last one used, and up to which one an answer came since
  // id -> {row, discarded, ready}: rows that left the outbox without an answer to this page, sent by the worker or
  // another page, or discarded while being sent. Only a state asked for once they are `ready` tells what became of them.
  const limbo = new Map();
  const answered = new Map(); // id -> result, for the promises of send and saveSettings
  const discarded = new Set();

  async function readHeld() {
    let n, now;
    do { n = ++reads; now = await outbox.all(); } while (n <= outOfDate);
    if (n < lastRead) return;
    lastRead = n;
    sure = now.sure;
    const ids = new Set(now.rows.map((r) => r.id));
    const left = held.filter((r) => !ids.has(r.id) && !answered.has(r.id) && !discarded.has(r.id));
    if (!sure) { held = [...left, ...now.rows]; return; }
    left.forEach((row) => limbo.set(row.id, { row, ready: true }));
    held = now.rows;
    if (left.length) tick();
  }

  // Shows a result at once; the next state from the server replaces it.
  function record(kind, rows, done, answer) {
    if (!server) return;
    if (kind === 'settings') {
      if (!isObject(answer.doc) || !isObject(answer.doc.settings)) return;
      server.settings = answer.doc.settings;
      // they go in order, so this answer has every earlier change in it, also those the worker sent
      held = held.filter((r) => r.kind !== 'settings' || r.seq > rows[0].seq);
      limbo.forEach((l, id) => { if (l.row.kind === 'settings' && !l.discarded) limbo.delete(id); });
      return;
    }
    for (const { id, body } of rows) {
      const res = done.get(id);
      if (!res) continue;
      if (res.status === 'waiting') server.waiting = [...server.waiting.filter((w) => w.id !== id), body];
      else server.outcomes = [...server.outcomes.filter((o) => o.id !== id), { ...body, ...res, time: new Date().toISOString() }];
    }
  }

  outbox.onAnswer((kind, rows, done, answer) => {
    posts += 1;
    outOfDate = reads;
    if (done.size) {
      record(kind, rows, done, answer);
      held = held.filter((r) => !done.has(r.id));
      done.forEach((res, id) => answered.set(id, res));
      busyUntil = Date.now() + BUSY_MS;
    }
    sendNotes[kind] = done.size === rows.length ? null : outbox.why(answer);
    changed();
  });
  outbox.onChange(async () => { await readHeld(); changed(); });

  async function flush() {
    await outbox.flush(TIMEOUT_MS);
    await readHeld();
    changed();
  }

  // What became of a change after a flush. The worker may have sent it: then this page got no answer.
  function fate(id, kind) {
    if (held.some((r) => r.id === id)) return { status: 'phone' };
    if (answered.has(id)) return answered.get(id);
    if (discarded.has(id)) return { status: 'discarded' };
    if (!sure) return { status: 'phone' };
    const refused = outbox.refused();
    if (kind === 'settings') return refused && refused.id === id ? { status: 'refused', reason: refused.reason } : { status: 'applied' };
    return { status: 'waiting' };
  }

  let adding = 0, persisted = false;

  async function sendRows(kind, bodies) {
    adding += 1;
    if (!persisted) {
      persisted = true;
      try { navigator.storage.persist().catch(() => {}); } catch { /* the browser decides alone what it keeps */ }
    }
    const ids = await Promise.all(bodies.map((body) => outbox.add(kind, body)));
    await readHeld();
    adding -= 1;
    ids.forEach((id, i) => { // sent by the worker before this page could read it
      if (fate(id).status === 'waiting') limbo.set(id, { row: { id, kind, kept: true, body: { ...bodies[i], id, at: new Date().toISOString() } }, ready: true });
    });
    changed();
    await askSync(); // before sending: the phone may be locked right now
    await flush();
    const mine = ids.map((id) => ({ id, reason: null, ...fate(id, kind) }));
    ids.forEach((id) => answered.delete(id));
    tick();
    return mine;
  }

  async function discard(id) {
    const row = held.find((r) => r.id === id);
    if (!row) return;
    discardNote = null;
    discarded.add(id);
    try {
      if (await outbox.discard(id)) { // the computer may have it: say so until it is known
        const entry = { row, discarded: true, ready: false };
        limbo.set(id, entry);
        outbox.idle(row.kind, TIMEOUT_MS).then(() => { entry.ready = true; tick(); });
      }
    } catch {
      discarded.delete(id);
      discardNote = 'The change was not discarded: this browser did not let the page remove it. Try again.';
    }
    await readHeld();
    changed();
    tick();
  }

  // --- polling --------------------------------------------------------------------------------

  let timer = 0, ticking = false, again = false, busyUntil = 0, asked = false;
  let frontAt = 0; // when the page opened or came back

  // While the computer does not answer, nobody knows; the last state must not keep the refresh button waiting.
  const jobRuns = () => reachable && (!!(server && server.running) || (asked && Date.now() < busyUntil));
  const waits = () => held.some((r) => r.kind) || limbo.size > 0 || (server !== null && server.waiting.length > 0);
  const late = () => !reachable && Date.now() - frontAt < LATE_MS;

  async function tick() {
    if (ticking) { again = true; return; }
    ticking = true;
    clearTimeout(timer);
    try {
      await opened;
      do {
        again = false;
        const answers = await loadState();
        changed();
        if (answers) await Promise.all([flush(), reachable && loadBundle().then(changed)]);
      } while (again);
    } finally {
      ticking = false;
      clearTimeout(timer);
      if (document.visibilityState === 'visible') {
        timer = setTimeout(tick, waits() || jobRuns() || late() || Date.now() < busyUntil ? POLL_FAST_MS : POLL_SLOW_MS);
      }
    }
  }

  async function askRefresh(body) {
    const answer = await outbox.call('/api/refresh', body, TIMEOUT_MS);
    if (answer.status === 200 && isObject(answer.doc) && answer.doc.started) {
      asked = true;
      busyUntil = Date.now() + BUSY_MS;
      changed();
    }
    tick();
    return answer;
  }

  function cameToFront() {
    if (document.visibilityState !== 'visible') { clearTimeout(timer); return; }
    frontAt = Date.now();
    quick = true;
    if (frontAt - answeredAt > 2 * POLL_SLOW_MS) reachable = null; // what it said before may be over
    if (registration) {
      registration.update().catch(() => {}); // an installed page can stay open for weeks
      nudge();
    }
    changed();
    askRefresh({ if_older_than_s: REFRESH_AGE_S });
    tick();
  }

  // --- the service worker ---------------------------------------------------------------------

  let registration = null; // once it has an active worker
  let outdated = false, reloading = false;
  const unsaved = [];

  // Asks for a send in the background, for when this page is closed or frozen before its own send is through.
  async function askSync() {
    if (!registration || !registration.sync) return;
    await Promise.race([registration.sync.register('outbox').catch(() => {}), sleep(SYNC_MS)]);
  }

  // Chrome now and then leaves a new worker waiting although it asked to take over. Asking again helps sometimes, a
  // reload more often; after one reload the version is left for a later open.
  let nudging = 0, nudged = null, nudges = 0, stuck = false;
  function nudge() {
    clearTimeout(nudging);
    nudging = setTimeout(() => {
      const worker = registration.waiting;
      if (!worker) { stuck = false; reloadMark('removeItem'); return; }
      if (document.visibilityState !== 'visible' || reloadMark('getItem')) return;
      if (worker !== nudged) { nudged = worker; nudges = 0; }
      if (nudges === MAX_NUDGES) { stuck = true; moveOn(); return; }
      nudges += 1;
      worker.postMessage('take over');
      nudge();
    }, NUDGE_MS);
  }

  // The mark of a reload for a version that still waits, which outlives the reload. Undefined when it cannot be kept.
  function reloadMark(method) {
    try { return sessionStorage[method](STUCK_KEY, '1'); } catch { return undefined; }
  }

  // Loads the new version of the page, once, as soon as a reload loses no input.
  function moveOn() {
    if (!(outdated || stuck) || reloading || adding || held.some((r) => !r.kept)) return;
    if (unsaved.some((fn) => fn())) return;
    if (!outdated) {
      stuck = false;
      reloadMark('setItem');
      if (!registration.waiting || !reloadMark('getItem')) return; // without the mark this could go on for ever
    }
    reloading = true;
    location.reload();
  }

  if (navigator.serviceWorker) {
    navigator.serviceWorker.addEventListener('message', (ev) => { if (ev.data === 'new version') { outdated = true; moveOn(); } });
    navigator.serviceWorker.ready.then((reg) => {
      registration = reg;
      if (held.length) askSync();
      const watch = () => {
        const worker = reg.installing;
        if (!worker) return;
        worker.addEventListener('statechange', () => {
          if (worker.state === 'installed') reloadMark('removeItem'); // it belonged to the version before
          nudge();
        });
      };
      reg.addEventListener('updatefound', watch);
      watch();
      nudge();
    });
    // without it the page still works, but only while the computer answers
    navigator.serviceWorker.register('sw.js', { updateViaCache: 'none' }).catch(() => {});
  }

  // --- datasets -------------------------------------------------------------------------------

  const calcs = new Map();
  let version = 0;       // of everything a dataset may depend on
  let paramsVersion = 0; // calcs may read params()
  const cache = new Map(); // id -> {version, raw, json, entry}

  // Whether the bundle already shows an applied request, so that it no longer has to be drawn on top of it.
  function inBundle(row) {
    if (!sections) return false;
    const section = sections.get(SECTION[row.op]);
    if (!section) return true; // the recipe leaves this section out
    const { meta } = section, p = row.params;
    const made = time(meta.generated), applied = time(row.time);
    if (meta.stale || made === null || applied === null || made <= applied) return false;
    const plain = (v) => String(v).toLowerCase().replace(/-/g, '');
    return !objects(meta.errors).some(({ parent }) => {
      if (!isObject(parent)) return false;
      if (row.op === 'effort.set') return String(parent.id) === String(p.activity_id);
      // the new shoe's list, or one whose kept rows still hold the activity
      return row.op === 'shoe.set' && (plain(parent.uuid) === plain(p.gear_uuid) || section.entry.data.some((r) =>
        r['parent.uuid'] === parent.uuid && String(r.activity_id) === String(p.activity_id)));
    });
  }

  const byTime = (a, b) => (time(a.at) ?? 0) - (time(b.at) ?? 0);
  const withParams = (r, more) => ({ id: r.id, op: r.op, at: r.at, params: isObject(r.params) ? r.params : {}, ...more });

  // What waits on this phone, and what the worker sent since the last state.
  const mine = (kind) => [...[...limbo.values()].filter((l) => !l.discarded).map((l) => l.row), ...held].filter((r) => r.kind === kind);

  // A list of the server's state. An old one does not know what became of a change that is still here.
  function theirs(list) {
    const rows = server ? server[list] : [];
    if (reachable) return rows;
    const ids = new Set(mine('request').map((r) => r.id));
    return rows.filter((r) => !ids.has(r.id));
  }

  // `old`: known from an earlier answer only.
  function pendingRows() {
    const outcomes = theirs('outcomes'), waiting = theirs('waiting'), old = reachable ? {} : { old: true };
    const known = new Set([...outcomes, ...waiting].map((r) => r.id));
    return [
      ...outcomes.filter((r) => r.status === 'applied' && !inBundle(withParams(r, { time: r.time }))).map((r) => withParams(r, { state: 'applied', ...old })),
      ...waiting.map((r) => withParams(r, { state: 'computer', ...old })),
      ...mine('request').filter((r) => !known.has(r.id)).map((r) => withParams(r.body, { state: r.kept ? 'phone' : 'memory' })),
    ].sort(byTime);
  }

  // Refused presses, without those the athlete has since replaced by another one for the same thing.
  function refusedRows() {
    // a new feel does not replace a refused RPE, nor a weigh-in one of another day
    const replaces = (a, b) => a.op === b.op && (a.op === 'weight.add' ? a.params.date === b.params.date
      : (String(a.params.activity_id) === String(b.params.activity_id) && Object.keys(b.params).every((k) => k in a.params)));
    const all = [...theirs('outcomes'), ...theirs('waiting'), ...mine('request').map((r) => r.body)].map((r) => withParams(r, { status: r.status, reason: r.reason, time: r.time }));
    return all.filter((r) => r.status === 'refused' && !all.some((o) => o.id !== r.id && replaces(o, r) && byTime(r, o) < 0)).sort(byTime);
  }

  const BUILT_IN = {
    settings_current: () => (server ? { status: 'ok', data: [server.settings] } : LOADING),
    settings_pending: () => {
      const { id, at, ...change } = Object.assign({}, ...mine('settings').map((r) => r.body));
      return { status: 'ok', data: Object.keys(change).length ? [change] : [], sure };
    },
    requests_pending: () => ({ status: 'ok', data: pendingRows() }),
    requests_refused: () => ({ status: 'ok', data: refusedRows() }),
  };

  function runCalc(id, spec) {
    const inputs = spec.inputs.map(data);
    if (spec.last && spec.last.params === paramsVersion && inputs.every((e, i) => e === spec.last.inputs[i])) return spec.last.entry;
    const optional = spec.optional || [];
    const bad = ['error', 'missing', 'loading'].find((s) => inputs.some((e, i) => e.status === s && !(s === 'missing' && optional.includes(spec.inputs[i]))));
    let entry;
    try {
      entry = bad ? { status: bad } : { status: 'ok', data: spec.fn(...inputs.map((e) => (e.status === 'ok' ? e.data : null))) };
    } catch (err) {
      console.warn(`dataset ${id}:`, err);
      entry = { status: 'error' };
    }
    spec.last = { params: paramsVersion, inputs, entry };
    return entry;
  }

  const BUNDLE = 'bundle:'; // before the ids of `rows`; no dataset or calc has a colon in its name

  function bundled(id) {
    if (sections) return sections.has(id) ? sections.get(id).entry : MISSING;
    return (server && !server.bundle) || reachable === false ? MISSING : LOADING;
  }

  let reading = null; // the ids the running drawing reads

  // The same object for as long as the content is the same: that is how a drawing knows it is up to date.
  function data(id) {
    if (reading) reading.add(id);
    const had = cache.get(id);
    if (had && had.version === version) return had.entry;
    const raw = id.startsWith(BUNDLE) ? bundled(id.slice(BUNDLE.length)) : calcs.has(id) ? runCalc(id, calcs.get(id)) : Object.hasOwn(BUILT_IN, id) ? BUILT_IN[id]() : bundled(id);
    if (had && had.raw === raw) { had.version = version; return had.entry; }
    const json = JSON.stringify(raw);
    const entry = had && had.json === json ? had.entry : raw;
    cache.set(id, { version, raw, json, entry });
    return entry;
  }

  // --- drawing --------------------------------------------------------------------------------

  const draws = new Map(); // name -> {fn, reads: [[id, entry]] or null before the first time}
  const listeners = [];
  const widths = new WeakMap();
  let day = new Date().toDateString();
  let queued = false;

  const resized = new ResizeObserver((entries) => {
    const names = new Set(entries.map((e) => e.target).filter((el) => el.clientWidth && el.clientWidth !== widths.get(el)).map((el) => el.dataset.draw));
    if (names.size) setTimeout(() => names.forEach((name) => draw(name)));
  });

  function run(name) {
    const spec = draws.get(name);
    if (!spec) return;
    const outer = reading;
    reading = new Set();
    document.querySelectorAll(`[data-draw="${CSS.escape(name)}"]`).forEach((el) => {
      try {
        spec.fn(el);
      } catch (err) { // one broken part leaves the others working
        console.warn(`drawing ${name}:`, err);
        el.replaceChildren(Object.assign(document.createElement('div'), { className: 'tl-fail', textContent: 'Failed to load' }));
      }
      widths.set(el, el.clientWidth);
      resized.observe(el);
    });
    spec.reads = [...reading].map((id) => [id, data(id)]);
    reading = outer;
  }

  function render(all) {
    queued = false;
    if (new Date().toDateString() !== day) { day = new Date().toDateString(); all = true; } // drawings show "today"
    listeners.forEach((fn) => { try { fn(); } catch (err) { console.warn('onData:', err); } });
    for (const [name, spec] of draws) {
      if (all || !spec.reads || spec.reads.some(([id, entry]) => data(id) !== entry)) run(name);
    }
    moveOn();
  }

  function changed() {
    version += 1;
    if (!queued) { queued = true; queueMicrotask(render); }
  }

  function draw(name, fn) {
    if (!fn) { run(name); return; }
    draws.set(name, { fn, reads: null });
    changed(); // not at once: the rest of the script it uses has not run yet
  }

  let params = {};
  try {
    const kept = JSON.parse(localStorage.getItem(PARAMS_KEY));
    if (isObject(kept)) params = kept;
  } catch { /* a private window, or not ours */ }

  window.dash = {
    data, draw,
    rows: (id) => data(BUNDLE + id),
    calc(id, spec) { calcs.set(id, spec); cache.delete(id); changed(); },
    onData(fn) { listeners.push(fn); changed(); },
    params: () => ({ ...params }),
    setParams(change) {
      params = { ...params, ...change };
      try { localStorage.setItem(PARAMS_KEY, JSON.stringify(params)); } catch { /* kept for this visit only */ }
      paramsVersion += 1;
      version += 1;
      render(true);
    },
    colors: [1, 2, 3, 4].map((n) => `var(--cds-series-${n})`),
    // [{op, params}] -> [{id, status, reason}], status `phone` for one that could not be sent yet; never rejects
    send: (requests) => sendRows('request', requests.map(({ op, params: p }) => ({ op, params: p }))),
    // {weight_days?, gear?, units?} -> {id, status, reason}
    saveSettings: (change) => sendRows('settings', [change]).then((rows) => rows[0]),
    discard,
    unsaved: (fn) => unsaved.push(fn),
    async refresh() {
      const answer = await askRefresh({});
      refreshNote = answer.status === 200 ? null : 'Not refreshed. ' + outbox.why(answer);
      changed();
    },
    state: () => ({
      ...(reachable ? server || {} : {}), reachable, offline: reachable === false && silent, note: note || refreshNote, bundle_note: bundleNote, discard_note: discardNote,
      send_notes: Object.fromEntries(Object.entries(sendNotes).map(([kind, text]) => [kind, held.some((r) => r.kind === kind) ? text : null])),
      // {id, kind, body, kept, discarded}; those the computer has by now are among the requests
      held: [...held, ...[...limbo.values()].filter((l) => l.discarded).map((l) => ({ ...l.row, discarded: true }))]
        .filter((r) => !reachable || ![...server.waiting, ...server.outcomes].some((o) => o.id === r.id)),
      settings_refused: outbox.refused(), refreshing: !!jobRuns(), layout,
      sections: sections && Object.fromEntries([...sections].map(([id, s]) => [id, { ...s.meta, empty: !s.entry.data.length }])),
    }),
  };

  const opened = Promise.race([openCopies(), sleep(OPEN_MS)]);
  document.addEventListener('visibilitychange', cameToFront);
  document.addEventListener('change', () => moveOn()); // a form may be empty again
  window.addEventListener('online', () => tick());
  document.addEventListener('DOMContentLoaded', cameToFront);
})();
