// Makes the pages behave like an installed app: registers the service worker (HTTPS or localhost only,
// a browser rule) and shows a small banner while the monitor can't be reached.
(function () {
  // Theme chosen on the Settings page ("system" stores nothing).
  try {
    var theme = localStorage.getItem('theme');
    if (theme === 'dark' || theme === 'light') document.documentElement.setAttribute('data-theme', theme);
    window.addEventListener('storage', function (e) {
      if (e.key !== 'theme') return;
      if (e.newValue === 'dark' || e.newValue === 'light') document.documentElement.setAttribute('data-theme', e.newValue); else document.documentElement.removeAttribute('data-theme');
    });
  } catch (e) {}
  // 12/24-hour preference (Settings page > Clock). Applied to every time the pages format.
  try {
    var pref = localStorage.getItem('netmon_hour12');
    if (pref === '12' || pref === '24') {
      ['toLocaleTimeString', 'toLocaleString'].forEach(function (m) {
        var orig = Date.prototype[m];
        Date.prototype[m] = function (loc, opts) {
          opts = Object.assign({}, opts);
          if (opts.hour12 === undefined && opts.hourCycle === undefined) opts.hour12 = pref === '12';
          return orig.call(this, loc, opts);
        };
      });
    }
  } catch (e) {}
  if ('serviceWorker' in navigator && (location.protocol === 'https:' || location.hostname === 'localhost')) {
    navigator.serviceWorker.register('sw.js').catch(function () {});
  }
  // Shared icons and navigation. glance.html is a self-contained phone page, so it keeps its own small nav.
  function load(src, done) {
    var el = document.createElement('script'); el.src = src; el.onload = done || null; document.head.appendChild(el);
  }
  var loadNav = function () { if (!window.NAV && !/(glance|status)\.html$/.test(location.pathname)) load('nav.js'); };
  if (window.icon) loadNav(); else load('icons.js', loadNav);
  function banner(show) {
    var el = document.getElementById('netmon-offline');
    if (!show) { if (el) el.remove(); return; }
    if (el) return;
    el = document.createElement('div');
    el.id = 'netmon-offline';
    el.textContent = 'Offline: showing the last saved page. Live data will return when the monitor is reachable.';
    el.style.cssText = 'position:fixed;left:0;right:0;bottom:var(--nv-tab-h,0px);z-index:9999;padding:.55rem 1rem;background:#c98a00;color:#000;font:600 .85rem system-ui,sans-serif;text-align:center';
    document.body.appendChild(el);
  }
  window.addEventListener('offline', function () { banner(true); });
  window.addEventListener('online', function () { banner(false); });
  if (!navigator.onLine) window.addEventListener('DOMContentLoaded', function () { banner(true); });
})();
