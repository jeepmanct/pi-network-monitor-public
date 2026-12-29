#!/usr/bin/env python3
"""The provider case file: one PDF for any period, with a written summary up front and all the evidence behind it.

Two steps, so the wording can be read and corrected before anything is sent to the provider:
  draft(...)  measures the period, asks Claude to word it, and keeps the draft in data/casefiles/
  build(...)  makes the PDF (or a zip with the spreadsheets) from that draft and the edited wording

Every figure is computed here. The AI is given those figures only and words them; check_numbers() lists any number in its text
that is not among them. What is sent to it is facts(): times, lengths, loss figures and check results, with every IP and
hardware address removed except the provider's own router addresses and the public test servers (they are what the report is
about). Never sent: public IP, home addresses, location, device names, account or ticket numbers, captured packets.
"""
import statistics
import json
import logging
import os
import re
import secrets
import tempfile
import time
import zipfile
from collections import Counter
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape

import requests

import casechecks
import config
import drop_points
import evidence
import evidence_pack
import insights
import ledger
import rain_case
import router_analysis
import sun_case
import technical
import web_check
import netsetup
from network_id import get_network_id, influx_scope, same_location_ids

DIR = config.DATA_DIR / "casefiles"
KEEP_DRAFTS = 30
MIN_DAYS, MAX_DAYS = 1 / 96, 30
AI_URL = "https://api.anthropic.com/v1/messages"
PRICES = {"claude-sonnet-5-5": (2.0, 10.0)}          # dollars per million tokens (input, output); other models show tokens only
LISTED = 40                                          # longest outages and drops named to the AI
EXAMPLE_ROWS = 5          # rows shown from each long list; the spreadsheets hold the rest
LENGTH_BANDS = (("Under 5 seconds", 0, 5), ("5 to 14 seconds", 5, 15), ("15 to 59 seconds", 15, 60), ("A minute or more", 60, float("inf")))
def where_means(w=netsetup.UNSET):
    Either = w.either[0].upper() + w.either[1:]
    return {"beyond": f"{Either} and the provider's first hop answered; loss was further out",
            "isp": f"{Either} answered; the provider's first hop lost packets too",
            "gateway": f"The {w.either} lost packets too",
            "upstream": f"{Either} answered; the provider's first hop was not being measured",
            "unknown": "Not enough readings at that moment to say"}


def burst_means(w=netsetup.UNSET):
    return {"clean_outage": f"{w.Hop1} answered, nothing beyond it did", "partial_loss": "Some pings were lost, not all",
            "modem_down": f"The {w.hop1} did not answer either", "recovered": "Connection was back before the test finished"}


WHERE_MEANS = where_means()


ID_RE = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{6}$")
ADDRESS_RE = re.compile(r"\b(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}\b|\b(?:\d{1,3}\.){3}\d{1,3}\b"
                        r"|\b(?:[0-9A-Fa-f]{1,4}:){3,7}[0-9A-Fa-f]{1,4}\b|\b(?:[0-9A-Fa-f]{1,4}:)+:(?:[0-9A-Fa-f]{1,4}\b)?(?::[0-9A-Fa-f]{1,4}\b)*")
SECTIONS = ("subject", "email_body", "summary", "what_happened", "key_evidence", "requests")
HEADINGS = {"summary": "Summary", "what_happened": "What happened", "key_evidence": "Key evidence", "requests": "What we are asking for"}
FIELDS = ("provider", "account", "ticket", "contact")

PROMPT = """You are writing a support case that a residential customer will email to their internet provider's technical staff, with the full evidence attached as a PDF. The JSON you are given was measured by a small computer plugged into the customer's connection.

Write so that a network technician takes it seriously: factual, calm, specific and concise. Lead with the strongest evidence. The cross_checks show whether one server could be to blame, what else failed at the same moments, and any cable link changes: use them, and mention a link change near an outage openly, without saying what caused it. Mention weather only if conditions at outages and drops differ clearly from the whole period, and never as a cause. Say what the data does not show where it matters, and never claim a cause the data does not prove. If download speed is at or near the plan, say plainly that the problem is dropouts and loss, not speed. If some measurements were taken behind the customer's own router, keep them apart from those taken at the modem.

Numbers: use only numbers that appear in the JSON, written as they appear there. Do not add, average, round or convert them, and do not count items yourself. Write times in 24-hour form.

Fields:
- subject: the email's subject line.
- email_body: a short email (under 150 words) saying what is wrong and that the evidence is attached. No names, account numbers or sign-off.
- summary: one paragraph a manager can read on its own.
- what_happened: two to four paragraphs, in order of time.
- key_evidence: 4 to 8 single-sentence points, strongest first.
- requests: 3 to 6 concrete things to ask the provider to do or check.

The "technical" facts name the provider's own routers by hop and address, with their loss at quiet times and during drops and how
often loss began at each. Use them: name the specific router(s) where loss began, with hop number and address, in key_evidence and
in requests (ask the provider to examine those devices and the links into them, and the node serving this address). When loss
begins past the gateway, ask for it to go to the provider's network operations or engineering team rather than a home visit, and
say plainly that the cable signal at the home can read fine while this happens, so a signal check is not an answer to it.
Say whether the monitor is cabled straight into the provider's gateway. Periods in "left_out_known_causes" were caused by the customer or by the
provider's own support staff (for example moving equipment); they are already excluded from every figure: mention them briefly
as excluded, and never count them as faults. "cross_checks.sunlight" compares faults with sun and cloud over its own dates, which can
be longer than the period: say so when you use it. If its same-hours range for short drops or outages stays above 1, give one key_evidence
point to it (the rate with the sun out against without, at the same hours, and that clear nights are not like clear days if the figures show
that), as a pattern in when the faults happen and never as proof of a cause. Give outages with and without the long runs if both are there.
"leaving_out_doubtful_sun" repeats the figures without hours whose sunlight and cloud estimates disagree: if you use it, give both.
Its "before" part is older readings at this address: keep them apart, and say if they were measured through the customer's router.
When "inspection" is there, its requests are added after yours word for word: do not write your own about an inspection in the sun.
"cross_checks.rain_and_wind" compares faults in rain with strong wind against dry, calm weather, leaving out time with the sun out. If a same-hours
range there for short drops or outages stays above 1, you may say in one key_evidence point that faults were also more frequent then, with that
multiple, its range and the number of such days (few days: say so). It is a second pattern beside the sun, never proof of a cause. If the range
includes 1, do not claim a link. Its "requests" are added after yours word for word. Never invent an address that is not in the facts."""

