#!/usr/bin/env python3
"""Early warnings from slow trends: things that get gradually worse over weeks and never trip a threshold alert.

Compares the latest week with the weeks before it for download speed, latency and the cable modem's uncorrectable errors.
Returns plain sentences for the dashboard ("Download speed has fallen 28% over 4 weeks"). Needs about three weeks of data.
"""

from network_id import get_network_id

WEEK = 7 * 86400


def _weekly(query, measurement, agg, nf, weeks=5):
    """Newest-last list of per-week values (None for empty weeks), aligned to weeks ending now."""
    out = []
    for w in range(weeks, 0, -1):
        rows = query(f"SELECT {agg}(value) AS v FROM {measurement} WHERE time > now() - {w * 7}d AND time <= now() - {(w - 1) * 7}d AND {nf}")
        out.append(rows[0]["v"] if rows and rows[0].get("v") is not None else None)
    return out


def analyse(query, net_id=None):
    nid = net_id or get_network_id()
    nf = f"(network_id = '{nid}' OR network_id = '')"
    found = []

    def split(series):
        have = [v for v in series[:-1] if v is not None]
        latest = series[-1]
        return (sum(have) / len(have), latest, len(have)) if latest is not None and len(have) >= 2 else None

    sp = split(_weekly(query, "speedtest_download_mbps", "mean", nf))
    if sp and sp[0] > 0 and sp[1] < 0.8 * sp[0]:
        found.append({"id": "speed", "severity": "warning",
                      "text": f"Download speed has fallen {round(100 * (1 - sp[1] / sp[0]))}% (about {sp[0]:.0f} to {sp[1]:.0f} Mbps) compared with the previous {sp[2]} weeks."})
    lat = split(_weekly(query, "ping_latency_ms", "mean", nf))
    if lat and lat[1] > 1.3 * lat[0] and lat[1] - lat[0] > 5:
        found.append({"id": "latency", "severity": "info",
                      "text": f"Latency has crept up from about {lat[0]:.0f} ms to {lat[1]:.0f} ms over the last weeks."})
    err = split(_weekly(query, "modem_uncorrected_delta", "sum", nf))
    if err and err[1] > 500 and err[1] > 3 * max(err[0], 1):
        found.append({"id": "modem", "severity": "warning",
                      "text": f"The cable modem is logging many more uncorrectable errors ({err[1]:.0f} last week against about {err[0]:.0f} before). That is the line, not your equipment."})
    return found
