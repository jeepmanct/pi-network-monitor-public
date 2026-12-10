#!/usr/bin/env python3
"""Charts for the Outage Summary, drawn here, so a shared link never needs anything else exposed.

A chart is a small plain-data spec (numbers and short labels only). One spec is drawn two ways:
  * to_svg()      inline SVG for the web page; colours come from the page's CSS variables so light/dark just work
  * to_drawing()  a reportlab vector drawing for the PDF report

Specs hold no addresses or names, only times, values and labels, so they are safe to share.
"""
import html
import time
from datetime import datetime

import outage_insights

MAX_POINTS = 420            # a chart never needs more than this many points across its width
W, H = 640, 190             # SVG viewBox for line charts
BAR_H = 170


# ------------------------------------------------------------------ building the specs
def _series(measurement, a, b, bucket, net_id):
    return outage_insights._series(measurement, "value", "mean", a, b, bucket, net_id)


def _xticks(a, b):
    """Round-number time ticks: every 6 h for a day or two, daily for a week, every 2 or 5 days for longer."""
    span_days = (b - a) / 86400
    step_h = 6 if span_days <= 2.5 else 24 if span_days <= 8 else 48 if span_days <= 16 else 120
    if span_days <= 13 / 24:                       # hour views: quarter hours up to two-hourly
        step_h = 0.25 if span_days <= 1.5 / 24 else 0.5 if span_days <= 3.5 / 24 else 1 if span_days <= 7 / 24 else 2
    t = datetime.fromtimestamp(a).replace(minute=0, second=0, microsecond=0)
    t = t.replace(hour=int(t.hour // max(step_h, 1) * max(step_h, 1))) if step_h < 24 else t.replace(hour=0)
    out, ts = [], t.timestamp()
    while ts <= b:
        if ts >= a:
            d = datetime.fromtimestamp(ts)
            out.append((ts, d.strftime("%a %-d") if step_h >= 24 else d.strftime("%-I:%M %p" if step_h < 1 else "%-I %p").lower().replace(" ", "")))
        ts += step_h * 3600
    return out


def _line(cid, title, note, unit, series, a, b, marks, bucket):
    pts = sorted(series.items())
    if len(pts) < 3:
        return None
    gap = bucket * 3
    out, prev = [], None
    for t, v in pts:
        if prev is not None and t - prev > gap:
            out.append(None)                    # monitor was off or the data has a hole: break the line, don't bridge it
        out.append((t, round(v, 2)))
        prev = t
    a = max(a, pts[0][0] - bucket)                 # start where the readings start, not in the days before the monitor existed
    return {"id": cid, "title": title, "note": note, "kind": "line", "unit": unit, "x0": a, "x1": b, "points": out,
            "marks": [round(m) for m in marks if m >= a][:2000], "xticks": _xticks(a, b)}


def specs(days, outages, day_list, net_id, now=None):
    """The page's charts, as plain specs. A chart with no data is simply left out."""
    now = now or time.time()
    a = now - days * 86400
    fine = 60 if days <= 0.25 else 300             # up to six hours, minute readings
    bucket = max(fine, int((now - a) / MAX_POINTS) // fine * fine + fine)
    marks = [o["_start"] for o in outages if o["_start"] >= a]
    out = []
    c = _line("latency", "Latency, with outages marked", "Average round-trip time to the internet. Each red mark is an outage.", " ms",
              _series("ping_latency_ms", a, now, bucket, net_id), a, now, marks, bucket)
    if c:
        out.append(c)
    c = _line("loss", "Packet loss, with outages marked", "Share of test packets that never came back.", " %",
              _series("packet_loss_percent", a, now, bucket, net_id), a, now, marks, bucket)
    if c and max(v for p in c["points"] if p for v in [p[1]]) > 0:
        out.append(c)
    hours = [0] * 24
    for d in day_list:
        for h, n in enumerate(d["by_hour"]):
            hours[h] += n
    if sum(hours):
        out.append({"id": "by_hour", "title": "Outages by time of day", "note": "How many outages began in each hour of the day (local time).",
                    "kind": "bars", "unit": "", "bars": [((f"{(h % 12) or 12}{'a' if h < 12 else 'p'}"), n) for h, n in enumerate(hours)]})
    if day_list and days >= 3:
        asc = sorted(day_list, key=lambda d: d["date"])
        out.append({"id": "per_day", "title": "Outages per day", "note": "Number of outages on each day.", "kind": "bars", "unit": "",
                    "bars": [(datetime.strptime(d["date"], "%Y-%m-%d").strftime("%b %-d"), d["count"]) for d in asc]})
    return out


# ------------------------------------------------------------------ SVG
def _nice_top(v):
    v = max(v, 1e-9) * 1.1
    for step in (1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000):
        if v <= step * 4:
            return step * 4, step
    return v, v / 4


def _fmt(v):
    return f"{v:.0f}" if abs(v - round(v)) < 1e-6 or v >= 10 else f"{v:.1f}"


def _line_svg(s):
    L, R, T, B = 46, 10, 12, 26
    pw, ph = W - L - R, H - T - B
    ys = [p[1] for p in s["points"] if p]
    top, step = _nice_top(max(ys))
    x = lambda t: L + pw * (t - s["x0"]) / max(s["x1"] - s["x0"], 1)
    y = lambda v: T + ph * (1 - v / top)
    g = []
    for i in range(5):
        v = step * i
        g.append(f'<line class="ch-grid" x1="{L}" x2="{W - R}" y1="{y(v):.1f}" y2="{y(v):.1f}"/>'
                 f'<text class="ch-txt" x="{L - 6}" y="{y(v) + 4:.1f}" text-anchor="end">{_fmt(v)}</text>')
    for t, label in s["xticks"]:
        g.append(f'<line class="ch-grid" x1="{x(t):.1f}" x2="{x(t):.1f}" y1="{T}" y2="{T + ph}"/>'
                 f'<text class="ch-txt" x="{x(t):.1f}" y="{H - 8}" text-anchor="middle">{html.escape(label)}</text>')
    for m in s["marks"]:
        g.append(f'<rect class="ch-mark" x="{x(m) - 0.9:.1f}" y="{T}" width="1.8" height="{ph}"/>')
    run = []

    def flush():
        if len(run) > 1:
            g.append('<polyline class="ch-line" points="' + " ".join(f"{x(t):.1f},{y(min(v, top)):.1f}" for t, v in run) + '"/>')
        elif len(run) == 1:
            g.append(f'<circle class="ch-dot" cx="{x(run[0][0]):.1f}" cy="{y(min(run[0][1], top)):.1f}" r="1.6"/>')
        run.clear()
    for p in s["points"]:
        if p is None:
            flush()
        else:
            run.append(p)
    flush()
    unit = html.escape(s["unit"].strip())
    g.append(f'<text class="ch-txt" x="{L}" y="9">{unit}</text>')
    desc = f"{s['title']}: from {_fmt(min(ys))} to {_fmt(max(ys))}{s['unit']}, {len(s['marks'])} outages marked."
    return desc, g, H


def _bars_svg(s):
    L, R, T, B = 34, 8, 14, 24
    pw, ph = W - L - R, BAR_H - T - B
    vals = [v for _, v in s["bars"]]
    top, step = _nice_top(max(vals + [1]))
    n = len(vals)
    slot = pw / n
    bw = min(slot * 0.7, 34)
    y = lambda v: T + ph * (1 - v / top)
    g = []
    for i in range(5):
        v = step * i
        g.append(f'<line class="ch-grid" x1="{L}" x2="{W - R}" y1="{y(v):.1f}" y2="{y(v):.1f}"/>'
                 f'<text class="ch-txt" x="{L - 6}" y="{y(v) + 4:.1f}" text-anchor="end">{_fmt(v)}</text>')
    every = 1 if n <= 14 else 2 if n <= 28 else 3
    for i, (label, v) in enumerate(s["bars"]):
        cx = L + slot * (i + 0.5)
        if v:
            g.append(f'<rect class="ch-bar" x="{cx - bw / 2:.1f}" y="{y(v):.1f}" width="{bw:.1f}" height="{T + ph - y(v):.1f}" rx="2"><title>{html.escape(label)}: {v}</title></rect>')
            if n <= 24:
                g.append(f'<text class="ch-txt" x="{cx:.1f}" y="{y(v) - 3:.1f}" text-anchor="middle">{v}</text>')
        if i % every == 0:
            g.append(f'<text class="ch-txt" x="{cx:.1f}" y="{BAR_H - 8}" text-anchor="middle">{html.escape(label)}</text>')
    busiest = max(s["bars"], key=lambda b: b[1])
    return f"{s['title']}: busiest is {busiest[0]} with {busiest[1]}.", g, BAR_H


def to_svg(s):
    """Inline SVG (no external references, no scripts), styled by the page's CSS classes."""
    desc, g, h = _line_svg(s) if s["kind"] == "line" else _bars_svg(s)
    return (f'<svg viewBox="0 0 {W} {h}" role="img" aria-label="{html.escape(desc, quote=True)}" preserveAspectRatio="xMidYMid meet">'
            f'<title>{html.escape(desc)}</title>{"".join(g)}</svg>')


def with_svg(chart_specs):
    """What the web page needs: id, title, note and the drawn SVG (not the raw spec)."""
    return [{"id": c["id"], "title": c["title"], "note": c["note"], "svg": to_svg(c)} for c in chart_specs or []]


# ------------------------------------------------------------------ PDF
def to_drawing(s, kit, w=470, h=140):
    """The same chart as a reportlab vector drawing."""
    from reportlab.graphics.shapes import Drawing, Line, PolyLine, Rect, String
    from reportlab.lib import colors
    d = Drawing(w, h)
    L, R, T, B = 34, 6, 8, 20
    pw, ph = w - L - R, h - T - B
    grid = colors.HexColor("#d9d8d0")
    if s["kind"] == "line":
        ys = [p[1] for p in s["points"] if p]
        top, step = _nice_top(max(ys))
        x = lambda t: L + pw * (t - s["x0"]) / max(s["x1"] - s["x0"], 1)
    else:
        vals = [v for _, v in s["bars"]]
        top, step = _nice_top(max(vals + [1]))
    y = lambda v: B + ph * v / top
    for i in range(5):
        v = step * i
        d.add(Line(L, y(v), w - R, y(v), strokeColor=grid, strokeWidth=0.4))
        d.add(String(L - 4, y(v) - 2.5, _fmt(v), fontSize=6.5, fillColor=kit.muted, textAnchor="end"))
    if s["kind"] == "line":
        for t, label in s["xticks"]:
            d.add(String(x(t), 6, label, fontSize=6.5, fillColor=kit.muted, textAnchor="middle"))
        for m in s["marks"]:
            d.add(Rect(x(m) - 0.4, B, 0.8, ph, fillColor=kit.bad, strokeColor=None, fillOpacity=0.45))
        run = []

        def flush():
            if len(run) > 1:
                pts = [c for t, v in run for c in (x(t), y(min(v, top)))]
                d.add(PolyLine(pts, strokeColor=kit.blue, strokeWidth=0.9))
            run.clear()
        for p in s["points"]:
            flush() if p is None else run.append(p)
        flush()
    else:
        n = len(s["bars"])
        slot = pw / n
        bw = min(slot * 0.7, 22)
        every = 1 if n <= 14 else 2 if n <= 28 else 3
        for i, (label, v) in enumerate(s["bars"]):
            cx = L + slot * (i + 0.5)
            if v:
                d.add(Rect(cx - bw / 2, B, bw, ph * v / top, fillColor=kit.blue, strokeColor=None))
                if n <= 24:
                    d.add(String(cx, B + ph * v / top + 2, str(v), fontSize=6.5, fillColor=kit.ink, textAnchor="middle"))
            if i % every == 0:
                d.add(String(cx, 6, label, fontSize=6.5, fillColor=kit.muted, textAnchor="middle"))
    return d
