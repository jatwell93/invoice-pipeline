"""Synthetic mail and document builders shared by ingest tests; every value is invented."""

import base64
import sys
from decimal import Decimal
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from types import SimpleNamespace

VENDOR_ABN = "69166626428"
ENTITY_ABN = "46138739580"
ENTITIES = [{"id": "store-a", "name": "Synthetic Store", "abn": ENTITY_ABN}]

PDF_BYTES = b"%PDF-1.4 synthetic"
CANARY_SUBJECT = "CANARY-SUBJECT-7f3a"
CANARY_SENDER = "canary-sender@canary-supplier.example.invalid"
CANARY_FILENAME = "CANARY-FILE-7f3a.pdf"
CANARY_BODY = "CANARY-BODY-7f3a"
CANARY_BYTES = b"CANARY-BYTES-7f3a"

_SENDER = "billing@synthetic-supplier.example.invalid"
_DATE = "Thu, 03 Dec 2026 10:00:00 +1100"


def pack():
    return {
        "schema_version": 1,
        "id": "synthetic-vendor",
        "name": "Synthetic Office Supplies",
        "abn": VENDOR_ABN,
        "match_names": ["SYNTHETIC OFFICE"],
        "currency": "AUD",
        "fields": {
            "invoice_number": r"Invoice Number:\s*([A-Z0-9-]+)",
            "invoice_date": r"Invoice Date:\s*(\d{2}/\d{2}/\d{4})",
            "due_date": r"Due Date:\s*(\d{2}/\d{2}/\d{4})",
            "ex_gst": {"regex": r"Ex GST:\s*\$?([\d,.]+)", "group": 1},
            "gst": {"regex": r"(?m)^GST:\s*\$?([\d,.]+)", "group": 1},
            "inc_gst": {"regex": r"Total:\s*\$?([\d,.]+)", "group": 1},
        },
    }


def invoice_text(total="110.00", due="20/01/2026"):
    return f"""Tax Invoice
Synthetic Office Supplies
ABN: 69 166 626 428
Buyer ABN: 46 138 739 580
Invoice Number: INV-7
Invoice Date: 10/01/2026
Due Date: {due}
Ex GST: 100.00
GST: 10.00
Total: {total}
"""


_CH2_LINES = (
    "Tax Invoice",
    "Clifford Hallam Healthcare Pty Ltd",
    "ABN: 38 001 655 554",
    "Buyer ABN: 46 138 739 580",
    "Invoice: 812345RI",
    "Date: 12/03/2026",
    "Date Due: 11/04/2026",
    "100.00 10.00 110.00 Totals in AUD",
)


def image_only_pdf(*, invisible_text: bool = False) -> bytes:
    """Build a single-page PDF painted as one gray image, optionally with hidden text."""
    return _invoice_pdf(strips=False, invisible_text=invisible_text)


def strip_invoice_pdf() -> bytes:
    """Build a text invoice whose logo strips can mask the native text layer."""
    return _invoice_pdf(strips=True, invisible_text=False)


def _invoice_pdf(*, strips: bool, invisible_text: bool) -> bytes:
    images, resources, commands = [], [], []
    for i in range(200 if strips else 1):
        width = 110 if strips else 1
        pixels = bytes([i + 32]) * width
        images.append(
            b"<< /Type /XObject /Subtype /Image /Width %d /Height 1 /ColorSpace /DeviceGray "
            b"/BitsPerComponent 8 /Length %d >>\nstream\n" % (width, len(pixels)) + pixels + b"\nendstream"
        )
        resources.append(f"/Im{i} {6 + i} 0 R")
        matrix = f"110 0 0 1 450 {580 + i}" if strips else "600 0 0 800 0 0"
        commands.append(f"q {matrix} cm /Im{i} Do Q")
    if strips or invisible_text:
        commands.append(f"BT /F1 12 Tf {3 if invisible_text else 0} Tr 48 750 Td 22 TL")
        commands.extend(f"({line}) Tj T*" for line in _CH2_LINES)
        commands.append("ET")
    paint = ("\n".join(commands) + "\n").encode("ascii")
    return _pdf((
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 800] "
            f"/Resources << /Font << /F1 5 0 R >> /XObject << {' '.join(resources)} >> >> "
            f"/Contents 4 0 R >>"
        ).encode("ascii"),
        b"<< /Length %d >>\nstream\n" % len(paint) + paint + b"endstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        *images,
    ))


