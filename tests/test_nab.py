"""Synthetic bytes for the assumed NAB format."""

import pytest

from pipeline.nab import BankRow, parse_csv

HEADER = b"Date,Amount,Reference,Type\n"


def test_parse_assumed_format_maps_headers_and_preserves_references() -> None:
    data = (
        b"\xef\xbb\xbfType,Reference,Amount,Unused,Date\r\n"
        b'  TRANSFER ," Ref, ""quoted"" ",-123.45,unused,29/02/2024\r\n'
        b"Transfer,,+0.1,,01/03/2024\r\n"
    )
    assert parse_csv(data) == [
        BankRow("2024-02-29", -12_345, ' Ref, "quoted" ', "transfer"),
        BankRow("2024-03-01", 10, "", "transfer"),
    ]


def test_parse_assumed_format_distinguishes_types_without_revealing_unknown_values() -> None:
    data = HEADER + (
        b"01/12/2026,-1,SYNTHETIC-A,Direct Debit\n"
        b"01/12/2026,-1,SYNTHETIC-B, STATEMENT  TOTAL\n"
        b"01/12/2026,1,SYNTHETIC-C,Reversal\n"
        b"01/12/2026,-1,SYNTHETIC-D,unrecognized synthetic text\n"
    )
    assert [
        row.mode for row in parse_csv(data) if isinstance(row, BankRow)
    ] == ["direct_debit", "statement_total", "reversal", "unknown"]


@pytest.mark.parametrize(
    ("row", "category"),
    [
        (b"01/12/2026,-1,REF", "bank_invalid_row"),
        (b"01/12/2026,-1,RE\x00F,Transfer", "bank_invalid_row"),
        (b"1/12/2026,-1,REF,Transfer", "bank_invalid_date"),
        (b"29/02/2026,-1,REF,Transfer", "bank_invalid_date"),
        (b"01/12/2026,-1.001,REF,Transfer", "bank_invalid_amount"),
        (b"01/12/2026,1e3,REF,Transfer", "bank_invalid_amount"),
        (b"01/12/2026,-$1.00,REF,Transfer", "bank_invalid_amount"),
        (b"01/12/2026,-92233720368547758.08,REF,Transfer", "bank_invalid_amount"),
        (b"01/12/2026,92233720368547758.08,REF,Transfer", "bank_invalid_amount"),
    ],
)
def test_parse_assumed_format_keeps_readable_siblings(row: bytes, category: str) -> None:
    valid = b"01/12/2026,-92233720368547758.07,REF,Transfer\n"
    assert parse_csv(HEADER + row + b"\n" + valid) == [
        category,
        BankRow("2026-12-01", -9_223_372_036_854_775_807, "REF", "transfer"),
    ]


@pytest.mark.parametrize(
    ("data", "category"),
    [
        (b"", "bank_invalid_header"),
        (b"Date,Amount,Type\n", "bank_invalid_header"),
        (b"Date,Amount,Reference,Type,Date\n", "bank_invalid_header"),
        (HEADER + b"01/12/2026,-1,REF,Transfer\n\xff", "bank_invalid_csv"),
        (HEADER + b'01/12/2026,-1,"unterminated synthetic text', "bank_invalid_csv"),
    ],
)
def test_parse_assumed_format_refuses_unreadable_files(data: bytes, category: str) -> None:
    with pytest.raises(ValueError) as exc:
        parse_csv(data)
    assert str(exc.value) == category
    assert exc.value.__suppress_context__ or exc.value.__context__ is None


def test_parse_assumed_format_accepts_header_only_and_signed_zero() -> None:
    # Reject a parser that errors on empty data sections or rejects -0.00 as invalid.
    assert parse_csv(HEADER) == []
    assert parse_csv(HEADER + b"01/12/2026,-0.00,SYNTHETIC-ZERO,Transfer\n") == [
        BankRow("2026-12-01", 0, "SYNTHETIC-ZERO", "transfer"),
    ]


@pytest.mark.parametrize(
    ("row", "category"),
    [
        (b"01/12/2026,-1,REF,Transfer,extra", "bank_invalid_row"),
        (b"", "bank_invalid_row"),
        (b"01/12/2026,12.,REF,Transfer", "bank_invalid_amount"),
        (b"01/12/2026,.50,REF,Transfer", "bank_invalid_amount"),
        (b"01/12/2026, -1.00,REF,Transfer", "bank_invalid_amount"),
        (b'01/12/2026,"1,000.00",REF,Transfer', "bank_invalid_amount"),
    ],
)
def test_parse_assumed_format_rejects_extra_columns_blank_lines_and_loose_amounts(
    row: bytes, category: str,
) -> None:
    # Reject a parser that only checks len(row) < width, skips blank lines, or accepts loose Decimal amounts.
    valid = b"01/12/2026,-1.00,REF,Transfer\n"
    assert parse_csv(HEADER + row + b"\n" + valid) == [
        category,
        BankRow("2026-12-01", -100, "REF", "transfer"),
    ]