SCHEMA = {"type": "object", "additionalProperties": False, "required": list(SECTIONS),
          "properties": {**{k: {"type": "string"} for k in SECTIONS[:4]},
                         **{k: {"type": "array", "items": {"type": "string"}} for k in SECTIONS[4:]}}}


class CaseError(Exception):
    pass


VOICE = (("You typically get", "The connection typically delivers"), ("your 500", "the 500"), (", so you would have noticed those", ""),
         ("Your router / LAN", "Customer router / LAN"),
         ("Your provider's", "The provider's"), ("your provider's", "the provider's"), ("your home network", "the home network"),
         ("Speed against your plan", "Speed against the plan"), ("Your router", "The customer's router"), ("your router", "the customer's router"),
         ("Your modem", "The modem"), ("your modem", "the modem"))


def voice(text):
    """The report's wording, which speaks to the customer, turned to speak to the provider."""
    for old, new in VOICE:
        text = text.replace(old, new)
    return re.sub(r"of your (\d+ Mbps)", r"of the \1", text)


def window(form, now=None):
    """(since, end) in epoch seconds from {"amount", "unit": "hours"|"days"} or {"from", "to"} (local 'YYYY-MM-DDTHH:MM')."""
    now = now or time.time()
    try:
        if form.get("from"):
            since = datetime.fromisoformat(str(form["from"])).timestamp()
            end = datetime.fromisoformat(str(form["to"])).timestamp() if form.get("to") else now
        else:
            seconds = float(form["amount"]) * {"hours": 3600, "days": 86400}[form["unit"]]
            since, end = now - seconds, now
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        raise CaseError("Choose a period: a number of hours or days, or a start and end time.")
    end = min(end, now)
    if not MIN_DAYS * 86400 <= end - since <= MAX_DAYS * 86400:            # also rejects NaN and an end before the start
        raise CaseError(f"The period must be between 15 minutes and {MAX_DAYS} days, and must have started already.")
    return since, end


def stamp(ts):
    return datetime.fromtimestamp(ts).astimezone().strftime("%Y-%m-%d %H:%M")


def redact(value, allow=frozenset()):
    """The same structure with every IP and hardware address taken out of its text, except the addresses in `allow`."""
    if isinstance(value, str):
        return ADDRESS_RE.sub(lambda m: m.group(0) if m.group(0) in allow else "[address]", value)
    if isinstance(value, dict):
        return {k: redact(v, allow) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v, allow) for v in value]
    return value


def router_lines(d):
    """The router's internet-link lines inside the period. Login lines are left out."""
    try:
        events = router_analysis.key_events((time.time() - d["since_ts"]) / 86400, same_location_ids(d["network_id"]))
    except Exception as e:
        logging.warning("case file: router lines unavailable: %s", e)
        return []
    return [e for e in events if e["type"] == "wan" and d["since_ts"] <= e["t"] <= d["end_ts"]]


