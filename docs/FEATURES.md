# Pi Network Monitor: feature reference

A self-hosted home network monitor for a Raspberry Pi (or any Debian box): continuous ping, latency and outage tracking, jitter and packet loss, DNS and HTTP checks, periodic speedtests with bufferbloat measurement, system health, graphs, a web control panel, and email alerts. Everything is stored in InfluxDB.

## Install

See the main README for installation.

## Day to day: the `netmon` command

```
netmon status            services and when each check last/next runs
netmon doctor            tests every component and says what's wrong
netmon logs [name]       follow logs (api, web, netcheck, ...)
netmon restart           restart all monitor services (after editing netmon.conf)
netmon run <check>       run one check now: netcheck, net_advanced, speed_logger, sys_monitor, daily_summary
netmon passwd            change the control-panel password
netmon config            edit netmon.conf and restart
netmon backup            back up InfluxDB and settings now (also runs daily)
netmon update            git pull and refresh the services
netmon uninstall         remove the services (data is kept)
```

## Configuration

All settings live in `netmon.conf` (created from [`netmon.conf.example`](netmon.conf.example)). It covers ports, the ping target, the network interface, and the InfluxDB URL. Check intervals and email are set on the **Settings** page of the web UI.

Nothing is hardcoded to a user name or path. The code lives wherever you clone it.

## How it works

The same story, with flowcharts, is built into the app: press the **i** at the top of the dashboard (or *How it works* under System) to open `web/about.html`. `web/reference.html` (*Reference* under System) is the same thing in full detail, feature by feature.

```
 systemd timers ──► collectors (src/*.py) ──► InfluxDB ──► Graphs page ───────┐
                                                   ▲                          ▼
 netmon-api (Flask, :5050) ◄── web UI (:8080, graphs, buttons, reports)
```

| Collector (timer) | Default | Measures |
|---|---|---|
| `netcheck.py` | 60s | Ping latency, up/down, outage start/duration. Emails on recovery |
| `net_advanced.py` | 5min | Public IP and location, DNS time, traceroute hops, jitter, packet loss, gateway/Google/Cloudflare ping, HTTP reachability |
| `speed_logger.py` | 15min | Ookla download/upload/ping plus bufferbloat (idle vs loaded latency) |
| `sys_monitor.py` | 60s | CPU temperature and load, RAM, disk, swap, uptime, bandwidth on the default-route interface |
| `device_scan.py` | 5min | Sweeps the LAN for devices, tracks who is online, flags unfamiliar ones (see the **Devices** page) |
| `dns_check.py` | 5min | Compares DNS servers (router, system, 1.1.1.1, 8.8.8.8, 9.9.9.9): cached vs fresh lookup time and reliability |
| `wifi_scan.py` | 10min | Surveys nearby Wi-Fi networks, finds your router's channel and how crowded it is (needs NetworkManager's `nmcli`; skipped otherwise) |
| `pi_health.py` | 2min | The Pi's own health: undervoltage and throttling flags, CPU clock, SD-card write volume and I/O errors, read-only filesystem |
| `scripts/backup.sh` | 03:30 | Backs up InfluxDB, dashboards, settings and secrets to `data/backups/` (and to another machine if `BACKUP_TARGET` is set). Keeps the newest `BACKUP_KEEP`; backups taken by `netmon update` are counted apart (`BACKUP_KEEP_UPDATE`) |
| `alerts.py` | 1min | Evaluates the alert rules against recent data and notifies you (see below) |
| `path_monitor.py` | 10min | Traces the route with 10 probes per hop; records loss and latency per hop, blames loss only if it continues to the destination, detects route changes |
| `hop_loss.py` | 5min | Pings the provider's first hops and several independent destinations together; shows where loss first appears and whether every destination dropped at once; also records clock sync |
| `drop_probe.py` | at each drop | A burst of fast pings to the modem, hops and destinations when a drop starts: clean outage or partial loss (also when only the provider's hop stops answering, to keep the packets; not counted as a drop) |
| `daily_baseline.py` | daily 03:30 | Fixed-time wired loss and latency test to the same targets, for fair day-to-day comparison |
| `evidence_pack.py` | with `netmon evidence` | One-page summary, before/after-the-move split, CSVs of drop windows and hop data |
| `link_health.py` | 2min | The Pi's Ethernet link: negotiated speed, duplex, flaps, error and drop counts |
| `lan_speed.py` | 1h | iperf3 speed between the Pi and another LAN machine (peer set per location on the Locations page) |
| `service_check.py` | 5min | Times DNS / connect / TLS / first byte for sites you rely on; IPv6 health; full-size-packet (MTU) check |
| `quality.py` | 5min | Call-quality score (MOS) from latency, jitter and loss |
| `weather.py` | 15min | Outdoor temperature, humidity, rain and wind at the location (Open-Meteo, free, sent only coordinates rounded to ~1 km). Each logged outage records the conditions at its start, so you can check whether heat, cold or damp lines up with outages. Location is found from the public IP (often miles off for cable customers); `netmon weather-set LAT LON` sets it exactly. Also logs sunshine (W/m², direct beam, cloud cover) and each day's sunrise and sunset (`sun_times`), shown under "Weather and sun" on the Graphs page with the night shaded. `netmon weather-history [days] --dry-run` shows, and without `--dry-run` does, a rewrite of the location's stored weather from Open-Meteo's record for the coordinates set (every 15 minutes for 90 days, hourly before that; default since the location's first data), saving the old readings to `data/weather-backup-*.lp` first and matching logged outages with the new readings |
| `blipmon.py` (always on) | 1s | Pings the router, your provider's router and the internet once a second; logs every drop of 2+ lost packets with where it was also seen. Also tests once a second a router deeper in the provider's network, the provider's DNS server, IPv6 (when the line has it) and ordinary traffic that is not ping (a TCP connection and a DNS lookup), and keeps with each drop what else failed |
| `daily_summary.py` | 08:00 | Emailed performance summary |
| `scripts/maintenance.sh` | Sun 03:00 | Dashboard backup and 30-day log pruning |

