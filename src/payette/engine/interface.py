# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Synchronous calculation boundary — the *only* deduction-calculation surface.

This module is the sole boundary through which the rest of the application
calls the calculation engine. The application calls exactly one
synchronous function here — :func:`calculate` — passing a Payette-owned
:class:`DeductionRequest` and the :class:`~payette.engine.editions.Edition` that
pins the CRA rate data to use, and receives a Payette-owned
:class:`DeductionResponse`. No module outside :mod:`payette.engine` imports the
vendored implementation (:mod:`payette.engine.vendor`); swapping that
implementation never changes a call site.

Design
------
* **Payette-owned request/response.** :class:`DeductionRequest` /
  :class:`DeductionResponse` are defined here in terms of stable primitives
  (a two-letter province code ``str`` and an integer pay-period), independent of
  the vendor's own Pydantic models and enums. :func:`calculate` translates to
  and from the vendored models internally, so the underlying engine
  implementation stays swappable.
* **Fully synchronous.** :func:`calculate` is a plain blocking function (no
  ``async``). Payroll math is fast and CPU-bound; it runs inline on the calling
  thread. (Only genuinely long tasks — the CRA download — use Qt workers.)
* **Edition-pinned data.** The CRA rate data for a run comes from the edition's
  own directory ``<cra_data_dir>/<edition.label>/``. Data is immutable per
  edition, so the parsed :class:`~...vendor...CraData` is cached per
  edition label; historical runs reproduce exactly.
* **Money is ``Decimal``.** Every monetary field in and out is
  :class:`decimal.Decimal`; the vendored core applies CRA rounding. No floats.

Quebec (``QC``) is a fully supported jurisdiction for this boundary. A QC request is
**never** routed through the vendored T4127 engine (which has no Quebec provincial
tax / QPP / QPIP): :func:`calculate` dispatches it to the Quebec engine
(:mod:`payette.engine.quebec`) and maps the result back into the
Payette-owned :class:`DeductionResponse`. Any province code outside
:data:`SUPPORTED_PROVINCES` is rejected before any vendored code runs.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from threading import Lock

from pydantic import BaseModel, ConfigDict, Field, field_validator

from payette.config import get_settings
from payette.engine.editions import Edition, on_edition_data_changed
from payette.engine.quebec.calculator import calculate_quebec
from payette.engine.quebec.params import QuebecTaxParams
from payette.engine.tax_config import TAX_CONFIG_FILENAME as _TAX_CONFIG_FILENAME
from payette.engine.tax_config import (
    FormulaConstants,
    ResidueUnavailableError,
    TaxConfig,
    default_formula_constants,
    default_quebec_params,
    formula_constants_from_config,
    quebec_params_from_config,
    residue_labels,
)
from payette.engine.tax_config import (
    cra_data_from_config as _cra_data_from_config,
)
from payette.engine.tax_config import (
    load_tax_config as _load_tax_config,
)
from payette.engine.vendor.payroll_calc.calculator import calculate as _vendor_calculate
from payette.engine.vendor.payroll_calc.config import PayPeriod as _VendorPayPeriod
from payette.engine.vendor.payroll_calc.config import Province as _VendorProvince
from payette.engine.vendor.payroll_calc.data.loader import load_cra_data as _load_cra_data
from payette.engine.vendor.payroll_calc.data.schema import CraData as _CraData
from payette.engine.vendor.payroll_calc.models import DeductionRequest as _VendorRequest
from payette.engine.vendor.payroll_calc.models import DeductionResponse as _VendorResponse
from payette.logging import get_logger

_logger = get_logger("payette.engine.interface")

# The jurisdictions the engine accepts. The first twelve are the non-Quebec
# provinces/territories the vendored T4127 engine computes; their two-letter codes
# match the vendored ``Province`` enum's values one-for-one. Quebec (``QC``) is
# accepted here (and by the province CHECK constraints and the employer
# validator) and is dispatched to the Quebec engine, never to the vendored
# T4127 core (see ``QUEBEC``/:func:`calculate`).
QUEBEC: str = "QC"

SUPPORTED_PROVINCES: tuple[str, ...] = (
    "AB",
    "BC",
    "MB",
    "NB",
    "NL",
    "NS",
    "NT",
    "NU",
    "ON",
    "PE",
    "SK",
    "YT",
    QUEBEC,
)