def facts(d, provider="", tech=None):
    """What the AI is told: figures already computed for the report, with addresses removed (the provider's router addresses kept)."""
    pack = d.get("pack") or {}
    outages, drops, dur = d["outages"], d.get("drop_list") or [], evidence.fmt_dur
    cause = lambda o: evidence.cause_label(o, d.get("network_id"))
    layout = netsetup.describe(d.get("words") or netsetup.UNSET, d.get("network_id"))
    answered = [a for a in (evidence_pack.modem_answered(o.get("cause")) for o in outages) if a is not None]
    dr = d.get("drops") or {}
    web = web_check.finding(pack.get("probes", []), pack.get("hop_log", []))
    wan = router_lines(d)
    near = pack.get("speed") or {}
    out = {
        "period": {"from": stamp(d["since_ts"]), "to": stamp(d["end_ts"]), "length": dur(d["end_ts"] - d["since_ts"])},
        "provider": provider,
        "plan_download_mbps": d["plan"].get("down") or None,
        "monitor": f"A Raspberry Pi pings the internet every {evidence.every(d['ping_every'])} to detect outages, pings once a second to catch "
                   f"short drops, and runs a speedtest every {evidence.every(d['speed_every'])}.",
        "connectivity_checks": d["samples"],
        "outages": {"count": len(outages), "total_downtime": dur(sum(o["seconds"] for o in outages)),
                    "longest": dur(max((o["seconds"] for o in outages), default=0)),
                    "by_cause": dict(Counter(cause(o) for o in outages)),
                    "modem_still_answered": {"yes": sum(answered), "out_of_diagnosed": len(answered)},
                    "longest_list": [{"start": f"{o['start']:%Y-%m-%d %H:%M:%S}", "length": dur(o["seconds"]), "cause": cause(o)}
                                     for o in sorted(outages, key=lambda o: -o["seconds"])[:LISTED]]},
        "short_drops": {"count": len(drops), "findings": [voice(x) for x in dr.get("findings", [])],
                        "what_else_failed": drop_points.findings(drops, provider),
                        "longest_list": [{"start": f"{datetime.fromtimestamp(b['t']):%Y-%m-%d %H:%M:%S}", "length": dur(b["seconds"])}
                                         for b in sorted(drops, key=lambda b: -b["seconds"])[:LISTED]]},
        "availability_percent": d["uptime_pct"],
        "average_packet_loss_percent": round(d["loss"], 2) if d.get("loss") is not None else None,
        "latency_ms": {k: round(v) for k, v in (("average", d["latency"].get("m")), ("95th_percentile", d["latency"].get("p95"))) if v is not None},
        "download": {"median_mbps": round(d["down"]["median"]), "percent_of_plan": d["report"]["speed"]["plan_pct_down"],
                     "tests": d["down"]["n"]} if d.get("down") else None,
        "speed_near_drops_vs_quiet": near,
        "findings": evidence_pack.findings(pack) if pack else [],
        "loss_location_during_drops": pack.get("path_findings", []),
        "loss_location_all_scheduled_measurements": pack.get("path_all", []),
        "modem_check": (d.get("beyond") or {}).get("headline"),
        "web_connections": web,
        "per_day": pack.get("daily", []),
        "measurement_periods": {label: pack["periods"][key] for key, label in zip(("before", "since"), pack["labels"])
                                if pack["periods"][key]["outages"] or pack["periods"][key]["drops"]} if pack else {},
        "router_internet_link_log": {"lines": len(wan), "distinct_messages": list(dict.fromkeys(e["text"] for e in wan))[:15]},
        "provider_tickets_logged": sum(len(i["tickets"]) for i in pack.get("incidents", [])),
    }
    if layout:
        out["network_layout"] = layout
    cross = dict(d.get("checks") or {})
    if cross.get("timing"):          # keep what the AI reads short: the busiest bursts only
        cross["timing"] = {**cross["timing"], "bursts": sorted(cross["timing"]["bursts"], key=lambda b: -b["drops"])[:10]}
    if cross.get("sunlight"):
        cross["sunlight"] = sun_case.facts(cross["sunlight"])
    if d.get("left_out"):
        out["left_out_known_causes"] = [{"from": f"{datetime.fromtimestamp(x['period']['start']):%Y-%m-%d %H:%M}",
                                         "to": f"{datetime.fromtimestamp(x['period']['end']):%Y-%m-%d %H:%M}", "reason": x["period"]["reason"],
                                         "outages_left_out": len(x["outages"]), "drops_left_out": len(x["drops"])} for x in d["left_out"]]
    allow = technical.provider_addresses(tech) if tech else set()
    if tech:
        out["technical"] = technical.facts(tech)
    # server addresses are public ones the monitor chose, so they are named; the provider's routers too; everything else is redacted
    return {**redact(out, allow), "cross_checks": {**cross, "link_change_note": casechecks.LINK_NOTE} if cross else None}


def check_numbers(sections, data):
    """Numbers in the wording that are not among the figures given to the AI, so they can be checked by hand."""
    find = lambda text: re.findall(r"\d+(?:\.\d+)?", re.sub(r"(?<=\d),(?=\d{3}\b)", "", text))
    known = {float(n) for n in find(json.dumps(data, default=str))}
    text = " ".join(" ".join(v) if isinstance(v, list) else v for v in sections.values())
    return sorted({n for n in find(text) if float(n) not in known}, key=float)


def prompt(data):
    """PROMPT, plus how this network is wired when that is known."""
    layout = data.get("network_layout")
    return PROMPT if not layout else PROMPT + "\n\n" + layout + " The measured data names each device accordingly: follow it."


def ask_ai(data, post=requests.post):
    """(sections, cost) from Claude."""
    key = config.get("ANTHROPIC_API_KEY")
    if not key:
        raise CaseError("No ANTHROPIC_API_KEY is set in netmon.conf, so the wording was not written for you.")
    model = config.get("AI_MODEL", "claude-sonnet-5-5")
    try:
        r = post(AI_URL, timeout=180,
                 headers={"x-api-key": key, "anthropic-version": "2023-06-01", "anthropic-beta": "server-side-fallback-2026-07-01",
                          "content-type": "application/json"},
                 json={"model": model, "max_tokens": 16000, "system": prompt(data), "fallbacks": "default",
                       "output_config": {"effort": "medium", "format": {"type": "json_schema", "schema": SCHEMA}},
                       "messages": [{"role": "user", "content": "Measured data (JSON):\n" + json.dumps(data, default=str)}]})
    except requests.RequestException as e:
        raise CaseError(f"Could not reach the AI service ({type(e).__name__}).")
    if r.status_code == 401:
        raise CaseError("The AI service rejected the API key. Check ANTHROPIC_API_KEY in netmon.conf.")
    if r.status_code >= 400:
        raise CaseError(f"The AI service returned an error (HTTP {r.status_code}).")
    try:
        body = r.json()
        if body.get("stop_reason") != "end_turn":
            raise CaseError(f"The AI did not finish the write-up ({body.get('stop_reason')}).")
        sections = clean(json.loads("".join(b.get("text", "") for b in body["content"] if b.get("type") == "text")))
    except (KeyError, ValueError, TypeError, AttributeError):
        raise CaseError("The AI service returned an unexpected reply.")
    usage = body.get("usage") or {}
    used, price = body.get("model", model), PRICES.get(body.get("model", model))
    tokens_in, tokens_out = usage.get("input_tokens", 0), usage.get("output_tokens", 0)
    return sections, {"model": used, "input_tokens": tokens_in, "output_tokens": tokens_out,
                      "dollars": round((tokens_in * price[0] + tokens_out * price[1]) / 1e6, 4) if price else None}


