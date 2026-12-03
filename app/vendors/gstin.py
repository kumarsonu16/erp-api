import re

_GSTIN = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")
_PAN = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
VALID_STATE_CODES = {f"{i:02d}" for i in range(1, 39)} | {"97"}


def normalise_gstin(s: str | None) -> str | None:
    if s is None:
        return None
    s = s.strip().upper()
    return s or None


def is_valid_gstin(s: str) -> bool:
    return bool(_GSTIN.match(s)) and s[:2] in VALID_STATE_CODES


def pan_from_gstin(gstin: str) -> str:
    return gstin[2:12]


def is_valid_pan(s: str) -> bool:
    return bool(_PAN.match(s))
