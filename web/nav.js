// Shared navigation for every app page: a grouped sidebar on wide screens, a bottom tab bar plus slide-out drawer on
// phones, count badges for firing alerts / unfamiliar devices, and keyboard shortcuts ("?" lists them).
// pwa.js loads this (and icons.js) on every page. index.html places its own <nav class="nv-side nv-sticky" id="appNav">;
// every other page gets a fixed sidebar injected automatically.
(function () {
  if (window.NAV) return;
  if (window.parent !== window && new URLSearchParams(location.search).has('embed')) return;   // a page framed by the dashboard, which has its own
  var GROUPS = [
    ['Monitor', [['index.html', 'Dashboard', 'wifi'], ['glance.html', 'At a Glance', 'phone'], ['alerts.html', 'Alerts', 'bell', 'alerts'], ['live_drops.html', 'Live Drops', 'activity'], ['case_file.html', 'Case File', 'clock'], ['timeline.html', 'Timeline', 'clock'], ['graphs.html', 'Graphs', 'activity']]],
    ['Outages', [['outage_summary.html', 'Outage Summary', 'search'], ['patterns.html', 'Outage Patterns', 'clock'], ['sun.html', 'Sun and Drops', 'sun'], ['rain.html', 'Rain and Wind', 'rain'], ['noise.html', 'Line Noise', 'noise'], ['report.html', 'Report & Export', 'file'], ['incidents.html', 'Incidents', 'ticket'], ['call.html', 'Support Call', 'call']]],
    ['Network', [['devices.html', 'Devices', 'monitor', 'devices'], ['diagnostics.html', 'Diagnostics', 'activity'], ['insights.html', 'Insights', 'bulb'], ['router_log.html', 'Router Log', 'file'], ['router_wifi.html', 'Router Wi-Fi', 'wifi'], ['outside_logins.html', 'Outside Logins', 'shield'], ['locations.html', 'Locations', 'pin']]],
    ['System', [['health.html', 'Monitor Health', 'shield'], ['selfimprove.html', 'Self-improve', 'zap'], ['sharing.html', 'Sharing', 'send'], ['settings.html', 'Settings', 'sliders'], ['about.html', 'How it works', 'info'], ['reference.html', 'Reference', 'file']]]
  ];
  var TABS = [['index.html', 'Dashboard', 'wifi'], ['alerts.html', 'Alerts', 'bell', 'alerts'], ['devices.html', 'Devices', 'monitor', 'devices']];
  var KEYS = { d: 'index.html', g: 'glance.html', t: 'timeline.html', a: 'alerts.html', v: 'devices.html', i: 'insights.html',
               o: 'outage_summary.html', l: 'locations.html', c: 'call.html', p: 'report.html', n: 'incidents.html', x: 'diagnostics.html', h: 'health.html', r: 'graphs.html', u: 'router_log.html', y: 'patterns.html', w: 'sun.html', b: 'rain.html', m: 'noise.html', e: 'outside_logins.html', k: 'sharing.html', f: 'selfimprove.html', s: 'settings.html' };
  if (window.NETMON_READONLY) {   // a shared read-only view (share_app.py): list only the pages it serves
    var ok = function (it) { return window.NETMON_READONLY.pages.indexOf(it[0]) >= 0; };
    GROUPS = GROUPS.map(function (g) { return [g[0], g[1].filter(ok)]; }).filter(function (g) { return g[1].length; });
    Object.keys(KEYS).forEach(function (k) { if (!ok([KEYS[k]])) delete KEYS[k]; });
  }
  var page = (location.pathname.split('/').pop() || 'index.html');

  var css = [
    '.nv-side,.nv-tabs,.nv-help{--nv-bg:#fcfcfb;--nv-page:#f9f9f7;--nv-text:#0b0b0b;--nv-muted:#898781;--nv-border:rgba(11,11,11,.10);--nv-good:#0ca30c;--nv-warn:#ec835a;--nv-crit:#d03b3b;font-family:system-ui,-apple-system,"Segoe UI",sans-serif}',
    '@media (prefers-color-scheme:dark){:root:not([data-theme=light]) .nv-side,:root:not([data-theme=light]) .nv-tabs,:root:not([data-theme=light]) .nv-help{--nv-bg:#1a1a19;--nv-page:#0d0d0d;--nv-text:#fff;--nv-border:rgba(255,255,255,.10);--nv-crit:#e66767}}',
    ':root[data-theme=dark] .nv-side,:root[data-theme=dark] .nv-tabs,:root[data-theme=dark] .nv-help{--nv-bg:#1a1a19;--nv-page:#0d0d0d;--nv-text:#fff;--nv-border:rgba(255,255,255,.10);--nv-crit:#e66767}',
    ':root{--nv-tab-h:0px}',
    '.nv-side{box-sizing:border-box;width:210px;padding:.9rem .7rem;background:var(--nv-bg);color:var(--nv-text);border-right:1px solid var(--nv-border);overflow-y:auto}',
    '.nv-side.nv-fixed{position:fixed;top:0;left:0;bottom:0;z-index:50}',
    '.nv-side.nv-sticky{position:sticky;top:57px;flex:0 0 210px;align-self:flex-start;height:calc(100vh - 57px)}',
    'body.nv-has-side{margin-left:210px}',
    '.nv-side h4{margin:1rem .55rem .3rem;font-size:.68rem;text-transform:uppercase;letter-spacing:.06em;color:var(--nv-muted);font-weight:600}',
    '.nv-side h4:first-child{margin-top:0}',
    '.nv-side a,.nv-side button{display:flex;align-items:center;gap:.55rem;width:100%;box-sizing:border-box;padding:.5rem .6rem;border-radius:8px;border:none;background:transparent;color:var(--nv-text);text-decoration:none;font:inherit;font-size:.88rem;cursor:pointer;text-align:left}',
    '.nv-side a:hover,.nv-side button:hover{background:var(--nv-page)}',
    '.nv-side a.active{background:var(--nv-page);font-weight:600;box-shadow:inset 3px 0 0 var(--nv-good)}',
    '.nv-badge{margin-left:auto;min-width:1.35rem;text-align:center;font-size:.72rem;font-weight:700;line-height:1.3;padding:.05rem .4rem;border-radius:999px;background:var(--nv-warn);color:#111;display:none}',
    '.nv-badge.crit{background:var(--nv-crit);color:#fff}',
    '.nv-tabs{display:none;position:fixed;left:0;right:0;bottom:0;z-index:55;height:calc(58px + env(safe-area-inset-bottom));padding-bottom:env(safe-area-inset-bottom);background:var(--nv-bg);border-top:1px solid var(--nv-border)}',
    '.nv-tabs a,.nv-tabs button{position:relative;flex:1;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:.15rem;border:none;background:transparent;color:var(--nv-muted);font:inherit;font-size:.68rem;text-decoration:none;cursor:pointer}',
    '.nv-tabs a.active{color:var(--nv-good);font-weight:600}',
    '.nv-tabs .ic{width:1.45rem;height:1.45rem}',
    '.nv-tabs .nv-badge{position:absolute;top:.3rem;left:calc(50% + .35rem);margin:0;min-width:1.1rem;font-size:.62rem;padding:0 .3rem}',
    '.nv-scrim{display:none;position:fixed;inset:0;z-index:58;background:rgba(0,0,0,.5)}',
    '.nv-help{display:none;position:fixed;inset:0;z-index:9998;background:rgba(0,0,0,.55);align-items:center;justify-content:center}',
    '.nv-help.open{display:flex}',
    '.nv-help div.box{background:var(--nv-bg);color:var(--nv-text);border:1px solid var(--nv-border);border-radius:12px;padding:1rem 1.3rem;max-width:92vw;box-shadow:0 20px 60px rgba(0,0,0,.35)}',
    '.nv-help h3{margin:0 0 .6rem;font-size:1rem}',
    '.nv-help table{border-collapse:collapse;font-size:.88rem}',
    '.nv-help td{padding:.2rem .8rem .2rem 0}',
    '.nv-help kbd{font:600 .78rem ui-monospace,monospace;background:var(--nv-page);border:1px solid var(--nv-border);border-radius:5px;padding:.05rem .4rem}',
    'html.nv-mobile{--nv-tab-h:calc(58px + env(safe-area-inset-bottom))}',
    'html.nv-mobile .nv-side,html.nv-mobile .nv-side.nv-fixed,html.nv-mobile .nv-side.nv-sticky{position:fixed;top:0;left:0;bottom:0;height:100vh;width:260px;z-index:60;transform:translateX(-100%);transition:transform .2s}',
    'html.nv-mobile body.nv-open .nv-side{transform:none}',
    'html.nv-mobile body.nv-open .nv-scrim{display:block}',
    'html.nv-mobile body.nv-has-side{margin-left:0}',
    'html.nv-mobile .nv-tabs{display:flex}',
    'html.nv-mobile body{padding-bottom:var(--nv-tab-h)}',
    /* phone view on a wide screen: a centred phone-width column */
    'html.nv-mobile.nv-wide body,html.nv-mobile.nv-wide body.nv-has-side{max-width:460px;margin-left:auto;margin-right:auto;border-left:1px solid var(--nv-border);border-right:1px solid var(--nv-border);min-height:100vh}',
    'html.nv-mobile.nv-wide .nv-tabs{left:50%;right:auto;width:460px;transform:translateX(-50%)}',
    'html.nv-mobile.nv-wide .nv-side,html.nv-mobile.nv-wide .nv-side.nv-fixed,html.nv-mobile.nv-wide .nv-side.nv-sticky{left:calc(50% - 230px);transform:translateX(-100%);visibility:hidden}',
    'html.nv-mobile.nv-wide body.nv-open .nv-side{transform:none;visibility:visible}',
    '.nv-view{margin-top:1rem;padding:.6rem .55rem 0;border-top:1px solid var(--nv-border)}',
    '.nv-view small{display:block;font-size:.68rem;text-transform:uppercase;letter-spacing:.06em;color:var(--nv-muted);font-weight:600;margin-bottom:.35rem}',
    '.nv-seg{display:flex;border:1px solid var(--nv-border);border-radius:8px;overflow:hidden}',
    '.nv-side .nv-seg button{flex:1;width:auto;justify-content:center;gap:.3rem;border-radius:0;padding:.4rem .2rem;font-size:.78rem}',
    '.nv-side .nv-seg button+button{border-left:1px solid var(--nv-border)}',
    '.nv-side .nv-seg button.on{background:var(--nv-good);color:#fff}',
    '@media print{.nv-side,.nv-tabs,.nv-scrim,.nv-help{display:none!important}body.nv-has-side{margin-left:0!important}body{padding-bottom:0!important;max-width:none!important}}'
  ].join('\n');

  // View: "auto" follows the screen width; "desktop" and "mobile" are forced and remembered (the dashboard uses the same choice
  // to pick its default time range). On a wide screen, phone view shows a centred phone-width column.
  var VKEY = 'netmon_view';
  function view() { try { var v = localStorage.getItem(VKEY); return v === 'desktop' || v === 'mobile' ? v : 'auto'; } catch (e) { return 'auto'; } }
  function isMobile() { var v = view(); return v === 'mobile' || (v === 'auto' && window.innerWidth <= 768); }
  var lastMobile = null;
  function applyView() {
    var m = isMobile(), root = document.documentElement;
    root.classList.toggle('nv-mobile', m);
    root.classList.toggle('nv-desktop', !m);
    root.classList.toggle('nv-wide', m && window.innerWidth > 768);
    document.querySelectorAll('.nv-seg button').forEach(function (b) { b.classList.toggle('on', b.getAttribute('data-v') === view()); });
    if (lastMobile !== null && lastMobile !== m) document.dispatchEvent(new Event('nv-view'));
    lastMobile = m;
  }
  function setView(v) {
    try { if (v === 'auto') localStorage.removeItem(VKEY); else localStorage.setItem(VKEY, v); } catch (e) {}
    lastMobile = null; applyView(); toggle(false); document.dispatchEvent(new Event('nv-view'));
  }
  (function early() {                        // before first paint where possible, so there is no flash of the wrong layout
    var st = document.createElement('style'); st.textContent = css; (document.head || document.documentElement).appendChild(st);
    applyView();
    window.addEventListener('resize', applyView);
  })();

  function apiBase() {
    var n = window.NETMON || {};
    var port = location.protocol === 'https:' ? (n.httpsApiPort || 8443) : (n.apiPort || 5050);
    return location.protocol + '//' + location.hostname + ':' + port;
  }
  function link(it, cls) {
    var active = it[0] === page;
    return '<a href="' + it[0] + '"' + (active ? ' class="active" aria-current="page"' : '') + '>' + icon(it[2]) + '<span>' + it[1] + '</span>' +
      (it[3] ? '<span class="nv-badge" data-badge="' + it[3] + '"></span>' : '') + '</a>';
  }

  function toggle(force) {
    document.body.classList.toggle('nv-open', typeof force === 'boolean' ? force : !document.body.classList.contains('nv-open'));
  }
  function setBadge(name, n, crit) {
    document.querySelectorAll('[data-badge="' + name + '"]').forEach(function (b) {
      b.style.display = n > 0 ? 'inline-block' : 'none';
      b.textContent = n;
      b.classList.toggle('crit', !!crit);
    });
  }
  // Alerts and devices need a login on the LAN. Use the saved login quietly; never prompt from a background refresh.
  function authed(path) {
    var creds = null;
    try { creds = sessionStorage.getItem('monitor_api_creds'); } catch (e) {}
    if (!creds) return Promise.reject(new Error('auth'));
    return fetch(apiBase() + path, { headers: { Authorization: 'Basic ' + creds } }).then(function (r) {
      if (!r.ok) throw new Error(r.status);
      return r.json();
    });
  }
  function refreshBadges() {
    authed('/alerts').then(function (a) {
      var firing = a.rules.filter(function (r) { return r.status === 'firing'; });
      setBadge('alerts', firing.length, firing.some(function (r) { return r.severity === 'critical'; }));
    }).catch(function () {});
    authed('/devices').then(function (d) { setBadge('devices', d.unknown, false); }).catch(function () {});
  }

  function help(force) {
    var el = document.getElementById('nvHelp');
    if (!el) {
      el = document.createElement('div'); el.id = 'nvHelp'; el.className = 'nv-help';
      var rows = Object.keys(KEYS).map(function (k) {
        var label = null;
        GROUPS.forEach(function (g) { g[1].forEach(function (it) { if (it[0] === KEYS[k]) label = it[1]; }); });
        return '<tr><td><kbd>g</kbd> <kbd>' + k + '</kbd></td><td>' + label + '</td></tr>';
      }).join('');
      el.innerHTML = '<div class="box"><h3>Keyboard shortcuts</h3><table>' + rows +
        '<tr><td><kbd>r</kbd></td><td>Refresh this page</td></tr><tr><td><kbd>?</kbd></td><td>Show or hide this list</td></tr></table></div>';
      el.addEventListener('click', function () { help(false); });
      document.body.appendChild(el);
    }
    el.classList.toggle('open', typeof force === 'boolean' ? force : !el.classList.contains('open'));
  }

  var pending = 0;
  function onKey(e) {
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    var t = e.target, tag = t && t.tagName;
    if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || (t && t.isContentEditable)) return;
    if (e.key === 'Escape') { toggle(false); help(false); return; }
    if (e.key === '?') { help(); return; }
    if (Date.now() < pending && KEYS[e.key]) { pending = 0; location.href = KEYS[e.key]; return; }
    if (e.key === 'g') { pending = Date.now() + 1500; return; }
    if (e.key === 'r') { pending = 0; if (typeof window.nvRefresh === 'function') window.nvRefresh(); else location.reload(); }
  }

  function mount() {
    var side = document.getElementById('appNav');
    if (!side) {
      side = document.createElement('nav'); side.id = 'appNav'; side.className = 'nv-side nv-fixed';
      document.body.appendChild(side); document.body.classList.add('nv-has-side');
    }
    side.setAttribute('aria-label', 'Pages');
    side.innerHTML = GROUPS.map(function (g) { return '<h4>' + g[0] + '</h4>' + g[1].map(link).join(''); }).join('');

    var vw = document.createElement('div'); vw.className = 'nv-view';
    vw.innerHTML = '<small>View</small><div class="nv-seg"><button type="button" data-v="auto">Auto</button><button type="button" data-v="desktop">' + icon('monitor') + 'PC</button><button type="button" data-v="mobile">' + icon('phone') + 'Phone</button></div>';
    vw.addEventListener('click', function (e) { var b = e.target.closest('button'); if (b) setView(b.getAttribute('data-v')); });
    side.appendChild(vw);
    applyView();

    var tabs = document.createElement('nav'); tabs.className = 'nv-tabs'; tabs.setAttribute('aria-label', 'Main');
    tabs.innerHTML = TABS.map(link).join('') + '<button type="button" aria-label="More pages">' + icon('menu') + '<span>More</span></button>';
    tabs.lastChild.addEventListener('click', function () { toggle(); });
    document.body.appendChild(tabs);

    var scrim = document.createElement('div'); scrim.className = 'nv-scrim'; scrim.addEventListener('click', function () { toggle(false); });
    document.body.appendChild(scrim);
    side.addEventListener('click', function (e) { if (e.target.closest('a')) toggle(false); });

    document.addEventListener('keydown', onKey);
    if (page !== 'index.html' && page !== 'glance.html') { refreshBadges(); setInterval(refreshBadges, 60000); }
    document.dispatchEvent(new Event('nav-ready'));
  }

  window.NAV = { view: view, setView: setView, isMobile: isMobile, toggle: toggle, setBadge: setBadge, refreshBadges: refreshBadges, help: help };
  function go() { if (window.icon) mount(); else setTimeout(go, 20); }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', go); else go();
})();