# The four standard pay-period frequencies (periods per year), matching the
# vendored ``PayPeriod`` enum. 52 weekly, 26 bi-weekly, 24 semi-monthly, 12 monthly.
SUPPORTED_PAY_PERIODS: tuple[int, ...] = (52, 26, 24, 12)


class EngineError(Exception):
    """Base class for calculation-boundary errors."""


class MissingAnnualMaximumsError(EngineError):
    """Raised when an edition's CRA data lacks the CPP/EI annual maximums.

    The parsed CRA data for the edition is present but does not carry the CPP
    (:class:`CppParams`) or EI (:class:`EiParams`) tables the year-end box 24/26
    caps need. Signals a corrupt or incomplete edition download rather than a
    caller error — never invent a maximum."""


class UnsupportedProvinceError(EngineError):
    """Raised for a province code the engine does not support."""


class EditionDataMissingError(EngineError):
    """Raised when an edition's CRA CSV data is not present on disk.

    The edition is registered (a ``cra_edition`` row exists) but its data
    directory ``<cra_data_dir>/<label>/`` is absent or incomplete, so the
    rate data cannot be loaded. The operator must (re-)download the edition.
    """


class DeductionRequest(BaseModel):
    """Inputs for one per-period payroll-deduction calculation (Payette-owned).

    All monetary fields are
    :class:`~decimal.Decimal`. Optional pensionable/insurable earnings default to
    ``gross_pay`` inside the engine when left ``None``. The model is frozen so a
    request cannot be mutated after construction.

    Attributes:
        province: Two-letter province/territory code; must be in
            :data:`SUPPORTED_PROVINCES`. ``QC`` is dispatched to the Quebec engine
            by :func:`calculate`, never to the T4127 core.
        pay_period: Pay-period frequency (periods per year); must be in
            :data:`SUPPORTED_PAY_PERIODS`.
        gross_pay: Gross remuneration for the pay period (``I``).
        federal_claim_code: Federal claim code 0-10 (TD1).
        provincial_claim_code: Provincial claim code 0-10 (TD1). **Not used for a QC
            employee** — Quebec has no claim-code system; supply
            :attr:`quebec_personal_amount` instead.
        pensionable_earnings: Pensionable earnings override (``PI``); defaults to
            ``gross_pay`` when ``None``.
        insurable_earnings: Insurable earnings override (``IE``); defaults to
            ``gross_pay`` when ``None``.
        rpp_contributions: Registered contribution reducing tax at source per
            period — the CRA factor ``F`` (RPP and/or group RRSP). ``F`` legitimately
            covers both, but only true **RPP** belongs in T4 box 20 (RC4120); the
            RRSP portion is tracked separately (``pay_line.group_rrsp``) so box 20
            excludes it. This field feeds ``F`` only; it does not decide box 20.
        union_dues: Union dues per period (``U1``).
        prescribed_zone: Annual prescribed-zone (northern) deduction (``HD``).
        annual_deductions: Other annual deductions authorised by CRA (``F1``).
        additional_tax: Additional tax to deduct per period (``L``).
        bonus: Non-periodic (bonus/retroactive) payment this period (``B``).
        ytd_cpp: Year-to-date CPP contributions already withheld (``D``).
        ytd_cpp2: Year-to-date CPP2 contributions already withheld (``D2``).
        ytd_ei: Year-to-date EI premiums already withheld (``D1``).
        ytd_pensionable: Year-to-date pensionable earnings (``PIYTD``).
        on_dependants_children: (Ontario only) Number of dependent children under 19
            for the Ontario tax reduction. Combined with
            :attr:`on_dependants_disabled` and the edition's per-dependant amount into
            the T4127 factor ``Y`` inside :func:`calculate`; ignored elsewhere.
        on_dependants_disabled: (Ontario only) Number of dependants with a mental or
            physical infirmity for the Ontario tax reduction (factor ``Y``).
        cpp_months: Months in the year CPP is required (``PM``), 1-12.
        ytd_qpip: (Quebec only) Year-to-date QPIP premiums, for the annual maximum.
        quebec_personal_amount: (Quebec only) The employee's TP-1015.3-V personal
            credit base ``E``; ``None`` uses the edition's basic personal amount.
        quebec_ftq_shares: (Quebec only) Fonds de solidarité FTQ share purchase this
            period (``Q``), credited at 15%.
        quebec_fondaction_shares: (Quebec only) Fondaction share purchase this
            period (``Q1``), credited at 15%.
    """

    model_config = ConfigDict(frozen=True)

    province: str
    pay_period: int
    gross_pay: Decimal

    federal_claim_code: int = Field(default=1, ge=0, le=10)
    provincial_claim_code: int = Field(default=1, ge=0, le=10)

    pensionable_earnings: Decimal | None = None
    insurable_earnings: Decimal | None = None

    rpp_contributions: Decimal = Decimal(0)
    union_dues: Decimal = Decimal(0)
    prescribed_zone: Decimal = Decimal(0)
    annual_deductions: Decimal = Decimal(0)
    additional_tax: Decimal = Decimal(0)

    bonus: Decimal = Decimal(0)

    ytd_cpp: Decimal = Decimal(0)
    ytd_cpp2: Decimal = Decimal(0)
    ytd_ei: Decimal = Decimal(0)
    ytd_pensionable: Decimal = Decimal(0)
    # Quebec only: YTD QPIP premiums already withheld, for the
    # annual QPIP maximum. Ignored by the non-Quebec (T4127) path.
    ytd_qpip: Decimal = Decimal(0)

    # Quebec only. Ignored by the non-Quebec (T4127) path; for a QC
    # employee the ``provincial_claim_code`` is *not* used (Quebec has no claim-code
    # system — it uses the TP-1015.3-V dollar amount ``quebec_personal_amount``).
    quebec_personal_amount: Decimal | None = None
    quebec_ftq_shares: Decimal = Decimal(0)
    quebec_fondaction_shares: Decimal = Decimal(0)

    # Ontario tax-reduction dependant counts (factor ``Y``). The per-dependant dollar
    # amount is edition data (T4127), applied inside :func:`calculate` so the tax
    # constant stays behind the boundary. Non-ON requests ignore these.
    on_dependants_children: int = Field(default=0, ge=0)
    on_dependants_disabled: int = Field(default=0, ge=0)

    cpp_months: int = Field(default=12, ge=1, le=12)

    @field_validator("province")
    @classmethod
    def _province_supported(cls, value: str) -> str:
        """Reject any province code the engine does not support.

        ``QC`` is accepted here; the Quebec-engine gate lives in
        :func:`calculate`, not in request validation, so a QC request can still be
        constructed and stored before dispatch.
        """
        code = value.strip().upper()
        if code not in SUPPORTED_PROVINCES:
            raise ValueError(
                f"Unsupported province {value!r}; supported: {', '.join(SUPPORTED_PROVINCES)}"
            )
        return code

    @field_validator("pay_period")
    @classmethod
    def _pay_period_supported(cls, value: int) -> int:
        """Reject any pay-period frequency outside the four CRA standard ones."""
        if value not in SUPPORTED_PAY_PERIODS:
            raise ValueError(
                f"Unsupported pay period {value!r}; supported: "
                f"{', '.join(str(p) for p in SUPPORTED_PAY_PERIODS)}"
            )
        return value


