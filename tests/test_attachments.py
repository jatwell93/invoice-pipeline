import base64
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser

from pipeline.attachments import header_message_id, scan_message, sender_address
from tests.synthetic import (
    PDF_BYTES,
    forward_as_attachment,
    message,
    nested_multipart,
    part,
)

ODS_BYTES = b"PK\x03\x04 synthetic ods"
XLSX_BYTES = b"PK\x03\x04 synthetic xlsx"


def test_paid_scan_is_one_logical_item_with_ordered_opaque_images():
    msg = EmailMessage()
    msg["Subject"] = "pAiDUP"
    msg.set_content("synthetic")
    msg.add_attachment(b"one", maintype="image", subtype="png", disposition="inline")
    msg.add_attachment(PDF_BYTES, maintype="application", subtype="pdf")
    msg.add_attachment(b"two", maintype="image", subtype="jpeg", filename="anything.pdf")
    scan = scan_message(msg.as_bytes())
    assert scan.items == () and scan.evidence_images == (b"one", b"two")
    assert scan_message(b"Subject: PAID\n\n").evidence_images == ()
    msg.replace_header("Subject", "Re: PAID")
    assert scan_message(msg.as_bytes()).evidence_images is None

NO_BOUNDARY = (
    b"From: billing@synthetic-supplier.example.invalid\r\n"
    b"Content-Type: multipart/mixed; boundary=missing-boundary\r\n"
    b"\r\n"
    b"This body mentions a PDF-looking part but has no boundary line.\r\n"
)

NO_CLOSE_BOUNDARY = (
    b"From: billing@synthetic-supplier.example.invalid\r\n"
    b"Content-Type: multipart/mixed; boundary=open-boundary\r\n"
    b"\r\n"
    b"--open-boundary\r\n"
    b"Content-Type: application/pdf\r\n"
    b"Content-Disposition: attachment; filename=synthetic.pdf\r\n"
    b"Content-Transfer-Encoding: base64\r\n"
    b"\r\n" + base64.b64encode(PDF_BYTES) + b"\r\n"
)

BROKEN_BASE64 = (
    b"From: billing@synthetic-supplier.example.invalid\r\n"
    b"Content-Type: multipart/mixed; boundary=broken-b64\r\n"
    b"\r\n"
    b"--broken-b64\r\n"
    b"Content-Type: application/pdf\r\n"
    b"Content-Disposition: attachment; filename=synthetic.pdf\r\n"
    b"Content-Transfer-Encoding: base64\r\n"
    b"\r\n"
    b"!!!!!\r\n"
    b"--broken-b64--\r\n"
)

EMPTY_BODY = (
    b"From: billing@synthetic-supplier.example.invalid\r\n"
    b"Content-Type: multipart/mixed; boundary=empty-body\r\n"
    b"\r\n"
    b"--empty-body\r\n"
    b"Content-Type: application/pdf\r\n"
    b"Content-Disposition: attachment; filename=synthetic.pdf\r\n"
    b"\r\n"
    b"\r\n"
    b"--empty-body--\r\n"
)

RFC2231_NAMES = (
    b"From: billing@synthetic-supplier.example.invalid\r\n"
    b"Content-Type: multipart/mixed; boundary=names\r\n"
    b"\r\n"
    b"--names\r\n"
    b"Content-Type: application/pdf\r\n"
    b"Content-Disposition: attachment; filename*=us-ascii'en'invoice%202.pdf\r\n"
    b"\r\n"
    + base64.b64encode(PDF_BYTES) + b"\r\n"
    b"--names\r\n"
    b"Content-Type: application/pdf\r\n"
    b'Content-Disposition: attachment; filename="INVITE 1.PDF"\r\n'
    b"\r\n"
    + base64.b64encode(PDF_BYTES) + b"\r\n"
    b"--names\r\n"
    b"Content-Type: application/pdf\r\n"
    b"Content-Disposition: attachment; filename=invoice.pdf.exe\r\n"
    b"\r\n"
    + base64.b64encode(PDF_BYTES) + b"\r\n"
    b"--names--\r\n"
)


def test_bodies_inline_images_and_other_file_types_are_not_eligible():
    raw = message(
        part(b"synthetic text", filename="notes.txt", content_type="text/plain"),
        part(b"\x89PNG synthetic", filename="logo.png", content_type="image/png", disposition="inline"),
        part(b"PK zip synthetic", filename="bundle.zip", content_type="application/zip"),
        html=True,
        inline_logo=True,
    )
    scan = scan_message(raw)
    assert scan.items == ()
    assert scan.malformed is False


