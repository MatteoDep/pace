// The page's data and what it sends. `window.dash`:
//   data(id) -> {status: 'loading' | 'ok' | 'missing' | 'error', data}: a dataset of the bundle, a calc, or one of
//     settings_current, settings_pending, requests_pending (rows with state phone, computer or applied) and
//     requests_refused
//   rows(id): the bundle's dataset of that name, whatever the page itself calls so (a recipe picks its ids freely)
//   calc(id, {inputs, optional, fn}): a dataset worked out from others; an `optional` one that is missing is null
//   draw(name, fn): fills the elements with data-draw="<name>", again whenever something it read changes;
//     draw(name) fills them now
//   onData(fn): called after every change, before the drawings
//   params(), setParams(obj): the page's choices, kept in this browser
//   send(requests), saveSettings(change), refresh(): what goes to the computer
//   state(): the server's state and how the page is doing
// The bundle and every message are untrusted text: they reach the page through textContent only.
(() => {
  'use strict';

  const POLL_FAST_MS = 3000, POLL_SLOW_MS = 60000, TIMEOUT_MS = 20000;
  const BUSY_MS = 10000; // keep polling fast this long after a job was seen: `running` is null between two steps
  const REFRESH_AGE_S = 900;
  const MAX_BATCH = 50; // presses in one POST
  const PARAMS_KEY = 'pace.params';
  // The section that shows an applied request.
  const SECTION = { 'effort.set': 'activity_effort', 'shoe.set': 'shoe_activities', 'weight.add': 'weight' };
  const LOADING = { status: 'loading' }, MISSING = { status: 'missing' };

  const isObject = (v) => typeof v === 'object' && v !== null && !Array.isArray(v);
  const objects = (v) => (Array.isArray(v) ? v.filter(isObject) : []);
  const time = (v) => { const t = typeof v === 'string' ? Date.parse(v) : NaN; return Number.isNaN(t) ? null : t; };

  let server = null;      // the last good /api/state
  let reachable = true;   // whether the last poll got one
  let sections = null;    // dataset id -> {entry, meta} of the last good bundle
  let layout = null;
  let loadedTag = null;   // the state's `bundle` that `sections` belongs to
  let note = null;        // why the last poll failed
  let bundleNote = null;  // why the newest bundle is not on the page
  const sendNotes = { settings: null, requests: null }; // why they stay on this phone
  let refreshNote = null; // why the refresh button did nothing
  let settingsRefused = null;

  // --- the server's answers -------------------------------------------------------------------

  // {status, text, doc}: status 0 when there was no usable answer, doc undefined when it is not JSON.
  async function call(path, body) {
    try {
      const post = { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) };
      const res = await fetch(path, { cache: 'no-store', signal: AbortSignal.timeout(TIMEOUT_MS), ...(body === undefined ? {} : post) });
      const text = await res.text();
      let doc;
      try { doc = JSON.parse(text); } catch { /* an error is plain text */ }
      return { status: res.status, text: text.trim().slice(0, 300), doc };
    } catch {
      return { status: 0, text: '' };
    }
  }

  function why(answer) {
    if (!answer.status) return 'The computer does not answer.';
    if (answer.status === 200) return 'The computer sent an answer this page cannot read.';
    return `The computer answered ${answer.status}${answer.text ? ': ' + answer.text.replace(/\.$/, '') : ''}.`;
  }

  let posts = 0; // answered POSTs: a state asked for before one is out of date

  async function loadState() {
    const before = posts;
    const answer = await call('/api/state');
    const doc = answer.status === 200 && isObject(answer.doc) ? answer.doc : null;
    reachable = doc !== null;
    note = doc ? null : why(answer);
    if (!doc) return;
    if (posts !== before) { again = true; return; }
    server = { ...doc, settings: isObject(doc.settings) ? doc.settings : {}, waiting: objects(doc.waiting),
               outcomes: objects(doc.outcomes), errors: objects(doc.errors) };
    if (server.running) { refreshNote = null; busyUntil = Date.now() + BUSY_MS; asked = false; }
  }

  async function loadBundle() {
    const tag = server && server.bundle;
    if (tag && tag === loadedTag) bundleNote = null;
    if (!tag || tag === loadedTag) return;
    const answer = await call('/api/bundle');
    if (answer.status !== 200 || !isObject(answer.doc)) { bundleNote = 'New data not loaded. ' + why(answer); return; }
    sections = new Map();
    for (const [id, s] of Object.entries(isObject(answer.doc.datasets) ? answer.doc.datasets : {})) {
      if (isObject(s) && Array.isArray(s.rows)) {
        sections.set(id, { entry: { status: 'ok', data: objects(s.rows) }, meta: isObject(s.meta) ? s.meta : {} });
      }
    }
    layout = Array.isArray(answer.doc.layout) ? answer.doc.layout : null;
    loadedTag = tag;
    bundleNote = null;
  }

  // --- what waits on this phone ---------------------------------------------------------------

  // Presses and settings changes without a result yet, oldest first. This is the only place that holds them.
  const outbox = {
    requests: [], settings: [],
    add(kind, rows) { this[kind].push(...rows); },
    drop(kind, ids) { this[kind] = this[kind].filter((r) => !ids.has(r.id)); },
  };

  // The one rule for what leaves the phone: id -> its result. Whatever is not in it is sent again, so an answer
  // that is lost or unexpected never loses a press.
  function results(kind, batch, answer) {
    const done = new Map(), ids = new Set(batch.map((r) => r.id));
    if (kind === 'requests' && answer.status === 200 && isObject(answer.doc)) {
      for (const r of objects(answer.doc.results)) {
        if (ids.has(r.id) && ['waiting', 'applied', 'refused'].includes(r.status)) done.set(r.id, { status: r.status, reason: r.reason });
      }
    }
    if (kind === 'settings' && answer.status === 200 && isObject(answer.doc)) done.set(batch[0].id, { status: 'applied' });
    if (kind === 'settings' && answer.status === 400) done.set(batch[0].id, { status: 'refused', reason: answer.text });
    return done;
  }

  // Shows a result at once; the next state from the server replaces it.
  function record(kind, batch, done, answer) {
    if (kind === 'settings') {
      if (isObject(answer.doc) && isObject(answer.doc.settings) && server) server.settings = answer.doc.settings;
      const res = done.get(batch[0].id);
      if (res.status === 'refused') settingsRefused = res.reason || 'no reason given';
      return;
    }
    if (!server) return;
    for (const r of batch) {
      const res = done.get(r.id);
      if (!res) continue;
      if (res.status === 'waiting') server.waiting = [...server.waiting.filter((w) => w.id !== r.id), r];
      else server.outcomes = [...server.outcomes.filter((o) => o.id !== r.id), { ...r, ...res, time: new Date().toISOString() }];
    }
  }

  const PATHS = { settings: '/api/settings', requests: '/api/requests' };
  const answered = new Map(); // id -> result, for the promises of send and saveSettings
  const sending = { settings: null, requests: null };

  async function sendAll(kind) {
    while (outbox[kind].length) {
      const batch = outbox[kind].slice(0, kind === 'settings' ? 1 : MAX_BATCH);
      const answer = await call(PATHS[kind], kind === 'settings' ? batch[0] : batch);
      const done = results(kind, batch, answer);
      posts += 1;
      if (done.size) {
        record(kind, batch, done, answer);
        outbox.drop(kind, new Set(done.keys()));
        done.forEach((res, id) => answered.set(id, res));
        busyUntil = Date.now() + BUSY_MS;
      }
      sendNotes[kind] = done.size === batch.length ? null : why(answer);
      changed();
      if (sendNotes[kind]) return; // the next poll tries again
    }
  }

  // Sends everything of one kind that waits, one POST at a time. The kinds do not wait for each other: settings
  // that cannot be saved must not hold back presses.
  function flush(kind) {
    sending[kind] ??= sendAll(kind).finally(() => { sending[kind] = null; });
    return sending[kind];
  }

  async function sendRows(kind, rows) {
    outbox.add(kind, rows);
    changed();
    await flush(kind);
    const mine = rows.map((r) => ({ id: r.id, status: 'phone', reason: null, ...answered.get(r.id) }));
    rows.forEach((r) => answered.delete(r.id));
    tick();
    return mine;
  }

  const stamped = (doc) => ({ ...doc, id: crypto.randomUUID(), at: new Date().toISOString() });

  // --- polling --------------------------------------------------------------------------------

  let timer = 0, ticking = false, again = false, busyUntil = 0, asked = false;

  // While the computer does not answer, nobody knows; the last state must not keep the refresh button waiting.
  const jobRuns = () => reachable && (!!(server && server.running) || (asked && Date.now() < busyUntil));
  const waits = () => outbox.requests.length + outbox.settings.length + (server ? server.waiting.length : 0) > 0;

  async function tick() {
    if (ticking) { again = true; return; }
    ticking = true;
    clearTimeout(timer);
    try {
      do {
        again = false;
        await loadState();
        changed();
        if (reachable) {
          await Promise.all([flush('settings'), flush('requests')]);
          await loadBundle();
          changed();
        }
      } while (again);
    } finally {
      ticking = false;
      clearTimeout(timer);
      if (document.visibilityState === 'visible') {
        timer = setTimeout(tick, waits() || jobRuns() || Date.now() < busyUntil ? POLL_FAST_MS : POLL_SLOW_MS);
      }
    }
  }

  async function askRefresh(body) {
    const answer = await call('/api/refresh', body);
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
    askRefresh({ if_older_than_s: REFRESH_AGE_S });
    tick();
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

  function pendingRows() {
    const outcomes = server ? server.outcomes : [], waiting = server ? server.waiting : [];
    const known = new Set([...outcomes, ...waiting].map((r) => r.id));
    return [
      ...outcomes.filter((r) => r.status === 'applied' && !inBundle(withParams(r, { time: r.time }))).map((r) => withParams(r, { state: 'applied' })),
      ...waiting.map((r) => withParams(r, { state: 'computer' })),
      ...outbox.requests.filter((r) => !known.has(r.id)).map((r) => withParams(r, { state: 'phone' })),
    ].sort(byTime);
  }

  // Refused presses, without those the athlete has since replaced by another one for the same thing.
  function refusedRows() {
    const outcomes = server ? server.outcomes : [];
    // a new feel does not replace a refused RPE, nor a weigh-in one of another day
    const replaces = (a, b) => a.op === b.op && (a.op === 'weight.add' ? a.params.date === b.params.date
      : (String(a.params.activity_id) === String(b.params.activity_id) && Object.keys(b.params).every((k) => k in a.params)));
    const all = [...outcomes, ...(server ? server.waiting : []), ...outbox.requests].map((r) => withParams(r, { status: r.status, reason: r.reason, time: r.time }));
    return all.filter((r) => r.status === 'refused' && !all.some((o) => o.id !== r.id && replaces(o, r) && byTime(r, o) < 0)).sort(byTime);
  }

  const BUILT_IN = {
    settings_current: () => (server ? { status: 'ok', data: [server.settings] } : LOADING),
    settings_pending: () => {
      const { id, at, ...change } = Object.assign({}, ...outbox.settings);
      return { status: 'ok', data: Object.keys(change).length ? [change] : [] };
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
    return server && !server.bundle ? MISSING : LOADING;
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
    send: (requests) => sendRows('requests', requests.map(({ op, params: p }) => stamped({ op, params: p }))),
    // {weight_days?, gear?, units?} -> {id, status, reason}
    saveSettings(change) {
      settingsRefused = null;
      return sendRows('settings', [stamped(change)]).then((rows) => rows[0]);
    },
    async refresh() {
      const answer = await askRefresh({});
      refreshNote = answer.status === 200 ? null : 'Not refreshed. ' + why(answer);
      changed();
    },
    state: () => ({
      ...(server || {}), reachable, note: note || refreshNote, bundle_note: bundleNote,
      send_notes: Object.fromEntries(Object.entries(sendNotes).map(([kind, text]) => [kind, outbox[kind].length ? text : null])),
      settings_refused: settingsRefused, refreshing: jobRuns(), layout,
      sections: sections && Object.fromEntries([...sections].map(([id, s]) => [id, { ...s.meta, empty: !s.entry.data.length }])),
    }),
  };

  document.addEventListener('visibilitychange', cameToFront);
  window.addEventListener('online', () => tick());
  document.addEventListener('DOMContentLoaded', cameToFront);
})();
