# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The CPA-005 (Payments Canada Standard 005) 1464-byte EFT generator.

Serialises an :class:`~payette.output.eft.interface.EftFileData` into the
1464-byte fixed-width AFT credit file every major Canadian bank accepts for batch
direct deposit. The layout below is taken field-for-field from an authoritative
bank specification of the format — TD's *Electronic Funds Transfer Customer
Guide*, "EFT 1464 Byte File Layout — Credits & Debits" — which matches the
vendor-neutral Payments Canada Standard 005. **No field is invented**: each
position, width, and pad rule is cited to that layout.

Structure (every record is exactly 1464 characters):

* **A — Header record.** Record type, record count ``000000001``, originator ID,
  file-creation number, creation date (Julian ``YYYDDD``), destination data
  centre, then space filler.
* **C — Credit records.** A 24-character control leader followed by up to **six**
  240-character payment segments (positions 25-264, 265-504, ..., 1225-1464).
  Unused segments are space-filled. Each segment carries the CPA transaction
  code, amount (cents, implied 2 decimals), due date, the payee's routing and
  account, the originator's short/long name, the payee name, the originator ID, a
  reference, and the return (charge-back) routing/account.
* **Z — Trailer record.** Record type, count, originator ID/file-creation number,
  then the total value and count of debit and credit payments (the credit totals
  must reconcile with the segments — TD file-reject reason 20).