class DeductionResponse(BaseModel):
    """Outputs of one per-period payroll-deduction calculation (Payette-owned).

    All values are
    :class:`~decimal.Decimal`, already CRA-rounded by the engine. The annual
    ``T1``-``T4`` / ``A`` fields are exposed as audit values for paystub and
    remittance transparency. The model is frozen.

    Attributes:
        federal_tax: Federal income tax to deduct this period.
        provincial_tax: Provincial income tax to deduct this period.
        total_tax: Total income tax this period (``T``), including any ``L``.
        cpp_total: Total CPP contribution this period (base + first additional).
        cpp_base_portion: The base-CPP portion of ``cpp_total``.
        cpp2: Second additional CPP (CPP2) contribution this period. For a Quebec
            employee this carries the second additional QPP (QPP2) contribution.
        ei_premium: EI premium this period (at the Quebec EI rate for a QC employee).
        qpip_premium: Quebec Parental Insurance Plan (QPIP) premium this period;
            ``0`` for the non-Quebec provinces (QPIP is Quebec-only).
        total_deductions: Sum of tax + CPP/QPP + CPP2/QPP2 + EI + QPIP (+ bonus tax
            if any).
        bonus_tax: Tax attributable to the bonus, or ``None`` when no bonus.
        annual_taxable_income: Annual taxable income (``A``).
        basic_federal_tax: Basic federal tax (``T3``).
        annual_federal_tax: Annual federal tax (``T1``).
        basic_provincial_tax: Basic provincial tax (``T4``).
        annual_provincial_tax: Annual provincial tax (``T2``).
    """

    model_config = ConfigDict(frozen=True)

    federal_tax: Decimal
    provincial_tax: Decimal
    total_tax: Decimal

    cpp_total: Decimal
    cpp_base_portion: Decimal
    cpp2: Decimal
    ei_premium: Decimal
    qpip_premium: Decimal = Decimal(0)

    total_deductions: Decimal

    bonus_tax: Decimal | None = None

    annual_taxable_income: Decimal
    basic_federal_tax: Decimal
    annual_federal_tax: Decimal
    basic_provincial_tax: Decimal
    annual_provincial_tax: Decimal