def clean(sections):
    """Exactly the known sections, as trimmed text and lists of text, with a size limit."""
    out = {}
    for k in SECTIONS:
        v = (sections or {}).get(k)
        if k in ("key_evidence", "requests"):
            out[k] = [str(x).strip()[:1000] for x in (v if isinstance(v, list) else []) if str(x).strip()][:20]
        else:
            out[k] = str(v or "").strip()[:8000]
    return out


PLAIN_SKIP = ("Fast bursts", "Fixed-time", "The daily fixed-time", "Incidents page", "Loss appeared in", "The modem answered every packet")


def plain_draft(data):
    """Used when the AI cannot be: the measured findings, strongest first, ready to edit by hand."""
    o = data["outages"]
    prov = data.get("provider") or "the provider"
    tech = data.get("technical") or {}
    routers = [r for r in tech.get("provider_routers_measured") or [] if r.get("drops_where_loss_started_here")]
    key = max(routers, key=lambda r: r["drops_where_loss_started_here"]) if routers else None
    where, evidence_lines, requests = "", [], []
    if key:
        where = (f" Loss starts inside {prov}'s network, at hop {key['hop']} ({key['address']}), not in the home.")
        quiet = key.get("average_loss_percent_quiet")
        evidence_lines.append(f"Loss starts inside {prov}'s network: in {key['drops_where_loss_started_here']} of {tech.get('drop_bursts')} drop bursts, "
                              f"packets stopped at hop {key['hop']} ({key['address']}) and every hop after it"
                              + (f", while the gateway lost only {tech['gateway_loss_percent_during_drops']:g}%" if tech.get("gateway_loss_percent_during_drops") is not None else "")
                              + (f". At quiet times the same router lost {quiet:g}%." if quiet is not None else "."))
        silent = [r for r in tech.get("provider_routers_measured") or [] if r.get("ignores_direct_pings") and r["hop"] < key["hop"]]
        requests.append(f"Examine the {prov} equipment and links where loss begins: hop {key['hop']} ({key['address']})"
                        + "".join(f" and hop {r['hop']}" + (f" ({r['address']})" if r["address"] != "[address]" else ", the internal router before it")
                                  for r in silent) + ".")
    if tech.get("monitor_cabled_directly_to_provider_gateway_since"):
        evidence_lines.append(f"The NetMonitor Tool has been cabled straight into the {prov} gateway since "
                              f"{tech['monitor_cabled_directly_to_provider_gateway_since']}, so the customer's router is not in the measured path.")
    evidence_lines += [f for f in data["findings"] if not f.startswith(PLAIN_SKIP)]
    summary = (f"Between {data['period']['from']} and {data['period']['to']} there were {o['count']} outages ({o['total_downtime']} down in total) "
               f"and {data['short_drops']['count']} short drops.{where}")
    if key:            # the loss begins past the gateway: a signal check at the home cannot find it
        requests.append(f"Refer this to {prov}'s network operations or engineering team, not a home visit: the loss begins past the "
                        "gateway, so the cable signal at the home can read fine while it happens. Examine the node and the upstream "
                        "links serving this address at the times listed.")
    else:
        requests.append("Check the line, the signal levels and the node serving this address at the times listed.")
    return clean({"subject": "Internet connection dropouts: evidence attached", "email_body": summary + " The full evidence is attached.",
                  "summary": summary, "what_happened": "", "key_evidence": evidence_lines[:7], "requests": requests})


def _path(draft_id):
    if not ID_RE.match(draft_id or ""):
        raise CaseError("No such draft.")
    return DIR / f"{draft_id}.json"


def _save(draft):
    DIR.mkdir(parents=True, exist_ok=True)
    DIR.chmod(0o700)
    path = _path(draft["id"])
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(draft))
    os.replace(tmp, path)
    for old in sorted(DIR.glob("*.json"))[:-KEEP_DRAFTS]:
        old.unlink(missing_ok=True)


def load(draft_id):
    try:
        return json.loads(_path(draft_id).read_text())
    except (OSError, ValueError):
        raise CaseError("No such draft.")


def drafts():
    """Saved drafts, newest first."""
    out = []
    for p in sorted(DIR.glob("*.json"), reverse=True):
        try:
            d = load(p.stem)
            out.append({k: d[k] for k in ("id", "created", "since", "end")})
        except (CaseError, KeyError):
            continue
    return out


