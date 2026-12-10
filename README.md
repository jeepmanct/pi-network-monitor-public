# Pi Network Monitor

A self-hosted home internet monitor for a Raspberry Pi (or any Debian machine). It pings your router and the internet every second, records outages, drops, latency, jitter, packet loss, DNS health, speed tests and the health of the Pi itself, works out *where* a fault is (your Pi, your router, or your provider), and shows it all on a web control panel you can open from any device on your network. It can push alerts to your phone, email you, and produce a dated evidence report to send your provider. History lives in InfluxDB on the Pi. Nothing is sent to anyone unless you turn a feature on.

This is the public edition of a tool that has been running on a home network. It has no accounts, no cloud service and no telemetry.

## Requirements

- A Raspberry Pi (3 or newer recommended) or another machine running Debian, Raspberry Pi OS or Ubuntu, with `systemd`, wired to your router (Wi-Fi works, Ethernet gives better numbers).
- Python 3.9 or newer, `sudo` access for the first install.
- About 500 MB of free disk and an internet connection during install.
- Optional: a free [ntfy](https://ntfy.sh) app for push alerts, a [Tailscale](https://tailscale.com) account for remote access and share links, a mail account for email alerts.

## Install

On a Raspberry Pi, as your normal user:

```bash
curl -fsSL https://raw.githubusercontent.com/jeepmanct/pi-network-monitor-public/main/get.sh | bash
```

That installs `git` if it is missing, downloads this repo into `~/pi-network-monitor` and runs the installer, which asks its questions as usual. If you would rather read the scripts before running them, do it by hand:

```bash
git clone https://github.com/jeepmanct/pi-network-monitor-public.git
cd pi-network-monitor-public
./install.sh
```

Run it as your normal user (not with `sudo`); it asks for your password only for the system steps. It is safe to run again at any time.

The installer explains each step and asks for what it needs, offering a detected default for each:

| It asks | Default | Used for |
|---|---|---|
| Time zone | the machine's current one | daily summaries, quiet hours, "busiest hour" findings |
| Internet interface | the one carrying your default route | the bandwidth graph |
| Host to ping, second host | `8.8.8.8`, `1.1.1.1` | deciding whether the internet is up |
| DNS servers to compare | router, system, 1.1.1.1, 8.8.8.8, 9.9.9.9 | the DNS comparison |
| Web and API ports | 8080, 5050 (checked for conflicts) | the control panel |
| InfluxDB address and database | local, `netmon` | where history is stored (use your own InfluxDB 1.x if you have one) |
| Your plan speeds | 0 (unknown) | showing how much of your plan you really get |
| Push notifications (ntfy) | no | alerts on your phone |
| Packet capture around drops | no | keeping packet headers from the minutes around each drop (needs `tcpdump`) |
| Router log | no | collecting your router's syslog (see below) |
| Tailscale remote access and share links | no | reaching the panel away from home, sharing a read-only summary |
| LAN speed test peer, SSH backup target | blank | optional extras |
| Sudo rule for restart/reboot buttons | yes | the buttons on the System page |

Then it installs packages (`python3-venv`, `traceroute`, `dnsutils`, InfluxDB 1.x), sets up the database (keeping data forever, listening on this machine only), builds a private Python environment, downloads Ookla's `speedtest` tool (asking first, because it has its own license), writes `netmon.conf`, creates systemd **user** services and timers that start at boot, runs a health check and prints the address of the control panel and a one-time login password.

What it never turns on by itself: sending e-mail to anyone, automatic abuse reports, the experimental self-improving loop, cable-modem readings, public share links. See [docs/FEATURES.md](docs/FEATURES.md) for each.

### Unattended / CI install

```bash
NETMON_WEB_PORT=8080 NETMON_PING_TARGET=9.9.9.9 NETMON_INSTALL_NTFY=no ./install.sh --yes
```

`--yes` asks nothing and uses detected defaults plus any `NETMON_*` values you set (names are the `netmon.conf` keys with a `NETMON_` prefix; choices are `NETMON_INSTALL_NTFY`, `NETMON_INSTALL_ROUTERLOG`, `NETMON_INSTALL_CAPTURE`, `NETMON_INSTALL_TAILSCALE`, `NETMON_INSTALL_SUDOERS`, `NETMON_INSTALL_SPEEDTEST`, `NETMON_INSTALL_TZ`, each `yes` or `no`). Other flags: `--no-system` (skip apt, InfluxDB and sudo; use it if you manage those yourself), `--no-services` (write files, start nothing), `--dry-run` (show what would happen, change nothing), `--reconfigure` (ask the questions again). `./install.sh --help` lists them all.

## Using it

Open `http://<your-pi>:8080` (the installer prints the exact address). Data appears within a minute; the first speed test within a few. Settings, email and reboot buttons need the login the installer printed (user `admin`).

```
netmon status          what is running and when each check last ran
netmon doctor          test every part and say what is wrong
netmon logs [name]     follow logs
netmon restart         restart everything (after editing netmon.conf)
netmon config          edit netmon.conf, then restart
netmon passwd          change the control-panel password
netmon notify-setup    set up ntfy push alerts (makes a private topic name)
netmon backup          back up now (also nightly, kept in data/backups)
netmon evidence 30     write a 30-day evidence PDF for your provider
netmon update          safe update (tests the new version first; rolls back if unhealthy)
netmon uninstall       remove the services (keeps your data)
```

If `netmon` is not found, add `~/.local/bin` to your `PATH` or run `bin/netmon`.

## Configuration

Everything lives in `netmon.conf` in the install folder (created from [`netmon.conf.example`](netmon.conf.example), readable only by you). Plain `KEY=VALUE` lines; any key can also be given as an environment variable `NETMON_<KEY>`. After editing run `netmon restart`; `netmon config-check` validates the file. The commented example lists every setting with its default. The most useful:

| Key | Meaning |
|---|---|
| `PING_TARGET`, `PING_TARGET_2` | hosts pinged to decide the internet is up; the second confirms short drops |
| `NET_IFACE` | interface for the bandwidth graph (blank = the default-route interface) |
| `WEB_PORT`, `API_PORT` | ports of the control panel and its API |
| `INFLUX_URL`, `INFLUX_DB` | InfluxDB 1.x address and database |
| `DNS_RESOLVERS` | servers compared on the DNS page |
| `PLAN_DOWN_MBPS`, `PLAN_UP_MBPS` | the speeds you pay for |
| `NTFY_SERVER`, `NTFY_TOPIC`, `NTFY_EVENTS` | push notifications |
| `BACKUP_KEEP`, `BACKUP_TARGET` | nightly backup retention; optional SSH copy |
| `ROUTERLOG_*` | the router syslog receiver |
| `AUTH_MODE`, `API_ALLOWED_HOSTS` | who must sign in |
| `DATA_DIR`, `LOG_DIR` | where data and logs live (default: inside the install folder) |

Check intervals and the mail account are set on the **Settings** page of the web UI. The time zone is the machine's (`timedatectl`).

### Optional features (all off until you enable them)

- **Email alerts and reports:** Settings page, SMTP details of your mail account.
- **Router log:** answer yes in the installer (or set `ROUTERLOG_FROM`), then set your router's *Remote Log Server* to the Pi's address, UDP port 5514. Only lines from your router are kept, on the Pi.
- **Remote access and share links:** need Tailscale. `netmon share on`, `netmon remote setup` / `netmon remote on` (see FEATURES).
- **Abuse reporting, self-improvement loop, cable-modem readings:** advanced; read the matching section of [docs/FEATURES.md](docs/FEATURES.md) first. The first two can send e-mail or change code on their own, which is why they are off and not offered by the installer.

## Updating

```bash
netmon update          # or: netmon update --check   to see what would change
```

It fetches the new version, runs its tests in a separate folder first, applies it, checks health and rolls back by itself if something is unhealthy. It refuses to run if you have local uncommitted changes.

## Uninstall

```bash
./uninstall.sh                 # removes services, the netmon command and the sudo rule; keeps your data
./uninstall.sh --purge-data    # also deletes data/, logs/ and the InfluxDB database (asks again)
```

InfluxDB, apt packages and the folder itself are left; delete the folder when you are done.

## Troubleshooting

- **`netmon doctor`** checks InfluxDB, the API, the web page, login, timers, config validity, linger, speedtest and tools, and says what to run for each failure.
- **Page does not load:** `netmon logs web`; check the port is not used by something else (`ss -ltn`) and that you used the Pi's real address.
- **No data after a few minutes:** `netmon run netcheck` runs one check and shows errors; `curl http://localhost:8086/ping` should answer (InfluxDB).
- **Speed panels empty:** the `speedtest` tool did not download; install it and set `SPEEDTEST_BIN` in `netmon.conf`.
- **Services stop when you log out:** run `sudo loginctl enable-linger $USER`.
- **History vanished after about 30 days:** the database has the wrong retention policy; check `SHOW RETENTION POLICIES ON netmon` (the installer sets it to infinite).
- **Unsupported OS (no apt):** install InfluxDB 1.x, `traceroute`, `dnsutils` and `python3-venv` yourself, then `./install.sh --no-system`.

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/ruff check .
.venv/bin/pytest
```

The tests use synthetic fixtures only and touch no network. Architecture and every feature are described in [docs/FEATURES.md](docs/FEATURES.md); the app also explains itself under *How it works* in the web UI.

## License

MIT, see [LICENSE](LICENSE). Copyright (c) netmon contributors. Ookla's `speedtest` tool and the other packages the installer fetches have their own licenses.
