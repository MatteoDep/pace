// What waits on this phone, and the only rules for sending it and letting it go. Shared by the page (a script before
// dash.js) and the service worker (importScripts). `self.outbox`:
//   add(kind, body) -> id: keeps a press (`request`: {op, params}) or a settings change (`settings`) with an id and
//     its time; resolves once it is on the disk, or known to be in the memory of this page only
//   all() -> {rows, sure}: rows [{id, seq, kind, body, kept}], oldest first, in the order of `seq`. `kept` is false for
//     one that is lost when the page closes, `kind` is null for one this version cannot send. `sure` is false when the
//     disk could not be read: the rows are then the last known ones, and one that is missing may still be there
//   discard(id) -> whether it was perhaps being sent at that moment; rejects when it could not be removed
//   flush(timeoutMs) -> true when nothing is left to send; never rejects
//   idle(kind, timeoutMs): resolves when no send of that kind runs any more
//   refused() -> {id, reason, time} of the last settings change the computer refused, as of the last all()
//   onAnswer(fn): fn(kind, rows, done, answer) after each POST of this page or worker; onChange(fn): after a change
//     by another page or the worker
//   call(), why(), keepCopy(), copy(): talking to the server, and the copies of its last answers
(() => {
  'use strict';

  const MAX_BATCH = 50; // presses in one POST
  const DB = 'pace', ITEMS = 'items', FACTS = 'facts', DB_MS = 3000;
  const COPIES = 'pace.data'; // not one of the caches the worker replaces
  const PATHS = { settings: '/api/settings', request: '/api/requests' };
  const KINDS = Object.keys(PATHS);
  const ID = /^[A-Za-z0-9_-]{1,128}$/;

  const isObject = (v) => typeof v === 'object' && v !== null && !Array.isArray(v);

  // --- the server -----------------------------------------------------------------------------

  // {status, text, body, doc}: status 0 when there was no usable answer, doc undefined when it is not JSON.
  async function call(path, body, timeoutMs) {
    try {
      const post = { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) };
      const res = await fetch(path, { cache: 'no-store', signal: AbortSignal.timeout(timeoutMs), ...(body === undefined ? {} : post) });
      const text = await res.text();
      let doc;
      try { doc = JSON.parse(text); } catch { /* an error is plain text */ }
      return { status: res.status, text: text.trim().slice(0, 300), body: text, doc };
    } catch {
      return { status: 0, text: '', body: '' };
    }
  }

  function why(answer) {
    if (!answer.status) return 'The computer does not answer.';
    if (answer.status === 200) return 'The computer sent an answer this page cannot read.';
    return `The computer answered ${answer.status}${answer.text ? ': ' + answer.text.replace(/\.$/, '') : ''}.`;
  }

  async function keepCopy(path, text, tag) {
    try {
      const headers = { 'Content-Type': 'application/json', ETag: tag || '' };
      await (await caches.open(COPIES)).put(path, new Response(text, { headers }));
    } catch { /* no Cache Storage, or full: the page then has nothing to show without the computer */ }
  }

  // {doc, tag} or null.
  async function copy(path) {
    try {
      const res = await (await caches.open(COPIES)).match(path);
      return res ? { doc: await res.json(), tag: res.headers.get('ETag') } : null;
    } catch {
      return null;
    }
  }

  // --- IndexedDB ------------------------------------------------------------------------------

  // Runs fn(transaction); resolves with what it returned once the transaction is complete. A connection for each
  // one, and no version number: a page of another version is then never blocked, nor blocks.
  function transact(mode, fn) {
    return new Promise((resolve, reject) => {
      let db = null, tx = null, over = false, result;
      const end = (settle, value) => {
        if (over) return;
        over = true;
        clearTimeout(timer);
        if (db) db.close();
        settle(value);
      };
      const cancel = (err) => {
        try { if (tx) tx.abort(); } catch { /* it is over already */ }
        end(reject, err);
      };
      const timer = setTimeout(() => cancel(new Error('IndexedDB does not answer')), DB_MS);
      try {
        const open = indexedDB.open(DB);
        open.onupgradeneeded = () => {
          open.result.createObjectStore(ITEMS, { keyPath: 'seq', autoIncrement: true }).createIndex('id', 'body.id');
          open.result.createObjectStore(FACTS, { keyPath: 'name' });
        };
        open.onerror = () => end(reject, open.error);
        open.onsuccess = () => {
          db = open.result;
          if (over) { db.close(); return; }
          try {
            tx = db.transaction([ITEMS, FACTS], mode, { durability: mode === 'readwrite' ? 'strict' : 'default' });
            tx.oncomplete = () => end(resolve, result);
            tx.onabort = () => end(reject, tx.error);
            result = fn(tx);
          } catch (err) {
            cancel(err);
          }
        };
      } catch (err) {
        cancel(err);
      }
    });
  }

  // --- what waits -----------------------------------------------------------------------------

  let memory = [];        // {kind, body, seq, failed}: not on the disk; `failed` once that is known
  let added = 2 ** 50;    // `seq` in memory: after everything on the disk, since a write takes all of the memory along
  let stored = [];        // the rows of the last good read, and those written since
  let refusedNow = null, refusedHere = null; // of the last read; one that could not be stored
  let writing = Promise.resolve(); // the changes, one after the other
  const gone = new Set(); // ids that are done, should removing them from the disk have failed

  const channel = typeof BroadcastChannel === 'undefined' ? null : new BroadcastChannel('pace.outbox');
  const tell = () => { if (channel) channel.postMessage('changed'); };

  function change(fn) {
    const run = writing.then(fn);
    writing = run.catch(() => {});
    return run;
  }

  // Everything in memory goes to the disk together and in order, so a later settings change is never there alone.
  const store = () => change(async () => {
    const rows = memory;
    if (!rows.length) return;
    try {
      const keys = await transact('readwrite', (tx) => {
        if (rows.some((r) => r.kind === 'settings')) tx.objectStore(FACTS).delete('refused');
        return rows.map(({ kind, body }) => tx.objectStore(ITEMS).add({ kind, body }));
      });
      stored = [...stored, ...rows.map(({ kind, body }, i) => shape({ seq: keys[i].result, kind, body }))];
      memory = memory.filter((r) => !rows.includes(r));
      tell();
    } catch {
      rows.forEach((r) => { r.failed = true; });
    }
  });

  const remove = (ids, refused) => change(() => transact('readwrite', (tx) => {
    const items = tx.objectStore(ITEMS);
    ids.forEach((id) => {
      if (id.startsWith('seq:')) { items.delete(Number(id.slice(4))); return; }
      const keys = items.index('id').getAllKeys(id);
      keys.onsuccess = () => keys.result.forEach((key) => items.delete(key));
    });
    if (refused) tx.objectStore(FACTS).put({ name: 'refused', ...refused });
  }));

  // A row may come from another version of this page: one that cannot be sent is shown, never removed.
  function shape(row) {
    const known = KINDS.includes(row.kind) && isObject(row.body) && typeof row.body.id === 'string' && ID.test(row.body.id);
    return { id: known ? row.body.id : 'seq:' + row.seq, seq: row.seq, kind: known ? row.kind : null, body: isObject(row.body) ? row.body : {}, kept: true };
  }

  // {rows, broken}: `broken` when the disk could not be read, and the rows are the last known ones.
  async function read() {
    let broken = false;
    try {
      const [items, refused] = await transact('readonly', (tx) => [tx.objectStore(ITEMS).getAll(), tx.objectStore(FACTS).get('refused')]);
      stored = items.result.map(shape);
      refusedNow = isObject(refused.result) ? refused.result : null;
    } catch {
      broken = true;
    }
    const ids = new Set(stored.map((r) => r.id));
    memory = memory.filter((r) => !(r.failed && ids.has(r.body.id))); // written after all
    const rows = [...stored, ...memory.filter((r) => r.failed).map(({ seq, kind, body }) => ({ id: body.id, seq, kind, body, kept: false }))];
    return { rows: rows.filter((r, i) => !gone.has(r.id) && rows.findIndex((o) => o.id === r.id) === i), broken };
  }

  async function add(kind, body) {
    const row = { kind, body: { ...body, id: crypto.randomUUID(), at: new Date().toISOString() }, seq: ++added, failed: false };
    if (kind === 'settings') { refusedHere = null; refusedNow = null; }
    memory = [...memory, row];
    await store();
    return row.body.id;
  }

  async function discard(id) {
    await writing;
    const row = [...stored, ...memory.map((r) => ({ id: r.body.id, kind: r.kind }))].find((r) => r.id === id);
    const only = memory.some((r) => r.body.id === id);
    memory = memory.filter((r) => r.body.id !== id);
    try {
      await remove([id]);
    } catch (err) {
      if (!only) throw err;
    }
    gone.add(id);
    tell();
    return !!(row && row.kind) && isSending(row.kind);
  }

  // --- sending --------------------------------------------------------------------------------

  // The one rule for what leaves the phone: id -> its result. Whatever is not in it is sent again, so an answer
  // that is lost or unexpected never loses a press.
  function results(kind, batch, answer) {
    const done = new Map(), ids = new Set(batch.map((r) => r.id));
    if (kind === 'request' && answer.status === 200 && isObject(answer.doc) && Array.isArray(answer.doc.results)) {
      for (const r of answer.doc.results.filter(isObject)) {
        if (ids.has(r.id) && ['waiting', 'applied', 'refused'].includes(r.status)) done.set(r.id, { status: r.status, reason: r.reason });
      }
    }
    if (kind === 'settings' && answer.status === 200 && isObject(answer.doc)) done.set(batch[0].id, { status: 'applied' });
    if (kind === 'settings' && answer.status === 400) done.set(batch[0].id, { status: 'refused', reason: answer.text || 'no reason given' });
    return done;
  }

  const answerFns = [], changeFns = [];
  if (channel) channel.onmessage = () => changeFns.forEach((fn) => fn());

  // Settings changes go one at a time and the next only after an answer, so an older one never comes after a newer one.
  async function sendAll(kind, timeoutMs) {
    for (;;) {
      const batch = (await read()).rows.filter((r) => r.kind === kind).slice(0, kind === 'settings' ? 1 : MAX_BATCH);
      if (!batch.length) return;
      const bodies = batch.map((r) => r.body);
      const answer = await call(PATHS[kind], kind === 'settings' ? bodies[0] : bodies, timeoutMs);
      const done = results(kind, batch, answer);
      if (done.size) {
        const [id, res] = [...done][0];
        const refused = kind === 'settings' && res.status === 'refused' ? { id, reason: res.reason, time: new Date().toISOString() } : null;
        done.forEach((_, one) => gone.add(one));
        memory = memory.filter((r) => !done.has(r.body.id));
        try {
          await remove([...done.keys()], refused);
        } catch {
          if (refused) refusedHere = refused; // `gone` keeps it from being sent again by this page
        }
        tell();
      }
      answerFns.forEach((fn) => fn(kind, batch, done, answer));
      if (done.size < batch.length) return; // the next flush tries again
    }
  }

  const LOCK = 'pace.send.';

  // One sender per kind among the page, other pages and the worker. A page that Android froze keeps its lock, so nobody
  // waits longer than timeoutMs: the server takes each id once, whoever sends it.
  async function locked(kind, timeoutMs, fn) {
    let ran = false;
    const run = () => { ran = true; return fn(); };
    try {
      return await navigator.locks.request(LOCK + kind, { signal: AbortSignal.timeout(timeoutMs) }, run);
    } catch (err) {
      if (ran) throw err;
      return run();
    }
  }

  const sending = {}, last = {}, next = {}; // by kind: how many run, the last one, the one that has not started

  // At most one runs and one waits. The one that waits reads the rows when it starts, so it takes what was added before.
  function send(kind, timeoutMs) {
    next[kind] ??= last[kind] = (last[kind] || Promise.resolve()).then(async () => {
      next[kind] = null;
      sending[kind] = true;
      try {
        await locked(kind, timeoutMs, () => sendAll(kind, timeoutMs));
      } catch (err) {
        console.warn('sending:', err);
      } finally {
        sending[kind] = false;
      }
    });
    return next[kind];
  }

  async function isSending(kind) {
    if (sending[kind]) return true;
    try {
      return (await navigator.locks.query()).held.some((l) => l.name === LOCK + kind);
    } catch {
      return false;
    }
  }

  async function flush(timeoutMs) {
    await Promise.all(KINDS.map((kind) => send(kind, timeoutMs)));
    const { rows, broken } = await read();
    return !broken && !rows.some((r) => r.kind);
  }

  self.outbox = {
    add, discard, flush, call, why, keepCopy, copy,
    all: async () => { const { rows, broken } = await read(); return { rows, sure: !broken }; },
    refused: () => refusedNow || refusedHere,
    idle: async (kind, timeoutMs) => { await last[kind]; await locked(kind, timeoutMs, () => {}); },
    onAnswer: (fn) => answerFns.push(fn),
    onChange: (fn) => changeFns.push(fn),
  };
})();
