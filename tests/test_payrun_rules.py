"""Payment terms, pay window and block rules, without SQLite or a workbook."""

from datetime import date
from itertools import product

import pytest

from pipeline.payrun_rules import InvoiceFacts, classify, due_date, window_end
from pipeline.vendors import load_packs, payment_terms, validate_pack

RUN = date(2027, 2, 1)
WINDOW = date(2027, 3, 3)


def facts(**changes):
    values = {
        "outstanding_cents": 11000,
        "due": date(2027, 3, 2),
        "band": "High",
        "score": 90,
        "currency": "AUD",
        "review_state": "unreviewed",
        "owner_evidenced": False,
        "disputed": False,
        "duplicate": False,
    }
    return InvoiceFacts(**{**values, **changes})


def place(**changes):
    return classify(facts(**changes), RUN, WINDOW)


def pack(**changes):
    return {
        "schema_version": 1, "id": "synthetic", "name": "Synthetic", "abn": "51824753556",
        "match_names": ["Synthetic"],
        "fields": dict.fromkeys(("invoice_number", "invoice_date", "ex_gst", "gst", "inc_gst"), "x"),
        **changes,
    }


@pytest.mark.parametrize("terms", ["eom30", "net30", "net14"])
def test_pack_may_name_its_payment_terms(terms):
    assert payment_terms(validate_pack(pack(payment_terms=terms))) == terms


def test_pack_without_payment_terms_uses_eom30():
    assert payment_terms(validate_pack(pack())) == "eom30"
    assert {payment_terms(item) for item in load_packs()} == {"eom30"}


@pytest.mark.parametrize("terms", ["net7", "EOM30", "", None, 30, ["net14"]])
def test_unsupported_payment_terms_are_refused(terms):
    with pytest.raises(ValueError, match="^vendor_pack_invalid_payment_terms$"):
        validate_pack(pack(payment_terms=terms))


@pytest.mark.parametrize(
    ("invoiced", "terms", "expected"),
    [
        # EOM+30 across February, ordinary and leap years.
        (date(2027, 1, 1), "eom30", date(2027, 3, 2)),
        (date(2027, 1, 31), "eom30", date(2027, 3, 2)),
        (date(2028, 1, 15), "eom30", date(2028, 3, 1)),
        (date(2027, 2, 1), "eom30", date(2027, 3, 30)),
        (date(2028, 2, 29), "eom30", date(2028, 3, 30)),
        (date(2026, 12, 10), "eom30", date(2027, 1, 30)),
        (date(2027, 1, 31), "net30", date(2027, 3, 2)),
        (date(2027, 2, 17), "net14", date(2027, 3, 3)),
        (date(2027, 2, 18), "net14", date(2027, 3, 4)),
        (date(2028, 2, 17), "net14", date(2028, 3, 2)),
    ],
)
def test_due_date(invoiced, terms, expected):
    assert due_date(invoiced, terms) == expected


@pytest.mark.parametrize(
    ("run", "grace", "expected"),
    [
        (date(2027, 2, 1), 3, date(2027, 3, 3)),
        (date(2027, 2, 28), 3, date(2027, 3, 3)),
        (date(2028, 2, 10), 3, date(2028, 3, 3)),
        (date(2027, 2, 1), 0, date(2027, 2, 28)),
        (date(2026, 12, 31), 3, date(2027, 1, 3)),
    ],
)
def test_window_end(run, grace, expected):
    assert window_end(run, grace) == expected


def test_window_defaults_to_three_grace_days():
    assert window_end(date(2027, 2, 1)) == date(2027, 3, 3)


@pytest.mark.parametrize("grace", [-1, True, 3.0, "3", None, 10**12])
def test_invalid_grace_is_refused(grace):
    with pytest.raises(ValueError, match="^payrun_invalid_grace$"):
        window_end(RUN, grace)


