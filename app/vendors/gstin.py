import re

_GSTIN = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")
_PAN = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
_WS = re.compile(r"\s+")
VALID_STATE_CODES = {f"{i:02d}" for i in range(1, 39)} | {"97"}


def _norm(s: str | None) -> str | None:
    """Upper-case with every whitespace character removed; None when blank."""
    if s is None:
        return None
    return _WS.sub("", s).upper() or None


def normalise_gstin(s: str | None) -> str | None:
    return _norm(s)


def normalise_pan(s: str | None) -> str | None:
    return _norm(s)


def is_valid_gstin(s: str) -> bool:
    return bool(_GSTIN.match(s)) and s[:2] in VALID_STATE_CODES


def pan_from_gstin(gstin: str) -> str:
    return gstin[2:12]


def is_valid_pan(s: str) -> bool:
    return bool(_PAN.match(s))


def valid_pan_or_none(s: str | None) -> str | None:
    """The normalised PAN when it is well-formed, else None."""
    p = normalise_pan(s)
    return p if p and is_valid_pan(p) else None