def earlier(d, query=None):
    """One sentence saying the problem was already being recorded before this period, or None if it was not."""
    where = f"time <= {int(d['since_ts'])}s AND {influx_scope(same_location_ids(d['network_id']))}"
    try:
        run = query or evidence._query
        count = run(f"SELECT count(value) AS n FROM network_outage_duration WHERE {where}")
        if not count or not count[0].get("n"):
            return None
        first = run(f"SELECT first(value) AS v FROM network_outage_duration WHERE {where}")[0]["time"]
    except Exception as e:                      # a missing sentence must not stop the document
        logging.warning("case file: earlier outages unavailable: %s", e)
        return None
    move = netsetup.move_for(d["network_id"])
    note = ""
    if move and first < move.timestamp():          # say where they were measured, so the earlier figures cannot be called misleading
        try:
            after = [] if d["since_ts"] <= move.timestamp() else run(
                f"SELECT count(value) AS n FROM network_outage_duration WHERE {where} AND time > {int(move.timestamp())}s")
        except Exception as e:
            logging.warning("case file: outages after the move unavailable: %s", e)
            after = [{"n": 1}]                     # unknown: use the wording that is true either way
        note = (" (measured behind the customer's router, before the monitor was moved onto the gateway)" if not (after and after[0].get("n"))
                else f" (those before {move:%Y-%m-%d %H:%M} were measured behind the customer's router, before the monitor was moved onto the gateway)")
    return (f"This was already happening before the period covered here: the monitor recorded {count[0]['n']} outage(s) "
            f"between {datetime.fromtimestamp(first):%Y-%m-%d} and the start of this report{note}.")


def draft(form, net_id=None, ai=ask_ai):
    """Measure the chosen period, have it worded, and keep the result for review."""
    since, end = window(form)
    nid = net_id or get_network_id()
    d = evidence.gather((end - since) / 86400, nid, end=end)
    if not d["samples"] and not d["outages"] and not d.get("drop_list"):
        raise CaseError("The monitor has no readings for that period.")
    given = {k: str(form.get(k) or "").strip()[:200] for k in FIELDS}
    given["provider"] = given["provider"] or d["provider"].get("name") or ""
    d["checks"] = casechecks.gather(d)
    d["provider"] = {**d["provider"], "name": given["provider"]}
    try:
        tech = technical.gather(d)
    except Exception as e:                          # the technical facts add to the wording; the draft must not fail without them
        logging.warning("case file: technical facts unavailable: %s", e)
        tech = None
    data = facts(d, given["provider"], tech)
    before = earlier(d)
    if before:
        data["before_this_period"] = before
    cost, problem = None, None
    try:
        sections, cost = ai(data)
    except CaseError as e:
        sections, problem = plain_draft(data), str(e)
    sections["requests"] += ((d["checks"].get("sunlight") or {}).get("inspection") or {}).get("requests", [])
    sections["requests"] += (d["checks"].get("rain_and_wind") or {}).get("requests", [])
    sections["email_body"] = f"{sections['email_body']}\n\n{evidence.FCC_NOTICE}".strip()      # in the review box, so it is seen before sending
    created = time.time()
    out = {"id": f"{datetime.fromtimestamp(created):%Y%m%d-%H%M%S}-{secrets.token_hex(3)}", "created": created, "since": since, "end": end,
           "network_id": nid, "form": given, "sections": sections, "cost": cost, "problem": problem,
           "unverified": check_numbers(sections, data) if cost else []}
    _save(out)
    return out


# --------------------------------------------------------------------- the PDF
PARTS = (("where", "1. Where the fault is", "Which point on the path loses packets, and what else fails at the same moment."),
         ("when", "2. How often and when", "Every outage and short drop in the period, by day, hour and length."),
         ("ours", "3. Ruling out the customer's side", "How the NetMonitor Tool is connected, the customer's own equipment, periods left out, "
                                                    "speed and other conditions."),
         ("appendix", "4. Technical appendix", "Full lists, route traces, packet captures, how the measurements were taken, and a glossary."))

# (part, section name) in reading order. Names come from evidence.build_pdf ("pdf:"), casechecks.sections ("check:"),
# _appendix_parts ("drops:") and technical.parts ("tech:"). A section that is empty for a period is skipped.
LAYOUT = (("where", "tech:path"), ("where", "pdf:pack_path"), ("where", "drops:Short drops: where packets were lost"),
          ("where", "drops:Short drops: what else failed at the same moment"), ("where", "check:Web connections during drops"),
          ("where", "check:Loss to each server during drops"), ("where", "check:Other checks at the same moments"),
          ("where", "drops:Measurements taken during drops: totals"), ("where", "pdf:beyond"),
          ("when", "pdf:pack_summary"), ("when", "pdf:outages"), ("when", "pdf:drops"), ("when", "drops:Short drops: totals by length"),
          ("when", "check:How long they last"), ("when", "check:By hour of day"), ("when", "check:Day by day"), ("when", "check:By day of the week"),
          ("when", "check:Bursts of drops"),
          ("ours", "tech:setup"), ("ours", "check:The customer's own equipment"), ("ours", "check:Cable link changes"), ("ours", "pdf:left_out"),
          ("ours", "pdf:modem"), ("ours", "pdf:summary"), ("ours", "pdf:speed"), ("ours", "pdf:servers"),
          ("ours", "check:Weather during outages and drops"), *(("ours", f"check:{title}") for title in (*sun_case.TITLES, *rain_case.TITLES)), ("ours", "check:Weather day by day"), ("ours", "drops:Router internet-link log"),
          ("appendix", "tech:routes"), ("appendix", "tech:points"), ("appendix", "tech:changes"), ("appendix", "tech:outages"),
          ("appendix", "tech:drops"), ("appendix", "drops:Short drops: examples"), ("appendix", "drops:Measurements taken during drops: examples"),
          ("appendix", "tech:captures"), ("appendix", "pdf:pack_incidents"), ("appendix", "pdf:method"), ("appendix", "glossary"),
          ("appendix", "tech:files"))