Field types follow the standard's rule (TD guide, "Field Types"): **N** numeric
is right-justified, zero-filled; **A/AN** text is left-justified, space-filled.
The *bank-specific* edits — destination data centre, return path, transaction
code, line terminator — live on the :class:`BankProfile`, so a concrete bank
(e.g. the bundled TD profile) or TD's older 80-byte layout is a drop-in, not a
rewrite. Banking details appear only in the file, never in a log.
"""

from __future__ import annotations

import unicodedata
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from payette.output.eft.interface import (
    GENERIC_PROFILE,
    BankProfile,
    EftEntry,
    EftFileData,
)

# Record geometry (TD guide, "File Information": record length 1,464; six
# payments per detail record, each a 240-character segment after the 24-char
# control leader). 24 + 6 * 240 == 1464.
RECORD_LENGTH = 1464
LEADER_LENGTH = 24
SEGMENT_LENGTH = 240
SEGMENTS_PER_RECORD = 6

_CENT = Decimal("0.01")


def _ascii(text: str) -> str:
    """Fold ``text`` to plain ASCII for a fixed-width bank field.

    Standard 005 files are ASCII. Accented Latin characters (e.g. ``é``) are
    decomposed and their marks dropped (``é`` → ``e``); any remaining
    non-ASCII character becomes a space. This never raises, so a stray accent in
    a name cannot abort a payroll file.
    """
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return "".join(ch if ch.isascii() and ch.isprintable() else " " for ch in stripped)


def _alpha(value: str, width: int) -> str:
    """Left-justify, space-fill (and ASCII-fold) an A/AN field to ``width``.

    Overlong text is truncated to the field width — the standard practice for a
    fixed-width name field (TD guide: "shortened into a field length of N").
    """
    return _ascii(value)[:width].ljust(width)


def _num(value: int, width: int) -> str:
    """Right-justify, zero-fill a numeric field to ``width``.

    Raises:
        ValueError: If ``value`` is negative or has more than ``width`` digits
            (an overflow must fail loudly, never silently truncate a money or
            control value).
    """
    if value < 0:
        raise ValueError("Numeric EFT field cannot be negative")
    text = str(value)
    if len(text) > width:
        raise ValueError(f"Numeric EFT field overflows its {width}-digit width")
    return text.zfill(width)


def _digits(value: str, width: int) -> str:
    """Right-justify, zero-fill an already-numeric string field to ``width``.

    Args:
        value: A string of digits (validated upstream).
        width: The field width.

    Raises:
        ValueError: If ``value`` is longer than ``width``.
    """
    if len(value) > width:
        raise ValueError(f"Numeric EFT field overflows its {width}-digit width")
    return value.zfill(width)


def _cents(amount: Decimal) -> int:
    """Return ``amount`` as a whole number of cents (implied 2 decimals).

    The amount is quantised to the cent with CRA's ``ROUND_HALF_UP`` rounding
    before scaling, so the on-file integer matches every other rounded figure.
    """
    return int(amount.quantize(_CENT, rounding=ROUND_HALF_UP) * 100)


def _julian(day: date) -> str:
    """Format a date in the CPA 6-digit Julian form ``YYYDDD``.

    ``YYY`` is a leading zero plus the two-digit year; ``DDD`` is the
    zero-padded day of the year (TD guide, field 5: 1999-01-31 → ``099031``,
    2000-01-31 → ``000031``, so 2026 → ``026`` + day-of-year).
    """
    return f"0{day.year % 100:02d}{day.timetuple().tm_yday:03d}"


def _routing(institution: str, transit: str) -> str:
    """Build the 9-digit routing field: ``0`` + institution(3) + transit(5).

    TD guide, field 7: "The first digit is a constant zero, the next 3 digits
    are the institution number, and the last 5 digits are the branch transit
    number" (example ``000410202``).
    """
    return "0" + _digits(institution, 3) + _digits(transit, 5)


class Cpa005Generator:
    """Standard-005 1464-byte credit-file generator, parameterised by a profile.

    The default profile (:data:`~payette.output.eft.interface.GENERIC_PROFILE`)
    is the vendor-neutral Standard 005; a bank profile (e.g. the bundled TD
    profile) overrides only the fields that bank edits. The generator is **pure**:
    it reads no database and drives no Qt.

    Attributes:
        format_key: Registry key of this generator/profile (from the profile).
        display_name: Human-readable name (from the profile).
        file_extension: Suffix for the save dialog's default file name.
    """

    file_extension = ".txt"

    def __init__(self, profile: BankProfile | None = None) -> None:
        """Bind a bank profile (defaults to the generic Standard-005 profile)."""
        self.profile = profile or GENERIC_PROFILE
        self.format_key = self.profile.key
        self.display_name = self.profile.display_name

    def generate(self, data: EftFileData, out_path: Path | str) -> Path:
        """Write ``data`` as a CPA-005 file and return the written path.

        Args:
            data: The assembled file inputs (originator, settlement, entries).
            out_path: Destination path (parent directory must exist).

        Returns:
            The written path.

        Raises:
            ValueError: If the file has no entries (a Standard-005 file requires
                at least one payment record).
        """
        if not data.entries:
            raise ValueError("An EFT file needs at least one credit entry")

        records: list[str] = [self._header(data)]
        count = 1
        for chunk in _chunked(data.entries, SEGMENTS_PER_RECORD):
            count += 1
            records.append(self._credit_record(data, chunk, count))
        count += 1
        records.append(self._trailer(data, count))

        for record in records:  # invariant: every record is exactly 1464 chars
            if len(record) != RECORD_LENGTH:  # pragma: no cover - guarded by construction
                raise ValueError(f"CPA-005 record is {len(record)} chars, expected {RECORD_LENGTH}")

        terminator = self.profile.line_terminator
        content = "".join(record + terminator for record in records)
        target = Path(out_path)
        target.write_bytes(content.encode("ascii"))
        return target

    def _header(self, data: EftFileData) -> str:
        """Build the A (header) record — TD guide, "Record Type: A"."""
        centre = self.profile.destination_data_centre
        header = (
            "A"  # field 1: record type
            + _num(1, 9)  # field 2: record count — always 000000001
            + _alpha(data.originator_id.upper(), 10)  # field 3: originator ID (AN)
            + _num(data.file_creation_number, 4)  # field 4: file creation number
            + _julian(data.creation_date)  # field 5: creation date (Julian)
            + _digits(centre, 5)  # field 6: destination data centre
        )
        return header.ljust(RECORD_LENGTH)  # field 7: filler (spaces)

    def _credit_record(self, data: EftFileData, entries: list[EftEntry], count: int) -> str:
        """Build one C (credit) record holding up to six payment segments."""
        leader = (
            "C"  # field 1: record type
            + _num(count, 9)  # field 2: record count (increments from 000000002)
            + _alpha(data.originator_id.upper(), 10)  # field 3a: originator ID
            + _num(data.file_creation_number, 4)  # field 3b: file creation number
        )
        segments = "".join(self._segment(data, entry) for entry in entries)
        # Pad the remaining unused payment segments with spaces (TD guide note 2).
        return (leader + segments).ljust(RECORD_LENGTH)

    def _segment(self, data: EftFileData, entry: EftEntry) -> str:
        """Build one 240-character payment segment — TD guide, "Payment #1"."""
        profile = self.profile
        return_inst = profile.return_institution or data.settlement_institution
        return_transit = profile.return_transit or data.settlement_transit
        return_account = profile.return_account or data.settlement_account

        segment = (
            _digits(profile.transaction_type, 3)  # 4: CPA transaction code
            + _num(_cents(entry.amount), 10)  # 5: amount (cents, implied 2 dp)
            + _julian(data.due_date)  # 6: due date (Julian)
            + _routing(entry.institution, entry.transit)  # 7: payee routing (9)
            + _alpha(entry.account, 12)  # 8: payee account (AN)
            + _num(0, 22)  # 9: reserved (zeroes)
            + _num(0, 3)  # 10: reserved (zeroes)
            + _alpha(data.originator_short_name, 15)  # 11: originator short name
            + _alpha(entry.payee_name, 30)  # 12: payee name
            + _alpha(data.originator_long_name, 30)  # 13: originator long name
            + _alpha(data.originator_id.upper(), 10)  # 14: originator ID
            + _alpha(entry.reference, 19)  # 15: originator reference number
            + _routing(return_inst, return_transit)  # 16: return routing (9)
            + _alpha(return_account, 12)  # 17: return account (AN)
            + _alpha("", 15)  # 18: originator sundry info (spaces)
            + _alpha("", 22)  # 19: reserved (spaces)
            + _alpha("", 2)  # 20: reserved (spaces)
            + _num(0, 11)  # 21: reserved (zeroes)
        )
        if len(segment) != SEGMENT_LENGTH:  # pragma: no cover - guarded by construction
            raise ValueError(f"CPA-005 segment is {len(segment)} chars, expected {SEGMENT_LENGTH}")
        return segment

    def _trailer(self, data: EftFileData, count: int) -> str:
        """Build the Z (trailer) record — TD guide, "Record Type: Z"."""
        credit_cents = sum(_cents(entry.amount) for entry in data.entries)
        trailer = (
            "Z"  # field 1: record type
            + _num(count, 9)  # field 2: record count
            + _alpha(data.originator_id.upper(), 10)  # field 3: originator ID
            + _num(data.file_creation_number, 4)  # field 4: file creation number
            + _num(0, 14)  # field 5: total debit value (none — payroll is credit)
            + _num(0, 8)  # field 6: total debit count
            + _num(credit_cents, 14)  # field 7: total credit value (reconciles)
            + _num(len(data.entries), 8)  # field 8: total credit count
        )
        return trailer.ljust(RECORD_LENGTH)  # field 9: filler (spaces)


def _chunked(items: list[EftEntry], size: int) -> list[list[EftEntry]]:
    """Split ``items`` into consecutive chunks of at most ``size`` (segments/record)."""
    return [items[i : i + size] for i in range(0, len(items), size)]
