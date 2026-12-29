/* FlashTape V5 Service Worker (Local-First 0ms 静态瞬开 · 原生 ES Modules 预缓存) */
const CACHE_NAME = "flashtape-v5-static-5.6";
const PRECACHE_URLS = [
  "/static/styles.css?v=5.6",
  "/static/app.js?v=5.6",
  "/static/js/main.js?v=5.6",
  "/static/js/store.js?v=5.6",
  "/static/js/ws.js?v=5.6",
  "/static/js/chart.js?v=5.6",
  "/static/js/tape.js?v=5.6",
  "/static/js/order.js?v=5.6",
  "/static/js/layout.js?v=5.6",
  "/static/js/smart_money.js?v=5.6",
  "/static/vendor/lightweight-charts.standalone.production.js",
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(PRECACHE_URLS).catch(() => {}))
  );
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)))
    )
  );
  self.clients.claim();
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;

  if (url.pathname.startsWith("/api/") || url.pathname.startsWith("/ws/")) return;

  if (url.pathname.startsWith("/static/")) {
    event.respondWith(
      caches.match(req).then((cached) => {
        if (cached) return cached;
        return fetch(req).then((resp) => {
          if (resp && resp.status === 200) {
            const clone = resp.clone();
            caches.open(CACHE_NAME).then((c) => c.put(req, clone));
          }
          return resp;
        });
      })
    );
    return;
  }

  if (url.pathname === "/trade" || url.pathname === "/") {
    event.respondWith(
      caches.match("/trade").then((cached) => {
        const net = fetch(req)
          .then((resp) => {
            if (resp && resp.status === 200) {
              const clone = resp.clone();
              caches.open(CACHE_NAME).then((c) => c.put("/trade", clone));
            }
            return resp;
          })
          .catch(() => cached);
        return cached || net;
      })
    );
  }
});
