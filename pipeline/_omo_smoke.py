"""Pure helper for the isolated OmO smoke test."""


def double(value: int) -> int:
    return value * 2


def smoke_token(s: str) -> str:
    """Return s stripped of surrounding whitespace and upper-cased."""
    return s.strip().upper()
