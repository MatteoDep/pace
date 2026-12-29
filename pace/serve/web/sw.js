// The service worker: opens the page without the computer, and sends in the background what waits on this phone.
// The server fills in the version, a hash of every file of this folder, and the files' names.
'use strict';

importScripts('outbox.js');

const PAGES = 'pace.page.';
const CACHE = PAGES + '__VERSION__';
const FILES = '__FILES__'.split(' ');
const TIMEOUT_MS = 20000;

// All files or none: when one fails, the version before stays at work.
self.addEventListener('install', (ev) => ev.waitUntil((async () => {
  try {
    // addAll takes no answer but a 2xx; a redirect would be another site's page
    await (await caches.open(CACHE)).addAll(FILES.map((name) => new Request(name, { cache: 'reload', redirect: 'error' })));
  } catch (err) {
    await caches.delete(CACHE);
    throw err;
  }
  await self.skipWaiting();
})()));

self.addEventListener('message', (ev) => { if (ev.data === 'take over') self.skipWaiting(); }); // see `nudge` in dash.js

self.addEventListener('activate', (ev) => ev.waitUntil((async () => {
  const old = (await caches.keys()).filter((name) => name.startsWith(PAGES) && name !== CACHE);
  await Promise.all(old.map((name) => caches.delete(name)));
  await self.clients.claim();
  if (!old.length) return; // the first version: the open page is this one
  // a message, not `controllerchange`: a page that is still loading gets it too
  for (const client of await self.clients.matchAll({ type: 'window', includeUncontrolled: true })) client.postMessage('new version');
})()));

// Only the page's own files, by exact name. Everything else, /api/ above all, goes to the network untouched.
self.addEventListener('fetch', (ev) => {
  const url = new URL(ev.request.url);
  const name = url.pathname === '/' ? 'index.html' : url.pathname.slice(1);
  if (ev.request.method !== 'GET' || url.origin !== self.location.origin || !FILES.includes(name)) return;
  ev.respondWith(caches.match(name, { cacheName: CACHE }).catch(() => null).then((hit) => hit || fetch(ev.request)));
});

let sent = false;
outbox.onAnswer((kind, rows, done) => { if (done.size) sent = true; });

async function background() {
  const clean = await outbox.flush(TIMEOUT_MS);
  if (sent) { // the page's copy shows them on the computer, even when it opens without it
    sent = false;
    const answer = await outbox.call('/api/state', undefined, TIMEOUT_MS);
    if (answer.status === 200 && answer.doc) await outbox.keepCopy('/api/state', answer.body);
  }
  if (!clean) throw new Error('some changes still wait'); // so that Chrome tries again
}

self.addEventListener('sync', (ev) => { if (ev.tag === 'outbox') ev.waitUntil(background()); });
