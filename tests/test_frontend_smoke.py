"""Front-end smoke test: load each page in headless Chromium against a stubbed API and fail on any JavaScript error.

Skipped when Chromium is not installed (or too slow to answer). Pages are copied to a scratch folder so the stub never
touches web/config.js, and the browser talks to no real server.
"""
import re
import shutil
from pathlib import Path

import pytest
from conftest import CHROME, run_chromium

ROOT = Path(__file__).resolve().parent.parent
pytestmark = pytest.mark.skipif(not CHROME, reason="Chromium is not installed")

STUB = r"""
window.NETMON = {apiPort: 5050};
try { sessionStorage.setItem('monitor_api_creds', btoa('tailnet:none')); } catch (e) {}
(function () {
  var now = Date.now() / 1000, iso = function (t) { return new Date(t * 1000).toISOString(); };
  var u = function (t) { return iso(t).replace('T', ' ').slice(0, 19) + ' UTC'; };
  var bucket = function (k) { return {t: iso(Math.floor((now - k * 600) / 300) * 300), up: 1, loss: k === 3 ? 9 : 0, lat: 20, why: k === 3 ? ["packet loss"] : []}; };
  var API = {
    '/report/status': {up: false, latency_ms: null, down_since: iso(now - 900), diagnosis: {cause: 'provider', label: 'Provider connection', summary: 'Nothing beyond the router answered.'}},
    '/insights/blips': {count: 3, segment_loss: {internet: 4.2}, findings: [], by_hour: [3], worst: [], burst_count: 1, burst_gap_s: 120,
                        bursts: [{t: now - 3000, seconds: 95, drops: 3, lost_seconds: 12, where: 'isp'}]},
    '/report/outages': {outages: [{start: u(now - 7200), end: u(now - 6000), duration_seconds: 1200, cause_label: 'Provider connection', cause_summary: 'x'}]},
    '/report/spark': {latency: [12, 14, 40, 20], loss: [0, 1, 4, 0]},
    '/report/connectivity': {step_min: 5, buckets: [0, 1, 2, 3, 4, 6, 7].map(bucket), blips: [{t: now - 3000, s: 4}]},
    '/health/services': {ok: false, checked: 23, problems: [{unit: 'weather.timer', problem: 'is inactive'}], data_age_s: 30},
    '/alerts': {rules: [{id: 'packet_loss', name: 'Packet loss', status: 'firing', severity: 'warning', acked: false, enabled: true, op: '>', threshold: 2, unit: '%', for_min: 5, text: 't'}],
                snooze_until: null, settings: {channels: {ntfy: false, email: false}, quiet_enabled: false, quiet_start: '23:00', quiet_end: '07:00', renotify_hours: 6, digest_enabled: false, digest_hour: 8, escalate_min: 30},
                available: {ntfy: false, email: false}, history: []},
    '/devices': {devices: [], unknown: 2, online: 5},
    '/events': {events: [{t: now - 300, kind: 'outage', title: 'Internet outage started', severity: 'critical'}], current: 'n1'},
    '/report/patterns': {days: 30, outages: 2, down_min: [[0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,30,12,0,0,0],[0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0],[0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0],[0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0],[0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0],[0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0],[0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0]],
                        drops: [[0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,3,0,0,0,0],[0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0],[0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0],[0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0],[0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0],[0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0],[0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0]]},
    '/insights/trends': {trends: [{id: 'speed', severity: 'warning', text: 'Download speed has fallen 28% compared with the previous 4 weeks.'}]},
    '/recovery': {configured: true, enabled: false, after_min: 10, on_provider: true, off_url: 'http://192.168.1.60/off', on_url: 'http://192.168.1.60/on', off_seconds: 10, cooldown_min: 30, max_per_day: 3, log: []},
    '/network/overview': {networks: [{id: 'n1', label: 'Home', is_current: true, up: true, last_seen: iso(now - 30), uptime_24h: 99.5, uptime_7d: 99.9}, {id: 'n2', label: 'Cabin', is_current: false, up: true, last_seen: iso(now - 86400 * 3), uptime_24h: null, uptime_7d: 98.1}]},
    '/router-log/outside': {days: 7, now: now, addresses: 1, mail_ready: true, automatic: false, min_attempts: 3, cooldown_days: 14, brute: {window_s: 600, in_window: 5, total: 20},
        rows: [{ip: '203.0.113.7', failed: 6, rejected: 0, other: 0, first: now - 900, last: now - 60, usual_gap_s: 60, peak: 6, brute_force: '6 attempts within 10 minutes', via: ['https'],
                looked_up: true, provider: 'EXAMPLE-NET <img src=x onerror=alert(1)>', abuse_email: 'abuse@example-net.test', public: true, let_in: false, last_reported: null, again_after: null,
                can_report: true, why_not: null, attempts: [{t: now - 60, via: '<b>https</b>', outcome: 'failed'}]}],
        history: [{t: now - 86400, ip: '198.51.100.4', to: 'abuse@example-net.test', subject: 'Made-up subject', body: '<img src=y>', how: 'by hand', result: 'sent', error: null}]},
    '/router-log/outside/draft': {ip: '203.0.113.7', to: 'abuse@example-net.test', from: 'owner@example.test', subject: 'Reviewed subject', body: 'Reviewed body <img src=z>', review: 'r1', attempts: 6},
    '/router-wifi': {device: 'wlan0', wired_interface: 'eth0', internet_on_wifi: false, ssid: 'ExampleNet', connected: true, other_connection: '', address: '192.168.88.20', gateway: '192.168.88.1', router: '192.168.88.1', port: 5514, last_line: iso(now - 60)},
    '/router-wifi/networks': {networks: [{ssid: 'ExampleNet', signal: 90, security: 'WPA2'}, {ssid: '<img src=w>', signal: 40, security: ''}]},
    '/network/list': {networks: [{id: 'n1', label: 'Home', is_current: true}]},
    '/insights/isp': {findings: [], isp: {org: 'Example Cable', ip_changes: 0}, outages: {count: 2, total_seconds: 300, by_hour: [2], by_weekday: [2, 0, 0, 0, 0, 0, 0], weekday_labels: ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']},
                      speed: {tests: 0, plan: {down: 300, up: 20}, down_by_hour: [], latency_by_hour: [], median_down: null, median_up: null, plan_pct_down: null, congestion: null}},
    '/insights/weather': {days: 30, findings: ['Made-up weather finding.'], factors: [], by_temp: [{from_f: 40, hours: 30, outages: 15, per_hour: 0.5, thin: false}], sun_days: null, drops: null},
    '/report/summary': {uptime_pct: 99.5, total_downtime_seconds: 1200, outage_count: 1},
    '/report/timeseries': {points: [{time: iso(now - 600), value: 3}, {time: iso(now - 300), value: 4}]},
    '/settings/intervals': {ping: {label: 'Ping Check', seconds: 60, min_seconds: 10}},
    '/mail/settings': {smtp_host: 'smtp.example.com', smtp_port: 587, to_address: 'someone@example.com'},
    '/outage-summary': {days: 7, generated: iso(now), count: 1, total_seconds: 60, longest_seconds: 60, quiet_days: 6, episodes: [], causes: [], charts: [], troubleshoot: {}, ai: {},
        day_list: [{date: '2026-12-10', count: 1, total_seconds: 60, longest_seconds: 60, causes: {provider: 1}, by_hour: [1],
                    outages: [{start: '2026-12-10T15:00:00Z', start_ts: 1796914800, seconds: 60, cause: 'provider', cause_label: 'Provider connection', evidence: [], flags: {}}]}],
        short_drops: {count: 2, total_seconds: 21, drops: [
          {start: '2026-12-11T14:22:05Z', start_ts: 1796998925, date: '2026-12-11', seconds: 9, estimated: false, where_label: 'past the modem', detail: '<img src=q>'},
          {start: '2026-12-10T16:00:00Z', start_ts: 1796918400, date: '2026-12-10', seconds: 12, estimated: true, where_label: 'past the modem', detail: 'x'}]}},
    '/outage-summary/shares': {public: false, base_url: 'https://pi.example.ts.net', port: 10000, links: [{id: 'a1', name: 'Example Person', token: 't', created: now - 86400, expires: 0, max_days: 30, sections: [], visits: 2, week: 1, last: now - 60, idle_days: 0}],
                               access: {recent: [], failed_24h: 0, failed_ips: []}, expiry_choices: [0, 30], day_choices: [7, 30], sections: []},
    '/insights/outage-patterns': {days: [{date: '2026-11-26', outages: Array(24).fill(0).map(function (v, i) { return i === 11 ? 6 : 0; }), total: 6, downtime_s: 300, complete: true, sun_kwh: 2.5, temp_f: 48}]},
    '/insights/sun': (function () {
      var f = function (h, d, o, l) { return {hours: h, little_data: h < 5, drops: d, outages: o, loss: l}; }, noon = new Date(2026, 11, 10, 12).getTime() / 1000;
      var band = function (label, d) { return Object.assign({label: label}, f(10, d, 1.25, 2.5)); };
      return {from: noon - 86400, to: noon, earlier_until: noon + 900, earlier_included: true, behind_router: true, known: [{start: noon - 7200, end: noon - 7000}],
        conditions: {sun: f(20, 48.6, 2.46, 7.3), other: f(12, 9.4, 0.99, 3.4), night: f(30, 5.8, 0.56, null)},
        same_hours: {drops: {times: 4.6, low: 2.9, high: 7.7}, outages: {times: 2.3, low: 1, high: 6.8}, loss: {times: null, low: null, high: null}},
        by_sun: [band('Under 50 W/m²', 6.2), band('50 to 150 W/m²', 15), band('150 to 300 W/m²', 22), band('300 W/m² or more', 73.7)],
        by_cloud: {day: ['a', 'b', 'c', 'd'].map(function (x) { return band(x, 40); }), night: ['a', 'b', 'c', 'd'].map(function (x) { return band(x, 4); })},
        by_hour: [{hour: 12, sun: f(4, 81, 4.15, 10.5), other: f(0, null, null, null)}],
        slots: {t: [noon, noon + 900, noon + 36000], solar: [350, 20, 0], cloud: [5, null, 90], state: ['sun', 'other', 'night'], drops: [12, 0, 0], outages: [1, 0, 0], loss: [30, null, 0], doubt: [true, false, false], through: ['solid', null, null], rain: [0, 5.08, 0], wind: [16.1, 32.2, null]},
        without_doubtful_sun: {hours: 11.8, cloud_over: 80, conditions: {sun: f(8, 53.6, 2.72, 8), other: f(12, 9.4, 0.99, 3.4), night: f(30, 5.8, 0.56, null)},
          same_hours: {drops: {times: 5.1, low: 3.1, high: 8.4}, outages: {times: null, low: null, high: null}, loss: {times: null, low: null, high: null}}}};
    })(),
    '/insights/noise': (function () {
      var t0 = Math.floor(now / 60) * 60 - 1200, t = Array(20).fill(0).map(function (v, i) { return t0 + i * 60; }), row = function (n, v) { return Array(n).fill(v); };
      return {from: now - 86400, to: now, status: {t: now, state: 'recording', version: 'tinySA4_test', sweeps: 12}, range: 'low', start: 5, stop: 85, slices: 80, bands: [[5, 15], [15, 30], [30, 42], [42, 85]],
        setup: {id: 'a1', place: '<img src=n>', attenuation: 10, lna: false, t: t0}, current: 'a1', setups: [{id: 'a1', place: '<img src=n>', attenuation: 10, lna: false, t: t0, minutes: 20}], attenuations: [0, 10, 20, 30],
        columns: {step: 60, t: t, typ: t.map(function (x, i) { return row(80, -100 + i); }), max: t.map(function (x, i) { return row(80, -80 + i); }), bands_typ: t.map(function (x, i) { return row(4, -100 + i); }), bands_max: t.map(function (x, i) { return row(4, -80 + i); })},
        latest: {t: t0 + 1140, s: 'a1', typ: row(800, -100), max: row(800, -80)}, too_strong: true, strongest: -12, mark_bands: [[5, 15], [15, 30], [30, 42], [42, 85]],
        marks: [{id: 'm1', t: t0 + 600, text: 'Wind <b>off</b>', minutes: [9, 9], before: row(4, -90), after: row(4, -100.5), before_max: row(4, -70), after_max: row(4, -71)}, {id: 'm2', t: t0 + 60, text: 'Early', minutes: [1, 8], before: null, after: null, before_max: null, after_max: null}],
        against_drops: {hours: 6.5, drops: 40, bands: row(4, 0).map(function () { return {noisy: 14.2, rest: 3.1, from_dbm: -72.5}; })}, drops: [t0 + 300, t0 + 310], outages: [t0 + 500], known: [], weather: [[t0, 350, 16.1, 30], [t0 + 900, 20, 32.2, null]]};
    })(),
    '/insights/rain': (function () {
      var f = function (h, d, o, l) { return {hours: h, days: 6, little_data: h < 5, drops: d, outages: o, loss: l}; }, noon = new Date(2026, 11, 10, 12).getTime() / 1000;
      var r = function (t, a, b) { return {times: t, low: a, high: b}; }, band = function (x) { return Object.assign({label: x}, f(10, 21.9, 1.25, 2.5)); };
      return {from: noon - 86400, to: noon, earlier_until: noon + 900, earlier_included: true, behind_router: false, known: [],
        conditions: {both: f(48, 17.2, 1.08, 3.4), rain: f(62, 5.6, 0.55, 1.7), wind: f(4, 5.7, 0.64, null), neither: f(668, 5.7, 0.34, 1), sun: f(266, 44.3, 2.57, 6.6)},
        same_hours: {both: {drops: r(1.7, 1.1, 4.4), outages: r(1.9, 0.9, 7), loss: r(null, null, null)}, rain: {drops: r(0.9, 0.3, 1.9), outages: r(null, null, null), loss: r(null, null, null)}, wind: {drops: r(null, null, null), outages: r(null, null, null), loss: r(null, null, null)}},
        with_long_runs: {drops: r(1.6, 1, 3.9), outages: r(1.3, 0.7, 4.2), loss: r(null, null, null)}, long_runs: [{start: noon - 7200, end: noon - 3600}],
        by_rain: [band('No rain'), band('Trace'), band('Light'), band('Heavier')], by_wind: ['a', 'b', 'c', 'd', 'e'].map(band), by_gust: ['a', 'b', 'c'].map(band).concat([Object.assign({label: 'none'}, f(0, null, null, null))]), after_rain: ['a', 'b', 'c', 'd', 'e'].map(band),
        days: [{date: '2026-12-10', rain_mm: 25.4, wind_kmh: 40.2, gust_kmh: null, sun_out_hours: 0.25, hours: 0.75, in_long_run: true, drops: 7, drops_in_sun: 2, outages: 3, outages_in_sun: 1}], limits: {wet_mm: 0.1, windy_kmh: 24},
        slots: {t: [noon, noon + 900, noon + 36000], solar: [350, 20, 0], state: ['sun', 'other', 'night'], kind: ['sun', 'both', null], run: [false, true, false], drops: [2, 7, 0], outages: [1, 3, 0], loss: [30, null, 0], rain: [0, 25.4, null], wind: [16.1, 40.2, null], gust: [null, 64.4, null]}};
    })(),
    '/insights/weather/charts': {days: 90, by_temp: [{from_f: 40, hours: 30, outages: 15, per_hour: 0.5, thin: false}],
                        sun_temp: {temps: ['Under 40°F'], hours: 20, rows: [{sun: 'Strong', cells: [{hours: 20, outages: 30, per_hour: 1.5, thin: false}]}]},
                        daily: [{date: '2026-11-26', temp_f: Array(24).fill(41.5), sun_wm2: Array(24).fill(210), outages: Array(24).fill(0).map(function (v, i) { return i === 14 ? 3 : 0; })}]},
    '/graphs/data': {from: now - 3600, to: now, outages: [[now - 600, now - 500]], tiles: [{group: 'Now', label: 'Latency', value: '250 ms', state: 'bad', note: '2 min 0 s ago'}], panels: [
      {id: 'status', section: 'Connection quality', kind: 'state', how: 'worst result', note: '', title: 'Connectivity status', unit: '', step: 300, t: [now - 3600, now - 1800], series: [{name: 'Internet (ping)', v: [1, 0]}, {name: 'Router (ping)', v: [null, 1], bridged: [0]}]},
      {id: 'speed', section: 'Speed and bandwidth', kind: 'bars', how: 'averages', note: 'A note', title: 'Speedtest throughput', unit: 'Mbps', step: 1800, t: [now - 3600, now - 1800], series: [{name: 'Download', v: [300, null]}, {name: 'Upload', v: [20, 21]}]},
      {id: 'loss', section: 'Speed and bandwidth', kind: 'line', how: 'averages', note: '', title: 'Packet loss', unit: '%', step: 300, t: [], series: [{name: 'Loss', v: []}]},
      {id: 'sundrops', section: 'Weather and sun', kind: 'sundrops', how: 'totals', note: '', title: 'Sunlight and short drops', unit: '', step: 900, night: true, t: [now - 3600, now - 1800], series: [{name: 'Sunlight', unit: 'W/m²', v: [300, null]}, {name: 'Sun out', unit: 'drops', v: [4, 0]}, {name: 'No direct sun', unit: 'drops', v: [2, 1]}, {name: 'Night', unit: 'drops', v: [0, 0]}]},
      {id: 'sunrate', section: 'Weather and sun', kind: 'sunrate', how: 'averages', note: '', title: 'Sun out or not', unit: 'drops per hour', step: 86400, from: now - 86400 * 2, t: [now - 86400, now], series: [{name: 'Sun out', v: [40, null]}, {name: 'No direct sun', v: [5, 6]}, {name: 'Sun out, average so far', v: [40, 40]}, {name: 'No direct sun, average so far', v: [5, 5.5]}]},
      {id: 'sunbands', section: 'Weather and sun', kind: 'sunbands', how: 'averages', note: '', title: 'By strength', unit: 'drops per hour', step: 86400, from: now - 86400 * 2, t: [], series: [], rows: {
        by_condition: [{label: 'Night', hours: 12, outages: 1, drops: 6, outages_per_hour: 0.08, drops_per_hour: 0.5, little_data: false}],
        by_strength: [{label: '300 W/m² or more', hours: 2, outages: 3, drops: 80, outages_per_hour: 1.5, drops_per_hour: 40, little_data: true}]}}]},
    '/selfimprove/status': {enabled: true, kill_switch: false, halted: null, auto_deploy_allowed: false, auto_deploy_problem: 'the gate changed', deploys_today: 0, deploys_max: 2,
                            gate_changed: true, in_flight: {what: 'x <img src=x onerror=alert(1)>', branch: 'selfimprove/x', stage: 'pr', pr: 5}, features: {tests: false}, proposals_waiting: 1,
                            history: [], log: ['2026-12-06 09:00:00 started: x'], update: {running: false, log: []},
                            actions: [{name: 'status', label: 'Service status', help: 'h', confirm: false}, {name: 'selfimprove on', label: 'Switch on', help: 'h', confirm: true}]},
    '/selfimprove/prs': {ok: true, stale: false, error: null, fetched: now, waiting: [{number: 5, title: 'Fix <b>x</b>', state: 'OPEN', draft: false, branch: 'selfimprove/x', created: iso(now - 600), merged: null, closed: null, url: 'https://example.test/5', selfimprove: true}],
                         merged: [], closed: [], other: []},
    '/monitor-health': {unavailable: ['changes'], selfcheck: {time: now - 3600, problems: [{id: 'data_gaps', text: 'Gaps.'}]},
                        rules: [{id: 'packet_loss', name: 'Packet loss', state: 'working', last_value: now}, {id: 'modem_levels', name: 'Cable signal', state: 'no_data', last_value: null}],
                        missed_alerts: [{date: '2026-11-25', count: null}, {date: '2026-11-26', count: 2}], changes: null,
                        digest: {date: '2026-11-26', reasons_to_review: [], errors: [{file: 'alerts.py', line: 1, type: 'ValueError', count: 2, days: 1}], unavailable: []}}
  };
  window.fetch = function (url) {
    var p = String(url).replace(/^[a-z]+:\/\/[^/]*/, '').split('?')[0];
    var body = API[p] || {status: 'success', rules: [], devices: [], events: [], networks: [], items: [], incidents: [], services: []};
    return Promise.resolve({ok: true, status: 200, json: function () { return Promise.resolve(body); }, text: function () { return Promise.resolve(''); }});
  };
})();
"""

