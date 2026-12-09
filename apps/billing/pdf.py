"""Invoice and proforma invoice PDFs (reportlab).

Layout: a purple header with the logo and the document title, who it is from and who it is billed to,
a strip with the key facts (number, dates, status), the lines with the totals, then how to pay and the
terms. SignConnect's own details come from company.company_details(), which prints placeholder values
until the real ones are set in the server settings.
"""

from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

from django.utils import timezone
from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from . import company
from .services import payment_text, ugx, wht_for

BRAND = colors.HexColor("#382c77")
ACCENT = colors.HexColor("#7c6cf0")
TINT = colors.HexColor("#f4f2fd")
RULE = colors.HexColor("#e2ddf5")
INK = colors.HexColor("#1e1b3a")
MUTED = colors.HexColor("#64748b")
STATUS_COLOURS = {
    "issued": colors.HexColor("#382c77"),
    "paid": colors.HexColor("#166534"),
    "overdue": colors.HexColor("#b45309"),
    "cancelled": colors.HexColor("#b91c1c"),
}

PAGE_W, PAGE_H = A4
MARGIN = 42
FRAME_PAD = 6  # SimpleDocTemplate's frame padding
WIDTH = PAGE_W - 2 * MARGIN - 2 * FRAME_PAD
HEADER_H = 92
LOGO = Path(__file__).resolve().parent / "assets" / "logo.png"  # white logo on the brand purple, 323x64
LOGO_HEIGHT = 32

_base = getSampleStyleSheet()["Normal"]
TEXT = ParagraphStyle("text", parent=_base, fontSize=9.5, leading=13.5, textColor=INK)
TEXT_R = ParagraphStyle("text_r", parent=TEXT, alignment=TA_RIGHT)
BOLD = ParagraphStyle("bold", parent=TEXT, fontName="Helvetica-Bold")
SMALL = ParagraphStyle("small", parent=TEXT, fontSize=8.5, leading=12, textColor=MUTED)
LABEL = ParagraphStyle("label", parent=SMALL, fontName="Helvetica-Bold", fontSize=7.5, textColor=BRAND)
HEAD = ParagraphStyle("head", parent=LABEL, textColor=colors.white)
HEAD_R = ParagraphStyle("head_r", parent=HEAD, alignment=TA_RIGHT)
FACT = ParagraphStyle("fact", parent=BOLD, fontSize=10.5, leading=14)
DUE_LABEL = ParagraphStyle("due_label", parent=BOLD, fontSize=10.5, textColor=colors.white)
DUE_AMOUNT = ParagraphStyle("due_amount", parent=DUE_LABEL, fontSize=12, alignment=TA_RIGHT)


def _p(text, style=TEXT):
    return Paragraph(escape(str(text)).replace("\n", "<br/>"), style)


def _day(value):
    if hasattr(value, "hour"):
        value = timezone.localtime(value)
    return value.strftime("%d %b %Y").lstrip("0")


def _page(title, subtitle, details):
    """Header (logo, title, subtitle) and footer (company details, page number) on every page."""

    def draw(canvas, doc):
        canvas.saveState()
        canvas.setFillColor(BRAND)
        canvas.rect(0, PAGE_H - HEADER_H, PAGE_W, HEADER_H, stroke=0, fill=1)
        canvas.setFillColor(ACCENT)
        canvas.rect(0, PAGE_H - HEADER_H - 4, PAGE_W, 4, stroke=0, fill=1)
        left, right = MARGIN + FRAME_PAD, PAGE_W - MARGIN - FRAME_PAD
        logo_y = PAGE_H - HEADER_H + (HEADER_H - LOGO_HEIGHT) / 2
        if LOGO.exists():
            canvas.drawImage(str(LOGO), left, logo_y, height=LOGO_HEIGHT, width=LOGO_HEIGHT * 323 / 64, mask="auto")
        else:
            canvas.setFillColor(colors.white)
            canvas.setFont("Helvetica-Bold", 20)
            canvas.drawString(left, logo_y + 8, details["name"])
        canvas.setFillColor(colors.white)
        canvas.setFont("Helvetica-Bold", 22)
        canvas.drawRightString(right, PAGE_H - 44, title)
        canvas.setFont("Helvetica", 9.5)
        canvas.setFillColor(colors.HexColor("#d9d3f7"))
        canvas.drawRightString(right, PAGE_H - 61, subtitle)

        canvas.setStrokeColor(RULE)
        canvas.setLineWidth(0.6)
        canvas.line(left, 44, right, 44)
        canvas.setFont("Helvetica", 7.5)
        canvas.setFillColor(MUTED)
        canvas.drawString(
            left, 30, f"{details['name']}  ·  TIN {details['tin']}  ·  {details['email']}  ·  {details['phone']}"
        )
        canvas.drawRightString(right, 30, f"Page {doc.page}")
        canvas.restoreState()

    return draw