def _pdf(objects) -> bytes:
    pdf = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for index, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf.extend(b"%d 0 obj\n" % index + obj + b"\nendobj\n")
    xref = len(pdf)
    pdf.extend(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    for offset in offsets:
        pdf.extend(b"%010d 00000 n \n" % offset)
    pdf.extend(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref))
    return bytes(pdf)


def install_pdf(monkeypatch, markdown=None, pdf_type="text"):
    if markdown is None:
        markdown = invoice_text()
    monkeypatch.setitem(
        sys.modules,
        "pdf_inspector",
        SimpleNamespace(process_pdf=lambda _: SimpleNamespace(markdown=markdown, pdf_type=pdf_type, confidence=Decimal("0.98"))),
    )


def part(
    data: bytes = PDF_BYTES,
    filename: str | None = "synthetic.pdf",
    content_type: str = "application/pdf",
    disposition: str | None = "attachment",
) -> EmailMessage:
    leaf = EmailMessage()
    leaf["Content-Type"] = content_type
    leaf["Content-Transfer-Encoding"] = "base64"
    leaf.set_payload(base64.b64encode(data).decode("ascii"))
    if disposition is not None:
        if filename is None:
            leaf.add_header("Content-Disposition", disposition)
        else:
            leaf.add_header("Content-Disposition", disposition, filename=filename)
    return leaf


def message(
    *parts: EmailMessage,
    subject: str = "Synthetic invoice",
    sender: str = _SENDER,
    body: str = "Please find attached.",
    html: bool = False,
    inline_logo: bool = False,
    message_id: str = "<synthetic-1@example.invalid>",
) -> bytes:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = "owner@synthetic-buyer.example.invalid"
    msg["Subject"] = subject
    msg["Message-ID"] = message_id
    msg["Date"] = _DATE
    msg.set_content(body)
    if html or inline_logo:
        img = '<img src="cid:logo-synthetic">' if inline_logo else ""
        msg.add_alternative(f"<p>{body}</p>{img}", subtype="html")
        if inline_logo:
            for candidate in msg.iter_parts():
                if isinstance(candidate, EmailMessage) and candidate.get_content_type() == "text/html":
                    candidate.add_related(
                        b"\x89PNG\r\n\x1a\nsynthetic", maintype="image", subtype="png", cid="<logo-synthetic>"
                    )
    if parts:
        msg.make_mixed()
        for leaf in parts:
            msg.attach(leaf)
    return msg.as_bytes()


def forward_as_attachment(inner: bytes, filename: str = "fwd.eml") -> bytes:
    outer = EmailMessage()
    outer["From"] = _SENDER
    outer["To"] = "owner@synthetic-buyer.example.invalid"
    outer["Subject"] = "Fwd: synthetic invoice"
    outer["Message-ID"] = "<synthetic-fwd@example.invalid>"
    outer["Date"] = _DATE
    outer.set_content("Forwarded message attached.")
    attached = EmailMessage()
    attached["Content-Type"] = "message/rfc822"
    attached["Content-Disposition"] = f'attachment; filename="{filename}"'
    parsed = BytesParser(policy=policy.default).parsebytes(inner)
    assert isinstance(parsed, EmailMessage)
    attached.set_payload([parsed])
    outer.make_mixed()
    outer.attach(attached)
    return outer.as_bytes()


def nested_multipart(depth: int) -> bytes:
    child = part(PDF_BYTES)
    for level in range(depth, 0, -1):
        wrapper = EmailMessage()
        wrapper.set_content(f"nest level {level}")
        wrapper.make_mixed()
        wrapper.attach(child)
        child = wrapper
    child["From"] = _SENDER
    child["To"] = "owner@synthetic-buyer.example.invalid"
    child["Subject"] = "Synthetic nested message"
    child["Message-ID"] = "<synthetic-nested@example.invalid>"
    child["Date"] = _DATE
    return child.as_bytes()
