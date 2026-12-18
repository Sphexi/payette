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

STATUS_CONFIG = "Tax configuration"
STATUS_NO_CONFIG = "CSVs only (no tax configuration)"


@dataclass(frozen=True)
class EditionRow:
    """One installed edition and what data it has on disk."""

    label: str
    effective_start: date
    status: str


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
    status_for: Callable[[str], str],
) -> TaxEditionOverview:
    """Group ``editions`` by tax year and report the current/next-year gap and pending edition."""
    rows = [EditionRow(e.label, e.effective_start, status_for(e.label)) for e in editions]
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
    """Read the installed editions and their on-disk data into an overview."""
    data_dir = cra_data_dir if cra_data_dir is not None else get_settings().cra_data_dir

    def status_for(label: str) -> str:
        has_config = (data_dir / label / TAX_CONFIG_FILENAME).is_file()
        return STATUS_CONFIG if has_config else STATUS_NO_CONFIG

    return build_tax_edition_overview(list_editions(db_path=db_path), today, status_for=status_for)