# shown elsewhere when the technical pages are there: the 40 longest drops in detail replace the ten examples
REPLACED_BY_TECH = {"drops:Short drops: examples"}

GLOSSARY = (("Outage", "The NetMonitor Tool could not reach the internet on consecutive once-a-minute checks."),
            ("Short drop", "Two or more once-a-second pings in a row without a reply, confirmed by a second internet server."),
            ("Gateway", "The provider's cable gateway (modem) that the NetMonitor Tool is plugged into."),
            ("Hop", "One router on the way to the internet, numbered from the gateway (hop 1) outwards."),
            ("Loss began here", "The nearest point from which every later point also lost packets during a drop: where the fault starts."),
            ("Quiet times", "Scheduled measurements taken at least five minutes away from any drop."),
            ("Drop burst", "Eight fast pings to every point on the path, sent as a drop begins."),
            ("Late reply", "A reply that came back after more than a second, counted as lost."),
            ("Known cause", "A period the customer marked as caused by something other than a fault, such as moving equipment; left out of every count."))


def _glance(d, tech, checks):
    """Rows for the cover's at-a-glance table."""
    rows = []
    o = d.get("outages") or []
    rows.append(["Outages", f"{len(o)}, {evidence.fmt_dur(sum(x['seconds'] for x in o))} in all, longest {evidence.fmt_dur(max(x['seconds'] for x in o))}"
                 if o else "none"])
    drops = d.get("drop_list") or []
    rows.append(["Short drops", f"{len(drops)}, {evidence.fmt_dur(sum(b['seconds'] for b in drops))} in all" if drops else "none"])
    kh = technical.key_hop(tech) if tech else None
    if kh:
        rows.append(["Where loss starts", f"Hop {kh['ttl']}, {kh['ip']} ({tech['provider']}): in {kh['began']} of {kh['bursts']} drop bursts"
                     + (f"; the gateway lost {kh['gateway_drop_loss']:g}%" if kh["gateway_drop_loss"] is not None else "")])
    p = ((d.get("pack") or {}).get("periods") or {}).get("since") or {}
    if p.get("diagnosed"):
        rows.append(["Gateway during outages", f"Answered in {p['answered']} of the {p['diagnosed']} outages that could be judged; nothing beyond it did"])
    web = [r for r in checks.get("web") or [] if r["tried"]]
    if web:
        failed, tried = sum(r["failed"] for r in web), sum(r["tried"] for r in web)
        rows.append(["Ordinary connections during drops", f"{failed} of {tried} web and TCP connections tried as drops began failed (not ping)"])
    if tech and tech.get("direct_since"):
        rows.append(["How it is connected", f"Cabled straight into the {tech['provider']} gateway since {tech['direct_since']:%Y-%m-%d}; "
                     "the customer's router is not in the path"])
    if d.get("down") and d["plan"].get("down"):
        rows.append(["Speed", f"Median download {d['down']['median']:.0f} Mbps, {d['report']['speed']['plan_pct_down']}% of the "
                     f"{d['plan']['down']} Mbps plan: the complaint is dropouts, not speed"])
    lo = d.get("left_out") or []
    if lo:
        rows.append(["Left out", f"{sum(len(x['outages']) for x in lo)} outage(s) and {sum(len(x['drops']) for x in lo)} drop(s) with a known cause "
                     "(listed in part 3)"])
    return rows


def _cover(sections, given, d, tech, checks, before=None):
    def story(kit):
        from reportlab.lib.units import inch
        from reportlab.platypus import KeepTogether, Paragraph, Spacer
        para = lambda text, style=kit.B: Paragraph(escape(text).replace("\n", "<br/>"), style)
        out = []
        ref = [[label, escape(given.get(k, ""))] for k, label in (("account", "Account number"), ("ticket", "Ticket number"), ("contact", "Contact")) if given.get(k)]
        if ref:
            out += [kit.table([[a, para(b)] for a, b in ref], [1.4 * inch, 5.4 * inch], header=False, zebra=False)]
        out += [Paragraph("At a glance", kit.H2),
                kit.table([[para(a), para(b)] for a, b in _glance(d, tech, checks)], [1.9 * inch, 4.9 * inch], header=False)]
        nodes = technical.path_nodes(tech, d.get("ping_target") or "the internet") if tech else None
        kh = technical.key_hop(tech) if tech else None
        if nodes and kh:
            out += [Spacer(1, 10), Paragraph("Where loss starts on the way to the internet", kit.S),
                    technical.diagram(kit, nodes, f"Loss began here in {kh['began']} of {kh['bursts']} drop bursts")]
        if before:
            out += [Spacer(1, 6), para(before, kit.S)]
        for key, heading in HEADINGS.items():
            value = sections.get(key)
            if not value:
                continue
            out.append(Paragraph(heading, kit.H2))
            if isinstance(value, list):
                out += [Paragraph("&bull; " + escape(v), kit.B) for v in value]
            else:
                for block in re.split(r"\n\s*\n", value):
                    out += [para(block), Spacer(1, 5)]
        out.append(KeepTogether([Paragraph(evidence.FCC_RULES_HEADING, kit.H2)] + [Paragraph("&bull; " + escape(v), kit.B) for v in evidence.FCC_RULES]
                                + [Spacer(1, 6), para(evidence.FCC_NOTICE)]))
        out.append(KeepTogether([Paragraph("What is in this file", kit.H2)]
                                + [Paragraph(f"<b>{escape(title)}</b>: {escape(note)}", kit.S) for _, title, note in PARTS]
                                + [para("The zip version adds spreadsheets of every reading and a checksum for every file.", kit.S)]))
        return out
    return story