PAGES = ["index.html", "alerts.html", "devices.html", "timeline.html", "call.html", "glance.html", "diagnostics.html",
         "insights.html", "locations.html", "incidents.html", "outage_summary.html", "status.html", "health.html", "selfimprove.html", "graphs.html", "tiles.html", "patterns.html", "sun.html", "rain.html", "noise.html", "router_log.html", "live_drops.html", "case_file.html", "router_wifi.html", "widget.html",
         "settings.html", "sharing.html", "report.html", "outside_logins.html", "about.html", "reference.html"]


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    d = tmp_path_factory.mktemp("site")
    for f in (ROOT / "web").iterdir():
        if f.is_file():
            shutil.copy(f, d / f.name)
    shutil.copytree(ROOT / "web" / "vendor", d / "vendor")
    (d / "config.js").write_text(STUB)
    index = (d / "index.html").read_text().replace('document.getElementById("graphsFrame").src =', 'void')
    (d / "index.html").write_text(index)                       # no graph frame in the test
    return d


def load(site, page, width=1300, flags=()):
    r = run_chromium("--enable-logging=stderr", "--v=0", "--virtual-time-budget=4000", f"--window-size={width},900", *flags,
                     "--dump-dom", f"file://{site}/{page}")
    return r.stdout, r.stderr


