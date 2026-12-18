# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Installed tax editions grouped by tax year, with the coverage gap and pending edition."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from payette.config import get_settings
from payette.engine.editions import Edition, list_editions
from payette.engine.tax_config import TAX_CONFIG_FILENAME
from payette.services.tax_config_service import edition_signature_status_for_label

TRUST_VERIFIED = "Verified"
TRUST_UNOFFICIAL = "Unofficial"
TRUST_NO_CONFIG = "No config (CSV only)"


@dataclass(frozen=True)
class EditionRow:
    """One installed edition and how far its config is trusted."""

    label: str
    effective_start: date
    trust: str


@dataclass(frozen=True)
class TaxYearGroup:
    """The editions installed for one tax year, or the gap when there are none."""

    tax_year: int
    editions: tuple[EditionRow, ...]
    gap_message: str | None


@dataclass(frozen=True)
class TaxEditionOverview:
    """Editions grouped by tax year plus the next edition not yet in effect."""

    groups: tuple[TaxYearGroup, ...]
    pending: EditionRow | None


def build_tax_edition_overview(
    editions: list[Edition],
    today: date,
    *,
    trust_for: Callable[[str], str],
) -> TaxEditionOverview:
    """Group ``editions`` by tax year and report the current/next-year gap and pending edition."""
    rows = [EditionRow(e.label, e.effective_start, trust_for(e.label)) for e in editions]
    by_year: dict[int, list[EditionRow]] = {}
    for row in rows:
        by_year.setdefault(row.effective_start.year, []).append(row)
    # Current and next year always get a row so a missing year is visible.
    years = sorted({*by_year, today.year, today.year + 1})
    groups = tuple(
        TaxYearGroup(
            tax_year=year,
            editions=tuple(sorted(by_year.get(year, ()), key=lambda r: r.effective_start)),
            gap_message=(
                f"{year}: not installed — required for pay dates from {year}-01-01"
                if year not in by_year and year in (today.year, today.year + 1)
                else None
            ),
        )
        for year in years
    )
    upcoming = [r for r in rows if r.effective_start > today]
    pending = min(upcoming, key=lambda r: r.effective_start) if upcoming else None
    return TaxEditionOverview(groups=groups, pending=pending)


def get_tax_edition_overview(
    today: date,
    *,
    cra_data_dir: Path | None = None,
    db_path: Path | str | None = None,
) -> TaxEditionOverview:
    """Read the installed editions and their on-disk trust state into an overview."""
    data_dir = cra_data_dir if cra_data_dir is not None else get_settings().cra_data_dir

    def trust_for(label: str) -> str:
        if not (data_dir / label / TAX_CONFIG_FILENAME).is_file():
            return TRUST_NO_CONFIG
        status = edition_signature_status_for_label(label, cra_data_dir=data_dir)
        return TRUST_VERIFIED if status == "verified" else TRUST_UNOFFICIAL

    return build_tax_edition_overview(list_editions(db_path=db_path), today, trust_for=trust_for)
