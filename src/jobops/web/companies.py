"""How a company looks: the square with its first letter, on the list and the tracker."""

from __future__ import annotations

from zlib import crc32

#: Colours for the letter of a company, ``.tone-0`` and on in app.css.
COMPANY_TONES = 8


def company_tone(company: str) -> int:
    """The same colour for a company every time, whatever else is in the list."""
    return crc32(company.strip().casefold().encode()) % COMPANY_TONES