def js_errors(stderr):
    return [l for l in stderr.splitlines() if "CONSOLE" in l and re.search(r"Uncaught|SyntaxError|ReferenceError|TypeError", l)]


@pytest.mark.parametrize("page", PAGES)
def test_page_loads_without_javascript_errors(site, page):
    dom, err = load(site, page)
    assert dom.strip(), "page rendered nothing"
    assert not js_errors(err), "\n".join(js_errors(err))
    assert "<i data-i" not in dom                              # every icon placeholder was replaced


def test_dashboard_renders_the_connectivity_bar_and_status(site):
    dom, err = load(site, "index.html")
    assert not js_errors(err)
    assert 'class="seg out live"' in dom or "seg out live" in dom      # the live outage
    assert "seg deg" in dom and "seg blip" in dom                      # degraded time and a short drop
    assert "Internet is DOWN" in dom and "issue" in dom                # status pill and the health indicator


def test_dashboard_has_one_row_of_degraded_time_per_reason(site):
    script = """<script>
      const b = (why, loss) => ({why, loss, lat: 20}), have = new Map([[0, b(['jitter'], 0)], [10, b(['jitter', 'packet loss'], 5)], [20, b([], 0)], [30, b(['jitter'], 0)], [40, b(['packet loss'], 9)]]);
      const rows = reasonRows(have, 10, 5, 45);
      document.body.dataset.rows = rows.map(r => r.why + '=' + r.ms + ':' + r.runs.map(g => g.s + '-' + g.e + '@' + g.loss).join(',')).join(';');
      document.body.dataset.none = reasonRows(new Map([[0, b([], 0)]]), 10, 0, 10).length;
    </script></body>"""
    (site / "index_rows.html").write_text((site / "index.html").read_text().replace("</body>", script))
    dom, err = load(site, "index_rows.html")
    assert not js_errors(err), "\n".join(js_errors(err))
    # longest first; neighbouring buckets join, a gap splits them, the ends are cut to the range, and the worst loss is kept
    assert 'data-rows="jitter=25:5-20@5,30-40@0;packet loss=15:10-20@5,40-45@9"' in dom and 'data-none="0"' in dom
    assert "<span>Packet loss</span>" in dom and 'class="r" tabindex="0"' in dom and 'class="o"' in dom


