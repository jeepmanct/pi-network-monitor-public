#!/usr/bin/env python3
"""What else failed during the internet drops, for the reports.

The drop monitor (blipmon) keeps, with each internet drop, how many packets every other watched point lost during it ("also") and
which address each point was ("points"). From those this says, per point, in how many drops it also failed for at least half the
drop: the provider's router (named by address and hop number), a deeper router in the provider's network, the provider's DNS server,
IPv6, and ordinary traffic (a TCP connection and a DNS lookup). Drops recorded before these points existed are simply not counted.
"""
from collections import Counter

import blipmon

ORDER = ("isp", "isp2", "isp_dns", "ipv6", "tcp", "dns")


def _main_ip(drops, point):
    ips = Counter((b.get("points") or {}).get(point) for b in drops)
    ips.pop(None, None)
    return ips.most_common(1)[0][0] if ips else None


def describe(point, ip, provider="", addresses=True, known=None):
    """A plain name for one watched point, such as "GammaNet router at hop 3 (198.51.100.3)"."""
    prov = provider or "Provider"
    info = (known if known is not None else blipmon.known_points()).get(ip or "", {})
    where = []
    if info.get("ttl"):
        where.append(f"hop {info['ttl']}")
    if addresses and ip:
        where.append(ip)
    if info.get("name") and addresses:
        where.append(info["name"])
    if info.get("asn"):
        where.append(f"network AS{info['asn']}")
    tail = f" ({', '.join(where)})" if where else ""
    return {"isp": f"{prov} router{tail}",
            "isp2": f"Deeper {prov} router{tail}",
            "isp_dns": f"{prov} DNS server{tail}",
            "ipv6": "IPv6 ping to the internet" + (f" ({ip})" if addresses and ip else ""),
            "tcp": "Ordinary web connection, TCP port 443" + (f" to {ip}" if addresses and ip else ""),
            "dns": "Ordinary DNS lookup" + (f" at {ip}" if addresses and ip else "")}.get(point, point)


def table(drops, provider="", addresses=True, known=None):
    """[{"point", "label", "watched", "failed"}] for each point that was watched during at least one of `drops`."""
    known = known if known is not None else blipmon.known_points()
    rows = []
    for point in ORDER:
        seen = [blipmon.also_failed(b, point) for b in drops]
        seen = [x for x in seen if x is not None]
        if seen:
            rows.append({"point": point, "label": describe(point, _main_ip(drops, point), provider, addresses, known),
                         "watched": len(seen), "failed": sum(seen)})
    return rows


def findings(drops, provider="", known=None):
    """Plain sentences (no addresses) for the written summary; [] when no drop has these readings yet."""
    rows = {r["point"]: r for r in table(drops, provider, addresses=False, known=known)}
    out = []
    traffic = [rows[p] for p in ("tcp", "dns") if p in rows]
    if traffic:
        parts = [f"{'an ordinary web connection' if r['point'] == 'tcp' else 'an ordinary DNS lookup'} also failed in {r['failed']} of "
                 f"{r['watched']} drops" for r in traffic]
        out.append("Ordinary traffic was tested once a second alongside the pings: " + " and ".join(parts) + ". "
                   "When these fail in the same seconds, the loss is not routers giving ping a low priority.")
    for point in ("isp", "isp2", "isp_dns"):
        if point in rows:
            r = rows[point]
            out.append(f"{r['label']} also stopped answering in {r['failed']} of {r['watched']} drops.")
    if "ipv6" in rows:
        out.append(f"IPv6 also failed in {rows['ipv6']['failed']} of {rows['ipv6']['watched']} drops.")
    return out


def where_label(drops, provider=""):
    """The name to print for drops that started at the provider's watched router ("isp"), or None to keep the generic one."""
    ip = _main_ip(drops, "isp")
    return describe("isp", ip, provider) if ip else None
