# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Calculation engine boundary and CRA-data edition versioning.

No module outside this package may import the vendored engine implementation
directly. The application calls the synchronous boundary in
:mod:`payette.engine.interface` — :func:`~payette.engine.interface.calculate`
with :class:`~payette.engine.interface.DeductionRequest` /
:class:`~payette.engine.interface.DeductionResponse` — and never touches the
vendored calculator in :mod:`payette.engine.vendor`.

The edition-versioning layer (``editions``) records and resolves the CRA
rate-data editions each pay run pins. The downloader (``downloader``)
fetches an edition's CSVs and registers it via that layer.
"""

from __future__ import annotations

from payette.engine.downloader import (
    CRA_CSV_MANIFEST,
    MANIFEST_POPULATED,
    DownloaderError,
    DownloadFailedError,
    EditionAlreadyExistsError,
    EmptyManifestError,
    ManifestEntry,
    download_edition,
)
from payette.engine.editions import (
    DuplicateEditionError,
    Edition,
    EditionError,
    NoEditionError,
    clear_edition_cache,
    get_edition,
    list_editions,
    register_edition,
    resolve,
)
from payette.engine.employer_side import (
    EmployerContribution,
    employer_contribution,
)
from payette.engine.interface import (
    QUEBEC,
    SUPPORTED_PAY_PERIODS,
    SUPPORTED_PROVINCES,
    AnnualMaximums,
    DeductionRequest,
    DeductionResponse,
    EditionDataMissingError,
    EngineError,
    MissingAnnualMaximumsError,
    UnsupportedProvinceError,
    annual_maximums,
    calculate,
    clear_cra_cache,
    employer_ei_multiplier,
    quebec_employer_qpip,
)

__all__ = [
    "CRA_CSV_MANIFEST",
    "MANIFEST_POPULATED",
    "QUEBEC",
    "SUPPORTED_PAY_PERIODS",
    "SUPPORTED_PROVINCES",
    "AnnualMaximums",
    "DeductionRequest",
    "DeductionResponse",
    "DownloadFailedError",
    "DownloaderError",
    "DuplicateEditionError",
    "Edition",
    "EditionAlreadyExistsError",
    "EditionDataMissingError",
    "EditionError",
    "EmployerContribution",
    "EmptyManifestError",
    "EngineError",
    "ManifestEntry",
    "MissingAnnualMaximumsError",
    "NoEditionError",
    "UnsupportedProvinceError",
    "annual_maximums",
    "calculate",
    "clear_cra_cache",
    "clear_edition_cache",
    "download_edition",
    "employer_contribution",
    "employer_ei_multiplier",
    "get_edition",
    "list_editions",
    "quebec_employer_qpip",
    "register_edition",
    "resolve",
]