def test_inner_pages_get_the_shared_sidebar_and_phone_view_gets_the_tab_bar(site):
    dom, err = load(site, "alerts.html")
    assert 'class="nv-side nv-fixed"' in dom and "nv-tabs" in dom
    dom, err = load(site, "alerts.html", width=420)
    assert "nv-mobile" in dom.split(">")[1] or 'class="nv-mobile' in dom[:300] or "nv-mobile" in dom[:400]


def test_dashboard_shows_trends_and_settings_holds_what_was_in_its_menu(site):
    dom, err = load(site, "index.html")
    assert not js_errors(err)
    assert "Download speed has fallen 28%" in dom                          # slow-trend warning in Needs attention
    assert 'href="settings.html"' in dom and "gearMenu" not in dom and 'id="patterns"' not in dom
    dom, err = load(site, "settings.html")
    assert not js_errors(err), "\n".join(js_errors(err))
    assert 'id="cycleItem" style=""' in dom                                # the router restart, shown because a plug is set up
    assert "Ping Check" in dom and 'data-card="graphs"' in dom and "Mail Settings" not in dom
    for word in ("Restart monitor services", "Reboot Pi", "Shut down Pi", "Send current report now", "Family status page", "iPhone widget"):
        assert word in dom, word


def test_email_cannot_be_saved_before_the_saved_settings_are_shown(site):
    assert re.search(r'id="saveMail"[^>]*disabled', (ROOT / "web" / "settings.html").read_text())
    dom, err = load(site, "settings.html")                                 # signed in: the settings load, then Save works
    assert not re.search(r'<button[^>]*id="saveMail"[^>]*disabled', dom)


