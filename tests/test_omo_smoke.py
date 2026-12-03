import pytest

from pipeline._omo_smoke import double, smoke_token


@pytest.mark.parametrize(("value", "expected"), [(3, 6), (0, 0), (-4, -8)])
def test_double(value: int, expected: int) -> None:
    assert double(value) == expected


def test_smoke_token() -> None:
    assert smoke_token("") == ""
    assert smoke_token(" \t\n") == ""
    assert smoke_token("  smoke  ") == "SMOKE"
