# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Pydantic v2 domain models for Payette.

The typed, validated representations of the core persisted entities — the single
:class:`~payette.models.employer.Employer` profile, each
:class:`~payette.models.employee.Employee`, and the operator's
:class:`~payette.models.settings.AppSettings` — plus the shared field validators
in :mod:`payette.models.validators`. Persistence for these models lives in the
:mod:`payette.services` layer.
"""

from __future__ import annotations

from payette.models.employee import Employee
from payette.models.employer import Employer
from payette.models.pay_schedule import PaySchedule
from payette.models.payrun import LineInput, PayLine, PayRun
from payette.models.remittance import REMITTANCE_STATUSES, Remittance
from payette.models.roe import (
    ROE_MAX_PAY_PERIODS,
    ROE_PAY_PERIOD_TYPES,
    ROE_REASON_CODES,
    RoeData,
    RoePayPeriod,
)
from payette.models.rq_remittance import RQ_REMITTANCE_STATUSES, RqRemittance
from payette.models.settings import AppSettings
from payette.models.t4 import T4_SLIP_BOX_FIELDS, T4Slip, T4Summary

__all__ = [
    "REMITTANCE_STATUSES",
    "ROE_MAX_PAY_PERIODS",
    "ROE_PAY_PERIOD_TYPES",
    "ROE_REASON_CODES",
    "RQ_REMITTANCE_STATUSES",
    "T4_SLIP_BOX_FIELDS",
    "AppSettings",
    "Employee",
    "Employer",
    "LineInput",
    "PayLine",
    "PayRun",
    "PaySchedule",
    "Remittance",
    "RoeData",
    "RoePayPeriod",
    "RqRemittance",
    "T4Slip",
    "T4Summary",
]