def test_sharing_and_report_pages_hold_what_moved_to_them(site):
    dom, err = load(site, "sharing.html")
    assert not js_errors(err), "\n".join(js_errors(err))
    assert "Example Person" in dom and "Create link" in dom and 'data-sh="revoke"' in dom
    dom, err = load(site, "outage_summary.html")
    assert not js_errors(err) and "Create link" not in dom and 'href="sharing.html"' in dom
    dom, err = load(site, "report.html")
    assert not js_errors(err), "\n".join(js_errors(err))
    assert 'id="evidenceBtn"' in dom and "Email me the last 24 hours" in dom and "20 min of downtime" in dom


def test_outage_list_labels_short_drops_and_keeps_them_out_of_the_outage_count(site):
    dom, err = load(site, "outage_summary.html")
    assert not js_errors(err), "\n".join(js_errors(err))
    body = dom.split('id="out"')[1].split("<script>")[0]
    assert body.count(">Short drop</span>") == 2 and "past the modem" in body and "about 12 sec" in body
    assert "<b>1</b> outage ·" in body and "plus <b>1</b> short drop<" in body and "No outages · plus <b>1</b> short drop<" in body
    assert "<img src=q>" not in body


def test_outside_logins_page_shows_the_email_before_any_send_and_escapes_everything(site, tmp_path):
    for f in site.iterdir():
        if f.is_file():
            shutil.copy(f, tmp_path / f.name)
    page = (tmp_path / "outside_logins.html").read_text().replace("</body>",
        "<script>window.confirm = function () { throw new Error('asked to confirm without a Send press'); };"
        "setTimeout(function () { document.querySelector('[data-act=review]').click(); }, 500);</script></body>")
    (tmp_path / "outside_logins.html").write_text(page)
    dom, err = load(tmp_path, "outside_logins.html")
    assert not js_errors(err), "\n".join(js_errors(err))
    assert "brute force likely" in dom and "forge" in dom and "Made-up subject" in dom
    assert "Reviewed subject" in dom and "Reviewed body &lt;img src=z&gt;" in dom and "Send this email" in dom
    assert "<img" not in dom and "<b>https" not in dom


