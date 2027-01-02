// Morning Brief offline worker: always try the internet first, so the app shows the latest news,
// and fall back to the last copy when there is no signal. News pictures, story links and the
// live search go straight to the web.
var CACHE = "morning-brief-v2";
var SHELL = ["./", "index.html", "manifest.webmanifest", "icon-180.png", "icon-192.png", "icon-512.png"];

self.addEventListener("install", function (e) {
  e.waitUntil(caches.open(CACHE).then(function (c) { return c.addAll(SHELL); }).then(function () { return self.skipWaiting(); }));
});

self.addEventListener("activate", function (e) {
  e.waitUntil(caches.keys().then(function (keys) {
    return Promise.all(keys.filter(function (k) { return k !== CACHE; }).map(function (k) { return caches.delete(k); }));
  }).then(function () { return self.clients.claim(); }));
});

self.addEventListener("fetch", function (e) {
  var req = e.request, url = new URL(req.url);
  if (req.method !== "GET" || url.origin !== self.location.origin) return;
  if (/\/latest\.json$/.test(url.pathname)) return;  // the "is there newer news?" check never uses a copy
  // One saved copy per file, whatever ?v= the page was opened with.
  var key = req.mode === "navigate" ? "index.html" : (url.pathname.replace(/^.*\//, "") || "index.html");
  e.respondWith(fetch(req).then(function (res) {
    if (res.ok) {
      var copy = res.clone();
      caches.open(CACHE).then(function (c) { c.put(key, copy); });
    }
    return res;
  }).catch(function () {
    return caches.match(key).then(function (hit) { return hit || caches.match("index.html"); });
  }));
});
