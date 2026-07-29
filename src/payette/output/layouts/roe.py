# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Service Canada Record of Employment (ROE) layout constants.

Plain-data description of the official **Record of Employment / Relevé d'emploi**
form: each numbered block, its bilingual (English/French) caption, and — where a
block maps directly to a single value — the :class:`~payette.models.roe.RoeData`
field the facsimile (:func:`payette.output.roe.render_roe_sheet`) fills it from.
No amounts, no tax logic; the values come from the validated
:class:`~payette.models.roe.RoeData`. Nothing here imports reportlab — the
drawing primitives live in :mod:`payette.output.facsimile`.

Sources: Service Canada's **Record of Employment** form and the guide
*How to complete the Record of Employment (ROE) form* (block numbers and the
prescribed bilingual block captions). Blocks 2 (amended-serial), 7 (postal code),
and 19 (paid-to-representative) are not modelled in v1 :class:`RoeData` and so are
not laid out here. The block-15C per-pay-period grid is drawn as a table by the
renderer; its column headings live in :data:`PAY_PERIOD_COLUMNS`.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Block:
    """One printed ROE block: its number, bilingual caption, and data source.

    Attributes:
        number: The block number as printed on the form (e.g. ``"10"``, ``"15A"``,
            ``"17C"``).
        label_en: The prescribed English caption.
        label_fr: The prescribed French caption (``""`` to omit).
        field: The :class:`~payette.models.roe.RoeData` attribute the renderer
            reads for this block, or ``None`` for a block the renderer fills from
            several fields (e.g. the employee name assembled from first/middle/
            last, or the block-15C table drawn from ``pay_periods``).
    """

    number: str
    label_en: str
    label_fr: str
    field: str | None = None


# ── Issuer / employer identity ────────────────────────────────────────────────
BLOCK_1_SERIAL = Block("1", "Serial number", "Numéro de série", "serial_number")
BLOCK_3_PAYROLL_REFERENCE = Block(
    "3",
    "Employer's payroll reference number",
    "Numéro de référence de la paie de l'employeur",
    "payroll_reference",
)
BLOCK_4_EMPLOYER = Block(
    "4", "Employer's name and address", "Nom et adresse de l'employeur", "employer_name"
)
BLOCK_5_CRA_ACCOUNT = Block(
    "5",
    "Employer's CRA payroll account number",
    "Numéro de compte de retenues de l'employeur (ARC)",
    "payroll_account",
)
BLOCK_6_PAY_PERIOD_TYPE = Block(
    "6", "Pay period type", "Genre de période de paie", "pay_period_type"
)

# ── Employee identity ─────────────────────────────────────────────────────────
BLOCK_8_SIN = Block("8", "Social Insurance Number", "Numéro d'assurance sociale", "employee_sin")
# Block 9 is assembled from the name fields plus the address; no single field.
BLOCK_9_EMPLOYEE = Block("9", "Employee's name and address", "Nom et adresse de l'employé(e)", None)

# ── Employment period ─────────────────────────────────────────────────────────
BLOCK_10_FIRST_DAY = Block("10", "First day worked", "Premier jour de travail", "first_day_worked")
BLOCK_11_LAST_DAY_PAID = Block(
    "11", "Last day for which paid", "Dernier jour payé", "last_day_paid"
)
BLOCK_12_FINAL_PERIOD_END = Block(
    "12",
    "Final pay period ending date",
    "Date de fin de la dernière période de paie",
    "final_pay_period_end",
)
BLOCK_13_OCCUPATION = Block("13", "Occupation", "Profession", "occupation")
BLOCK_14_EXPECTED_RECALL = Block(
    "14", "Expected date of recall", "Date prévue de rappel", "expected_recall_date"
)

# ── Insurable hours / earnings (block 15) ─────────────────────────────────────
BLOCK_15A_TOTAL_HOURS = Block(
    "15A", "Total insurable hours", "Total des heures assurables", "total_insurable_hours"
)
BLOCK_15B_TOTAL_EARNINGS = Block(
    "15B",
    "Total insurable earnings",
    "Total de la rémunération assurable",
    "total_insurable_earnings",
)
# Block 15C is a per-pay-period grid (drawn as a table from ``pay_periods``).
BLOCK_15C_EARNINGS_BY_PERIOD = Block(
    "15C",
    "Insurable earnings by pay period",
    "Rémunération assurable par période de paie",
    "pay_periods",
)

# Bilingual column headings for the block-15C table (drawn by the renderer).
PAY_PERIOD_COLUMNS: tuple[tuple[str, str], ...] = (
    ("Pay period", "Période de paie"),
    ("Period ending", "Date de fin"),
    ("Insurable earnings", "Rémunération assurable"),
    ("Insurable hours", "Heures assurables"),
)

# ── Reason, separation monies, comments (blocks 16-18) ────────────────────────
BLOCK_16_REASON = Block(
    "16", "Reason for issuing this ROE", "Raison de l'émission de ce RE", "reason_code"
)
BLOCK_17A_VACATION_PAY = Block("17A", "Vacation pay", "Paye de vacances", "vacation_pay")
BLOCK_17B_STAT_HOLIDAY_PAY = Block(
    "17B", "Statutory holiday pay", "Indemnité de jours fériés", "stat_holiday_pay"
)
BLOCK_17C_OTHER_MONIES = Block("17C", "Other monies", "Autres sommes", "other_monies")
BLOCK_18_COMMENTS = Block("18", "Comments", "Observations", "comment")

# ── Certification (blocks 20-22) ──────────────────────────────────────────────
BLOCK_20_LANGUAGE = Block(
    "20", "Communication preference (language)", "Langue de communication", "language"
)
BLOCK_21_ISSUER_PHONE = Block("21", "Telephone number", "Numéro de téléphone", "issuer_phone")
BLOCK_22_ISSUER_NAME = Block("22", "Name of issuer", "Nom de l'émetteur", "issuer_name")