def test_router_wifi_page_shows_the_setup_and_escapes_network_names(site):
    dom, err = load(site, "router_wifi.html")
    assert not js_errors(err), "\n".join(js_errors(err))
    assert "ExampleNet" in dom and "192.168.88.20" in dom and "Remote Log Server" in dom and "leave blank to keep" in dom
    assert "<img src=w" not in dom.split("<body")[1].replace('value="<img src=w>"', "")


def test_the_menu_lists_every_page_once_and_every_link_in_it_exists(site):
    dom, err = load(site, "alerts.html")
    menu = dom.split('id="appNav"')[1].split("</nav>")[0]
    links = re.findall(r'href="([^"]+)"', menu)
    assert len(links) == len(set(links)) and all((ROOT / "web" / x).is_file() for x in links)
    assert {"outside_logins.html", "report.html", "sharing.html", "settings.html", "patterns.html"} <= set(links) and "tiles.html" not in links


def test_every_page_link_points_at_a_page_that_exists():
    for page in (ROOT / "web").glob("*.html"):
        for target in re.findall(r'href="([a-z_]+\.html)[?#"]', page.read_text()):
            assert (ROOT / "web" / target).is_file(), f"{page.name} -> {target}"


def test_a_saved_theme_reaches_pages_that_used_to_ignore_it():
    for page in (ROOT / "web").glob("*.html"):
        text = page.read_text()
        if page.name != "share_more.html" and "prefers-color-scheme" in text:
            assert 'data-theme="dark"]' in text or "data-theme=dark]" in text, page.name