def _assemble(cover, checks, appendix, tech_parts):
    """The case file in reading order: the cover, then the four parts of LAYOUT. `appendix` and `tech_parts` are functions of the kit."""
    def build(kit, chunks):
        from reportlab.platypus import PageBreak, Paragraph
        found = {f"pdf:{k}": v for k, v in chunks.items()}
        found.update({f"check:{k}": v for k, v in casechecks.sections(kit, checks).items()})
        found.update({f"drops:{k}": v for k, v in appendix(kit).items()})
        if tech_parts:
            found.update({f"tech:{k}": v for k, v in tech_parts(kit).items()})
            for name in REPLACED_BY_TECH:
                found.pop(name, None)
        found["glossary"] = [Paragraph("Glossary", kit.H2),
                             kit.table([[Paragraph(f"<b>{escape(a)}</b>", kit.S), Paragraph(escape(b), kit.S)] for a, b in GLOSSARY],
                                       [1.5 * 72, 5.3 * 72], header=False)]
        story = chunks.get("header", []) + cover(kit)
        placed = set()
        for key, title, note in PARTS:
            body = []
            for part, name in LAYOUT:
                if part == key and found.get(name):
                    body += [f for f in found[name] if not isinstance(f, PageBreak)]
                    placed.add(name)
            if key == "appendix":                          # anything not in LAYOUT still goes in, at the end
                body += [f for name, flow in found.items() if name not in placed and name not in ("pdf:header", "tech:intro") for f in flow
                         if not isinstance(f, PageBreak)]
            if body:
                story += [PageBreak(), Paragraph(title, kit.H1), Paragraph(note, kit.S)] + body
        return story
    return build


def drop_totals(drops):
    """Counts and time lost by length and by where packets were lost, and the longest few as examples."""
    secs = lambda xs: sum(b["seconds"] for b in xs)
    bands = [(label, [b for b in drops if lo <= b["seconds"] < hi]) for label, lo, hi in LENGTH_BANDS]
    where = {}
    for b in drops:
        where.setdefault(b.get("where") or "unknown", []).append(b)
    return {"seconds": secs(drops), "median": statistics.median(b["seconds"] for b in drops),
            "bands": [(label, len(xs), secs(xs)) for label, xs in bands if xs],
            "where": [(k, len(xs), secs(xs)) for k, xs in sorted(where.items(), key=lambda kv: -len(kv[1]))],
            "longest": sorted(drops, key=lambda b: (-b["seconds"], b["t"]))[:EXAMPLE_ROWS]}


def _appendix(d):
    parts = _appendix_parts(d)
    return lambda kit: [f for part in parts(kit).values() for f in part]


