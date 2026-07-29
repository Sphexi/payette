# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Concrete bank profiles for the CPA-005 generator.

Every major Canadian bank accepts a Payments Canada Standard 005 file but applies
its own *field edits*. A :class:`~payette.output.eft.interface.BankProfile`
captures exactly those edits; the generic Standard-005 profile
(:data:`~payette.output.eft.interface.GENERIC_PROFILE`) is the vendor-neutral
baseline. This module holds the bank profiles whose edits are backed by a cited
specification — **no bank's field edits are invented**.

Currently bundled:

* **TD** — from TD's *Electronic Funds Transfer Customer Guide*, "EFT 1464 Byte
  File Layout — Credits & Debits".

Adding another bank (RBC, CIBC, BMO, Desjardins, ...) is a matter of transcribing
its published spec into a profile here and validating the bytes against it — the
generator itself does not change.
"""

from __future__ import annotations

from payette.output.eft.interface import BankProfile

# TD Canada Trust, 1464-byte layout. Field 6 (destination data centre) selects
# where TD prints reports; TD's file-reject list requires a valid centre and
# cites Toronto (00420) as an example. The other documented centres are
# Vancouver 00400, Montreal 00410, Halifax 00430, Winnipeg 00470, Calgary 00490.
# The return (charge-back) path must be a TD account (institution 004); the
# transit and account fall back to the originator's own TD settlement account.
TD_PROFILE = BankProfile(
    key="cpa005-td",
    display_name="CPA-005 — TD Canada Trust (1464-byte)",
    transaction_type="200",  # CPA code 200 = payroll/direct deposit
    destination_data_centre="00420",  # Toronto (TD guide, field 6)
    return_institution="004",  # TD; transit/account inherit the settlement account
)