class AnnualMaximums(BaseModel):
    """The CPP/EI annual maximums an edition pins, for year-end box caps.

    Payette-owned (independent of the vendored data classes) and edition-pinned so
    historical years reproduce. The two caps a T4 slip needs are
    :attr:`ei_max_insurable` (box 24 — EI insurable earnings) and :attr:`ympe`
    (box 26 — CPP pensionable earnings). ``yampe`` and ``cpp_basic_exemption`` are
    surfaced for completeness. All values are :class:`~decimal.Decimal`. Frozen.

    Attributes:
        ympe: CPP Year's Maximum Pensionable Earnings — the box 26 cap.
        cpp_basic_exemption: CPP annual basic exemption (e.g. $3,500).
        yampe: CPP Year's Additional Maximum Pensionable Earnings (CPP2 ceiling).
        ei_max_insurable: EI maximum insurable earnings — the box 24 cap.
        qpip_max_insurable: QPIP maximum insurable earnings — the T4 box 56 cap
            (Quebec only).
    """

    model_config = ConfigDict(frozen=True)

    ympe: Decimal
    cpp_basic_exemption: Decimal
    yampe: Decimal
    ei_max_insurable: Decimal
    qpip_max_insurable: Decimal


def annual_maximums(edition: Edition, *, cra_data_dir: Path | None = None) -> AnnualMaximums:
    """Return the CPP/EI annual maximums pinned by ``edition``.

    Reads the edition's parsed CRA data (cached like :func:`calculate`) and
    projects the CPP YMPE/YAMPE/exemption and EI maximum insurable earnings into a
    Payette-owned :class:`AnnualMaximums`. No vendored type appears in the
    signature — the year-end box 24/26 caps come through this boundary, never by
    importing the vendored data classes directly.

    Args:
        edition: The CRA edition to read the maximums from (the year-end path
            resolves the edition in effect for the tax year).
        cra_data_dir: Optional override for the root CRA-data directory. Defaults
            to ``get_settings().cra_data_dir``.

    Returns:
        The edition's :class:`AnnualMaximums`.

    Raises:
        EditionDataMissingError: If the edition's CRA data is not on disk.
        MissingAnnualMaximumsError: If the loaded data lacks the CPP or EI tables.
    """
    resolved_dir = cra_data_dir if cra_data_dir is not None else get_settings().cra_data_dir
    cra = _load_edition_bundle(edition, resolved_dir).cra
    if cra.cpp is None or cra.ei is None:
        raise MissingAnnualMaximumsError(
            f"CRA data for edition {edition.label!r} is missing the CPP or EI annual "
            "maximums; re-download the edition"
        )
    if cra.qpip is None:
        # The QPIP maximum insurable earnings is the T4 box-56 cap.
        # Every edition carries the QPIP table (the Quebec engine needs it);
        # its absence signals a corrupt/incomplete download — never invent one.
        raise MissingAnnualMaximumsError(
            f"CRA data for edition {edition.label!r} is missing the QPIP maximum "
            "insurable earnings (T4 box 56 cap); re-download the edition"
        )
    return AnnualMaximums(
        ympe=cra.cpp.ympe,
        cpp_basic_exemption=cra.cpp.basic_exemption,
        yampe=cra.cpp.yampe,
        ei_max_insurable=cra.ei.max_insurable,
        qpip_max_insurable=cra.qpip.max_insurable,
    )


@dataclass(frozen=True)
class _EditionBundle:
    """Everything an edition supplies to a calculation.

    Groups the parsed CRA ``cra`` data with the resolved PDF-transcribed residue —
    the :class:`FormulaConstants` the boundary threads into the vendored formulas and
    the Quebec :class:`QuebecTaxParams` (``None`` when the edition carries no config
    ``quebec`` section, signalling the in-code Revenu Québec fallback). Cached per
    edition so the config is parsed once (an edition's data is immutable).
    """

    cra: _CraData
    constants: FormulaConstants
    quebec: QuebecTaxParams | None


