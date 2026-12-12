"""A4 PDF for Mukululo contributor statements (single or batch).

ReportLab only (already a dependency). One document, each contributor
starting on a new page, header row repeated on continuation pages, and
"Page n of m" counted per contributor so a single contributor's pages can
be handed out on their own. Layout is built in two passes: the first only
counts each contributor's pages.
"""
import io
from datetime import datetime
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.platypus import (
    BaseDocTemplate, Flowable, Frame, Image, KeepTogether, PageBreak, PageTemplate,
    Paragraph, Spacer, Table, TableStyle,
)

from app.services.mukululo_statement import PROVISIONAL_NOTE, period_label

GREEN = colors.HexColor("#1f4e3d")
GREEN_SOFT = colors.HexColor("#eef4f1")
INK = colors.HexColor("#1b2420")
MUTED = colors.HexColor("#5f6b66")
RULE = colors.HexColor("#d5ddd9")
DASH = "—"


def _fmt(amount) -> str:
    return f"UGX {int(amount):,}"


def _d(value, fmt="%d %b %Y"):
    return value.strftime(fmt) if value else DASH


class _Mark(Flowable):
    """Zero-size marker: tells the document a new contributor's page run starts."""

    def __init__(self, index):
        super().__init__()
        self.index = index
        self.width = self.height = 0

    def wrap(self, *_):
        return 0, 0

    def draw(self):
        pass


class _Doc(BaseDocTemplate):
    def __init__(self, buf, counts, footer_left, **kw):
        super().__init__(buf, pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm,
                         topMargin=16 * mm, bottomMargin=20 * mm, **kw)
        self.counts = counts          # {index: pages} from pass 1 (or None)
        self.pages_seen = {}          # pass-1 result
        self.starts = {}
        self.current = 0
        self.footer_left = footer_left
        frame = Frame(self.leftMargin, self.bottomMargin, self.width, self.height, id="body",
                      leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)
        self.addPageTemplates([PageTemplate(id="p", frames=[frame], onPageEnd=self._footer)])

    def afterFlowable(self, flowable):
        if isinstance(flowable, _Mark):
            self.current = flowable.index
            self.starts[flowable.index] = self.page

    def _footer(self, canvas, doc):
        idx = self.current
        self.pages_seen[idx] = self.pages_seen.get(idx, 0) + 1
        number = doc.page - self.starts.get(idx, doc.page) + 1
        total = (self.counts or {}).get(idx)
        canvas.saveState()
        canvas.setStrokeColor(RULE)
        canvas.setLineWidth(0.5)
        canvas.line(self.leftMargin, 14 * mm, A4[0] - self.rightMargin, 14 * mm)
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(MUTED)
        canvas.drawString(self.leftMargin, 9.5 * mm, self.footer_left)
        label = f"Page {number} of {total}" if total else f"Page {number}"
        canvas.drawRightString(A4[0] - self.rightMargin, 9.5 * mm, label)
        canvas.restoreState()


def _styles():
    base = dict(fontName="Helvetica", textColor=INK, fontSize=9, leading=12)
    return {
        "org": ParagraphStyle("org", **{**base, "fontName": "Helvetica-Bold", "fontSize": 15, "leading": 18}),
        "title": ParagraphStyle("title", **{**base, "fontName": "Helvetica-Bold", "fontSize": 10.5,
                                            "leading": 13, "textColor": GREEN}),
        "name": ParagraphStyle("name", **{**base, "fontName": "Helvetica-Bold", "fontSize": 19, "leading": 23}),
        "muted": ParagraphStyle("muted", **{**base, "textColor": MUTED, "fontSize": 9}),
        "cell": ParagraphStyle("cell", **{**base, "fontSize": 9, "leading": 11.5}),
        "cell_r": ParagraphStyle("cell_r", **{**base, "fontSize": 9, "leading": 11.5, "alignment": TA_RIGHT}),
        "th": ParagraphStyle("th", **{**base, "fontName": "Helvetica-Bold", "fontSize": 8.5,
                                      "textColor": colors.white}),
        "th_r": ParagraphStyle("th_r", **{**base, "fontName": "Helvetica-Bold", "fontSize": 8.5,
                                          "textColor": colors.white, "alignment": TA_RIGHT}),
        "k_label": ParagraphStyle("kl", **{**base, "fontSize": 7.5, "leading": 9, "textColor": MUTED}),
        "k_value": ParagraphStyle("kv", **{**base, "fontName": "Helvetica-Bold", "fontSize": 11, "leading": 14}),
        "k_big": ParagraphStyle("kb", **{**base, "fontName": "Helvetica-Bold", "fontSize": 15, "leading": 18,
                                         "textColor": GREEN}),
        "total": ParagraphStyle("tot", **{**base, "fontName": "Helvetica-Bold", "fontSize": 12, "leading": 15}),
        "total_r": ParagraphStyle("totr", **{**base, "fontName": "Helvetica-Bold", "fontSize": 12, "leading": 15,
                                             "alignment": TA_RIGHT}),
    }


