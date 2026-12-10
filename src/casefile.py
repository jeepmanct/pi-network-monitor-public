#!/usr/bin/env python3
"""The provider case file: one PDF for any period, with a written summary up front and all the evidence behind it.

Two steps, so the wording can be read and corrected before anything is sent to the provider:
  draft(...)  measures the period, asks Claude to word it, and keeps the draft in data/casefiles/
  build(...)  makes the PDF (or a zip with the spreadsheets) from that draft and the edited wording

Every figure is computed here. The AI is given those figures only and words them; check_numbers() lists any number in its text
that is not among them. What is sent to it is facts(): times, lengths, loss figures and check results, with every IP and
hardware address removed. Never sent: public IP, location, device names, account or ticket numbers, captured packets.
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
import evidence
import evidence_pack
import insights
import ledger
import outage_diag
import router_analysis
import web_check
from network_id import get_network_id, influx_scope, same_location_ids

DIR = config.DATA_DIR / "casefiles"
KEEP_DRAFTS = 30
MIN_DAYS, MAX_DAYS = 1 / 96, 30
AI_URL = "https://api.anthropic.com/v1/messages"
PRICES = {"claude-sonnet-5-5": (2.0, 10.0)}          # dollars per million tokens (input, output); other models show tokens only
LISTED = 40                                          # longest outages and drops named to the AI
EXAMPLE_ROWS = 5          # rows shown from each long list; the spreadsheets hold the rest
LENGTH_BANDS = (("Under 5 seconds", 0, 5), ("5 to 14 seconds", 5, 15), ("15 to 59 seconds", 15, 60), ("A minute or more", 60, float("inf")))
WHERE_MEANS = {"beyond": "Router or modem and the provider's first hop answered; loss was further out",
               "provider": "Router or modem answered; loss began at the provider's first hop",
               "local": "The router or modem lost packets too",
               "unknown": "Not enough readings at that moment to say"}
BURST_MEANS = {"clean_outage": "Modem answered, nothing beyond it did", "partial_loss": "Some pings were lost, not all",
               "modem_down": "The modem did not answer either", "recovered": "Connection was back before the test finished"}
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
- requests: 3 to 6 concrete things to ask the provider to do or check."""

SCHEMA = {"type": "object", "additionalProperties": False, "required": list(SECTIONS),
          "properties": {**{k: {"type": "string"} for k in SECTIONS[:4]},
                         **{k: {"type": "array", "items": {"type": "string"}} for k in SECTIONS[4:]}}}


class CaseError(Exception):
    pass


VOICE = (("You typically get", "The connection typically delivers"), ("your 500", "the 500"), (", so you would have noticed those", ""),
         ("Your router / LAN", "Customer router / LAN"),
         ("Your provider's", "The provider's"), ("your provider's", "the provider's"), ("your home network", "the home network"),
         ("Speed against your plan", "Speed against the plan"), ("Your router", "The customer's router"), ("your router", "the customer's router"))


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