def _block(label, lines):
    return [_p(label, LABEL), Spacer(1, 3)] + [
        _p(line, BOLD if i == 0 else TEXT) for i, line in enumerate(lines) if line
    ]


def _parties(details, bill_to):
    seller = _block(
        "FROM",
        [details["name"], details["address"], f"TIN: {details['tin']}", details["email"], details["phone"]],
    )
    buyer = _block(
        "BILL TO",
        [
            bill_to["name"],
            bill_to.get("address"),
            f"TIN: {bill_to['tin']}" if bill_to.get("tin") else "",
            bill_to.get("email"),
        ],
    )
    table = Table([[seller, buyer]], colWidths=[WIDTH / 2, WIDTH / 2])
    table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 12),
            ]
        )
    )
    return table


def _facts(facts):
    """The tinted strip with the key facts: [(label, value, colour or None)], four across."""
    cells = []
    for label, value, colour in facts:
        style = ParagraphStyle("fact_c", parent=FACT, textColor=colour) if colour else FACT
        cells.append([_p(label, LABEL), Spacer(1, 3), _p(value, style)])
    table = Table([cells], colWidths=[WIDTH / len(facts)] * len(facts))
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), TINT),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 10),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
                ("LEFTPADDING", (0, 0), (-1, -1), 12),
                ("LINEBEFORE", (1, 0), (-1, -1), 0.6, RULE),
            ]
        )
    )
    return table


def _lines(lines, subtotal, vat_percent, vat_amount, total, total_label):
    rows = [[_p("DESCRIPTION", HEAD), _p("QTY", HEAD_R), _p("UNIT PRICE", HEAD_R), _p("AMOUNT", HEAD_R)]]
    for d, q, u, a in lines:
        if u == 0 and a == 0:  # an information line (e.g. minutes used): no price
            rows.append([_p(d, SMALL), _p(""), _p(""), _p("–", TEXT_R)])
        else:
            rows.append([_p(d), _p(q, TEXT_R), _p(ugx(u), TEXT_R), _p(ugx(a), TEXT_R)])
    items = Table(rows, colWidths=[WIDTH - 230, 40, 95, 95], repeatRows=1)
    n = len(rows)
    items.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), BRAND),
                ("LINEBELOW", (0, 1), (-1, n - 1), 0.6, RULE),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 8),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
                ("LEFTPADDING", (0, 0), (-1, -1), 10),
                ("RIGHTPADDING", (0, 0), (-1, -1), 10),
            ]
        )
    )
    # No VAT is charged (SignConnect is not VAT registered); an older invoice that had VAT still shows it.
    rows = []
    if vat_amount:
        rows += [
            [_p("Subtotal"), _p(ugx(subtotal), TEXT_R)],
            [_p(f"VAT ({vat_percent}%)"), _p(ugx(vat_amount), TEXT_R)],
        ]
    last = len(rows)
    rows.append([_p(total_label, DUE_LABEL), _p(ugx(total), DUE_AMOUNT)])
    totals = Table(rows, colWidths=[105, 125])
    totals.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, last), (-1, last), BRAND),
                ("LINEBELOW", (0, 0), (-1, 0), 0.6, RULE),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 7),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
                ("LEFTPADDING", (0, 0), (-1, -1), 10),
                ("RIGHTPADDING", (0, 0), (-1, -1), 10),
                ("TOPPADDING", (0, last), (-1, last), 10),
                ("BOTTOMPADDING", (0, last), (-1, last), 10),
            ]
        )
    )
    wrapper = Table([["", totals]], colWidths=[WIDTH - 230, 230])
    wrapper.setStyle(TableStyle([("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))
    return [items, Spacer(1, 6), wrapper]


def _payment_and_terms(details, reference, terms):
    half = WIDTH / 2
    bank = Table(
        [[_p(label, SMALL), _p(value, BOLD)] for label, value in details["bank"]]
        + [[_p("Reference", SMALL), _p(reference, BOLD)]],
        colWidths=[82, half - 82 - 24],
    )
    bank.setStyle(
        TableStyle(
            [
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 2),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
            ]
        )
    )
    airtel = Table(
        [[_p(label, SMALL), _p(value, BOLD)] for label, value in details["airtel"]],
        colWidths=[82, half - 82 - 24],
    )
    airtel.setStyle(
        TableStyle(
            [
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 2),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
            ]
        )
    )
    pay = [
        _p("HOW TO PAY", LABEL),
        Spacer(1, 4),
        _p("Bank transfer (EFT or RTGS) to:", SMALL),
        Spacer(1, 4),
        bank,
        Spacer(1, 6),
        _p("Or Airtel Money to our merchant account (quote the reference):", SMALL),
        Spacer(1, 4),
        airtel,
    ]
    notes = [_p("TERMS", LABEL), Spacer(1, 4)]
    for term in filter(None, terms):
        notes += [_p(term, SMALL), Spacer(1, 3)]
    table = Table([[pay, notes]], colWidths=[half, half])
    table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("BOX", (0, 0), (0, 0), 0.6, RULE),
                ("LEFTPADDING", (0, 0), (0, 0), 12),
                ("RIGHTPADDING", (0, 0), (0, 0), 12),
                ("TOPPADDING", (0, 0), (-1, -1), 10),
                ("BOTTOMPADDING", (0, 0), (0, 0), 10),
                ("LEFTPADDING", (1, 0), (1, 0), 18),
                ("RIGHTPADDING", (1, 0), (1, 0), 0),
            ]
        )
    )
    return table