def test_pdf_ods_xlsx_by_filename_are_eligible_with_stable_part_paths():
    raw = message(
        part(PDF_BYTES),
        part(ODS_BYTES, filename="sheet.ods", content_type="application/vnd.oasis.opendocument.spreadsheet"),
        part(XLSX_BYTES, filename="book.xlsx", content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    )
    scan = scan_message(raw)
    assert [item.part_path for item in scan.items] == ["2", "3", "4"]
    assert [item.suffix for item in scan.items] == [".pdf", ".ods", ".xlsx"]
    assert [item.data for item in scan.items] == [PDF_BYTES, ODS_BYTES, XLSX_BYTES]
    assert scan.malformed is False


def test_filenameless_part_uses_content_type():
    scan = scan_message(message(part(PDF_BYTES, filename=None)))
    assert len(scan.items) == 1
    assert scan.items[0].suffix == ".pdf"


def test_forward_as_attachment_is_walked():
    raw = forward_as_attachment(message(part(PDF_BYTES)))
    scan = scan_message(raw)
    assert len(scan.items) == 1
    assert scan.items[0].part_path == "2.1.2"
    assert scan.items[0].data == PDF_BYTES


def test_rfc2231_filename_and_uppercase_suffix():
    scan = scan_message(RFC2231_NAMES)
    assert [item.suffix for item in scan.items] == [".pdf", ".pdf"]


def test_empty_decoded_payload_keeps_raw_evidence():
    scan = scan_message(BROKEN_BASE64)
    assert len(scan.items) == 1
    assert scan.items[0].data == b"!!!!!"
    scan = scan_message(EMPTY_BODY)
    assert len(scan.items) == 1
    assert scan.items[0].data == b""


def test_structural_defects_mark_the_message_malformed_but_cosmetic_defects_do_not():
    scan = scan_message(NO_BOUNDARY)
    assert scan.malformed is True
    assert scan.items == ()

    scan = scan_message(NO_CLOSE_BOUNDARY)
    assert scan.malformed is False
    assert len(scan.items) == 1

    scan = scan_message(BROKEN_BASE64)
    assert scan.malformed is False

    scan = scan_message(_forward_with_broken_inner())
    assert scan.malformed is True
    assert [item.suffix for item in scan.items] == [".pdf"]


def _forward_with_broken_inner() -> bytes:
    outer = EmailMessage()
    outer["From"] = "billing@synthetic-supplier.example.invalid"
    outer.set_content("forwarded")
    outer.make_mixed()
    attached = EmailMessage()
    attached["Content-Type"] = "message/rfc822"
    parsed = BytesParser(policy=policy.default).parsebytes(NO_BOUNDARY)
    assert isinstance(parsed, EmailMessage)
    attached.set_payload([parsed])
    outer.attach(attached)
    outer.attach(part(PDF_BYTES))
    return outer.as_bytes()


def test_sender_and_message_id_headers():
    raw = message(
        sender="Synthetic Supplier <Billing@Synthetic-Supplier.example.invalid>",
        message_id="<synthetic-42@example.invalid>",
    )
    scan = scan_message(raw)
    assert scan.message is not None
    assert sender_address(scan.message) == "billing@synthetic-supplier.example.invalid"
    assert header_message_id(scan.message) == "<synthetic-42@example.invalid>"

    bare = scan_message(b"Content-Type: text/plain\r\n\r\nno headers\r\n")
    assert bare.message is not None
    assert sender_address(bare.message) is None
    assert header_message_id(bare.message) is None



def _hostile_from_raw(*, depth: int = 500) -> bytes:
    """Craft From with deeply nested comment parentheses; scan stays lazy."""
    nested = b"(" * depth + b"x" + b")" * depth
    b64 = base64.b64encode(PDF_BYTES)
    return (
        b"From: " + nested + b" billing@synthetic-supplier.example.invalid\r\n"
        b"Message-ID: <ok@example.invalid>\r\n"
        b"MIME-Version: 1.0\r\n"
        b"Content-Type: multipart/mixed; boundary=b\r\n\r\n"
        b"--b\r\n"
        b"Content-Type: application/pdf\r\n"
        b"Content-Disposition: attachment; filename=synthetic.pdf\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\n"
        + b64
        + b"\r\n--b--\r\n"
    )


def test_deeply_nested_from_comment_does_not_raise():
    scan = scan_message(_hostile_from_raw())
    assert scan.malformed is False
    assert len(scan.items) == 1
    assert scan.message is not None
    # Lazy policy.default parsing must not escape as RecursionError.
    assert sender_address(scan.message) is None
    assert header_message_id(scan.message) == "<ok@example.invalid>"


def test_deeply_nested_message_id_comment_does_not_raise():
    nested = "(" * 500 + "x" + ")" * 500
    raw = (
        "From: billing@synthetic-supplier.example.invalid\r\n"
        f"Message-ID: {nested} <ok@example.invalid>\r\n"
        "\r\n"
        "body\r\n"
    ).encode()
    scan = scan_message(raw)
    assert scan.message is not None
    assert header_message_id(scan.message) is None


def test_container_nesting_is_bounded():
    scan = scan_message(nested_multipart(12))
    assert scan.malformed is True
    assert scan.items == ()

    scan = scan_message(nested_multipart(5))
    assert scan.malformed is False
    assert len(scan.items) == 1
