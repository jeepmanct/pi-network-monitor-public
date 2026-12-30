// Service worker: lets the app open instantly and show its last-seen pages when the Pi is
// unreachable. Only same-origin GETs are handled; every call to the API and to other services (other
// ports) goes straight to the network, so data is never stale or cached here.
const VERSION = 'netmon-v25';
const SHELL = ['index.html', 'glance.html', 'status.html', 'alerts.html', 'devices.html', 'diagnostics.html', 'incidents.html', 'insights.html',
               'locations.html', 'timeline.html', 'tiles.html', 'patterns.html', 'sun.html', 'rain.html', 'noise.html', 'router_log.html', 'live_drops.html', 'case_file.html', 'router_wifi.html', 'graphs.html', 'health.html', 'selfimprove.html', 'call.html', 'report.html', 'settings.html', 'sharing.html', 'outside_logins.html', 'outage_summary.html', 'about.html', 'reference.html', 'graphs.html?view=tiles', 'pwa.js', 'auth.js', 'icons.js', 'nav.js', 'weather_page.js', 'weather_page.css', 'manifest.webmanifest', 'icon-192.png', 'apple-touch-icon.png'];

// The copy must be taken before the response goes to the page: once the page starts reading it, it cannot be cloned.
const keep = (req, copy) => caches.open(VERSION).then(c => c.put(req, copy));

self.addEventListener('install', event => {
  event.waitUntil(caches.open(VERSION).then(c => Promise.all(SHELL.map(u => c.add(u).catch(() => null)))).then(() => self.skipWaiting()));
});

self.addEventListener('activate', event => {
  event.waitUntil(caches.keys().then(keys => Promise.all(keys.filter(k => k !== VERSION).map(k => caches.delete(k)))).then(() => self.clients.claim()));
});

self.addEventListener('fetch', event => {
  const req = event.request, url = new URL(req.url);
  if (req.method !== 'GET' || url.origin !== self.location.origin) return;       // API / other services / anything cross-origin: untouched
  const fresh = url.pathname.endsWith('config.js') || url.pathname.endsWith('sw.js');
  if (fresh || req.mode === 'navigate' || /\.(html|js|css)$/.test(url.pathname)) {
    // pages, scripts and styles: the network when reachable (always current), the cache when not
    event.respondWith(fetch(req).then(res => { if (res.ok && !fresh) keep(req, res.clone()); return res; })
                                .catch(() => caches.match(req).then(hit => hit || caches.match('index.html'))));
  } else {
    event.respondWith(caches.match(req).then(hit => hit || fetch(req).then(res => { if (res.ok) keep(req, res.clone()); return res; })));
  }
});
