#!/usr/bin/env python3
"""A PDF of the Outage Summary, built from the SAME cleaned payload the shared page shows (share.sanitize), so it can never
contain more than that viewer is allowed to see: sections a link doesn't include are simply absent, and there are no addresses,
device names or location. Charts are drawn natively (outage_charts.to_drawing); no browser.
"""
import io
from datetime import datetime
from xml.sax.saxutils import escape

import outage_charts
import netsetup


def _span(s):
    s = round(s)
    return f"{s} sec" if s < 90 else f"{round(s / 60)} min" if s < 5400 else f"{s / 3600:.1f} hr"


def _local(iso):
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone()


def build(p, chart_specs=None, compress=True):
    """PDF bytes for a sanitized payload `p` and (optional) chart specs."""
    # reportlab is imported here, not at module level: it costs ~1.2 s on a Pi and most runs never build a PDF.
    from reportlab.lib.units import inch
    from reportlab.platypus import KeepTogether, PageBreak, Paragraph, Preformatted, SimpleDocTemplate, Spacer

    import pdfutil
    kit = pdfutil.Kit()
    gen = _local(p["generated"])
    para = lambda t, st=None: Paragraph(escape(str(t)), st or kit.B)
    hours = p.get("hours")
    period = ("hour" if hours == 1 else f"{hours} hours") if hours else f"{p['days']} days"
    story = [Paragraph("Internet outage report", kit.H1),
             Paragraph(f"Last {period}, as of {gen:%A %B %-d, %Y at %-I:%M %p}", kit.S), Spacer(1, 8)]

    cols = 3 if hours else 5                       # day counts mean nothing over a few hours
    story.append(kit.table([["Outages", "Time down", "Longest", "Days with outages", "Quiet days"][:cols],
                            [str(p["count"]), _span(p["total_seconds"]), _span(p["longest_seconds"]), str(len(p["day_list"]) or "-"), str(p["quiet_days"])][:cols]],
                           [90, 90, 90, 110, 90][:cols], zebra=False))
    base = (p.get("troubleshoot") or {}).get("baseline")
    if base and base.get("message"):
        story += [Spacer(1, 6), para(base["message"])]

    if chart_specs:
        story.append(Paragraph("Charts", kit.H2))
        for s in chart_specs:
            story.append(KeepTogether([Paragraph(f"<b>{escape(s['title'])}</b>", kit.B), outage_charts.to_drawing(s, kit), para(s["note"], kit.S), Spacer(1, 6)]))

    if p["causes"]:
        story.append(Paragraph("Likely causes", kit.H2))
        for c in p["causes"]:
            block = [Paragraph(f"<b>{escape(c['title'])}</b> &nbsp;<font color='#6b6a66'>({escape(c['confidence'])} confidence)</font>", kit.B)]
            block += [Paragraph("&bull; " + escape(w), kit.B) for w in c["why"]]
            if c.get("try"):
                block += [Paragraph("<font color='#6b6a66'>What to try</font>", kit.S)] + [Paragraph("&bull; " + escape(t), kit.B) for t in c["try"]]
            story += [KeepTogether(block), Spacer(1, 5)]

    t = p.get("troubleshoot") or {}
    cmp_ = t.get("compare")
    if cmp_ and cmp_.get("available"):
        story += [Paragraph("Worst spell vs a quiet day", kit.H2), para(f"{cmp_['window']}, against the same hours on {cmp_['quiet_day']}.")]
        rows = [["", "Worst spell", "Quiet day"]] + [[r["label"], f"{r['during']}{r['unit']}" if r["during"] is not None else "-",
                                                        f"{r['quiet']}{r['unit']}" if r["quiet"] is not None else "-"] for r in cmp_["rows"]]
        if cmp_.get("weather"):
            rows.append(["Weather", cmp_["weather"]["during"], cmp_["weather"]["quiet"]])
        story += [kit.table(rows, [150, 150, 150]), para(cmp_.get("verdict", ""))]
    w = t.get("weather")
    if w and w.get("findings"):
        story += [Paragraph("Temperature, humidity and rain", kit.H2)] + [para(f) for f in w["findings"]]
    m = t.get("modem")
    if m:
        story += [Paragraph("Modem signal levels", kit.H2)] + [para(f) for f in (m.get("findings") if m["state"] == "collecting" else [m.get("message", "")])]

    if p["episodes"]:
        story.append(Paragraph("Burst periods", kit.H2))
        rows = [["From", "To", "Outages", "Time down"]]
        for e in sorted(p["episodes"], key=lambda e: e["start"]):
            a, b = _local(e["start"]), _local(e["end"])
            rows.append([f"{a:%a %b %-d, %-I:%M %p}", f"{b:%-I:%M %p}", str(e["count"]), _span(e["total_seconds"])])
        story.append(kit.table(rows, [160, 80, 70, 90]))

    if p["day_list"]:
        story.append(Paragraph("Day by day", kit.H2))
        rows = [["Date", "Outages", "Time down", "Longest", "Diagnoses"]]
        for d in sorted(p["day_list"], key=lambda d: d["date"]):
            rows.append([d["date"], str(d["count"]), _span(d["total_seconds"]), _span(d["longest_seconds"]),
                         ", ".join(f"{n} {k}" for k, n in sorted(d["causes"].items(), key=lambda kv: -kv[1]))])
        story.append(kit.table(rows, [70, 60, 70, 60, 190]))

    ai = (p.get("ai") or {}).get("analysis")
    if ai:
        story.append(Paragraph("AI analysis", kit.H2))
        story += [para(x) for x in ai["text"].split("\n") if x.strip()]
        story.append(para("AI can be wrong: treat it as a second opinion.", kit.S))

    pack = t.get("provider_pack")
    if pack:
        story += [PageBreak(), Paragraph("Evidence for the provider", kit.H2)]
        from reportlab.lib.styles import ParagraphStyle
        mono = ParagraphStyle("mono", parent=kit.B, fontName="Courier", fontSize=8, leading=10.5)
        story.append(Preformatted(pack, mono))

    w = netsetup.for_setup(p.get("setup"))
    story += [Spacer(1, 10), para("Measured by a small device on the home network that tests the connection every minute and, when a test fails, checks "
                                  f"its own cable, the {w.gw} and several separate public addresses to find where the break is. Times, counts and "
                                  "diagnoses only: no addresses, device names or location.", kit.S)]
    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=pdfutil.LETTER, leftMargin=0.75 * inch, rightMargin=0.75 * inch, topMargin=0.7 * inch, bottomMargin=0.8 * inch,
                      title="Internet outage report", author="Network monitor", pageCompression=1 if compress else 0
                      ).build(story, onFirstPage=kit.footer(gen), onLaterPages=kit.footer(gen))
    return buf.getvalue()