# Process-local cache of resolved edition bundles, keyed by (data-directory, edition
# label). An edition's data + residue are immutable, so a given edition's
# bundle never changes within a process. Keyed on the resolved directory as well so
# tests and environments pointing at different roots never share a parse. Guarded by a
# lock because a QThreadPool worker and the GUI thread could both trigger a first
# calculate() for the same edition concurrently.
_cra_cache: dict[tuple[str, str], _EditionBundle] = {}
_cra_cache_lock = Lock()


def clear_cra_cache() -> None:
    """Clear the process-local resolved-edition cache.

    Runs on every edition registration (an operator can replace an installed
    edition's config or CSVs); safe to call at any time.
    """
    with _cra_cache_lock:
        _cra_cache.clear()


on_edition_data_changed(clear_cra_cache)


def _load_edition_bundle(edition: Edition, cra_data_dir: Path) -> _EditionBundle:
    """Load (and cache) the CRA data + resolved residue for ``edition``.

    Args:
        edition: The edition whose rate data + residue to load.
        cra_data_dir: Root directory holding per-edition data subdirectories.

    Returns:
        The :class:`_EditionBundle` for the edition.

    Raises:
        EditionDataMissingError: If the edition's data directory is missing or
            its CSVs cannot be read.
        ValueError: If the edition's ``tax_config.json`` parses but carries an
            incomplete residue — the engine never invents a value; the
            import UI warns via :func:`validate_config_completeness`.
    """
    data_dir = cra_data_dir / edition.label
    key = (str(data_dir), edition.label)

    with _cra_cache_lock:
        cached = _cra_cache.get(key)
        if cached is not None:
            return cached

    if not data_dir.is_dir():
        raise EditionDataMissingError(
            f"CRA data for edition {edition.label!r} not found at {data_dir}; "
            "download the edition before calculating"
        )

    # Prefer the consolidated ``tax_config.json`` when present: it is
    # the single source of truth an imported/downloaded edition carries, and its
    # ``cra`` half deserialises to the same CraData the CSVs parse to. Fall back to
    # the raw CSVs when there is no config (an edition downloaded before configs
    # were produced) or the config is unreadable (corrupt) but CSVs are present.
    config: TaxConfig | None = None
    cra: _CraData | None = None
    config_path = data_dir / _TAX_CONFIG_FILENAME
    if config_path.is_file():
        try:
            config = _load_tax_config(config_path)
            cra = _cra_data_from_config(config)
        except Exception as exc:
            _logger.warning(
                "edition_config_unreadable_fallback_csv",
                label=edition.label,
                error=str(exc),
            )
            config = None
            cra = None

    if cra is None:
        try:
            cra = _load_cra_data(data_dir)
        except (OSError, ValueError, KeyError) as exc:
            raise EditionDataMissingError(
                f"Failed to load CRA data for edition {edition.label!r} from {data_dir}: {exc}"
            ) from exc

    # Residue: a usable config supplies its own residue (a present-but-
    # incomplete residue raises rather than silently defaulting); a CSV-only
    # or corrupt-config edition falls back to the residue bundled for its own
    # label, and is refused when there is none.
    try:
        constants = (
            formula_constants_from_config(config)
            if config is not None
            else default_formula_constants(edition.label)
        )
    except ResidueUnavailableError as exc:
        raise EditionDataMissingError(str(exc)) from exc
    quebec = quebec_params_from_config(config) if config is not None else None
    if quebec is None and edition.label in residue_labels():
        quebec = default_quebec_params(edition.label)

    bundle = _EditionBundle(cra=cra, constants=constants, quebec=quebec)
    with _cra_cache_lock:
        # Another thread may have populated it while we parsed; either value is
        # equivalent (same immutable edition), so keep whichever is present.
        return _cra_cache.setdefault(key, bundle)


