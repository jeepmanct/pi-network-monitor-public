#!/usr/bin/env python3
"""Call-quality score: turns latency, jitter and packet loss into the
1-5 MOS ("mean opinion score") a voice or video call would get, using the
common simplified E-model. Useful because a connection can have great
speed and still make calls (or a WebSDR audio stream) sound terrible.

  >= 4.3 excellent   >= 4.0 good   >= 3.6 fair   >= 3.1 poor   below: bad

Collector: writes call_quality_mos / call_quality_r every run from the last 10 minutes.
"""
import logging

import requests

import config
from network_id import get_network_id

BANDS = [(4.3, "Excellent"), (4.0, "Good"), (3.6, "Fair"), (3.1, "Poor"), (0, "Bad")]


def r_factor(latency_ms, jitter_ms, loss_pct):
    eff = latency_ms + 2 * jitter_ms + 10          # jitter buffers add delay; 10 ms codec delay
    r = 93.2 - (eff / 40 if eff < 160 else (eff - 120) / 10)
    return max(0.0, r - 2.5 * loss_pct)


def mos(latency_ms, jitter_ms, loss_pct):
    r = r_factor(latency_ms, jitter_ms or 0, loss_pct or 0)
    score = 1 + 0.035 * r + r * (r - 60) * (100 - r) * 7e-6
    return round(max(1.0, min(4.5, score)), 2)


def rating(score):
    return next(label for floor, label in BANDS if score >= floor)


def main():
    nid = get_network_id()
    where = f"WHERE time > now() - 10m AND (network_id = '{nid}' OR network_id = '')"

    def mean(measurement):
        try:
            r = requests.get(config.INFLUX_QUERY_URL, params={"db": config.INFLUX_DB, "q": f'SELECT mean("value") AS v FROM "{measurement}" {where}'}, timeout=8)
            return r.json()["results"][0]["series"][0]["values"][0][1]
        except Exception:
            return None
    latency, jitter, loss = mean("ping_latency_ms"), mean("ping_jitter_ms"), mean("packet_loss_percent")
    if latency is None:
        print("no recent latency data")
        return
    score = mos(latency, jitter or 0, loss or 0)
    r = round(r_factor(latency, jitter or 0, loss or 0), 1)
    base = f"host={config.HOSTNAME},network_id={nid}"
    try:
        requests.post(config.INFLUX_WRITE_URL, data=f"call_quality_mos,{base} value={score}\ncall_quality_r,{base} value={r}", timeout=5)
    except Exception as e:
        logging.error("Failed to write call quality: %s", e)
    print(f"MOS {score} ({rating(score)}) from latency {latency:.0f} ms, jitter {jitter or 0:.1f} ms, loss {loss or 0:.2f}%")


if __name__ == "__main__":
    config.setup_logging("quality")
    main()
