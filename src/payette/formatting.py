# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Canonical app-wide formatting and value-coercion helpers (D4/D5).

Small, pure helpers that were previously re-declared verbatim across the output
and service layers. Consolidating them here keeps a single source of truth for:

* reading a stored TEXT money value back into a :class:`~decimal.Decimal`
  (:func:`decimal_from_text` — never via ``float``);
* the on-screen/PDF money string (:func:`money`);
* the ``NNN NNN NNN`` SIN presentation used on the artifacts a SIN legitimately
  appears on — the T4/ROE (:func:`format_sin`); and
* an employee/employer postal address formatted into display lines
  (:func:`address_lines` / :func:`employee_address_lines`).

Every helper is deliberately dependency-light: only the standard library is
imported at runtime, so this module sits at the bottom of the import graph and
any layer may import it without risking a cycle. The :class:`Employee` reference
in :func:`employee_address_lines` is a typing-only import for the same reason.

These are **display/parse** helpers only — they perform no rounding or monetary
arithmetic (that stays in the engine/service money paths), and they never log the
values they format — SIN/address are surfaced only on the specific
artifacts they belong on.
"""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from payette.models.employee import Employee


def decimal_from_text(value: object) -> Decimal:
    """Coerce a stored money TEXT value into a :class:`~decimal.Decimal`.

    The canonical "read TEXT money from the database" conversion. SQLite stores
    money as a canonical decimal string; this parses it straight through
    ``str`` so a :class:`float` never enters a money path.

    Args:
        value: The raw column value read from SQLite (a canonical decimal string,
            or any value whose ``str`` is a valid decimal literal).

    Returns:
        The value as a :class:`~decimal.Decimal`.
    """
    return Decimal(str(value))


def money(value: Decimal) -> str:
    """Format a monetary amount as a grouped two-decimal string (``1,234.56``).

    The presentation format shared by the paystub, cheque, ROE, T4 slip, and the
    display columns of the reporting views. It is a *display* helper: it does not
    round (the value is already CRA-rounded) and adds thousands separators.

    Args:
        value: The amount to format (already rounded to the intended precision).

    Returns:
        The amount as a grouped, fixed two-decimal string.
    """
    return f"{value:,.2f}"


#: Display labels for the supported pay-period frequencies (periods per year).
_PAY_FREQUENCY_LABELS: dict[int, str] = {
    52: "Weekly",
    26: "Biweekly",
    24: "Semi-monthly",
    12: "Monthly",
}


def pay_frequency_label(pay_period: int) -> str:
    """Return the human label for a pay-period frequency (52/26/24/12).

    Args:
        pay_period: The number of pay periods per year.

    Returns:
        The display label (e.g. ``"Biweekly"``), or ``"<n>/year"`` for an
        unrecognized frequency so an unexpected value is shown, never hidden.
    """
    return _PAY_FREQUENCY_LABELS.get(pay_period, f"{pay_period}/year")


def format_sin(sin: str) -> str:
    """Format a nine-digit SIN as ``NNN NNN NNN`` for the T4/ROE artifacts.

    Non-digit characters are stripped; a value that is not exactly nine digits is
    returned unchanged so a malformed SIN is never silently reshaped. Used only on
    the artifacts a SIN legitimately appears on; this helper never logs.

    Args:
        sin: The raw SIN string (may contain spaces or dashes).

    Returns:
        The grouped ``NNN NNN NNN`` form, or the input unchanged when it is not
        exactly nine digits.
    """
    digits = "".join(ch for ch in sin if ch.isdigit())
    if len(digits) == 9:
        return f"{digits[0:3]} {digits[3:6]} {digits[6:9]}"
    return sin


def address_lines(
    *,
    line1: str | None,
    line2: str | None,
    city: str | None,
    province: str | None,
    postal_code: str | None,
    country: str | None,
) -> list[str]:
    """Format a postal address into display lines, omitting empty parts.

    The shared address formatter for the paystub and T4 slip (employer and
    employee blocks). ``city``/``province`` collapse onto one line with the postal
    code appended; ``country`` is shown only when it is present and not ``CA``.

    Args:
        line1: Street address line 1.
        line2: Street address line 2.
        city: City/municipality.
        province: Province/territory (any casing).
        postal_code: Postal code.
        country: Country code/name; a ``CA`` (any casing) is omitted.

    Returns:
        The non-empty display lines, in render order.
    """
    lines: list[str] = []
    if line1:
        lines.append(line1)
    if line2:
        lines.append(line2)
    city_line = ", ".join(part for part in (city, province) if part)
    if postal_code:
        city_line = f"{city_line}  {postal_code}".strip()
    if city_line:
        lines.append(city_line)
    if country and country.upper() != "CA":
        lines.append(country)
    return lines


def employee_address_lines(employee: Employee) -> list[str]:
    """Return an employee's postal address as display lines.

    Thin convenience wrapper over :func:`address_lines` for the paystub and T4
    slip employee blocks (identical output to the previously duplicated
    ``_employee_address`` helpers). Contains no PII beyond the address itself and
    never logs.

    Args:
        employee: The employee whose address to format.

    Returns:
        The employee's non-empty address display lines.
    """
    return address_lines(
        line1=employee.address_line1,
        line2=employee.address_line2,
        city=employee.city,
        province=employee.province,
        postal_code=employee.postal_code,
        country=employee.country,
    )
