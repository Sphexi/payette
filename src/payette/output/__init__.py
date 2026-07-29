# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Output generation: paystubs, cheque register, EFT files, T4 slips/XML, and ROE.

Includes the paystub PDF (:mod:`payette.output.paystub`), the cheque
register and optional printable cheque (:mod:`payette.output.cheque`), the
amount-in-words helper (:mod:`payette.output.amount_words`), and the
CPA-005 EFT credit file behind a pluggable per-bank interface
(:mod:`payette.output.eft`). These renderers/generators are **pure** (no
database, no Qt): :mod:`payette.services.output_service` assembles their inputs
from the database. T4/XML and ROE round out the rest of this package.
"""

from __future__ import annotations

from payette.output.amount_words import amount_to_words, dollars_in_words
from payette.output.cheque import (
    ChequeEntry,
    ChequeLayout,
    ChequeRegisterData,
    render_cheque_register,
    render_cheques,
)
from payette.output.eft import (
    BankProfile,
    Cpa005Generator,
    EftEntry,
    EftFileData,
    PaymentFileGenerator,
    available_formats,
    get_generator,
    register_generator,
)
from payette.output.paystub import PayFigures, PaystubData, render_paystub_set
from payette.output.roe import render_roe_sheet
from payette.output.roe_xml import (
    RoeXmlError,
    build_roe_xml,
    render_roe_xml,
    roe_xml_string,
)

__all__ = [
    "BankProfile",
    "ChequeEntry",
    "ChequeLayout",
    "ChequeRegisterData",
    "Cpa005Generator",
    "EftEntry",
    "EftFileData",
    "PayFigures",
    "PaymentFileGenerator",
    "PaystubData",
    "RoeXmlError",
    "amount_to_words",
    "available_formats",
    "build_roe_xml",
    "dollars_in_words",
    "get_generator",
    "register_generator",
    "render_cheque_register",
    "render_cheques",
    "render_paystub_set",
    "render_roe_sheet",
    "render_roe_xml",
    "roe_xml_string",
]
