/* Service worker de Glaciar: precache mínimo y cache-first para media pesada. */
// v2: the infrastructure panel summary (/infra/) must never be served from a cache.
// The public dialog feed (/dialog/) follows the same rule; no version bump: no cache changes.
// v3: the 2017 client boots from club_penguin.swf; drop media caches that still hold the legacy
// load.swf/shell.swf, which left the stage blank once the edge cache expired.
// v4: game_configs.bin now includes '/' in chat_restrict; drop cached unpatched bundles.
// v5: seasonal holiday party media overlay (holiday2412); drop cached default rooms.
const VERSION = 'glaciar-puffle-v5';
// Actualiza el shell y su identidad sin descartar la caché pesada del juego.
const ESTATICO = 'pre-aipenguins-ui-v5';
const MEDIA = `media-${VERSION}`;
const PRECACHE = ['/', '/register.html', '/manifest.webmanifest', '/icons/linux.svg', '/icons/aipenguins-192.png', '/icons/aipenguins-180.png', '/icons/puffle-headphones.webp'];

self.addEventListener('install', event => {
  event.waitUntil(
    caches.open(ESTATICO).then(cache => cache.addAll(PRECACHE)).then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', event => {
  event.waitUntil((async () => {
    for (const name of await caches.keys()) {
      if (name !== ESTATICO && name !== MEDIA) await caches.delete(name);
    }
    await self.clients.claim();
  })());
});

self.addEventListener('fetch', event => {
  const url = new URL(event.request.url);
  // Solo same-origin GET; nunca interfiere con sockets, salud, registro ni navegación offline.
  if (event.request.method !== 'GET' || url.origin !== self.location.origin) return;
  if (url.pathname.startsWith('/socket/') || url.pathname === '/healthz' || url.pathname.startsWith('/create/') || url.pathname.startsWith('/puffle/')) return;
  // Monitoring summary: always live from the network, never cached, never a cached fallback.
  if (url.pathname.startsWith('/infra/') || url.pathname.startsWith('/dialog/')) {
    event.respondWith(fetch(event.request, {cache: 'no-store'}));
    return;
  }
  // The protocol renderer must match the deployed world, including after rollback; the patched
  // login must match the page that frames it on phones (an old cached copy shows the banner again).
  // create.swf must match too: an old copy still shows the parent-email screen after Continuar.
  if (url.pathname.endsWith('/engine.swf') || url.pathname.endsWith('/login.swf')
      || url.pathname.endsWith('/create.swf') || url.pathname.endsWith('/club_penguin.swf')
      || url.pathname.endsWith('/shell.swf')) {
    event.respondWith(fetch(event.request, {cache: 'no-store'}));
    return;
  }

  // Media y runtime de Ruffle: cache-first con refresco en segundo plano (180 días de vida útil).
  if (url.pathname.startsWith('/media/') || url.pathname.startsWith('/ruffle/') || url.pathname.startsWith('/play/')) {
    event.respondWith(
      caches.open(MEDIA).then(async cache => {
        const cached = await cache.match(event.request);
        const refresco = fetch(event.request).then(response => {
          if (response.ok) cache.put(event.request, response.clone());
          return response;
        }).catch(error => {
          if (cached) return cached;
          throw error;   // sin copia: que el navegador vea el error de red, no una respuesta vacía
        });
        return cached || refresco;
      })
    );
    return;
  }

  // Navegación del shell: red primero, lobby cacheado como respaldo.
  if (event.request.mode === 'navigate') {
    event.respondWith(
      fetch(event.request).then(response => {
        const copia = response.clone();
        caches.open(ESTATICO).then(cache => cache.put('/', copia));
        return response;
      }).catch(() => caches.match('/'))
    );
  }
});