@pytest.mark.parametrize(
    ("due", "block"),
    [
        (date(2027, 3, 2), "recommended"),
        (date(2027, 3, 3), "recommended"),
        (date(2027, 3, 4), "not_due"),
        (date(2027, 2, 1), "recommended"),
        (date(2027, 1, 31), "recommended"),
        (date(2020, 1, 1), "recommended"),
    ],
)
def test_grace_boundary_and_overdue(due, block):
    placement = place(due=due)
    assert placement.block == block
    assert ("Overdue" in placement.reasons) is (due < RUN)


def test_zero_grace_leaves_a_second_of_march_invoice_for_the_next_run():
    assert classify(facts(), RUN, window_end(RUN, 0)).block == "not_due"


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"band": "Low"}, "Low confidence"),
        ({"band": None, "score": None}, "No confidence recorded"),
        ({"band": None, "score": 95}, "No confidence band recorded"),
        ({"band": "Excellent"}, "Confidence band not recognised"),
        ({"review_state": "unconfirmed"}, "Unconfirmed"),
        ({"review_state": "Duplicate_Suspected"}, "Possible duplicate"),
        ({"duplicate": True}, "Possible duplicate"),
        ({"review_state": "disputed"}, "Disputed"),
        ({"disputed": True}, "Disputed"),
        ({"currency": "USD"}, "Not in Australian dollars"),
        ({"due": None}, "No usable invoice date"),
    ],
)
def test_each_doubt_sends_a_due_invoice_to_check_first(changes, reason):
    placement = place(**changes)
    assert placement.block == "check_first"
    assert placement.reasons == (reason,)


def test_medium_is_recommended_and_keeps_its_band():
    placement = place(band="medium", score=65)
    assert (placement.block, placement.band, placement.reasons) == ("recommended", "Medium", ())


def test_disputed_beats_owner_evidenced():
    assert place(owner_evidenced=True).block == "awaiting_bank"
    assert place(owner_evidenced=True).reasons == ("You say paid; bank not confirmed",)
    assert place(owner_evidenced=True, disputed=True).block == "check_first"
    assert place(owner_evidenced=True, review_state="disputed").block == "check_first"


def test_doubtful_invoice_that_is_not_due_waits_and_says_why():
    placement = place(due=date(2027, 3, 4), band="Low")
    assert placement.block == "not_due"
    assert placement.reasons == ("Not due this run", "Low confidence")


def expected_block(case):
    """Reference model: the rules of the Plan's first diagram, as one list."""
    disputed = case["disputed"] or case["review_state"] == "disputed"
    doubtful = (
        disputed
        or case["band"] not in ("High", "Medium")
        or case["review_state"] in ("unconfirmed", "duplicate-suspected")
        or case["duplicate"]
        or case["currency"] != "AUD"
        or case["due"] is None
    )
    rules = [
        (case["outstanding_cents"] <= 0, "omitted"),
        (case["owner_evidenced"] and not disputed, "awaiting_bank"),
        (case["due"] is not None and case["due"] > WINDOW, "not_due"),
        (doubtful, "check_first"),
        (True, "recommended"),
    ]
    return next(block for matches, block in rules if matches)


def test_every_combination_matches_the_reference_model():
    choices = {
        "outstanding_cents": [-1, 0, 1],
        "due": [None, date(2027, 1, 31), WINDOW, date(2027, 3, 4)],
        "band": ["High", "Medium", "Low", None],
        "currency": ["AUD", "NZD"],
        "review_state": ["unreviewed", "unconfirmed", "duplicate-suspected", "disputed"],
        "owner_evidenced": [False, True],
        "disputed": [False, True],
        "duplicate": [False, True],
    }
    seen = set()
    for values in product(*choices.values()):
        case = dict(zip(choices, values, strict=True))
        block = place(**case).block
        assert block == expected_block(case), case
        seen.add(block)
    assert seen == {"omitted", "awaiting_bank", "not_due", "check_first", "recommended"}