def _ontario_y(req: DeductionRequest, constants: FormulaConstants) -> Decimal:
    """Return the Ontario tax-reduction dependant amount ``Y`` for ``req`` (dollars).

    ``Y`` = per-dependant amount x (children under 19 + infirm dependants) — the two
    categories share one per-dependant figure and a dependant who is both is counted
    in both (T4127 122nd ed., Ontario tax reduction). ``Y`` is ``0`` for any non-ON
    province or when no dependants are recorded.

    The per-dependant dollar figure is the edition-sourced residue value
    ``constants.ontario_tax_reduction_per_dependant`` — it is **not** in the CRA CSVs
    (it lives in the T4127 Ontario tax-reduction prose) but is carried, cited, in the
    edition config's residue and threaded here at the boundary so the tax constant
    stays behind :func:`calculate`, mirroring how the BC/Alberta
    province-specific constants are handled. No amount is ever invented —
    a config missing the figure is flagged by ``validate_config_completeness`` and a
    residue-incomplete config raises when its bundle is loaded.
    """
    total_dependants = req.on_dependants_children + req.on_dependants_disabled
    if req.province != "ON" or total_dependants == 0:
        return Decimal(0)
    return constants.ontario_tax_reduction_per_dependant * total_dependants


def _to_vendor_request(req: DeductionRequest, *, y_amount: Decimal) -> _VendorRequest:
    """Translate a Payette request into the vendored engine's request model.

    ``y_amount`` is the Ontario tax-reduction dollar amount (factor ``Y``) computed
    from the request's dependant counts and the edition's per-dependant figure
    (:func:`_ontario_y`); it is ``0`` for non-ON requests.
    """
    return _VendorRequest(
        province=_VendorProvince(req.province),
        pay_period=_VendorPayPeriod(req.pay_period),
        gross_pay=req.gross_pay,
        federal_claim_code=req.federal_claim_code,
        provincial_claim_code=req.provincial_claim_code,
        pensionable_earnings=req.pensionable_earnings,
        insurable_earnings=req.insurable_earnings,
        rpp_contributions=req.rpp_contributions,
        union_dues=req.union_dues,
        prescribed_zone=req.prescribed_zone,
        annual_deductions=req.annual_deductions,
        additional_tax=req.additional_tax,
        bonus=req.bonus,
        ytd_cpp=req.ytd_cpp,
        ytd_cpp2=req.ytd_cpp2,
        ytd_ei=req.ytd_ei,
        ytd_pensionable=req.ytd_pensionable,
        dependants_for_reduction=y_amount,
        cpp_months=req.cpp_months,
    )


_CENT = Decimal("0.01")


def _round_cent(value: Decimal) -> Decimal:
    """Round a monetary amount to the nearest cent (CRA rule, round half up).

    T4127 Chapter 1: tax, CPP, and EI amounts to be deducted are rounded to the
    nearest cent (a third decimal digit of 5 or more rounds the cent up). This is
    Payette's own guard, independent of the vendored implementation, so it holds
    even if the engine is swapped.
    """
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


def _from_vendor_response(resp: _VendorResponse) -> DeductionResponse:
    """Translate the vendored engine's response into the Payette response model.

    Applies one **wrap+guard** correction: the
    vendored engine returns ``bonus_tax`` as the raw annual tax *difference*
    without CRA rounding — every other amount it returns is already rounded to a
    cent, but this one is not (see ``documentation/engine-validation.md``). A
    withholding amount must be a whole number of cents (T4127 Ch. 1), so
    the guard rounds ``bonus_tax`` here and re-derives ``total_deductions`` as the
    exact sum of the rounded per-period components, keeping the reported total
    penny-consistent with its parts. When there is no bonus, both values are
    identical to the vendor's (its non-bonus components are already rounded), so
    the guard is a no-op in the common case.
    """
    bonus_tax = None if resp.bonus_tax is None else _round_cent(resp.bonus_tax)

    total_deductions = resp.total_tax + resp.cpp_total + resp.cpp2 + resp.ei_premium
    if bonus_tax is not None:
        total_deductions += bonus_tax
    total_deductions = _round_cent(total_deductions)

    return DeductionResponse(
        federal_tax=resp.federal_tax,
        provincial_tax=resp.provincial_tax,
        total_tax=resp.total_tax,
        cpp_total=resp.cpp_total,
        cpp_base_portion=resp.cpp_base_portion,
        cpp2=resp.cpp2,
        ei_premium=resp.ei_premium,
        total_deductions=total_deductions,
        bonus_tax=bonus_tax,
        annual_taxable_income=resp.annual_taxable_income,
        basic_federal_tax=resp.basic_federal_tax,
        annual_federal_tax=resp.annual_federal_tax,
        basic_provincial_tax=resp.basic_provincial_tax,
        annual_provincial_tax=resp.annual_provincial_tax,
    )


