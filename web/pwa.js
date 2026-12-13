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
  // What this network's gateway is called (Settings > Your network setup). Elements marked data-term="gw", "Gw", "hop1" or
  // "Hop1" take that word, including ones a page draws later. With no setup chosen the page's own words stay.
  var words = null;
  window.netWord = function (key, fallback) { return (words && words.setup && words[key]) || fallback; };
  function fill(root) {
    var found = Array.prototype.slice.call(root.querySelectorAll('[data-term]'));
    if (root.getAttribute && root.getAttribute('data-term')) found.push(root);
    found.forEach(function (el) { var w = words[el.getAttribute('data-term')]; if (w && el.textContent !== w) el.textContent = w; });
  }
  function named(w) {
    words = w;
    if (!w.setup) return;
    var go = function () {
      fill(document.documentElement);
      new MutationObserver(function (changes) {
        changes.forEach(function (c) { Array.prototype.forEach.call(c.addedNodes, function (n) { if (n.nodeType === 1) fill(n); }); });
      }).observe(document.documentElement, { childList: true, subtree: true });
    };
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', go); else go();
  }
  try {
    var ports = window.NETMON || {};
    var port = location.protocol === 'https:' ? (ports.httpsApiPort || 8443) : (ports.apiPort || 5050);
    fetch(location.protocol + '//' + location.hostname + ':' + port + '/network/setup')
      .then(function (r) { return r.ok ? r.json() : null; }).then(function (w) { if (w) named(w); }).catch(function () {});
  } catch (e) {}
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