def _header(app_name, logo_bytes, st, width):
    left = [Paragraph(escape((app_name or "").upper()), st["org"]),
            Paragraph("MUKULULO CONTRIBUTOR STATEMENT", st["title"])]
    if logo_bytes:
        try:
            reader = ImageReader(io.BytesIO(logo_bytes))
            iw, ih = reader.getSize()
            h = 15 * mm
            w = min(h * iw / ih, 30 * mm)
            img = Image(io.BytesIO(logo_bytes), width=w, height=w * ih / iw)
            tbl = Table([[img, left]], colWidths=[w + 4 * mm, width - w - 4 * mm])
        except Exception:
            tbl = Table([[left]], colWidths=[width])
    else:
        tbl = Table([[left]], colWidths=[width])
    tbl.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 0),
                             ("RIGHTPADDING", (0, 0), (-1, -1), 0), ("TOPPADDING", (0, 0), (-1, -1), 0),
                             ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
                             ("LINEBELOW", (0, 0), (-1, -1), 1.2, GREEN)]))
    return tbl


def _kpi(label, value, st, big=False):
    return [Paragraph(label.upper(), st["k_label"]), Paragraph(escape(value), st["k_big" if big else "k_value"])]


def _statement_story(stmt, app_name, logo_bytes, st, width, index):
    story = [_Mark(index), _header(app_name, logo_bytes, st, width), Spacer(1, 7 * mm)]
    if getattr(stmt, "provisional", False):
        note = Table([[Paragraph(f"<b>{escape(PROVISIONAL_NOTE)}</b>", st["cell"])]], colWidths=[width])
        note.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), 1.2, colors.HexColor("#b45309")),
                                  ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#fff7e6")),
                                  ("LEFTPADDING", (0, 0), (-1, -1), 6), ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                                  ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5)]))
        story.append(note)
        story.append(Spacer(1, 3 * mm))
    story.append(Paragraph(escape(stmt.contributor.name), st["name"]))
    story.append(Paragraph(f"Reporting period: {escape(period_label(stmt.start, stmt.end))}", st["muted"]))
    story.append(Spacer(1, 5 * mm))

    cols = [width * 0.34, width * 0.20, width * 0.23, width * 0.23]
    kpis = Table([[
        _kpi("Total Mukululo contributed", _fmt(stmt.total), st, big=True),
        _kpi("Contributions", str(stmt.count), st),
        _kpi("First contribution", _d(stmt.first_date), st),
        _kpi("Latest contribution", _d(stmt.latest_date), st),
    ]], colWidths=cols)
    kpis.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), GREEN_SOFT), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                              ("LEFTPADDING", (0, 0), (-1, -1), 8), ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                              ("TOPPADDING", (0, 0), (-1, -1), 7), ("BOTTOMPADDING", (0, 0), (-1, -1), 8)]))
    story.append(kpis)

    if stmt.target:
        t = stmt.target
        story.append(Spacer(1, 3 * mm))
        tgt = Table([[
            _kpi(f"Annual target {t['year']}", _fmt(t["amount"]), st),
            _kpi("Contributed", _fmt(t["contributed"]), st),
            _kpi("Remaining", _fmt(t["remaining"]), st),
            _kpi("Progress", f"{t['percent']}%", st),
        ]], colWidths=cols)
        tgt.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), 0.6, RULE), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                                 ("LEFTPADDING", (0, 0), (-1, -1), 8), ("TOPPADDING", (0, 0), (-1, -1), 5),
                                 ("BOTTOMPADDING", (0, 0), (-1, -1), 6)]))
        story.append(tgt)

    story.append(Spacer(1, 6 * mm))
    if not stmt.lines:
        story.append(Paragraph("No Mukululo contributions recorded in this period.", st["muted"]))
    else:
        data = [[Paragraph("Contribution date", st["th"]), Paragraph("Amount", st["th_r"]),
                 Paragraph("Reported / entered on", st["th"]), Paragraph("Source", st["th"]),
                 Paragraph("Note", st["th"])]]
        for line in stmt.lines:
            source = escape(line.source)
            for extra in ((f"Book name: {line.book_name}" if line.book_name else ""), line.reference):
                if extra:
                    source += f"<br/><font size=7.5 color='#5f6b66'>{escape(extra)}</font>"
            data.append([Paragraph(_d(line.date), st["cell"]), Paragraph(_fmt(line.amount), st["cell_r"]),
                         Paragraph(_d(line.entered_on), st["cell"]), Paragraph(source, st["cell"]),
                         Paragraph(escape(line.note) if line.note else DASH, st["cell"])])
        widths = [width * 0.20, width * 0.19, width * 0.21, width * 0.19, width * 0.21]
        tbl = Table(data, colWidths=widths, repeatRows=1)
        style = [("BACKGROUND", (0, 0), (-1, 0), GREEN), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                 ("LEFTPADDING", (0, 0), (-1, -1), 5), ("RIGHTPADDING", (0, 0), (-1, -1), 5),
                 ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                 ("LINEBELOW", (0, 1), (-1, -1), 0.4, RULE)]
        for i in range(2, len(data), 2):
            style.append(("BACKGROUND", (0, i), (-1, i), colors.HexColor("#f7f9f8")))
        tbl.setStyle(TableStyle(style))
        story.append(tbl)
        story.append(Spacer(1, 4 * mm))

    if stmt.lines:
        subs = Table([[Paragraph(f"Historical book contributions ({stmt.historical_count})", st["cell"]),
                       Paragraph(_fmt(stmt.historical_total), st["cell_r"])],
                      [Paragraph(f"Live entries ({stmt.live_count})", st["cell"]),
                       Paragraph(_fmt(stmt.live_total), st["cell_r"])]], colWidths=[width * 0.55, width * 0.45])
        subs.setStyle(TableStyle([("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
                                  ("LEFTPADDING", (0, 0), (-1, -1), 5), ("RIGHTPADDING", (0, 0), (-1, -1), 5)]))
        story.append(subs)
    total = Table([[Paragraph("TOTAL MUKULULO", st["total"]), Paragraph(_fmt(stmt.total), st["total_r"])]],
                  colWidths=[width * 0.55, width * 0.45])
    total.setStyle(TableStyle([("LINEABOVE", (0, 0), (-1, 0), 1.2, GREEN), ("LINEBELOW", (0, 0), (-1, 0), 0.6, GREEN),
                               ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                               ("LEFTPADDING", (0, 0), (-1, -1), 5), ("RIGHTPADDING", (0, 0), (-1, -1), 5)]))
    story.append(KeepTogether([total]))
    return story


def _build(statements, app_name, logo_bytes, generated, counts):
    buf = io.BytesIO()
    footer_left = f"{app_name}  |  Generated {generated}"
    doc = _Doc(buf, counts, footer_left, title=f"{app_name} Mukululo statements", author=app_name)
    st = _styles()
    story = []
    for i, stmt in enumerate(statements):
        if i:
            story.append(PageBreak())
        story.extend(_statement_story(stmt, app_name, logo_bytes, st, doc.width, i))
    doc.build(story)
    return buf.getvalue(), dict(doc.pages_seen)


def render_statements_pdf(statements, app_name, logo_bytes=None, generated_at=None) -> bytes:
    if not statements:
        raise ValueError("No statements to render")
    generated = (generated_at or datetime.now()).strftime("%d %b %Y, %H:%M")
    _, counts = _build(statements, app_name, logo_bytes, generated, None)
    pdf, _ = _build(statements, app_name, logo_bytes, generated, counts)
    return pdf