**Devices page.** The first scan on a network adopts everything it sees as known. After that, any new device is flagged **new** and counted in the *Unknown Devices* dashboard tile. Open **Devices** in the UI to rename, approve or forget devices. Tick *Email me when an unfamiliar device joins* under Settings > Email to get an alert. Vendor names come from the `ieee-data` package (installed by `install.sh`), and phones using private Wi-Fi addresses show as randomized. A device counts as offline after two missed scans.

**Insights page.** Shows patterns over 7-365 days: speed and latency by hour of day, evening slowdowns, short drops, and how much of your plan speed you actually get (enter it on the Locations page or set `PLAN_DOWN_MBPS` / `PLAN_UP_MBPS`). Plain-English findings call out things like "5 of 6 outages started between 2 and 5 AM" or "downloads are 30% slower 7-11 PM". It also ranks your DNS servers and maps the Wi-Fi airspace around the Pi, suggesting a quieter 2.4 GHz channel when there is a clearly better one. Nothing is concluded without enough data; most findings need a few days of history.

**Backups.** Every night at 03:30 the monitor writes `data/backups/netmon-<date>.tar.gz` (history, dashboards, settings and secrets; the newest 14 are kept). To also copy them to another machine, run `netmon backup-setup user@host:/path`. It creates a dedicated SSH key, authorizes it (asking for that machine's password once) and runs a test backup. `netmon backup` runs one now. `netmon restore <file>` loads the history into a new database (`netmon_restored`) without touching the live one; add `--config` to restore settings and timers too. Backups contain your SMTP password and login hash, so keep the destination private.

**Old records are archived, not deleted.** The drop log, the drop bursts and the hop log keep their newest entries in `data/` for speed; older ones move to monthly files in `data/archive/` (one JSON record per line), which reports read when asked about an earlier period and which the nightly backup includes. A log file that cannot be read (for example after a power cut mid-write) is kept beside it as `<name>.damaged-<time>` instead of being overwritten.

**How drops are counted.** A ping without a reply within a second counts as lost; if the reply turns up later it is counted as *late*, per drop and per minute, not as a second packet. A drop counts in reports only when the second destination (`PING_TARGET_2`) also lost packets for at least half of it. The drops spreadsheet shows both numbers for every drop.

**ISP evidence report.** On the Report & Export page, *Evidence PDF* (or `netmon evidence 30`) produces a dated PDF with availability, a timestamped outage log, speed against your plan, latency and packet loss, and a plain description of how it was measured. Enter your plan speeds on the Locations page first so it can show the share you actually receive.

**Pi health.** The *Pi Power Supply* tile turns red if the Pi has been under-powered, frequency-capped or throttled since boot, which is the most common reason a Pi gives flaky readings. *SD Card Writes* shows write volume, and I/O errors or a read-only filesystem are recorded too.

**Alerts.** Every minute the monitor checks 13 rules against recent data and notifies you by ntfy push and/or email when one trips, and again when it clears: high latency, packet loss, jitter, bufferbloat (off by default), slow download vs your plan, DNS failing, Pi too hot, disk nearly full, Pi power problems, SD-card errors, read-only filesystem, no recent backup, and *monitor stopped reporting* (a dead-man check). A rule must be in breach on consecutive checks before it fires, so one bad ping never pages you; it reminds you every 6 hours (configurable) while a problem continues. The **Alerts** page lets you switch rules on and off, change thresholds and severities, set quiet hours (warnings wait until morning; critical alerts always come through), choose channels and send a test. The *slow download* rule needs your plan speed (set it on the Insights page). The *Packet loss* alert also says what the outage diagnosis found so far (your router, the provider, or the Pi's own link), and non-critical alerts are held for 5 minutes after the Pi boots so a restart doesn't trigger a burst of false alarms. During an outage, alerts that stem from the same fault (call quality, short drops, slow speed, latency, DNS, route/first-hop loss and each service check) are held while *Packet loss* is firing and folded into one *Resolved: Packet loss* message listing what else was affected. *Risky open ports* and *Loss at your provider's first hop* remind every 24 hours instead of 6. Outage-recovery and new-device alerts remain separate; they fire as events rather than thresholds.

**iPhone widget.** Open `widget.html` on the phone by the monitor's Tailscale address and follow the steps: it copies a script for the free *Scriptable* app that shows up/down, latency, outages in the last 24 hours and the last 6 hours. The phone needs Tailscale on.

**Drops, speeds and graphs on a shared link.** On the Sharing page, tick *Also show drops, speeds and graphs* when making a link, or press *Add graphs* on an existing one. That link then gets a second read-only page: time lost to short drops by day, the longest drops, and download, upload, latency, loss and jitter graphs. No devices, router log, addresses, settings or controls. It is off unless you switch it on for that link.

**Full read-only view on a shared link.** On the Sharing page, press *Add full view* on an existing link (you are asked to confirm). That link then also opens a read-only copy of the whole app at `<link>/app/index.html`: every page except Settings, Sharing, Self-improve, Support Call, Case File and Report & Export, **including device names and addresses, the router log, your locations and outside login attempts**. It has no controls: `netmon-share` passes on only a fixed list of API routes that read, GET only, from the Pi itself (nothing the browser sends goes with it), and blanks passwords, keys, tokens, account numbers, logins and email addresses in every answer. Tests, scans, reports, PDFs, CSVs, the AI, alerts, snoozes and every setting are refused by the server whatever the page does; the buttons are also hidden. It is off unless you switch it on for that link, and *Remove full view* takes it away at once.

**The whole app from anywhere.** `netmon remote setup` (choose a password of 12 or more characters and add an authenticator app), then `netmon remote on`. The app is then at your Tailscale name, port 10000, under `/netmon-app/`, with everything you have on Tailscale, controls included. `netmon remote off` closes it and ends all sessions. Five wrong tries from one address lock it out for 15 minutes; 30 from anywhere lock sign-in for an hour. Funnel points only at this sign-in, never at the app itself.

**Your network setup.** On the Settings page (or per location on the Locations page) say how the Pi is connected: *modem > router > Pi*, *modem > Pi with your router on another modem port*, or *combined modem/router > Pi*. Pages, alerts, graphs, reports and AI wording then use the right name for the device the Pi's cable goes into, and with the router off to the side nothing blames or clears it. Router log, Router Wi-Fi and outside logins always mean your router. If you moved the Pi, set `MODEM_MOVE_AT` too: readings from before that time still say router. Left unchosen, the wording is as before.

**Pi on the modem.** If the Pi is cabled straight to the modem, it can still receive the router's log: the **Router Wi-Fi** page (`router_wifi.html`) joins the router's Wi-Fi, sets which address log lines are accepted from, and shows the address to type into the router's *Remote Log Server*. That Wi-Fi link never carries the internet checks. A once-a-minute watcher (`routerlog_watch`) reconnects it if it drops and notes the gap on the Timeline; alerts tell you if it stays down for more than 5 minutes, or if the router sends nothing for an hour.

**Packet capture around drops.** `netmon-capture` keeps the packet headers (ping, ARP, DNS, port 443) from the minutes around each drop in `data/captures/drops` (at most 300 MB). They are not put in reports or backups. It needs tcpdump with capture permission, once: `sudo apt-get install -y tcpdump && sudo chgrp $USER /usr/bin/tcpdump && sudo chmod 750 /usr/bin/tcpdump && sudo setcap cap_net_raw=eip /usr/bin/tcpdump`, then `systemctl --user restart netmon-capture`. A tcpdump package upgrade resets the permission; run the last three commands again.

**Case File page.** Both the PDF and the drafted email (and the incident case file below) say that a formal FCC complaint will be filed if the matter is not looked into and resolved, and both PDFs cite the FCC's broadband transparency rule and label. Pick a period of up to 30 days (the last X hours or days, or a start and end) and get one PDF to send your provider: a written summary, then totals for outages and drops with a few examples of each (every one is in the spreadsheets), the loss measurements, drops by hour, day and length and in bursts, loss to each server, the weather at the time, other checks that failed at the same moments, what is known about your own equipment (including cable link changes), speeds, modem checks and your router's internet-link lines, with the raw rows as spreadsheets in a zip. With `ANTHROPIC_API_KEY` set, Claude words the summary from the computed figures (a few cents each time); you read and edit it before downloading. Home addresses, your public IP, device names, your location and account number are not sent to it (your provider's own router addresses are, since they are the point of the report), and any number it writes that was not measured is flagged.

The case file ends with **technical evidence** pages: how the monitor is connected (from its routing table), the path hop by hop with every provider router address, who operates it, its loss at quiet times and during drops and how often loss began there, route traces, the points checked once a second, route and cable link changes, every outage, the longest drops in detail, and the packet captures kept around drops. The zip adds those tables as spreadsheets and `manifest.txt`, a SHA-256 checksum of every file and capture, so a copy can be checked later.

**Known causes.** If you caused an outage yourself (moving equipment, a power strip) or the provider's support restarted your gateway, mark the period so reports don't count it against the provider: `netmon known-cause add "2026-12-12 08:55" "2026-12-12 09:04" "Moved the modem to a new power strip"` (`netmon known-cause list`, `netmon known-cause remove ID`). Reports leave those outages and drops out of every count and list them in a *Left out* table with your reason. You can also mark, list and remove these periods on the Case File page.

**Where loss begins.** Once an hour the route scan looks at the last day of drop bursts for the hop where packet loss most often begins. If that moves to another hop, or the hop becomes a different router, and it stays that way on the next check too, you get an alert through your alert channels, and the change is listed among the route changes in reports. That shows when the provider changes something on its side, even if nobody tells you.

**Test failures on GitHub.** Set `CI_WATCH=on` in `netmon.conf` and the Pi checks GitHub's automatic tests for its branch every hour. When they fail you get an alert through your alert channels, and another when they pass again. It needs the `gh` command signed in.

**What else failed during each drop.** Providers often answer ping loss with "routers give ping a low priority". So the drop monitor also tries an ordinary TCP connection and an ordinary DNS lookup every second, and pings a router deeper in the provider's network and the provider's own DNS server (and IPv6 when the line has it). Each drop keeps how many of those failed with it, and the Case File has a table, *Short drops: what else failed at the same moment*, plus columns in the drops spreadsheet. The provider's router is named by hop number, address and owning network. Once chosen, a provider router keeps being watched while it stays on the route, so every drop is compared against the same one; it is only replaced if it stops answering pings while the internet beyond it still answers. Settings: `TRAFFIC_PROBES`, `PROVIDER_DNS`, `PROVIDER_DOMAIN`, `ASN_LOOKUP`, `PING_TARGET_V6` in `netmon.conf`.

**Live Drops page.** Shows each drop within seconds, what failed, and the captured packets around it, with unanswered pings in red. It needs the same login (or Tailscale) as the router log.

**Router log.** Set your router's *Remote Log Server* to the Pi's address, port 5514, and `netmon-routerlog` keeps what it sends in `data/router_log`, stamped with the Pi's clock. Only lines from the router are kept, up to 30 days or 50 MB. They hold device addresses, so they stay on the Pi: they are not in reports, backups or read-only share links. `netmon router-log` shows the newest lines. Syslog travels as unencrypted UDP, so lines can be lost, or forged from inside your network.

The router's internet-link (WAN) lines also appear on the **Timeline**, with any successful logins, and beside each outage on the Outage report (both need the same sign-in as the Router Log page; neither is on read-only share links).

The **Router Log** page (`router_log.html`, data behind the same login as the Devices page) reads those lines: what needs attention; volume over time by kind and process; failed router logins by address, outside or home network (it says when no successful login appears, which is not proof there was none); WAN lines beside the outages and drops the monitor recorded; Wi-Fi joins and departures and DHCP per device, with devices you have not approved; message types, and which turn up near outages and long drops more often than chance; unrecognised lines; and a searchable, filterable list of the lines, including everything around a chosen moment, with CSV download. Key values the router writes into its log are hidden. Nothing is sent anywhere and no setting is changed.

Two alerts watch for trouble you would want to catch while it is happening: **Long drops repeating** (three or more drops of a minute or longer within 30 minutes) and **Router login from outside** (a login line from an internet address that does not report a failure). The key values the router writes into its log are removed before a line is saved.

**Outside Logins page.** Network > Outside Logins lists each internet address in the router's login lines: its provider and published abuse contact (looked up at rdap.org), failed and rejected counts, timing, and a "brute force likely" mark (5 or more attempts within 10 minutes, or 20 or more in the period). **Review email** shows the exact recipient, sender, subject and text; nothing goes out until you press Send and confirm, and if anything changed since you read it you are asked to review again. What was sent is kept on the page, the same waiting period as below applies, and an address with a successful or unrecognised login line is never offered for reporting. Router log lines can be forged by a device inside your network, so read the evidence first. It needs the same login as the other controls and is never part of a share link.

**Abuse reporting (optional, off by default).** Built on the router log above: once an outside address has made at least `ABUSE_MIN_ATTEMPTS` (default 3) failed or rejected login attempts against your router in a day, the monitor looks up who is responsible for that address and emails their published abuse contact the evidence (timestamps and outcomes), using the mail account from Mail Settings. This is a real email sent to a third party, automatically and without any review step, the moment an address crosses the threshold. The same address is not reported again for `ABUSE_COOLDOWN_DAYS` (default 14), and at most `ABUSE_MAX_PER_RUN` (default 5) new reports go out in one run, so a parsing mistake cannot turn into a flood of email. Turn it on by setting `ABUSE_REPORT_ENABLED=true` in `netmon.conf` (then `netmon restart`); it is off until you do. `netmon run abuse_report --dry-run` looks everything up and prints what would be sent, without emailing or recording anything, whether or not the feature is enabled, so you can see what it would do before turning it on. To turn it off again, set `ABUSE_REPORT_ENABLED=false` (or just stop the timer: `systemctl --user disable --now abuse_report.timer`).

**Outage diagnosis.** While the connection is down, every failed check also probes the router and several public addresses, and when it returns the monitor records *where* it broke: the Pi's own link, your router, the provider's connection (router reachable, nothing beyond it), or just the path to one server. The recovery alert, the Outage report (with a *Likely cause* column and CSV), the Insights findings ("2 of 3 outages looked like the provider's connection") and the evidence PDF all use it. Outages shorter than a check interval can't be diagnosed and show as "Not diagnosed". Diagnoses are kept in `data/outage_log.json`.

**Device watch list.** On the **Devices** page, press *Watch* on a device (the Radio, repeater, NAS...) and choose how many minutes it may be unreachable. It's probed every minute (ping, or a fresh ARP entry for devices that ignore ping), and you get an alert when it goes quiet and another when it's back. Watched devices appear on the Alerts page too.

**Snooze and acknowledge.** *Snooze* on the Alerts page (or `netmon snooze 2h` / `netmon snooze off`) mutes warnings and the outage and new-device messages, for example while you reboot the router. Critical alerts (SD-card failure, monitor stopped reporting) always come through, and anything still wrong when the snooze ends is announced then. *Acknowledge* on a firing alert stops its repeat reminders until it clears.

**Diagnostics page.** Shows the route to the internet hop by hop (with who owns each hop, reverse DNS and the culprit highlighted if loss persists to the destination), the Pi's own Ethernet link health, LAN versus internet speed with a plain verdict, call quality now and by hour of day, and a service table with DNS/connect/TLS/wait breakdowns where you can add your own services (a WebSDR, a bank). Alerts cover route loss, a downgraded or flapping Ethernet link, Ethernet errors, poor call quality and each service going down.

**LAN speed test.** Install iperf3 on both machines and enter the other machine's address for this location on the **Locations** page (`sudo apt install iperf3`, then start the server on the other end with `sudo systemctl enable --now iperf3` or `iperf3 -s -D`). If the LAN is fast but the internet is slow, the problem is outside your house.

**Baseline alerts.** Besides fixed limits, the *Latency unusually high* and *Speed unusually low* rules compare readings with what is normal for that weekday/weekend and hour, learned from the last 4 weeks. They stay silent ("no data") for about a week while learning, then catch things a fixed limit can't, such as 45 ms at 3 AM when it's usually 12.

**Timeline.** The Timeline page lists outages, alerts, new devices, public-IP changes, route changes, link problems, Pi reboots, Wi-Fi channel moves, backup failures and snoozes in order, with filters and search. Events are stored in `data/events.json` and InfluxDB.

**Outage patterns.** A page with a day-by-hour outage map, daily sunlight against outages, and outages and downtime per day.

**Sun and drops.** The **Sun and Drops** page sets short drops, outages or packet loss against sunlight and cloud: matching day-by-hour maps, one day in detail (with rain and wind), rates by strength of the sun and by cloud cover (day and night apart), and the same hour of the day with and without sun. Periods with a known cause are left out. It shows when faults happen, not why. The day chart says when the sun came through cloud and whether that was thin high cloud, broken cloud or cloud put at near solid, from hourly low, middle and high cloud (measurement `cloud_layers`, filled in 92 days back the first time). Hours that count as sun out under more than 80% cloud that was not just thin high cloud, where the two estimates disagree, are flagged, and the comparison is given with and without them (in the case file too). Readings from the address's earlier connections (linked as the same location) are included and marked, unless you choose the present connection only.

**Rain and wind.** The **Rain and Wind** page (`src/rain_page.py`) does the same for rain, wind and gusts: maps, one day in detail, a list of the wet and windy days, and rates by amount of rain, by hours since it stopped, and by strength of the wind and gusts. Time with the sun out is left out, because drops follow the sun too, and so are long unbroken runs of outages; the comparison with the runs in is shown beside it. Rain with strong wind is compared with dry, calm weather at the same hours of the day. The Case File has the same figures (`src/rain_case.py`), with earlier connections in rows of their own, and asks for the outdoor cable to be checked for water and movement when the link is clear. Gusts are logged with the weather; `weather.py gusts` adds them to readings from before they were collected, up to 92 days back.

**Line noise.** Plug a tinySA spectrum analyzer into the Pi's USB port and `netmon-noise` (`src/noisemon.py`) starts recording by itself; without one it only waits. It sweeps 5 to 85 MHz (where a cable modem sends) over and over in 100 kHz steps and keeps the usual and highest level of each 1 MHz every minute, plus one sweep of 85 to 800 MHz every 10 minutes, about 2 MB a day in `data/noise`, kept for a year. The **Line Noise** page shows it as a heat map with drops, outages, sun and wind on the same time line, the spectrum of the last minute, a before-and-after comparison for each moment you mark ("wind generator off"), and how often drops came in the noisiest quarter of the time. Note where the antenna or loop is each time you move it: readings from different places are never mixed. The attenuation is fixed, not automatic, so the noise floor does not move by itself. Levels are those at the antenna or loop, not inside the cable. The page is not part of shared read-only links.

**Sunlight in the case file.** The Case File sets faults against sun and cloud (`src/sun_case.py`): rates by condition and strength of the sun, cloud cover by day and at night, day-by-hour maps, each hour with and without sun, every day, and how firm the link is, with and without long unbroken runs of outages (each beginning within 15 minutes of the one before, for 6 hours or more). When short drops or outages were clearly more frequent in the sun, it also names the three hours when an inspection is most likely to find the fault and adds requests to inspect the outdoor equipment then; you can edit or delete them before making the PDF. Readings from the address's earlier connections, up to 90 days back, get a table of their own and are never mixed into the others. The zip has every quarter hour as `-sunlight.csv`.

**Graphs and patterns.** The **Current values** tab of the Graphs page lists every single-value reading, grouped by subject. **Outage Patterns** shows when outages happen (weekday by hour, day by day) and charts them against temperature and sunlight. Under *Weather and sun*, the Graphs page also sets short drops against sunlight as they happen: over time, per hour with the sun out and without it, and by strength of the sun (`src/sun_drops.py`). The Graphs page, also shown on the dashboard, draws the charts from InfluxDB with the monitor's own code (`src/graphs.py`, `src/graph_tiles.py`), with logged outages marked along each graph. Drag across a graph to zoom.

**Moving the monitor between locations.** Every network is identified by its router's hardware address, so a new router means a new location with its own history. Everything that depends on where you are is kept per location and starts empty at a new one: plan speed, provider details, the LAN-speed peer, watched services, notes, the outage log, the Timeline, the Ethernet-speed baseline, learned baselines and the route and Wi-Fi snapshots. When the Pi lands on a network it hasn't seen it pushes and emails *Moved to a new network* asking you to name it, resets the old location's firing alerts without messages. The **Locations** page holds each location's provider (name, phone, account), plan speeds, LAN peer, notes and its own evidence PDF. If the router can't be identified for a while (cable out, router rebooting) the monitor keeps the last known location for up to 6 hours instead of filing data under "unknown", unless the Pi has rebooted in between.

**Escalating to your provider.** Everything here is built to give support evidence they can't brush off:

- **Short drops.** A 5-second drop is invisible to once-a-minute checks, so `netmon-blip` pings once a second at three points (your router, your provider's first hop from the route scan, the internet). Each run of lost packets is logged with its start, length and where else loss was seen at that moment, so "30 of 37 drops happened while my router kept answering" is a measured statement. They appear on the Insights page, the Timeline (10 s or longer), in alerts and in the evidence PDF. Drops no more than 2 minutes apart are also grouped into **bursts** (start, length, number of drops), listed on the Insights page. The Outage Summary also lists as **short drop** every drop of 5 seconds or more, seen past your router or modem, that has no outage entry; they are counted apart from outages and send nothing.
- **Incidents and ticket log.** On the **Incidents** page create an incident (or start one from a recent outage; outages of 10 minutes or more create one automatically), then log each contact with the provider: how, rep, ticket number, what they promised, follow-up date. You get a reminder when a follow-up date passes. *Case file (PDF)* exports everything measured in the incident window against that location's normal: availability, latency and loss, where packets were lost, route hops, short drops, outages with causes, speedtests, a checklist ruling out your own equipment (cable, power, router), the events during that window, the contact log and your notes.
- **Support call mode.** On the **Support Call** page, one button runs a full diagnostic (your cable and power, router, provider's first hop, internet, route, DNS, a few websites and a speed test) in about a minute, explains each result in plain language, says where the problem is and writes a short script to read to the agent. It can save the result into an incident. Below it are *talking points* built from the last 7 to 90 days of your own data (provider, account, availability, outages and their causes, short drops, speed against plan, what you've ruled out, open tickets). Statements are only included when the data supports them.
- **Per location.** Provider name, phone, account number, plan speed and notes are set per location on the **Locations** page and appear in the evidence PDF and case files.

**Updating safely.** `netmon update` (or `netmon update --check` to preview) fetches the new code and runs the test suite, the compile check and the config validator on it in a temporary folder, so the live folder (which the web pages are served from) is unchanged until they pass; then it applies it, waits for `netmon doctor` to pass and rolls back automatically if the system isn't healthy afterwards. It refuses to run with uncommitted changes, so a rollback can never lose work, and takes a backup first. `netmon config-check` validates `netmon.conf` (bad ports, malformed URLs, typos in key names).

**Tests.** `pip install -r requirements-dev.txt && python -m pytest` runs about 90 tests against a throwaway data directory and a fake InfluxDB, so they never touch real data or the network. They cover the alert state machine, location handling, parsers, incidents, the API's authentication and endpoints, PDF generation, the update script (in a scratch repository, including its rollback paths) and guards on the repo itself (valid dashboards, units matching the unit list, shell syntax, example config keys). Several are regression tests for bugs that really happened.

**Network security watch.** Two checks run on your own LAN, using the device scanner's view:

- *ARP / duplicate-IP detection* flags two devices fighting over one IP address (flaky for both, and what ARP spoofing looks like), your router's hardware address flapping (two devices answering for the router: a rogue DHCP server or interception) and one device answering for many addresses. Alerts repeat at most every 6 hours.
- *Open-port scan* (every 6 hours, plain TCP connects, no root) checks each online device for about 40 services that are risky on a LAN: telnet, FTP, remote desktop, VNC, databases, Docker's API and so on. The first scan of a device is its baseline; a *new* risky port raises an event, and the **Risky open ports** alert stays on until you review the list on the Devices page and accept the ports you want. It also checks that this monitor's own database is not reachable from the network.

**More evidence for your provider.**

- **Service credit calculator.** On the Locations page enter the monthly price, the promised uptime and your contract's credit tiers (`99.9=5, 99=10` means "below 99.9% uptime, credit 5%; below 99%, credit 10%"). *Calculate* shows each recent month's measured availability, how much of the month the monitor covered, whether the promise was missed and the credit you can ask for (and a pro-rata figure if no tier applies). Availability is measured by the Pi, so it can include faults in your own equipment.
- **Tamper-evident reports.** Every PDF the monitor generates (evidence report, case file, monthly report) is fingerprinted into a hash-chained ledger (`data/report_ledger.json`) and carries a Report ID. `netmon verify report.pdf`, or the *Verify a report* box on the Locations page (which fingerprints the file in your browser), confirms a file is genuine and unchanged; altering or deleting a past entry breaks the chain. It proves a file came from this monitor at that time and hasn't changed, not that the measurements are right.
- **Monthly report email.** Tick *Email me a monthly report* under Settings > Email and on the 1st you get a PDF for the previous month with the credit estimate and the ledger head hash (your mail provider's timestamp on that email is an independent record).
- **Evening congestion.** Compares 7-11 PM with overnight for speed, latency and loss, scales it none/mild/moderate/severe and explains that a pattern that follows the clock suggests a shared line (typical of cable) rather than a fault in your home.
- **Speed by server.** Twice a day the monitor tests your provider's own speedtest server and servers on other networks. Once it has 3 tests per server it says whether other networks are consistently slower (congested peering) or similar (healthy), and notes that a slow provider server may just be busy.
- **Cable modem signal levels.** Set the modem's status-page address (often `http://192.168.100.1/`) per location on the Locations page. The monitor reads downstream/upstream power, SNR and the corrected/uncorrectable counters every 5 minutes, graphs them, alerts when levels leave the healthy range or uncorrectable errors climb, and puts a section in the evidence PDF. It reads the HTML tables most modems use; `netmon modem-test` shows what was understood and `netmon modem-test page.html` tries a saved page.
- **Beyond the modem.** The monitor pings the modem's own address every minute and again during every failed check. The evidence PDF and incident case file then have a *Beyond the modem* section: for each outage and short drop since the first modem reading, did the modem answer throughout while the internet did not ("31 of 34 (91%) ... the modem answered throughout"), was the modem itself unreachable (not counted against the provider), or was there no reading inside the window. New outage-log entries also carry a `modem` field. The section says what this proves (the break is past the modem's LAN port) and what it doesn't. Logic is in `src/beyond_modem.py`.
- **Modem reachability.** No login needed: every minute the monitor also just pings the modem's LAN address (the same one above, or `MODEM_IP` in `netmon.conf`, default `192.168.100.1`), plotted on Graphs next to internet and router reachability. If the modem stays reachable through a drop, the fault is beyond it (the line or provider, as the provider's own tests would see); if the modem also drops, the fault is between here and the modem (router, cabling, or the modem itself) - useful for telling the two apart when a technician's test disagrees with what you're seeing.

**Weather and outages.** Sunshine (whether the sun was out, its strength, cloud cover) is logged too, to check solar heating; `.venv/bin/python src/weather.py backfill 30` adds it to older readings. The report also compares sun with no direct sun at the same time of day and similar temperature, compares whole sunny days with cloudy ones, and repeats the checks for confirmed short drops. A pattern must hold up both counting single outages and counting whole days, since outages come in bursts. `weather.py` logs outdoor temperature, humidity, rain and wind every 15 minutes, and each logged outage records the conditions at its start and end. The **Insights** page (and `netmon weather-report [days]`) asks whether outages are over-represented when it is cold, hot, humid, raining or sunny, compared with how many hours the area spent in each condition. It says "too early" until there are at least 8 outages and a week of weather, divides its significance bar by the number of comparisons made so chance patterns are rarely reported, and shows association only, never cause. On arrival at a new network the weather log starts at once, using a location found from the public IP (often miles off). For the exact spot, open the **Locations** page on your phone at its `https://` (Tailscale) address and press *Use my phone's location* (browsers only share location on https pages), paste a map link or `lat, lon` into the same card, or run `netmon weather-set LAT LON` (it also takes a pasted map link). It is remembered for that location.

**Daily self-check.** Every morning (`netmon run selfcheck` runs it now) the monitor checks itself: a ping target that has stopped answering, a drop log close to discarding recent history, gaps in the recorded data, collectors that have stopped or record impossible values, alert rules that have failed for 6 hours or had no value for 48 hours while their data arrives, and failed or stopped services. A new problem goes to the Timeline and your alert channels; results are kept in `data/selfcheck.json`. It only reports, and changes nothing. The provider's first hop is only watched if it answers pings (re-tested every 10 minutes); otherwise drops are marked as beyond your router.

**Monitor Health page.** Shows the last self-check, whether each enabled alert rule is working, missed alerts for the last 28 days, recorded changes and their scores, and the latest weekly digest (keyboard: `g` then `h`).

**True outage lengths.** Outages are timed by once-a-minute checks. The Outage Summary and the report's outage table and CSV also show what the once-a-second drop monitor measured: total time offline and the longest unbroken drop, counting confirmed drops from a minute before the outage was noticed until it ended. Both can exceed the recorded duration, and two outages close together can share a drop. A dash means nothing was recorded.

**Weekly review digest (stage 1).** Every Sunday at 09:00 (`netmon run review_digest` builds one now) the monitor saves a summary of its own health to `data/digests/`: 28 days of the figures below, recorded changes and their scores, which self-check problems occurred each day, the last week's errors counted by code location, and what became of earlier review pull requests. It holds no log messages; change titles are the only hand-written text. Nothing is sent anywhere. It also notes whether anything looks worth reviewing (self-check problems, a change scored worse, or errors from the same place in the code on 3 or more of the last 7 days), and the self-check reports a digest more than 8 days old. Errors are only counted from the day this was installed.

**Did a change help?** After changing the monitor, run `netmon change add "what changed" false_alerts` (add the date it went live if that was not today). Measures: `false_alerts` (alerts that cleared within 10 minutes), `data_gap_minutes`, `missed_alerts` (outages of 2 minutes or more, or bursts losing 60 seconds or more, with no connection alert and no outage message; counted from the day after it was installed), `failed_services`, `selfcheck_problems` and `checks_not_run`; lower is better for all. Figures are saved daily by the self-check. After 14 full days the monitor compares them with the 14 days before and puts the verdict on the Timeline: *better*, *worse*, *no clear difference* or *not enough data* (10 days with figures are needed on each side). `netmon change list` shows them. Outage and drop counts are left out because they depend mostly on your line, and a verdict shows what moved alongside a change, not that the change caused it. The three self-check measures only have figures from the day scoring was installed.

**Phone app.** The web UI is an installable app: open it on your iPhone in Safari, tap *Share > Add to Home Screen* (Android: *Install app*), and it opens full-screen with its own icon. Long-press the icon for shortcuts (At a glance, Alerts, Support call, Diagnostics). **At a Glance** (`glance.html`) is a one-screen status page built for a phone: a big green/red "Internet is up/DOWN", latency, call quality, short drops and loss in the last 24 hours, and the current location, refreshing every 30 seconds. Over HTTPS (for example through Tailscale Serve) a service worker also lets the app open instantly and show the last saved pages when the Pi is unreachable; browsers only allow service workers on HTTPS, so on a plain `http://` address you still get the home-screen icon and full-screen mode but not the offline cache. Regenerate the icons with `python3 scripts/make_icons.py`.

Metrics are tagged with a `network_id` derived from the gateway's MAC address, so moving the Pi between networks keeps each network's history separate. Name networks in the UI.

### Repo layout

```
install.sh, uninstall.sh   setup / teardown
bin/netmon                 management CLI
netmon.conf.example        settings template
src/                       Python: config.py (all paths/URLs), collectors, monitor_api.py, mailer.py, graphs.py
web/                       the web pages (index.html is the dashboard; nav.js holds the menu)
systemd/*.in               unit templates filled in by install.sh
scripts/maintenance.sh     weekly backup + log pruning
legacy/                    superseded scripts, kept for reference only
data/, logs/, .venv/       your local state (git-ignored)
```

## Self-improvement (off by default)

`netmon selfimprove on|off|status|run-now|log|resume`. Once on, an hourly timer starts at most one background Claude session a day (after the 08:00 digest) to fix ONE known problem (failed self-check, repeating error, missed alert, failing tests, slow job) in a fresh worktree and open a pull request. A fixed gate in code (`src/selfimprove_gate.py`, not Claude's opinion) then decides whether it may be merged and deployed without you: full tests pass (run by the gate itself), under 60 changed lines in at most 4 files, only web wording/CSS, graph/report rendering, removal of unused code, or added tests, nothing on the never-automatic list (alerts, evidence, mail/notify, sharing/sign-in, backups, data, systemd, requirements, the loop itself), no new dependency, no stored-format change. Anything else stays an open pull request for you. An automatic deploy takes a backup, notes the previous commit, merges that exact commit, runs `netmon update`, then checks services, the API, `netmon doctor` and fresh per-minute data; any failure reverts, labels the PR `failed deploy`, opens a revert PR and stops automatic deploys until `netmon selfimprove resume`. At most 2 automatic deploys a day; `touch data/selfimprove.STOP` stops everything at once; the log is `data/selfimprove.log`; the daily digest email says what it opened and deployed. Switching on records a fingerprint of the gate and loop; if either file changes, automatic deploys stop until you switch it on again.

**Extra loops (each off until `netmon selfimprove feature NAME on`).** `thresholds`: weekly, learns normal per hour and weekday for each alert rule and writes *proposals* to raise limits that ordinary hours already reach (never while serious problems went unannounced in the last 14 days). `tests`: adds untested modules as lowest-priority findings; the job is tests-only and the gate refuses it if anything else changed. `measure`: after an automatic deploy waits 30 minutes, compares page load, CPU load and job times with the week before (needs 4+ samples; slower means 1.5x and a minimum absolute rise) and reverts like a failed health check. `diagnosis`: after outages, compares router log, drop data and Wi-Fi behaviour with past outages and *proposes* cause wording from fixed phrases. `review`: a second read-only Claude session comments a verdict on each PR; the gate never looks at it. See proposals with `netmon selfimprove proposals`; `approve ID` applies an alert limit (and records it so missed/false alerts judge it) or records wording (no report or evidence uses it until you wire it in); `reject ID` drops it.

## Extending it

- **New collector:** copy `src/sys_monitor.py`, change what it measures, and add a `systemd/<name>.service.in` and `.timer.in`. Add the name to the `TIMERS` list in `install.sh` and `bin/netmon`. Run `./install.sh --no-system`.
- **New metric on the report page:** add it to `ALLOWED_METRICS` in `src/monitor_api.py`.
- **New graphs:** add a panel to `PANELS` in `src/graphs.py`.
- Every script gets paths, URLs and credentials from `src/config.py`. Add new settings there.

## Security notes

- InfluxDB is bound to `127.0.0.1`. The web UI listens on your LAN.
- Settings, mail, restart and reboot endpoints need the control-panel login **unless the request arrives over Tailscale** (`AUTH_MODE=tailnet`, the default): then there is no login, because only your tailnet can reach it. Plain LAN requests still log in. That exemption is only honoured for loopback/Tailscale connections that did not come through Funnel, that use a known host name (so DNS rebinding fails) and that the browser doesn't flag as cross-site; CORS is limited to the same host. Set `AUTH_MODE=always` to make everyone log in, and `API_ALLOWED_HOSTS=name1,name2` if you reach the Pi by another name. The diagnostics endpoints (ping, traceroute, speedtest) are open to your LAN.
- For access away from home, use Tailscale rather than forwarding ports (see below). The UI builds its URLs from the hostname you load it with.
- Secrets (`netmon.conf`, `data/`) are git-ignored and mode 600.

## Remote access over HTTPS (Tailscale)

Install Tailscale and sign in (`curl -fsSL https://tailscale.com/install.sh | sh && sudo tailscale up`). Then:

```bash
sudo tailscale set --operator=$USER      # once
scripts/tailscale-serve.sh               # publish to your tailnet only
```

That gives a trusted HTTPS certificate and these tailnet-only URLs (replace the name with yours from `tailscale status`):

| URL | What |
|---|---|
| `https://<pi>.<tailnet>.ts.net` | Control panel |
| `https://<pi>.<tailnet>.ts.net:8443` | API (used by the panel) |

The plain `http://` LAN ports keep working. Turn it off with `scripts/tailscale-serve.sh off`. HTTPS Certificates must be enabled in the Tailscale admin console (DNS page).

## Sharing the Outage Summary (read-only links)

The **Sharing** page makes one named link to the Outage Summary per person (their name, an optional note and welcome message, an expiry or never, how many days of history, which sections they may open, and whether to push you the first time they open it). Per link you can copy it again, share it, show a QR code, make a new link (the old one stops at once), extend it or revoke it, and see visits and failed attempts. A link that may open *Live status* also shows whether the internet is up now and the last 24 hours, refreshed every minute. It follows the same model as the hamai and adamai Sharing tabs.

A viewer sees times, durations, evidence and findings, plus charts (latency and loss with the outages marked, outages by time of day and per day) drawn by the monitor itself, so nothing else is exposed. They can press Refresh for a new snapshot (at most once a minute) and download a PDF of exactly what their link shows. There are no IP addresses, device names, location or nearby-event details. They can't change anything or run the AI. The `netmon-share` service serves that copy on `127.0.0.1` only, and nothing reaches the internet until you run:

```bash
netmon share on      # explains what it exposes, asks first, then enables Tailscale Funnel for /netmon only
netmon share off
```

Funnel only allows ports 443, 8443 and 10000, and `tailscale-serve.sh` uses 443 and 8443 for your private tailnet access. `SHARE_PORT` (default 10000) is the one given to sharing. `tailscale-serve.sh` skips any port that is currently public. Until you run `netmon share on`, links only work for devices on your tailnet.

## Troubleshooting

Run `netmon doctor` first. Common causes:

- **No data on the graphs:** `netmon run netcheck`, then `netmon logs netcheck`.
- **Dashboard missing or "datasource not found":** `netmon import-dashboard`.
- **Services stop after logout:** `sudo loginctl enable-linger $USER`.
- **Wi-Fi instead of Ethernet:** the bandwidth graph auto-detects the default-route interface. Override it with `NET_IFACE` in `netmon.conf`.
- **History vanished after about 30 days:** the database has the wrong retention policy. `install.sh` sets it to infinite. Check with `SHOW RETENTION POLICIES ON netmon`.

`legacy/` holds the original flat-layout scripts, including the old `setup_netmon.sh`. Don't run them.


**Navigation and shortcuts.** Every page shares one sidebar (`web/nav.js`): a bottom tab bar plus a *More* drawer on phones, with badges for firing alerts and unfamiliar devices. Keyboard: `g` then `d` Dashboard, `a` Alerts, `v` Devices, `t` Timeline, `i` Insights, `o` Outage Summary, `l` Locations, `c` Support Call, `p` Report, `n` Incidents, `x` Diagnostics, `g` At a Glance; `r` refreshes; `?` lists them. The dashboard also has an outage banner (how long, and the likely cause), 24-hour sparklines, a *Needs attention* card with Snooze and Acknowledge buttons, and a recent-activity list.

**Fewer, better alerts.** Each rule has an *only if it lasts* delay (Alerts page): a brief dip never notifies you, and the defaults wait 5 minutes for packet loss and DNS, 10 for latency. Alerts marked *info* can be sent as one daily summary instead of live. An outage that is still going after 30 minutes (configurable) sends one louder *Still down* alert, which quiet hours do not hold back. The dashboard header shows a health dot that turns red when a monitor service or timer stops, a collector fails, or no data has arrived for 10 minutes (*Settings > Restart monitor services* restarts them).

**Connectivity bar.** The first thing on the dashboard: green online, amber degraded (loss over 2%, latency over 150 ms or far above usual for the hour, high jitter, poor call quality, three or more short drops within 10 minutes, failing DNS lookups or website checks), grey no data (the Pi was off or collectors stopped), red outages with their diagnosed cause, and thin ticks for short drops. Drag across it to zoom the bar and the graphs, and it compares uptime with the previous period. *Report & Export* builds a ready-to-send summary of the last 30 days with a credit estimate and the evidence PDF. `tests/test_frontend_smoke.py` loads every page in headless Chromium and fails on JavaScript errors (skipped if Chromium is missing).

**More things to switch on.**
- *Buttons on phone alerts.* Set `ACTION_URL` (and optionally `DASHBOARD_URL`) in `netmon.conf` to the API as your phone reaches it, for example your Tailscale address. Push alerts then carry *Snooze 1 h*, *Acknowledge* and *Open dashboard* buttons. Over Tailscale no login is needed; on a plain LAN the buttons would be refused, so leave it unset there.
- *Weekly summary.* Every Monday at 08:00 a short message: uptime against the week before, outages and causes, when they start, and what to do. Turn it off on the Alerts page. `netmon run weekly_report` sends one now.
- *Slow-trend warnings.* Download speed, latency and cable-modem errors are compared with the weeks before; a steady decline shows under *Needs attention* before it becomes outages.
- *When problems happen.* A weekday-by-hour grid at the top of Outage Patterns.
- *What changed just before.* Hovering an outage on the connectivity bar lists events from the 10 minutes before it (IP change, Wi-Fi channel move, reboot, power loss, new device).
- *Automatic router restart* (Alerts page, off by default). Give it the web addresses that switch a smart plug off and on (for example Tasmota's `http://<plug>/cm?cmnd=Power%20Off`); after an outage has lasted the chosen time with a stuck router or provider side, it cycles the router, at most a few times a day with a cool-down. Only addresses on your own network are accepted. *Power-cycle router* also appears under Settings > This Pi.
- *Second connection.* Set `BACKUP_IFACE` (for example a phone hotspot on `usb0`); during an outage the Pi also tests it, and the diagnosis says whether the fault is on the main connection.
- *Family status page.* `status.html` (Settings > Other pages) is a plain "is the internet working" page with no controls.
- *All locations.* The Locations page compares uptime across every network the Pi has been on.
- *Customize.* The Settings page hides dashboard cards you don't need and sets the theme, the PC/phone layout and 12/24-hour time for every page.

**Home Assistant.** The API serves flat JSON at `/integrations/homeassistant` (no login). For example:

```yaml
rest:
  - resource: http://PI_ADDRESS:5050/integrations/homeassistant
    scan_interval: 60
    binary_sensor:
      - name: Internet up
        value_template: "{{ value_json.internet_up }}"
        device_class: connectivity
    sensor:
      - name: Internet latency
        value_template: "{{ value_json.latency_ms }}"
        unit_of_measurement: ms
      - name: Internet uptime 24h
        value_template: "{{ value_json.uptime_percent_24h }}"
        unit_of_measurement: "%"
      - name: Monitor alerts firing
        value_template: "{{ value_json.alerts_firing }}"
```
