# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Payment-file interface and CPA-005 EFT generator (pluggable per bank spec).

The public surface of the EFT layer:

* the shared value objects and pluggable interface (:mod:`.interface`),
* the Standard-005 1464-byte generator (:mod:`.cpa005`), and
* concrete, spec-backed bank profiles (:mod:`.profiles`).

Registering the generators here (rather than in :mod:`.interface`) keeps the
interface module free of any dependency on the generators, avoiding an import
cycle. The generic Standard-005 generator is registered under ``"cpa005"`` (the
default ``app_settings.default_bank_format``); the TD profile is registered under
``"cpa005-td"``. A bank-specific variant — or TD's 80-byte layout — is added by
registering another generator, without touching the callers.
"""

from __future__ import annotations

from payette.output.eft.cpa005 import Cpa005Generator
from payette.output.eft.interface import (
    GENERIC_PROFILE,
    BankProfile,
    EftEntry,
    EftFileData,
    PaymentFileGenerator,
    available_formats,
    get_generator,
    register_generator,
)
from payette.output.eft.profiles import TD_PROFILE

# Register the built-in generators. The generic Standard-005 generator is the
# default (``app_settings.default_bank_format == "cpa005"``); TD is the first
# concrete bank profile.
register_generator(Cpa005Generator(GENERIC_PROFILE))
register_generator(Cpa005Generator(TD_PROFILE))

__all__ = [
    "GENERIC_PROFILE",
    "TD_PROFILE",
    "BankProfile",
    "Cpa005Generator",
    "EftEntry",
    "EftFileData",
    "PaymentFileGenerator",
    "available_formats",
    "get_generator",
    "register_generator",
]