def _appendix_parts(d):
    """A function of the PDF kit giving {title: flowables} for the drop and burst tables."""
    def story(kit):
        from reportlab.lib.units import inch
        from reportlab.platypus import Paragraph
        out = {}
        when = lambda t: datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M:%S")
        w = d.get("words") or netsetup.UNSET

        def section(title, note, head, rows, widths):
            if rows:
                out[title] = [Paragraph(title, kit.H2), Paragraph(note, kit.S),
                              kit.table([head] + [[Paragraph(str(x), kit.B) for x in r] for r in rows], [w * inch for w in widths])]

        drops = d.get("drop_list") or []
        if drops:
            t = drop_totals(drops)
            section("Short drops: totals by length",
                    f"{len(drops)} drops of two or more lost pings in a row, {evidence.fmt_dur(t['seconds'])} in all; "
                    f"typical (median) length {evidence.fmt_dur(t['median'])}.",
                    ["LENGTH", "DROPS", "SHARE", "TIME LOST"],
                    [[label, n, f"{100 * n / len(drops):.0f}%", evidence.fmt_dur(secs)] for label, n, secs in t["bands"]], [2.4, 1.2, 1.2, 2.0])
            provider = (d.get("provider") or {}).get("name") or ""
            hop_name = drop_points.where_label(drops, provider)
            def where(k, words=w):
                return hop_name if k == "isp" and hop_name else voice(insights.where_labels(words).get(k, "unknown"))
            section("Short drops: where packets were lost", "The monitor pings each step of the path during a drop.",
                    ["WHERE", "WHAT IT MEANS", "DROPS", "TIME LOST"],
                    [[where(k), voice(where_means(w).get(k, where_means(w)["unknown"])), n, evidence.fmt_dur(secs)]
                     for k, n, secs in t["where"]], [1.8, 3.2, 0.7, 1.1])
            others = drop_points.table(drops, provider)
            section("Short drops: what else failed at the same moment",
                    "Each point was tested once a second alongside the pings. A point counts as failed in a drop when it missed at "
                    "least half of it. The ordinary web connection and DNS lookup are not ping, so their failures cannot be put down "
                    "to routers giving ping a low priority. Only drops recorded while a point was watched are counted.",
                    ["ALSO TESTED", "DROPS WATCHED", "ALSO FAILED", "SHARE"],
                    [[r["label"], r["watched"], r["failed"], f"{100 * r['failed'] / r['watched']:.0f}%"] for r in others], [3.4, 1.1, 1.1, 0.8])
            section("Short drops: examples", f"The {len(t['longest'])} longest. Every drop is listed in the spreadsheets.",
                    ["START", "LENGTH", "ALSO LOST PACKETS AT"],
                    [[when(b["t"]), evidence.fmt_dur(b["seconds"]), where(b.get("where"), netsetup.words(d.get("network_id"), b["t"]))]
                     for b in t["longest"]], [2.1, 1.2, 3.5])

        loss = lambda xs: f"{sum(x['loss'] for x in xs) / len(xs):.0f}%" if xs else "-"
        probes = sorted((d.get("pack") or {}).get("probes", []), key=lambda p: p["t"])
        if probes:
            kinds = Counter(p["kind"] for p in probes)
            section("Measurements taken during drops: totals",
                    f"{len(probes)} bursts of fast pings to the {w.hop1}, the provider's hops and several unrelated servers, each as a drop began.",
                    ["RESULT", "WHAT IT MEANS", "BURSTS", "SHARE"],
                    [[k.replace("_", " ").replace("modem", w.hop1), burst_means(w).get(k, "-"), n, f"{100 * n / len(probes):.0f}%"] for k, n in kinds.most_common()],
                    [1.5, 3.7, 0.8, 0.8])
            examples = []
            for p in probes[-EXAMPLE_ROWS:]:
                hops = [h for h in p.get("hops", []) if not h.get("silent")]
                failed = web_check.failed(p)
                examples.append([when(p["t"]), p["kind"].replace("_", " ").replace("modem", netsetup.words(d.get("network_id"), p["t"]).hop1), loss([p["gateway"]] if p.get("gateway") else []), loss(hops[:1]),
                                 loss(p.get("dests", [])), f"{failed[0]} of {failed[1]}" if failed[1] else "-"])
            section("Measurements taken during drops: examples",
                    f"The {len(examples)} most recent. Loss is the share of those pings that went unanswered. The spreadsheets list every one.",
                    ["TIME", "RESULT", w.hop1.upper(), "FIRST HOP", "INTERNET", "WEB FAILED"], examples, [1.8, 1.4, 0.8, 0.9, 0.9, 1.0])

        lines = router_lines(d)
        if lines:
            seen = {}
            for e in lines:
                seen.setdefault(redact(e["text"]), []).append(e["t"])
            common = sorted(seen.items(), key=lambda kv: -len(kv[1]))
            section("Router internet-link log",
                    f"{len(lines)} lines the customer's router logged about its internet connection, {len(common)} different messages; "
                    f"the most frequent {min(len(common), EXAMPLE_ROWS)} are shown. Supporting evidence only.",
                    ["ROUTER MESSAGE", "TIMES", "FIRST", "LAST"],
                    [[escape(text), len(ts), when(min(ts)), when(max(ts))] for text, ts in common[:EXAMPLE_ROWS]], [3.4, 0.6, 1.4, 1.4])
        return out
    return story


def period_text(since, end):
    return f"{stamp(since)} to {stamp(end)} ({evidence.fmt_dur(end - since)})"


def build(draft_id, sections=None, as_zip=False):
    """(bytes, file name) of the PDF, or of a zip holding it and the spreadsheets, from a draft and the edited wording."""
    saved = load(draft_id)
    if sections is not None:
        saved["sections"] = clean(sections)
        _save(saved)
    given = saved["form"]
    d = evidence.gather((saved["end"] - saved["since"]) / 86400, saved["network_id"], end=saved["end"])
    d["provider"] = {**d["provider"], "name": given["provider"], "account": ""}      # the account number is printed once, below the title
    try:
        tech = technical.gather(d)
    except Exception as e:
        logging.warning("case file: technical pages unavailable: %s", e)
        tech = None
    checks = casechecks.gather(d)
    cover = _cover(saved["sections"], given, d, tech, checks, earlier(d))
    d["case"] = {"period": period_text(saved["since"], saved["end"]), "voice": voice, "method": casechecks.method_text(d.get("words") or netsetup.UNSET),
                 "assemble": _assemble(cover, checks, _appendix_parts(d), technical.parts(tech, voice) if tech else None)}
    d["report_id"] = ledger.next_id()
    name = f"case-file-{datetime.fromtimestamp(saved['since']):%Y%m%d-%H%M}-to-{datetime.fromtimestamp(saved['end']):%Y%m%d-%H%M}"
    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp) / f"{name}.pdf"
        evidence.build_pdf(pdf, d)
        ledger.record_file(str(pdf), "evidence", meta={"days": round(d["days"], 3), "network_id": d["network_id"]})
        if not as_zip:
            return pdf.read_bytes(), pdf.name
        stem = str(pdf)[:-len(".pdf")]
        files = [pdf] + ([Path(p) for p in evidence_pack.write_csvs(stem, d)] if d.get("pack") else [])
        if checks.get("sunlight"):
            files.append(Path(sun_case.write_csv(stem, checks["sunlight"])))
        if tech:
            files += [Path(p) for p in technical.write_csvs(stem, tech)]
            man = Path(tmp) / "manifest.txt"
            man.write_text(technical.manifest(files, tech, d.get("report_id")))
            files.append(man)
        out = Path(tmp) / f"{name}.zip"
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            for f in files:
                z.write(f, f.name)
        return out.read_bytes(), out.name

