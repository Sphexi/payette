# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Payette — single-tenant, self-hosted Canadian payroll application.

Runs payroll per pay period for one employer entity, calculates statutory
deductions using the CRA's T4127 formulas, tracks year-to-date figures, and
generates paystubs, remittance figures, T4/ROE artifacts, and payment files.
"""

from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version

#: Single source of truth for the application version. Read from the installed
#: package metadata (which hatchling populates from ``pyproject.toml``) so there
#: is never a hand-copied literal to drift. Falls back to a sentinel only when
#: the package is not installed (e.g. running straight from a source checkout
#: that was never ``pip install``-ed).
try:
    __version__ = _pkg_version("payette")
except PackageNotFoundError:  # pragma: no cover - source-checkout fallback
    __version__ = "0.0.0+unknown"