def redact(value):
    """The same structure with every IP and hardware address taken out of its text."""
    if isinstance(value, str):
        return ADDRESS_RE.sub("[address]", value)
    if isinstance(value, dict):
        return {k: redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


def router_lines(d):
    """The router's internet-link lines inside the period. Login lines are left out."""
    try:
        events = router_analysis.key_events((time.time() - d["since_ts"]) / 86400, same_location_ids(d["network_id"]))
    except Exception as e:
        logging.warning("case file: router lines unavailable: %s", e)
        return []
    return [e for e in events if e["type"] == "wan" and d["since_ts"] <= e["t"] <= d["end_ts"]]


def facts(d, provider=""):
    """What the AI is told: figures already computed for the report, with addresses removed."""
    pack = d.get("pack") or {}
    outages, drops, dur = d["outages"], d.get("drop_list") or [], evidence.fmt_dur
    cause = lambda o: outage_diag.LABELS.get(o.get("cause"), "Not diagnosed")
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
    cross = dict(d.get("checks") or {})
    if cross.get("timing"):          # keep what the AI reads short: the busiest bursts only
        cross["timing"] = {**cross["timing"], "bursts": sorted(cross["timing"]["bursts"], key=lambda b: -b["drops"])[:10]}
    # server addresses are public ones the monitor chose, so they are named; everything else is still redacted
    return {**redact(out), "cross_checks": {**cross, "link_change_note": casechecks.LINK_NOTE} if cross else None}


def check_numbers(sections, data):
    """Numbers in the wording that are not among the figures given to the AI, so they can be checked by hand."""
    find = lambda text: re.findall(r"\d+(?:\.\d+)?", re.sub(r"(?<=\d),(?=\d{3}\b)", "", text))
    known = {float(n) for n in find(json.dumps(data, default=str))}
    text = " ".join(" ".join(v) if isinstance(v, list) else v for v in sections.values())
    return sorted({n for n in find(text) if float(n) not in known}, key=float)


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
                 json={"model": model, "max_tokens": 16000, "system": PROMPT, "fallbacks": "default",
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


def plain_draft(data):
    """Used when the AI cannot be: the measured findings, ready to edit by hand."""
    o = data["outages"]
    summary = (f"Between {data['period']['from']} and {data['period']['to']} there were {o['count']} outages ({o['total_downtime']} down in total) "
               f"and {data['short_drops']['count']} short drops.")
    return clean({"subject": "Internet connection dropouts: evidence attached", "email_body": summary + " The full evidence is attached.",
                  "summary": summary, "what_happened": "", "key_evidence": data["findings"][:8],
                  "requests": ["Check the line, the signal levels and the provider equipment serving this address for the times listed."]})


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
    return (f"This was already happening before the period covered here: the monitor recorded {count[0]['n']} outage(s) "
            f"between {datetime.fromtimestamp(first):%Y-%m-%d} and the start of this report.")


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
    data = facts(d, given["provider"])
    before = earlier(d)
    if before:
        data["before_this_period"] = before
    cost, problem = None, None
    try:
        sections, cost = ai(data)
    except CaseError as e:
        sections, problem = plain_draft(data), str(e)
    created = time.time()
    out = {"id": f"{datetime.fromtimestamp(created):%Y%m%d-%H%M%S}-{secrets.token_hex(3)}", "created": created, "since": since, "end": end,
           "network_id": nid, "form": given, "sections": sections, "cost": cost, "problem": problem,
           "unverified": check_numbers(sections, data) if cost else []}
    _save(out)
    return out


# --------------------------------------------------------------------- the PDF
def _cover(sections, given, checks, before=None):
    def story(kit):
        from reportlab.lib.units import inch
        from reportlab.platypus import PageBreak, Paragraph, Spacer
        para = lambda text, style=kit.B: Paragraph(escape(text).replace("\n", "<br/>"), style)
        out = []
        ref = [[label, escape(given.get(k, ""))] for k, label in (("account", "Account number"), ("ticket", "Ticket number"), ("contact", "Contact")) if given.get(k)]
        if ref:
            out += [kit.table([[a, para(b)] for a, b in ref], [1.4 * inch, 5.4 * inch], header=False, zebra=False)]
        if before:
            out += [Spacer(1, 6), para(before)]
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
        out += [Spacer(1, 8), para("The pages that follow hold the measurements behind this summary.", kit.S), PageBreak()]
        cross = casechecks.story(kit, checks)
        if cross:
            out += cross + [PageBreak()]
        return out
    return story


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
    def story(kit):
        from reportlab.lib.units import inch
        from reportlab.platypus import Paragraph
        out = []
        when = lambda t: datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M:%S")

        def section(title, note, head, rows, widths):
            if rows:
                out.extend([Paragraph(title, kit.H2), Paragraph(note, kit.S),
                            kit.table([head] + [[Paragraph(str(x), kit.B) for x in r] for r in rows], [w * inch for w in widths])])

        drops = d.get("drop_list") or []
        if drops:
            t = drop_totals(drops)
            section("Short drops: totals by length",
                    f"{len(drops)} drops of two or more lost pings in a row, {evidence.fmt_dur(t['seconds'])} in all; "
                    f"typical (median) length {evidence.fmt_dur(t['median'])}.",
                    ["LENGTH", "DROPS", "SHARE", "TIME LOST"],
                    [[label, n, f"{100 * n / len(drops):.0f}%", evidence.fmt_dur(secs)] for label, n, secs in t["bands"]], [2.4, 1.2, 1.2, 2.0])
            section("Short drops: where packets were lost", "The monitor pings each step of the path during a drop.",
                    ["WHERE", "WHAT IT MEANS", "DROPS", "TIME LOST"],
                    [[voice(insights.WHERE_LABELS.get(k, "unknown")), voice(WHERE_MEANS.get(k, WHERE_MEANS["unknown"])), n, evidence.fmt_dur(secs)]
                     for k, n, secs in t["where"]], [1.8, 3.2, 0.7, 1.1])
            section("Short drops: examples", f"The {len(t['longest'])} longest. Every drop is listed in the spreadsheets.",
                    ["START", "LENGTH", "ALSO LOST PACKETS AT"],
                    [[when(b["t"]), evidence.fmt_dur(b["seconds"]), voice(insights.WHERE_LABELS.get(b.get("where"), "unknown"))]
                     for b in t["longest"]], [2.1, 1.2, 3.5])

        loss = lambda xs: f"{sum(x['loss'] for x in xs) / len(xs):.0f}%" if xs else "-"
        probes = sorted((d.get("pack") or {}).get("probes", []), key=lambda p: p["t"])
        if probes:
            kinds = Counter(p["kind"] for p in probes)
            section("Measurements taken during drops: totals",
                    f"{len(probes)} bursts of fast pings to the modem, the provider's hops and several unrelated servers, each as a drop began.",
                    ["RESULT", "WHAT IT MEANS", "BURSTS", "SHARE"],
                    [[k.replace("_", " "), BURST_MEANS.get(k, "-"), n, f"{100 * n / len(probes):.0f}%"] for k, n in kinds.most_common()],
                    [1.5, 3.7, 0.8, 0.8])
            examples = []
            for p in probes[-EXAMPLE_ROWS:]:
                hops = [h for h in p.get("hops", []) if not h.get("silent")]
                failed = web_check.failed(p)
                examples.append([when(p["t"]), p["kind"].replace("_", " "), loss([p["gateway"]] if p.get("gateway") else []), loss(hops[:1]),
                                 loss(p.get("dests", [])), f"{failed[0]} of {failed[1]}" if failed[1] else "-"])
            section("Measurements taken during drops: examples",
                    f"The {len(examples)} most recent. Loss is the share of those pings that went unanswered. The spreadsheets list every one.",
                    ["TIME", "RESULT", "MODEM", "FIRST HOP", "INTERNET", "WEB FAILED"], examples, [1.8, 1.4, 0.8, 0.9, 0.9, 1.0])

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
    d["case"] = {"period": period_text(saved["since"], saved["end"]), "cover": _cover(saved["sections"], given, casechecks.gather(d), earlier(d)),
                 "appendix": _appendix(d), "voice": voice, "method": casechecks.method_text()}
    d["report_id"] = ledger.next_id()
    name = f"case-file-{datetime.fromtimestamp(saved['since']):%Y%m%d-%H%M}-to-{datetime.fromtimestamp(saved['end']):%Y%m%d-%H%M}"
    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp) / f"{name}.pdf"
        evidence.build_pdf(pdf, d)
        ledger.record_file(str(pdf), "evidence", meta={"days": round(d["days"], 3), "network_id": d["network_id"]})
        if not as_zip:
            return pdf.read_bytes(), pdf.name
        files = [pdf] + ([Path(p) for p in evidence_pack.write_csvs(str(pdf)[:-len(".pdf")], d)] if d.get("pack") else [])
        out = Path(tmp) / f"{name}.zip"
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            for f in files:
                z.write(f, f.name)
        return out.read_bytes(), out.name