def test_graphs_page_draws_charts_summaries_and_says_when_there_is_no_data(site):
    dom, err = load(site, "graphs.html")
    assert not js_errors(err), "\n".join(js_errors(err))
    assert "Speedtest throughput" in dom and "<canvas" in dom and "300.0" in dom
    assert "No readings in this period." in dom
    assert "latest readings" in dom and ">21 Mbps<" in dom and ">300 Mbps<" in dom      # the key, with nothing pointed at
    assert re.search(r">Down \([A-Z][a-z]{2} \d+ \d+:\d\d[ap]m\)<", dom)                  # an old reading says when it is from
    assert ">300 W/m² (" in dom and "Sun out, average so far" in dom      # sun and drops: newest readings in the key
    assert "300 W/m² or more (few hours)" in dom and "<td>Daylight, 300 W/m² or more</td><td>2</td><td>3</td><td>1.50</td><td>80</td><td>40.0</td>" in dom
    assert "250 ms" in dom and "✕ Problem" in dom
    assert "Connectivity status" in dom and "Steps down" in dom and 'href="#sec-speed-and-bandwidth"' in dom
    assert 'href="index.html"' in dom
    assert 'href="graphs.html?view=tiles"' in dom


def test_sun_page_draws_the_maps_the_day_and_the_comparisons(site):
    dom, err = load(site, "sun.html")
    assert not js_errors(err), "\n".join(js_errors(err))
    assert "Short drops came 4.6 times as often with the sun out as without it" in dom and "Likely range: 2.9 to 7.7 times." in dom
    assert dom.count('data-d="2026-12-10" data-h="12"') == 3               # the same hour on all three maps
    assert dom.count('data-d="2026-12-10" data-h="22"') == 3 and 'data-h="3"' not in dom      # an hour without readings stays blank
    assert "December" in dom and "Cloud cover (%)" in dom and ">73.7<" in dom and "too few to rely on" in dom
    assert "<td>12 PM, no direct sun</td><td>0</td><td>–</td><td>–</td><td>–</td>" in dom
    assert "11.8 hours count as sun out although cloud cover was over 80% and not just thin high cloud" in dom and "Without them: 5.1 times (likely range 3.1 to 8.4), against 4.6 with them." in dom
    assert "Black dots at the top" in dom and "Sun out, without the 11.8 flagged hours" in dom and len(re.findall(r'<circle class="flag" cx="\d+\.\d"', dom)) == 2      # on the map and on the day
    assert "12 PM to 1 PM: low or middle cloud was put at over 80% yet the sunlight was strong" in dom and "· sun through cloud</option>" in dom
    assert "0.20 in of rain (12 PM to 1 PM); wind up to 20 mph (around 12 PM)." in dom and "· rain 0.20 in · sun through cloud</option>" in dom
    assert "Rain (inches in 15 minutes)" in dom and "Wind (mph)" in dom
    assert len(re.findall(r'<circle class="ring" cx="\d', dom)) == 1
    assert "taken through your own router, before the monitor was moved onto the modem" in dom and len(re.findall(r'class="switch" x1="0" x2="\d', dom)) == 3
    assert "Left out, because the cause is known: " in dom and "NaN" not in dom and "undefined" not in dom.split("<div class=\"wrap\">")[1].split("<script>")[0]


def test_rain_page_draws_the_maps_the_day_the_list_and_the_comparisons(site):
    dom, err = load(site, "rain.html")
    assert not js_errors(err), "\n".join(js_errors(err))
    assert "Short drops came 1.7 times as often in rain with wind as in dry, calm weather" in dom and "It rests on 6 days with both." in dom
    assert "Rain without wind: 0.9 times (likely range 0.3 to 1.9). Wind without rain: too little to compare." in dom
    assert "Left out: a long unbroken run of outages" in dom and "With it in: 1.6 times (likely range 1 to 3.9)." in dom
    assert dom.count('data-d="2026-12-10" data-h="12"') == 3 and dom.count('data-d="2026-12-10" data-h="22"') == 1        # nothing recorded there but the drops
    assert "Strongest gust (mph)" in dom and "1.00 in of rain (12 PM to 1 PM); wind up to 25 mph (around 12 PM)." in dom and "· rain 1.00 in · wind 25 mph</option>" in dom
    assert '<button data-day="2026-12-10">' in dom and "1 outages, 2 drops in 0.25 h" in dom and "(long run)" in dom
    assert len(re.findall(r'<circle class="flag" cx="\d+\.\d"', dom)) == 2 and "Part of this day is in a long run of outages" in dom
    assert "* under 5 hours: too few to rely on" in dom and ">21.9<" in dom and "<td>Gusts: none</td><td>0</td><td>6</td><td>–</td><td>–</td><td>–</td>" in dom
    assert "NaN" not in dom and "undefined" not in dom.split("<div class=\"wrap\">")[1].split("<script")[0]