def _build(story, title, subtitle, details):
    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=MARGIN,
        rightMargin=MARGIN,
        topMargin=HEADER_H + 26,
        bottomMargin=60,
        title=f"{details['name']} {title.lower()} {subtitle}",
        author=details["name"],
    )
    page = _page(title, subtitle, details)
    doc.build(story, onFirstPage=page, onLaterPages=page)
    return buffer.getvalue()


def invoice_pdf(invoice):
    details = company.company_details()
    bill_to = {
        "name": invoice.bill_to_name,
        "address": invoice.bill_to_address,
        "email": invoice.bill_to_email,
        "tin": invoice.bill_to_tin,
    }
    status = invoice.status
    paid = status == "paid"
    facts = [
        ("INVOICE NUMBER", invoice.number, None),
        ("ISSUE DATE", _day(invoice.issued_at), None),
        ("DUE DATE", _day(invoice.due_date), None),
        ("STATUS", invoice.get_status_display(), STATUS_COLOURS.get(status)),
    ]
    lines = [(line.description, line.quantity, line.unit_price, line.amount) for line in invoice.lines.all()]

    story = [_parties(details, bill_to), Spacer(1, 18), _facts(facts), Spacer(1, 18)]
    story += _lines(
        lines,
        invoice.subtotal,
        invoice.vat_percent,
        invoice.vat_amount,
        invoice.total,
        "Total paid" if paid else "Amount due",
    )
    if paid:
        story += [Spacer(1, 8), _p(f"Paid on {_day(invoice.paid_at)}: {payment_text(invoice)}.", BOLD)]
    if status == "cancelled":
        story += [Spacer(1, 8), _p(f"This invoice was cancelled: {invoice.cancel_reason}", BOLD)]
    if invoice.efris_fdn:
        story += [Spacer(1, 6), _p(f"EFRIS fiscal document number (FDN): {invoice.efris_fdn}", SMALL)]

    terms = [
        f"Payment is due within {details['payment_terms_days']} days of the issue date, by {_day(invoice.due_date)}.",
        f"Please quote {invoice.number} as the payment reference.",
        "All amounts are in Uganda Shillings (UGX).",
        f"Questions about this invoice: {details['email']}.",
    ]
    if not paid and status != "cancelled":
        terms.insert(2, _wht_note(invoice.total, details))
    story += [
        Spacer(1, 22),
        _payment_and_terms(details, invoice.number, terms),
        Spacer(1, 18),
        _p("Thank you for using SignConnect.", BOLD),
    ]
    return _build(story, "INVOICE", invoice.number, details)


def _wht_note(total, details):
    """Institutions that withhold tax deduct it and send SignConnect the certificate."""
    percent = details["wht_percent"]
    if not percent or not total:
        return ""
    wht = wht_for(total, percent)
    return (
        f"If your institution withholds tax, you may deduct {percent}% withholding tax ({ugx(wht)}) and pay "
        f"{ugx(total - wht)} by bank transfer. Please send the WHT certificate to {details['email']}."
    )


def proforma_pdf(institution, bill_to, plan, period, description, price):
    """A quote for a plan, so the institution can raise a purchase order. Not numbered, not stored."""
    details = company.company_details()
    facts = [
        ("QUOTE DATE", _day(timezone.localdate()), None),
        ("PLAN", plan.name, None),
        ("BILLING", period.capitalize(), None),
        ("VALID FOR", "30 days", None),
    ]
    terms = [
        "This is a quote, not a tax invoice. The invoice is issued when the billing period starts.",
        f"Invoices are due within {details['payment_terms_days']} days of issue, by bank transfer.",
        "All amounts are in Uganda Shillings (UGX).",
        _wht_note(price, details),
        f"Questions about this quote: {details['email']}.",
    ]
    story = [
        _parties(details, bill_to),
        Spacer(1, 18),
        _facts(facts),
        Spacer(1, 18),
        *_lines([(description, 1, price, price)], price, 0, 0, price, "Total"),
        Spacer(1, 22),
        _payment_and_terms(details, institution.organisation_name, terms),
    ]
    return _build(story, "PROFORMA INVOICE", "Quote for a purchase order", details)