def calculate(
    req: DeductionRequest,
    edition: Edition,
    *,
    cra_data_dir: Path | None = None,
) -> DeductionResponse:
    """Compute per-period payroll deductions for ``req`` using ``edition``'s data.

    This is the single, synchronous calculation surface for the whole
    application. It loads the CRA rate data pinned by
    ``edition`` (cached per edition), runs the vendored T4127 calculation, and
    returns a Payette-owned :class:`DeductionResponse`. No vendored type appears
    in the signature.

    Args:
        req: The per-period calculation inputs.
        edition: The CRA edition pinning which rate data to use. A pay run stores
            its edition so the run reproduces exactly.
        cra_data_dir: Optional override for the root CRA-data directory. Defaults
            to ``get_settings().cra_data_dir``; the edition's data is read from
            ``<cra_data_dir>/<edition.label>/``.

    Returns:
        The computed :class:`DeductionResponse`, with CRA-rounded amounts.

    Raises:
        UnsupportedProvinceError: If the request's province is not supported.
        EditionDataMissingError: If the edition's CRA data is not on disk.
        MissingAnnualMaximumsError: If a QC request's edition data lacks the
            QPP/Quebec-EI/QPIP tables the Quebec engine needs.
    """
    resolved_dir = cra_data_dir if cra_data_dir is not None else get_settings().cra_data_dir
    bundle = _load_edition_bundle(edition, resolved_dir)

    if req.province == QUEBEC:
        # Quebec is dispatched to the second engine, never to the
        # vendored T4127 core (which has no Quebec provincial tax / QPP / QPIP).
        response = _calculate_quebec(req, edition, bundle)
        _logger.debug(
            "deduction_calculated",
            province=req.province,
            pay_period=req.pay_period,
            edition=edition.label,
            total_deductions=str(response.total_deductions),
        )
        return response

    cra = bundle.cra
    # The lowest federal rate (``R1`` for the K2/K4 credits) is edition-sourced from
    # the federal brackets, not hard-coded; combined with the config
    # residue it forms the vendored FormulaResidue the boundary threads in.
    if not cra.federal.brackets:
        raise MissingAnnualMaximumsError(
            f"CRA data for edition {edition.label!r} is missing the federal tax "
            "brackets; re-download the edition"
        )
    residue = bundle.constants.to_vendor_residue(federal_lowest_rate=cra.federal.brackets[0].rate)

    try:
        vendor_req = _to_vendor_request(req, y_amount=_ontario_y(req, bundle.constants))
    except ValueError as exc:
        # Province/pay-period already validated on the Payette model, but guard
        # the vendor-enum coercion so any mismatch surfaces as a domain error.
        raise UnsupportedProvinceError(str(exc)) from exc

    vendor_resp = _vendor_calculate(vendor_req, cra, residue)
    response = _from_vendor_response(vendor_resp)

    _logger.debug(
        "deduction_calculated",
        province=req.province,
        pay_period=req.pay_period,
        edition=edition.label,
        total_deductions=str(response.total_deductions),
    )
    return response


