// Asks the API whether a login is needed for THIS connection. Over Tailscale it is not, so the pages skip the username/password
// prompt; on the plain LAN (or if anything is unclear) nothing changes and the pages prompt as before. The server decides: the
// value stored here is only a placeholder the server ignores when no login is needed, and the pages' existing 401 handling asks
// for the real password if that ever stops being true.
(function () {
  try {
    if (sessionStorage.getItem('monitor_api_creds')) return;
    var n = window.NETMON || {};
    var port = location.protocol === 'https:' ? (n.httpsApiPort || 8443) : (n.apiPort || 5050);
    var x = new XMLHttpRequest();
    x.open('GET', location.protocol + '//' + location.hostname + ':' + port + '/auth/status', false);   // synchronous on purpose: it must finish before the page's first request
    x.send();
    if (x.status === 200 && JSON.parse(x.responseText).required === false) sessionStorage.setItem('monitor_api_creds', btoa('tailnet:none'));
  } catch (e) { /* unreachable or unclear: fall back to the normal login prompt */ }
})();
