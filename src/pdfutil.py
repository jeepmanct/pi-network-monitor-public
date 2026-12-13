#!/usr/bin/env python3
"""Shared look for the generated PDFs (evidence report, incident case files):
styles, striped tables, simple bar charts and a footer. Needs reportlab."""
from reportlab.graphics.charts.barcharts import VerticalBarChart
from reportlab.graphics.shapes import Drawing, Line, String
from reportlab.lib import colors
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import Table, TableStyle

LETTER = (612, 792)


class Kit:
    def __init__(self):
        self.ink, self.muted = colors.HexColor("#1b1b1a"), colors.HexColor("#6b6a66")
        self.blue, self.orange = colors.HexColor("#2a78d6"), colors.HexColor("#e5742c")
        self.good, self.bad = colors.HexColor("#0ca30c"), colors.HexColor("#d03b3b")
        ss = getSampleStyleSheet()
        self.H1 = ParagraphStyle("H1", parent=ss["Title"], fontSize=20, leading=24, textColor=self.ink, alignment=0, spaceAfter=2)
        self.H2 = ParagraphStyle("H2", parent=ss["Heading2"], fontSize=13, textColor=self.ink, spaceBefore=14, spaceAfter=4,
                                 keepWithNext=1)              # a heading never sits alone at the foot of a page
        self.B = ParagraphStyle("B", parent=ss["BodyText"], fontSize=9.5, leading=13, textColor=self.ink)
        self.S = ParagraphStyle("S", parent=self.B, fontSize=8.5, leading=11, textColor=self.muted)

    def table(self, rows, widths, header=True, zebra=True):
        t = Table(rows, colWidths=widths, repeatRows=1 if header else 0)
        style = [("FONTSIZE", (0, 0), (-1, -1), 9), ("TEXTCOLOR", (0, 0), (-1, -1), self.ink),
                 ("BOTTOMPADDING", (0, 0), (-1, -1), 4), ("TOPPADDING", (0, 0), (-1, -1), 4),
                 ("LINEBELOW", (0, 0), (-1, -1), 0.25, colors.HexColor("#d9d8d0")), ("VALIGN", (0, 0), (-1, -1), "TOP")]
        if header:
            style += [("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("TEXTCOLOR", (0, 0), (-1, 0), self.muted), ("FONTSIZE", (0, 0), (-1, 0), 8)]
        if zebra:
            style += [("ROWBACKGROUNDS", (0, 1 if header else 0), (-1, -1), [colors.white, colors.HexColor("#f6f5f1")])]
        t.setStyle(TableStyle(style))
        return t

    def bars(self, values, labels, line=None, color=None, w=470, h=130):
        dr = Drawing(w, h)
        vals = [0 if v is None else v for v in values]
        top = max([line or 0] + vals + [1]) * 1.15
        c = VerticalBarChart()
        c.x, c.y, c.width, c.height = 32, 22, w - 40, h - 34
        c.data = [vals]
        c.valueAxis.valueMin, c.valueAxis.valueMax = 0, top
        c.valueAxis.labels.fontSize = c.categoryAxis.labels.fontSize = 7
        c.valueAxis.labelTextFormat = lambda v: f"{v:.0f}"
        c.categoryAxis.categoryNames = labels
        c.categoryAxis.labels.dy = -2
        c.bars[0].fillColor = color or self.blue
        c.bars[0].strokeColor = None
        c.groupSpacing = 3
        dr.add(c)
        if line:
            y = c.y + c.height * (line / top)
            dr.add(Line(c.x, y, c.x + c.width, y, strokeColor=self.good, strokeDashArray=[4, 3], strokeWidth=1))
            dr.add(String(c.x + c.width - 2, y + 3, f"plan {line} Mbps", fontSize=7, fillColor=self.good, textAnchor="end"))
        return dr

    def footer(self, generated, report_id=None):
        def draw(canvas, doc):
            canvas.saveState()
            canvas.setFont("Helvetica", 7.5)
            canvas.setFillColor(self.muted)
            canvas.drawString(0.75 * inch, 0.5 * inch, f"Pi Network Monitor - generated {generated:%Y-%m-%d %H:%M %Z}"
                              + (f" - report {report_id}" if report_id else ""))
            canvas.drawRightString(LETTER[0] - 0.75 * inch, 0.5 * inch, f"Page {doc.page}")
            canvas.restoreState()
        return draw
