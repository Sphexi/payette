# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Consolidated annual tax-config artifact.

Payette's year-specific tax parameters come from two provenance classes:

* **CSV-auto** — CPP/CPP2/EI, the federal + 12 provincial bracket/claim-code
  tables, and QPP/QPP2/QPIP/Quebec-EI, parsed from the 21 CRA CSVs an edition
  downloads (``engine/downloader.py`` → :func:`...data.loader.load_cra_data` →
  :class:`...data.schema.CraData`).
* **PDF-transcribed** — a bounded residue (BPAF/BPAMB, Ontario Health Premium,
  BC tax-reduction, Alberta K5P, table step sizes, the employer-EI multiplier,
  and the Quebec provincial-tax parameters + abatement + FTQ/Fondaction) that the
  CRA/Revenu Québec publish only in T4127/TP-1015 PDF prose — no machine-readable
  feed — so today they live as literals in vendored engine code.

This module defines the **single consolidated config artifact** that carries
*both* halves in one validated, self-describing JSON file per edition
(``<cra_data_dir>/<label>/tax_config.json``). It is:

* **produced** at download time (``engine.downloader`` assembles it from the
  parsed CSVs + the residue constants below) — the file that will eventually be
  the whole downloadable package;
* **importable** from disk so a hand-edited version can
  be registered without an app build;
* **round-trippable** — :func:`cra_data_from_config` reconstructs the exact
  :class:`CraData` the engine consumes.

**Engine consumption.** ``engine.interface`` loads an edition's
:class:`CraData` **from this config** when ``tax_config.json`` is present (falling
back to the CSVs only when there is no config, or it is unreadable), so an
imported config is what the app runs from. :func:`validate_config_completeness`
reports any edition data a config is missing that would break a pay run (the
import UI warns).