def test_noise_page_draws_the_heat_map_the_marks_and_the_comparison(site):
    dom, err = load(site, "noise.html")
    assert not js_errors(err), "\n".join(js_errors(err))
    body = dom.split('<div class="wrap">')[1].split("<script")[0]
    assert "Recording. 12 sweeps in the last full minute. tinySA4_test" in body and 'class="dot on"' in body
    assert "Signal too strong (-12.0 dBm)" in body and 'href="data:image/png' in body and body.count('class="marked"') == 2
    assert "Short drops per 1 min" in body and "Sunlight (W/m²)" in body and "Wind (mph)" in body
    assert "−10.5 dB" in body and "Not enough yet: 1 minutes before, 8 after" in body and "Wind &lt;b&gt;off&lt;/b&gt;" in body and "<img src" not in body
    assert "<td>14.2</td><td>3.1</td>" in body and "NaN" not in body and "undefined" not in body


def test_the_old_tiles_address_lands_on_current_values(site):
    dom, err = load(site, "tiles.html")
    assert not js_errors(err), "\n".join(js_errors(err))
    assert "Current values" in dom and "250 ms" in dom and "✕ Problem" in dom and "Every single-value reading" in dom


def test_outage_patterns_page_draws_the_week_the_days_and_the_weather(site):
    dom, err = load(site, "patterns.html")
    assert not js_errors(err), "\n".join(js_errors(err))
    assert 'class="hc dr"' in dom                                          # weekday-by-hour cell with short drops
    assert "11 AM: 6 outages" in dom and "2.5 kWh/m², 6 outages, average 48°F" in dom and ": 5 minutes down" in dom
    assert "3 outages this day." in dom and "2 PM: 41.5°F, 210 W/m² sun, 3 outages" in dom
    assert "1.5 (20 h)" in dom and "40°F: 0.5 outages per hour (15 in 30 hours)" in dom
    assert "Made-up weather finding." in dom and "Outages by weekday" in dom and not re.search(r"Could not load: [^$]", dom)


def test_graphs_inside_the_dashboard_have_no_second_menu_or_header(site):
    (site / "framed.html").write_text('<iframe src="graphs.html?embed=1&days=1" width="1000" height="800"></iframe>'
                                      '<script>setTimeout(function () { var d = document.querySelector("iframe").contentDocument;'
                                      ' document.body.setAttribute("data-inner", [!!d.querySelector(".nv-side"), !!d.querySelector(".nv-tabs"),'
                                      ' d.body.className.indexOf("embed") >= 0, !!d.querySelector("canvas")].join()); }, 2500);</script>')
    dom, err = load(site, "framed.html", flags=["--allow-file-access-from-files"])
    assert not js_errors(err), "\n".join(js_errors(err))
    assert 'data-inner="false,false,true,true"' in dom


def test_locations_overview_and_the_family_status_page(site):
    dom, err = load(site, "locations.html")
    assert not js_errors(err) and "Status by location" in dom and "Cabin" in dom
    dom, err = load(site, "status.html")
    assert "The internet is down" in dom and "nv-side" not in dom         # no admin navigation on the family page


def test_router_log_page_shows_the_analysis_and_never_runs_text_from_the_log(site, tmp_path):
    import json
    import time

    import router_analysis
    import router_log
    now = time.time()
    bad = '<img src=x onerror=alert(1)>"'                      # made up: what a hostile device name or log line might hold
    store = router_log.Store(tmp_path / "log")
    for i, message in enumerate((f"dnsmasq-dhcp[1]: DHCPACK(br0) 192.168.88.9 00:00:5e:00:00:02 {bad}", f"odd{bad}: {bad}", f"newthing: {bad}",
                                 f"WAN(0) Connection: {bad}", "HTTPD: [LOGIN][https][APP] fail (203.0.113.7)",
                                 "wlceventd: wlceventd_proc_event(1): eth3: Assoc 00:00:5E:00:00:02, status: Successful (0), rssi:-50")):
        store.add("<30>Dec  3 10:00:00 RT-TEST " + message, "n1", now - 600 + i)
    router_analysis._cache.clear()
    data = {"/router-log": router_analysis.report(1, "n1", now=now, directory=store.directory, outages=[], blips=[], inventory={}),
            "/router-log/lines": router_analysis.lines(1, "n1", now=now, directory=store.directory)}
    for f in site.iterdir():
        if f.is_file():
            shutil.copy(f, tmp_path / f.name)
    (tmp_path / "config.js").write_text(STUB.replace("var API = {", "var API = Object.assign(" + json.dumps(data) + ", {", 1)
                                        .replace("  };\n  window.fetch", "  });\n  window.fetch", 1))
    page = (tmp_path / "router_log.html").read_text().replace("</body>",
        "<script>setTimeout(function () { document.querySelector('#typeTable button').click(); }, 500);</script></body>")
    (tmp_path / "router_log.html").write_text(page)
    for width in (1300, 400):
        dom, err = load(tmp_path, "router_log.html", width=width)
        assert not js_errors(err), "\n".join(js_errors(err))
        assert "<img" not in dom and "&lt;img src=x" in dom
        assert "Login attempts from outside your network" in dom and "203.0.113.7" in dom and "Successful logins are not seen" in dom
        assert "Type: <span" in dom and "6 lines shown" in dom and "<svg" in dom.split('id="lanes"')[1][:200]