def _calculate_quebec(
    req: DeductionRequest, edition: Edition, bundle: _EditionBundle
) -> DeductionResponse:
    """Run the Quebec engine for a QC request and map it to a DeductionResponse.

    Uses the edition config's Quebec residue (``bundle.quebec``) when present, else
    resolves the in-code Revenu Québec provincial-tax edition for the pay date,
    calls :func:`payette.engine.quebec.calculator.calculate_quebec`,
    and projects its Payette-owned result into the boundary's
    :class:`DeductionResponse` (QPP → ``cpp_total``, QPP2 → ``cpp2``, Quebec EI →
    ``ei_premium``, QPIP → ``qpip_premium``, Quebec tax → ``provincial_tax``).

    Raises:
        MissingAnnualMaximumsError: If the edition data lacks the QPP/Quebec-EI/
            QPIP tables the Quebec engine needs.
    """
    cra = bundle.cra
    if (
        cra.qpp is None
        or cra.ei_qc is None
        or cra.qpip is None
        or not cra.federal.brackets
        or not cra.federal_claim_codes
    ):
        raise MissingAnnualMaximumsError(
            f"CRA data for edition {edition.label!r} is missing the QPP, Quebec-EI, "
            "QPIP, or federal tables the Quebec engine needs; re-download the edition"
        )

    qc_params = bundle.quebec
    if qc_params is None:
        raise EditionDataMissingError(
            f"Edition {edition.label!r} carries no Quebec income-tax parameters; "
            f"import the signed tax configuration for {edition.label}"
        )
    gross = req.gross_pay
    result = calculate_quebec(
        P=req.pay_period,
        gross=gross,
        pensionable=req.pensionable_earnings if req.pensionable_earnings is not None else gross,
        insurable=req.insurable_earnings if req.insurable_earnings is not None else gross,
        federal_claim_code=req.federal_claim_code,
        rpp=req.rpp_contributions,
        union_dues=req.union_dues,
        prescribed_zone=req.prescribed_zone,
        annual_deductions=req.annual_deductions,
        additional_tax=req.additional_tax,
        bonus=req.bonus,
        ytd_cpp=req.ytd_cpp,
        ytd_cpp2=req.ytd_cpp2,
        ytd_ei=req.ytd_ei,
        ytd_pensionable=req.ytd_pensionable,
        ytd_qpip=req.ytd_qpip,
        cpp_months=req.cpp_months,
        cra=cra,
        qc_params=qc_params,
        e_amount=req.quebec_personal_amount,
        ftq_shares_period=req.quebec_ftq_shares,
        fondaction_shares_period=req.quebec_fondaction_shares,
    )

    total_deductions = _round_cent(
        result.total_tax + result.qpp_total + result.qpp2 + result.quebec_ei + result.qpip
    )
    return DeductionResponse(
        federal_tax=result.federal_tax,
        provincial_tax=result.quebec_tax,
        total_tax=result.total_tax,
        cpp_total=result.qpp_total,
        cpp_base_portion=result.qpp_base_portion,
        cpp2=result.qpp2,
        ei_premium=result.quebec_ei,
        qpip_premium=result.qpip,
        total_deductions=total_deductions,
        bonus_tax=None,
        annual_taxable_income=result.annual_taxable_income,
        basic_federal_tax=result.basic_federal_tax,
        annual_federal_tax=result.annual_federal_tax,
        basic_provincial_tax=result.annual_quebec_tax,
        annual_provincial_tax=result.annual_quebec_tax,
    )


def quebec_employer_qpip(
    qpip_premium: Decimal,
    edition: Edition,
    *,
    cra_data_dir: Path | None = None,
) -> Decimal:
    """Return the employer QPIP premium matching an employee ``qpip_premium``.

    The employer QPIP premium is the employer rate applied to the same insurable
    earnings; because the employee and employer QPIP maximums share one insurable
    ceiling, this equals ``qpip_premium * employer_rate / employee_rate`` at and
    below the cap (Revenu Québec TP-1015.F-V §4.2). The two QPIP rates come from
    the edition data through this boundary, so no caller reads them
    directly. Returns ``0`` when ``qpip_premium`` is ``0``.

    Args:
        qpip_premium: The employee's QPIP premium for the period.
        edition: The CRA edition pinning the QPIP rates.
        cra_data_dir: Optional CRA-data root override.

    Returns:
        The employer QPIP premium, rounded to a cent.

    Raises:
        MissingAnnualMaximumsError: If the edition data lacks the QPIP table.
    """
    if qpip_premium == Decimal(0):
        return Decimal(0)
    resolved_dir = cra_data_dir if cra_data_dir is not None else get_settings().cra_data_dir
    cra = _load_edition_bundle(edition, resolved_dir).cra
    if cra.qpip is None:
        raise MissingAnnualMaximumsError(
            f"CRA data for edition {edition.label!r} is missing the QPIP table; "
            "re-download the edition"
        )
    return _round_cent(qpip_premium * (cra.qpip.employer_rate / cra.qpip.employee_rate))


def employer_ei_multiplier(
    edition: Edition,
    *,
    cra_data_dir: Path | None = None,
) -> Decimal:
    """Return the employer EI premium multiplier for ``edition``.

    The employer EI premium is the employee premium times this multiplier (1.4 for
    2026 — CRA employer guide). The value is edition-sourced from the resolved config
    residue (``formula_constants.employer_ei_multiplier``), so a future-year change is
    honoured; it is read here at the boundary and passed to
    :func:`payette.engine.employer_side.employer_contribution` so no caller outside
    ``engine/`` reads the config directly.

    Args:
        edition: The CRA edition pinning the multiplier.
        cra_data_dir: Optional CRA-data root override.

    Returns:
        The employer EI multiplier for the edition.

    Raises:
        EditionDataMissingError: If the edition's data is not on disk.
    """
    resolved_dir = cra_data_dir if cra_data_dir is not None else get_settings().cra_data_dir
    return _load_edition_bundle(edition, resolved_dir).constants.employer_ei_multiplier
