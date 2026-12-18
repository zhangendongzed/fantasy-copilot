// Lets the app open with no signal; whenever there is signal, everything comes fresh.
const SHELL = "fc-shell-v2";
const FILES = ["./", "index.html", "style.css", "app.js", "manifest.webmanifest", "icons/icon-180.png", "icons/icon-192.png"];

self.addEventListener("install", e => {
  e.waitUntil(caches.open(SHELL).then(c => c.addAll(FILES)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", e => {
  e.waitUntil(caches.keys().then(keys => Promise.all(keys.filter(k => k !== SHELL).map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});

// Network first for everything, so updates show up at once; the cached copy is only for
// opening the app with no signal.
self.addEventListener("fetch", e => {
  const url = new URL(e.request.url);
  if (e.request.method !== "GET" || url.origin !== location.origin) return;
  const key = url.pathname.endsWith("/") ? url.pathname + "index.html" : url.pathname;
  e.respondWith(fetch(e.request).then(r => {
    if (r.ok) { const copy = r.clone(); caches.open(SHELL).then(c => c.put(key, copy)); }
    return r;
  }).catch(() => caches.match(key).then(r => r || caches.match("index.html"))));
});

// deadline reminders (sent by the scheduled job)
self.addEventListener("push", e => {
  let msg = { title: "Fantasy Copilot", body: "New advice is ready." };
  try { msg = Object.assign(msg, e.data.json()); } catch (_) {}
  e.waitUntil(self.registration.showNotification(msg.title, { body: msg.body, icon: "icons/icon-192.png", data: { url: "./" } }));
});

self.addEventListener("notificationclick", e => {
  e.notification.close();
  e.waitUntil(self.clients.openWindow(e.notification.data && e.notification.data.url || "./"));
});