**Fully config-driven.** The engine reads its
PDF-transcribed residue from the resolved config too: :func:`formula_constants_from_config`
/ :func:`quebec_params_from_config` parse the ``formula_constants`` / ``quebec``
sections into a :class:`FormulaConstants` / a
:class:`~payette.engine.quebec.params.QuebecTaxParams`, which
:mod:`payette.engine.interface` threads into the vendored formulas at the boundary.
A CSV-only edition (no config) falls back to the cited defaults
(:func:`default_formula_constants`), so both paths stay penny-for-penny. A
future-year config's edited residue is therefore honoured, and a config missing a
consumed residue value is flagged by :func:`validate_config_completeness`.
The province-specific / credit literals that used to live in the vendored code have
been removed. The ``bpaf``/``bpamb`` band values remain in the config for provenance
only — the income-tested BPA clawback is deliberately not applied at source (the CSV
claim-code ``K1`` carries the maximum BPA; confirmed correct against
CRA PDOC), so no formula consumes them.
"""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from payette.engine.quebec.params import QuebecTaxBracket, QuebecTaxParams
from payette.engine.vendor.payroll_calc.config import (
    FormulaResidue,
    OntarioHealthPremiumTier,
)
from payette.engine.vendor.payroll_calc.data.schema import (
    ClaimCode,
    CppParams,
    CraData,
    EiParams,
    JurisdictionParams,
    QpipParams,
    TaxBracket,
    V1Tier,
)

# The schema version of the consolidated config format. Bump on any
# backwards-incompatible change to the JSON structure below.
SCHEMA_VERSION = 1

# The on-disk filename of the consolidated config within an edition directory
# (``<cra_data_dir>/<label>/tax_config.json``).
TAX_CONFIG_FILENAME = "tax_config.json"

# Ontario tax-reduction per-dependant amount (T4127 factor Y). The
# figure is the SAME for a dependent child under 19 and for a dependant with a mental
# or physical infirmity (a dependant who is both is counted in both categories). It is
# NOT present in the CRA CSVs (it lives in the T4127 Ontario "tax reduction" prose), so
# it is a cited PDF-transcribed residue value carried in the edition config
# (_build_formula_constants → ``ontario_tax_reduction_per_dependant``) and consumed at
# the calculation boundary (engine.interface._ontario_y) from the resolved
# :class:`FormulaConstants` — the same treatment as the BC/Alberta
# province constants. Value confirmed against the live T4127 122nd ed. Ontario
# tax-reduction formula (2026: Y = $554 per disabled dependant + $554 per dependant
# under 19, from Form TD1ON; the S2 basic amount $300 comes from the CSV). Indexed
# annually — re-verify each edition.
_T4127_ON_REDUCTION = "T4127 122nd ed., Ontario tax reduction (per-dependant amount, Form TD1ON)"
_T4127_YUKON_K4P = "T4127 122nd ed., Yukon Canada Employment Amount credit (K4P rate)"


# ---------------------------------------------------------------------------
# Cited-value leaf (the schema rejects a residue field with no citation on
# load).
# ---------------------------------------------------------------------------
class CitedValue(BaseModel):
    """A single transcribed numeric value plus its authoritative-source citation.

    Used for every PDF-transcribed residue field so the artifact carries its own
    provenance. Monetary/rate values are :class:`~decimal.Decimal`
    serialized as strings (never JSON floats).

    Attributes:
        value: The parameter's value.
        cite: A non-empty authoritative-source citation (e.g. ``"T4127 122nd
            ed., Ch.2"``). The schema rejects an empty citation.
    """

    model_config = ConfigDict(frozen=True)

    value: Decimal
    cite: str = Field(min_length=1)


# ---------------------------------------------------------------------------
# Pydantic mirrors of the vendored CraData dataclasses. These validate the
# CSV-auto half of the artifact and convert to/from the runtime CraData.
# Decimals serialize as strings via ``model_dump(mode="json")`` because Pydantic
# renders Decimal as a JSON string.
# ---------------------------------------------------------------------------
class _TaxBracketModel(BaseModel):
    model_config = ConfigDict(frozen=True)
    threshold: Decimal
    rate: Decimal
    constant: Decimal


class _V1TierModel(BaseModel):
    model_config = ConfigDict(frozen=True)
    threshold: Decimal
    rate: Decimal


class _JurisdictionParamsModel(BaseModel):
    model_config = ConfigDict(frozen=True)
    brackets: tuple[_TaxBracketModel, ...] = ()
    basic_personal_amount: Decimal | None = None
    basic_personal_amount_label: str | None = None
    index_rate: Decimal | None = None
    lcp_rate: Decimal | None = None
    lcp_max: Decimal | None = None
    cea: Decimal | None = None
    s2: Decimal | None = None
    v1_tiers: tuple[_V1TierModel, ...] = ()
    abatement: Decimal | None = None
    surtax: Decimal | None = None


class _ClaimCodeModel(BaseModel):
    model_config = ConfigDict(frozen=True)
    code: int
    tc_from: Decimal | None
    tc_to: Decimal | None
    tc: Decimal
    k1: Decimal


class _CppParamsModel(BaseModel):
    model_config = ConfigDict(frozen=True)
    ympe: Decimal
    basic_exemption: Decimal
    ymce: Decimal
    total_rate: Decimal
    max_total: Decimal
    base_rate: Decimal
    max_base: Decimal
    first_additional_rate: Decimal
    max_first_additional: Decimal
    yampe: Decimal
    second_additional_rate: Decimal
    max_second_additional: Decimal


class _EiParamsModel(BaseModel):
    model_config = ConfigDict(frozen=True)
    max_insurable: Decimal
    employee_rate: Decimal
    employer_rate: Decimal
    max_employee_premium: Decimal
    max_employer_premium: Decimal


class _QpipParamsModel(BaseModel):
    model_config = ConfigDict(frozen=True)
    max_insurable: Decimal
    employee_rate: Decimal
    employer_rate: Decimal
    max_employee_premium: Decimal
    max_employer_premium: Decimal


class CraDataModel(BaseModel):
    """The CSV-auto half of the config — a validated mirror of :class:`CraData`.

    Serializes the parsed CRA data losslessly. :meth:`from_cra_data` /
    :meth:`to_cra_data` convert to and from the runtime dataclass the engine
    consumes.
    """

    model_config = ConfigDict(frozen=True)

    federal: _JurisdictionParamsModel = _JurisdictionParamsModel()
    provinces: dict[str, _JurisdictionParamsModel] = Field(default_factory=dict)
    outside_canada: _JurisdictionParamsModel = _JurisdictionParamsModel()
    federal_claim_codes: tuple[_ClaimCodeModel, ...] = ()
    provincial_claim_codes: dict[str, tuple[_ClaimCodeModel, ...]] = Field(default_factory=dict)
    cpp: _CppParamsModel | None = None
    qpp: _CppParamsModel | None = None
    ei: _EiParamsModel | None = None
    ei_qc: _EiParamsModel | None = None
    qpip: _QpipParamsModel | None = None

    @classmethod
    def from_cra_data(cls, cra: CraData) -> CraDataModel:
        """Build the serializable mirror from a runtime :class:`CraData`."""

        def jur(p: JurisdictionParams) -> _JurisdictionParamsModel:
            return _JurisdictionParamsModel(
                brackets=tuple(
                    _TaxBracketModel(threshold=b.threshold, rate=b.rate, constant=b.constant)
                    for b in p.brackets
                ),
                basic_personal_amount=p.basic_personal_amount,
                basic_personal_amount_label=p.basic_personal_amount_label,
                index_rate=p.index_rate,
                lcp_rate=p.lcp_rate,
                lcp_max=p.lcp_max,
                cea=p.cea,
                s2=p.s2,
                v1_tiers=tuple(
                    _V1TierModel(threshold=t.threshold, rate=t.rate) for t in p.v1_tiers
                ),
                abatement=p.abatement,
                surtax=p.surtax,
            )

        def codes(cc: list[ClaimCode]) -> tuple[_ClaimCodeModel, ...]:
            return tuple(
                _ClaimCodeModel(code=c.code, tc_from=c.tc_from, tc_to=c.tc_to, tc=c.tc, k1=c.k1)
                for c in cc
            )

        return cls(
            federal=jur(cra.federal),
            provinces={k: jur(v) for k, v in cra.provinces.items()},
            outside_canada=jur(cra.outside_canada),
            federal_claim_codes=codes(cra.federal_claim_codes),
            provincial_claim_codes={k: codes(v) for k, v in cra.provincial_claim_codes.items()},
            cpp=None if cra.cpp is None else _CppParamsModel(**vars(cra.cpp)),
            qpp=None if cra.qpp is None else _CppParamsModel(**vars(cra.qpp)),
            ei=None if cra.ei is None else _EiParamsModel(**vars(cra.ei)),
            ei_qc=None if cra.ei_qc is None else _EiParamsModel(**vars(cra.ei_qc)),
            qpip=None if cra.qpip is None else _QpipParamsModel(**vars(cra.qpip)),
        )

    def to_cra_data(self) -> CraData:
        """Reconstruct the runtime :class:`CraData` the engine consumes."""

        def jur(p: _JurisdictionParamsModel) -> JurisdictionParams:
            return JurisdictionParams(
                brackets=[
                    TaxBracket(threshold=b.threshold, rate=b.rate, constant=b.constant)
                    for b in p.brackets
                ],
                basic_personal_amount=p.basic_personal_amount,
                basic_personal_amount_label=p.basic_personal_amount_label,
                index_rate=p.index_rate,
                lcp_rate=p.lcp_rate,
                lcp_max=p.lcp_max,
                cea=p.cea,
                s2=p.s2,
                v1_tiers=[V1Tier(threshold=t.threshold, rate=t.rate) for t in p.v1_tiers],
                abatement=p.abatement,
                surtax=p.surtax,
            )

        def codes(cc: tuple[_ClaimCodeModel, ...]) -> list[ClaimCode]:
            return [
                ClaimCode(code=c.code, tc_from=c.tc_from, tc_to=c.tc_to, tc=c.tc, k1=c.k1)
                for c in cc
            ]

        return CraData(
            federal=jur(self.federal),
            provinces={k: jur(v) for k, v in self.provinces.items()},
            outside_canada=jur(self.outside_canada),
            federal_claim_codes=codes(self.federal_claim_codes),
            provincial_claim_codes={k: codes(v) for k, v in self.provincial_claim_codes.items()},
            cpp=None if self.cpp is None else CppParams(**self.cpp.model_dump()),
            qpp=None if self.qpp is None else CppParams(**self.qpp.model_dump()),
            ei=None if self.ei is None else EiParams(**self.ei.model_dump()),
            ei_qc=None if self.ei_qc is None else EiParams(**self.ei_qc.model_dump()),
            qpip=None if self.qpip is None else QpipParams(**self.qpip.model_dump()),
        )


# ---------------------------------------------------------------------------
# The top-level consolidated config.
# ---------------------------------------------------------------------------
class ConfigProvenance(BaseModel):
    """How a config file was produced (audit trail; not security-critical)."""

    model_config = ConfigDict(frozen=True)

    builder: str = "unknown"  # "downloader" | "manual" | "unknown"
    csv_source_checksum: str | None = None
    note: str | None = None


class TaxConfig(BaseModel):
    """The single consolidated annual tax-config artifact for one edition.

    Carries both provenance halves (``cra`` = CSV-auto, ``formula_constants`` /
    ``quebec`` = PDF-transcribed) plus edition metadata, in one validated file.
    The edition label + effective date mirror the CRA-edition scheme
    (``engine/editions.py``) so a config pins and resolves identically.

    Attributes:
        schema_version: The format version (:data:`SCHEMA_VERSION`).
        label: The edition label (``"YYYY-MM"``; user versions e.g.
            ``"2026-01-custom"``).
        effective_start: The date this edition takes effect.
        source_edition: Human-readable citation of the source edition(s).
        cra: The CSV-auto data (serialized :class:`CraData`).
        formula_constants: The PDF-transcribed federal/provincial residue, each a
            :class:`CitedValue` or list thereof.
        quebec: The PDF-transcribed Quebec provincial-tax residue.
        provenance: How the file was produced.
    """

    model_config = ConfigDict(frozen=True)

    schema_version: int = SCHEMA_VERSION
    label: str = Field(min_length=1)
    effective_start: date
    source_edition: str = ""
    cra: CraDataModel = CraDataModel()
    formula_constants: dict[str, object] = Field(default_factory=dict)
    quebec: dict[str, object] = Field(default_factory=dict)
    provenance: ConfigProvenance = ConfigProvenance()


# ---------------------------------------------------------------------------
# The PDF-transcribed residue, each field cited.
# ---------------------------------------------------------------------------
_T4127_BPAF = "T4127 122nd ed., Ch.2 (BPAF dynamic formula)"
_T4127_STEP5 = "T4127 122nd ed., Step 5 (province-specific)"
_TP1015 = "Revenu Québec TP-1015.F-V (2026-01), p.5-6"


def _build_formula_constants() -> dict[str, object]:
    """The federal/provincial PDF-transcribed residue for the 2026-01 edition.

    This is the **single cited source** of the residue values: :func:`assemble_tax_config`
    writes them into every edition's ``tax_config.json`` and the engine reads them from
    the resolved config; a CSV-only edition falls back to the same values
    via :func:`default_formula_constants`. The ``bpaf``/``bpamb`` entries are retained
    for provenance only — the income-tested BPA clawback is deliberately **not** applied
    at source (the CSV claim-code ``K1`` carries the maximum BPA; confirmed correct
    against CRA PDOC), so no formula consumes them.
    """
    return {
        # BPAF/BPAMB — provenance only (not applied at source; see the docstring).
        # Kept cited so a future maintainer has the band values.
        "bpaf": {
            "max": CitedValue(value=Decimal("16452"), cite=_T4127_BPAF).model_dump(mode="json"),
            "min": CitedValue(value=Decimal("14829"), cite=_T4127_BPAF).model_dump(mode="json"),
            "clawback_start": CitedValue(value=Decimal("181440"), cite=_T4127_BPAF).model_dump(
                mode="json"
            ),
            "clawback_end": CitedValue(value=Decimal("258482"), cite=_T4127_BPAF).model_dump(
                mode="json"
            ),
            "clawback_amount": CitedValue(value=Decimal("1623"), cite=_T4127_BPAF).model_dump(
                mode="json"
            ),
            "clawback_range": CitedValue(value=Decimal("77042"), cite=_T4127_BPAF).model_dump(
                mode="json"
            ),
        },
        "bpamb": {
            "max": CitedValue(value=Decimal("15780"), cite="T4127 122nd ed. (BPAMB)").model_dump(
                mode="json"
            ),
            "clawback_start": CitedValue(
                value=Decimal("200000"), cite="T4127 122nd ed. (BPAMB)"
            ).model_dump(mode="json"),
            "clawback_end": CitedValue(
                value=Decimal("400000"), cite="T4127 122nd ed. (BPAMB)"
            ).model_dump(mode="json"),
        },
        # Ontario Health Premium graduated schedule (province_specific.ontario_v2).
        "ontario_health_premium_tiers": [
            {"upper": "20000", "base": "0", "rate": "0", "cap": "0", "cite": _T4127_STEP5},
            {"upper": "36000", "base": "0", "rate": "0.06", "cap": "300", "cite": _T4127_STEP5},
            {"upper": "48000", "base": "300", "rate": "0.06", "cap": "450", "cite": _T4127_STEP5},
            {"upper": "72000", "base": "450", "rate": "0.25", "cap": "600", "cite": _T4127_STEP5},
            {"upper": "200000", "base": "600", "rate": "0.25", "cap": "750", "cite": _T4127_STEP5},
            {"upper": None, "base": "750", "rate": "0.25", "cap": "900", "cite": _T4127_STEP5},
        ],
        # BC tax reduction breakpoints (province_specific.bc_s).
        "bc_tax_reduction": {
            "low": CitedValue(value=Decimal("25570"), cite=_T4127_STEP5).model_dump(mode="json"),
            "high": CitedValue(value=Decimal("41722"), cite=_T4127_STEP5).model_dump(mode="json"),
            "rate": CitedValue(value=Decimal("0.0356"), cite=_T4127_STEP5).model_dump(mode="json"),
        },
        # Alberta supplemental credit K5P (credits.calc_k5p_alberta).
        "alberta_k5p": {
            "threshold": CitedValue(value=Decimal("4896"), cite=_T4127_STEP5).model_dump(
                mode="json"
            ),
            "rate": CitedValue(value=Decimal("0.25"), cite=_T4127_STEP5).model_dump(mode="json"),
        },
        # Yukon Canada Employment Amount credit rate K4P (credits.calc_k4p_yukon).
        "yukon_k4p": {
            "rate": CitedValue(value=Decimal("0.064"), cite=_T4127_YUKON_K4P).model_dump(
                mode="json"
            ),
        },
        # Ontario tax-reduction per-dependant amount (factor Y). NOT in
        # the CSVs; consumed at the calculation boundary (interface._ontario_y). Same
        # figure for a dependent child under 19 and an infirm dependant (the S2 basic
        # amount $300 is CSV-sourced, Table 8.2). Mirrors the app constant
        # ONTARIO_TAX_REDUCTION_DEPENDANT_AMOUNT.
        "ontario_tax_reduction_per_dependant": CitedValue(
            value=Decimal("554"), cite=_T4127_ON_REDUCTION
        ).model_dump(mode="json"),
        # Employer EI premium multiplier (engine.employer_side, EI 1.4x rule).
        "employer_ei_multiplier": CitedValue(
            value=Decimal("1.4"), cite="CRA employer guide (EI 1.4x rule)"
        ).model_dump(mode="json"),
    }


def _build_quebec_params() -> dict[str, object]:
    """The Quebec PDF-transcribed residue for the 2026-01 edition (TP-1015.F-V)."""
    return {
        "brackets": [
            {"threshold": "0", "rate": "0.14", "constant": "0", "cite": _TP1015},
            {"threshold": "54345", "rate": "0.19", "constant": "2717", "cite": _TP1015},
            {"threshold": "108680", "rate": "0.24", "constant": "8151", "cite": _TP1015},
            {"threshold": "132245", "rate": "0.2575", "constant": "10465", "cite": _TP1015},
        ],
        "basic_personal_amount": CitedValue(value=Decimal("18952"), cite=_TP1015).model_dump(
            mode="json"
        ),
        "credit_rate": CitedValue(value=Decimal("0.14"), cite=_TP1015).model_dump(mode="json"),
        "worker_deduction_rate": CitedValue(value=Decimal("0.06"), cite=_TP1015).model_dump(
            mode="json"
        ),
        "worker_deduction_annual_max": CitedValue(value=Decimal("1450"), cite=_TP1015).model_dump(
            mode="json"
        ),
        "federal_abatement": CitedValue(
            value=Decimal("0.165"), cite="CRA T4127 (Quebec abatement)"
        ).model_dump(mode="json"),
        "ftq_rate": CitedValue(value=Decimal("0.15"), cite="TP-1015.F-V (FTQ credit)").model_dump(
            mode="json"
        ),
        "fondaction_rate": CitedValue(
            value=Decimal("0.15"), cite="TP-1015.F-V (Fondaction credit)"
        ).model_dump(mode="json"),
    }


# ---------------------------------------------------------------------------
# The runtime residue models + config parsers. The engine reads the
# residue from the resolved edition config (or these cited defaults for a CSV-only
# edition) and threads it into the vendored formulas via the boundary, so
# a future-year config recalculates faithfully and never invents a value —
# a missing residue raises rather than silently defaulting.
# ---------------------------------------------------------------------------
class _OhpTierModel(BaseModel):
    """One parsed Ontario Health Premium tier (see :data:`OntarioHealthPremiumTier`)."""

    model_config = ConfigDict(frozen=True)

    upper: Decimal | None
    base: Decimal
    rate: Decimal
    cap: Decimal


class FormulaConstants(BaseModel):
    """The engine-side view of an edition's PDF-transcribed residue.

    Parsed from a resolved config's ``formula_constants`` (or the cited defaults),
    this carries the Step-5 residue the calculation boundary threads into the
    vendored formulas, plus the two engine-level residue values consumed directly in
    :mod:`payette.engine.interface` (the Ontario factor-Y per-dependant amount) and
    :mod:`payette.engine.employer_side` (the employer EI multiplier). Frozen; all
    values are :class:`~decimal.Decimal`. The ``bpaf``/``bpamb`` provenance
    residue is intentionally **not** parsed here (no formula consumes it).
    """

    model_config = ConfigDict(frozen=True)

    ontario_health_premium_tiers: tuple[_OhpTierModel, ...]
    bc_reduction_low: Decimal
    bc_reduction_high: Decimal
    bc_reduction_rate: Decimal
    alberta_k5p_threshold: Decimal
    alberta_k5p_rate: Decimal
    yukon_k4p_rate: Decimal
    ontario_tax_reduction_per_dependant: Decimal
    employer_ei_multiplier: Decimal

    def to_vendor_residue(self, *, federal_lowest_rate: Decimal) -> FormulaResidue:
        """Build the vendored :class:`FormulaResidue` for the T4127 formula path.

        ``federal_lowest_rate`` (``R1``) is edition-sourced by the caller from the
        federal brackets (``cra.federal.brackets[0].rate``) rather than transcribed,
        so it stays correct across editions.
        """
        return FormulaResidue(
            federal_lowest_rate=federal_lowest_rate,
            ontario_health_premium_tiers=tuple(
                OntarioHealthPremiumTier(upper=t.upper, base=t.base, rate=t.rate, cap=t.cap)
                for t in self.ontario_health_premium_tiers
            ),
            bc_reduction_low=self.bc_reduction_low,
            bc_reduction_high=self.bc_reduction_high,
            bc_reduction_rate=self.bc_reduction_rate,
            alberta_k5p_threshold=self.alberta_k5p_threshold,
            alberta_k5p_rate=self.alberta_k5p_rate,
            yukon_k4p_rate=self.yukon_k4p_rate,
        )


def _residue_value(section: dict[str, object], *path: str) -> Decimal:
    """Return the Decimal at a nested cited-value residue ``path``.

    Raises:
        ValueError: If the path is absent or does not point at a ``{"value": ...}``
            cited-value leaf — the engine never invents a residue value.
    """
    node: object = section
    for key in path:
        if not isinstance(node, dict) or key not in node:
            raise ValueError(f"tax config residue is missing {'.'.join(path)!r}")
        node = node[key]
    if not isinstance(node, dict) or "value" not in node:
        raise ValueError(f"tax config residue {'.'.join(path)!r} is not a cited value")
    return Decimal(str(node["value"]))


def _residue_present(section: dict[str, object], *path: str) -> bool:
    """Return whether a nested cited-value residue ``path`` is present and well-formed."""
    node: object = section
    for key in path:
        if not isinstance(node, dict) or key not in node:
            return False
        node = node[key]
    return isinstance(node, dict) and "value" in node


def _formula_constants_from_dict(fc: dict[str, object]) -> FormulaConstants:
    """Parse a ``formula_constants`` mapping into a :class:`FormulaConstants`."""
    tiers_raw = fc.get("ontario_health_premium_tiers")
    if not isinstance(tiers_raw, list) or not tiers_raw:
        raise ValueError("tax config residue is missing 'ontario_health_premium_tiers'")
    tiers = tuple(
        _OhpTierModel(
            upper=(None if t.get("upper") is None else Decimal(str(t["upper"]))),
            base=Decimal(str(t["base"])),
            rate=Decimal(str(t["rate"])),
            cap=Decimal(str(t["cap"])),
        )
        for t in tiers_raw
    )
    return FormulaConstants(
        ontario_health_premium_tiers=tiers,
        bc_reduction_low=_residue_value(fc, "bc_tax_reduction", "low"),
        bc_reduction_high=_residue_value(fc, "bc_tax_reduction", "high"),
        bc_reduction_rate=_residue_value(fc, "bc_tax_reduction", "rate"),
        alberta_k5p_threshold=_residue_value(fc, "alberta_k5p", "threshold"),
        alberta_k5p_rate=_residue_value(fc, "alberta_k5p", "rate"),
        yukon_k4p_rate=_residue_value(fc, "yukon_k4p", "rate"),
        ontario_tax_reduction_per_dependant=_residue_value(
            fc, "ontario_tax_reduction_per_dependant"
        ),
        employer_ei_multiplier=_residue_value(fc, "employer_ei_multiplier"),
    )


def formula_constants_from_config(config: TaxConfig) -> FormulaConstants:
    """Parse a resolved edition config's residue into a :class:`FormulaConstants`.

    Raises:
        ValueError: If any consumed residue value is missing; call
            :func:`validate_config_completeness` first to report all gaps.
    """
    return _formula_constants_from_dict(config.formula_constants)


def default_formula_constants() -> FormulaConstants:
    """The cited default residue (2026-01) for a CSV-only edition with no config."""
    return _formula_constants_from_dict(_build_formula_constants())


def quebec_params_from_config(config: TaxConfig) -> QuebecTaxParams | None:
    """Parse a config's ``quebec`` residue into :class:`QuebecTaxParams`, or ``None``.

    Returns ``None`` when the config carries no ``quebec`` section (a CSV-only or
    older config), signalling the boundary to fall back to the in-code
    Revenu Québec edition (:func:`resolve_quebec_tax_params`). A *partial* section
    raises.
    """
    q = config.quebec
    if not q:
        return None
    brackets_raw = q.get("brackets")
    if not isinstance(brackets_raw, list) or not brackets_raw:
        raise ValueError("tax config 'quebec' residue is missing 'brackets'")
    brackets = tuple(
        QuebecTaxBracket(
            threshold=Decimal(str(b["threshold"])),
            rate=Decimal(str(b["rate"])),
            constant=Decimal(str(b["constant"])),
        )
        for b in brackets_raw
    )
    return QuebecTaxParams(
        label=config.label,
        effective_start=config.effective_start,
        source=config.source_edition or f"tax config {config.label}",
        brackets=brackets,
        basic_personal_amount=_residue_value(q, "basic_personal_amount"),
        credit_rate=_residue_value(q, "credit_rate"),
        worker_deduction_rate=_residue_value(q, "worker_deduction_rate"),
        worker_deduction_annual_max=_residue_value(q, "worker_deduction_annual_max"),
        federal_abatement=_residue_value(q, "federal_abatement"),
        ftq_rate=_residue_value(q, "ftq_rate"),
        fondaction_rate=_residue_value(q, "fondaction_rate"),
    )


def assemble_tax_config(
    cra: CraData,
    *,
    label: str,
    effective_start: date,
    source_edition: str = "",
    builder: str = "downloader",
    csv_source_checksum: str | None = None,
) -> TaxConfig:
    """Build a consolidated :class:`TaxConfig` from parsed CRA data + the residue.

    Args:
        cra: The parsed CRA data (from :func:`...data.loader.load_cra_data`).
        label: The edition label (e.g. ``"2026-01"``).
        effective_start: The date the edition takes effect.
        source_edition: Human-readable source citation.
        builder: Who produced the file (``"downloader"`` / ``"manual"``).
        csv_source_checksum: The edition's CSV ``source_checksum`` if known.

    Returns:
        The assembled :class:`TaxConfig`.
    """
    return TaxConfig(
        label=label,
        effective_start=effective_start,
        source_edition=source_edition,
        cra=CraDataModel.from_cra_data(cra),
        formula_constants=_build_formula_constants(),
        quebec=_build_quebec_params(),
        provenance=ConfigProvenance(builder=builder, csv_source_checksum=csv_source_checksum),
    )


def cra_data_from_config(config: TaxConfig) -> CraData:
    """Return the runtime :class:`CraData` reconstructed from a config's ``cra`` half."""
    return config.cra.to_cra_data()


# The provinces/territories the engine calculates for. Kept local (not imported
# from ``engine.interface``) to avoid an import cycle — ``interface`` imports this
# module for its edition-data loader.
_NON_QC_PROVINCES: tuple[str, ...] = (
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
)


# The consumed non-Quebec residue every config must carry. Each entry
# is a cited-value path plus a human-readable label. The ``bpaf``/``bpamb`` provenance
# residue is intentionally excluded — no formula consumes it.
_REQUIRED_RESIDUE: tuple[tuple[tuple[str, ...], str], ...] = (
    (("bc_tax_reduction", "low"), "BC tax-reduction low breakpoint (formula residue)"),
    (("bc_tax_reduction", "high"), "BC tax-reduction high breakpoint (formula residue)"),
    (("bc_tax_reduction", "rate"), "BC tax-reduction rate (formula residue)"),
    (("alberta_k5p", "threshold"), "Alberta K5P threshold (formula residue)"),
    (("alberta_k5p", "rate"), "Alberta K5P rate (formula residue)"),
    (("yukon_k4p", "rate"), "Yukon K4P rate (formula residue)"),
    (
        ("ontario_tax_reduction_per_dependant",),
        "Ontario tax-reduction per-dependant amount (formula residue)",
    ),
    (("employer_ei_multiplier",), "employer EI multiplier (formula residue)"),
)

# The Quebec residue keys required when a ``quebec`` section is present (a config may
# omit the whole section and fall back to the in-code Revenu Québec edition).
_REQUIRED_QUEBEC_RESIDUE: tuple[str, ...] = (
    "basic_personal_amount",
    "credit_rate",
    "worker_deduction_rate",
    "worker_deduction_annual_max",
    "federal_abatement",
    "ftq_rate",
    "fondaction_rate",
)


# ---------------------------------------------------------------------------
# The config-key ↔ ``tax-items-reference.md`` lockstep.
#
# ``CONFIG_KEY_INVENTORY`` is the single canonical list of dotted PDF-transcribed
# residue keys the hosted config carries. It anchors a three-way cross-check
# (``tests/test_tax_config_lockstep.py``) that fails on drift:
#
#   * every key here appears verbatim in ``documentation/tax-items-reference.md`` (a key
#     can never enter the config without being documented + cited);
#   * every residue value the engine *consumes* (:data:`_REQUIRED_RESIDUE` /
#     :data:`_REQUIRED_QUEBEC_RESIDUE`, plus the two tiered-list keys) maps to a
#     key here (the engine can't read a residue that isn't inventoried/documented);
#   * every non-provenance key here resolves in a freshly-assembled config, so the
#     inventory can't list a key the config does not actually produce.
#
# When adding a residue key: add it here AND to ``tax-items-reference.md`` in the
# same change. The CSV-auto ``cra.*`` tree is provenance-cited by the CSV manifest
# hash (not per leaf), so it is documented as a tree, not enumerated here.
# ---------------------------------------------------------------------------
CONFIG_KEY_INVENTORY: tuple[str, ...] = (
    # formula_constants — federal/provincial PDF-transcribed residue.
    "formula_constants.bpaf",  # provenance only (clawback not applied at source)
    "formula_constants.bpamb",  # provenance only
    "formula_constants.ontario_health_premium_tiers",
    "formula_constants.bc_tax_reduction",
    "formula_constants.alberta_k5p",
    "formula_constants.yukon_k4p",
    "formula_constants.ontario_tax_reduction_per_dependant",
    "formula_constants.employer_ei_multiplier",
    # quebec — Quebec provincial-tax residue (TP-1015.F-V).
    "quebec.brackets",
    "quebec.basic_personal_amount",
    "quebec.credit_rate",
    "quebec.worker_deduction_rate",
    "quebec.worker_deduction_annual_max",
    "quebec.federal_abatement",
    "quebec.ftq_rate",
    "quebec.fondaction_rate",
)

# Inventory keys carried for provenance only — no formula consumes them, so they
# are exempt from the "must be a consumed residue" direction of the lockstep.
PROVENANCE_ONLY_CONFIG_KEYS: frozenset[str] = frozenset(
    {"formula_constants.bpaf", "formula_constants.bpamb"}
)


def validate_config_completeness(config: TaxConfig) -> list[str]:
    """Return a list of missing pieces that would break calculation, empty if OK.

    Checks that a config carries everything the engine needs to run a pay run: the
    edition-sourced ``cra`` half (federal/provincial tables, CPP/EI/QPIP) **and** the
    PDF-transcribed ``formula_constants`` residue the engine now reads from the config
    (Ontario Health Premium tiers, BC/Alberta/Yukon credit constants, the
    Ontario factor-Y per-dependant amount, and the employer EI multiplier). A
    non-empty result means importing/using the config will fail for at least some pay
    runs (the operator is warned; the specific piece is named). The ``bpaf``/``bpamb``
    provenance residue is not required (no formula consumes it); the Quebec residue is
    required only when the config carries a ``quebec`` section at all (otherwise the
    engine falls back to the in-code Revenu Québec edition).

    Args:
        config: The tax-config to validate.

    Returns:
        Human-readable descriptions of missing required data (e.g.
        ``"federal income-tax brackets"``, ``"ON claim-code table"``,
        ``"Yukon K4P rate (formula residue)"``), or an empty list when complete.
    """
    cra = config.cra
    problems: list[str] = []

    # Federal + statutory pieces every pay run needs.
    if not cra.federal.brackets:
        problems.append("federal income-tax brackets")
    if not cra.federal_claim_codes:
        problems.append("federal claim-code table")
    if cra.cpp is None:
        problems.append("CPP parameters")
    if cra.ei is None:
        problems.append("EI parameters")

    # Per-province tables (a run for a province with no table would fail).
    for province in _NON_QC_PROVINCES:
        jurisdiction = cra.provinces.get(province)
        if jurisdiction is None or not jurisdiction.brackets:
            problems.append(f"{province} income-tax brackets")
        if not cra.provincial_claim_codes.get(province):
            problems.append(f"{province} claim-code table")

    # Quebec-only tables (needed for QC pay runs).
    if cra.qpp is None:
        problems.append("QPP parameters (Quebec)")
    if cra.ei_qc is None:
        problems.append("Quebec EI parameters")
    if cra.qpip is None:
        problems.append("QPIP parameters (Quebec)")

    # PDF-transcribed residue the engine reads from the config.
    fc = config.formula_constants
    tiers = fc.get("ontario_health_premium_tiers")
    if not isinstance(tiers, list) or not tiers:
        problems.append("Ontario Health Premium tiers (formula residue)")
    for path, label in _REQUIRED_RESIDUE:
        if not _residue_present(fc, *path):
            problems.append(label)

    # Quebec residue: required only when a ``quebec`` section is present (a partial
    # section would raise on a QC pay run; a wholly-absent one falls back in-code).
    quebec = config.quebec
    if quebec:
        brackets = quebec.get("brackets")
        if not isinstance(brackets, list) or not brackets:
            problems.append("Quebec tax brackets (formula residue)")
        for key in _REQUIRED_QUEBEC_RESIDUE:
            if not _residue_present(quebec, key):
                problems.append(f"Quebec {key} (formula residue)")

    return problems


def config_to_json(config: TaxConfig) -> str:
    """Serialize a :class:`TaxConfig` to indented JSON (Decimals as strings)."""
    return json.dumps(config.model_dump(mode="json"), indent=2, ensure_ascii=False)


def config_from_json(text: str) -> TaxConfig:
    """Parse and validate a :class:`TaxConfig` from JSON text.

    Raises:
        pydantic.ValidationError: If the JSON does not satisfy the schema.
        json.JSONDecodeError: If the text is not valid JSON.
    """
    return TaxConfig.model_validate(json.loads(text))


def write_tax_config(config: TaxConfig, path: Path) -> None:
    """Write a :class:`TaxConfig` to ``path`` as UTF-8 JSON."""
    path.write_text(config_to_json(config), encoding="utf-8")


def load_tax_config(path: Path) -> TaxConfig:
    """Read and validate a :class:`TaxConfig` from ``path``."""
    return config_from_json(path.read_text(encoding="utf-8"))


def build_edition_config(
    data_dir: Path,
    *,
    label: str,
    effective_start: date,
    source_edition: str = "",
    csv_source_checksum: str | None = None,
    builder: str = "downloader",
) -> TaxConfig:
    """Assemble the consolidated config for an edition directory of CRA CSVs.

    Parses the 21 CRA CSVs in ``data_dir`` (via the vendored loader) and merges
    them with the PDF-transcribed residue into a :class:`TaxConfig`.

    Args:
        data_dir: An edition directory holding the CRA CSVs.
        label: The edition label (e.g. ``"2026-01"``).
        effective_start: The date the edition takes effect.
        source_edition: Human-readable source citation (defaults to a label-based
            string when empty).
        csv_source_checksum: The edition's CSV ``source_checksum`` if known.
        builder: Who produced the file (``"downloader"`` / ``"manual"``).

    Returns:
        The assembled :class:`TaxConfig`.

    Raises:
        Exception: Whatever the CSV loader raises if the directory is missing
            files or the CRA CSV format has drifted (the caller decides whether
            that is fatal).
    """
    # Imported here (not at module top) to keep the vendored loader dependency
    # local to config assembly; the loader pulls in the CRA CSV parsing stack.
    from payette.engine.vendor.payroll_calc.data.loader import load_cra_data

    cra = load_cra_data(data_dir)
    return assemble_tax_config(
        cra,
        label=label,
        effective_start=effective_start,
        source_edition=source_edition or f"CRA edition {label}",
        builder=builder,
        csv_source_checksum=csv_source_checksum,
    )


def build_and_write_edition_config(
    data_dir: Path,
    *,
    label: str,
    effective_start: date,
    source_edition: str = "",
    csv_source_checksum: str | None = None,
    builder: str = "downloader",
) -> Path:
    """Assemble the edition's config and write it to ``data_dir/tax_config.json``.

    Returns:
        The path of the written ``tax_config.json``.

    Raises:
        Exception: If assembly (CSV parsing) or the write fails.
    """
    config = build_edition_config(
        data_dir,
        label=label,
        effective_start=effective_start,
        source_edition=source_edition,
        csv_source_checksum=csv_source_checksum,
        builder=builder,
    )
    path = data_dir / TAX_CONFIG_FILENAME
    write_tax_config(config, path)
    return path
