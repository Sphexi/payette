"""Quebec engine tests — penny-for-penny against Revenu Québec worked examples.

The authoritative offline oracle for the Quebec engine is the set
of **worked examples printed in Revenu Québec guide TP-1015.F-V (2026-01)** — the
same role the vendored engine's CRA cross-check plays for the federal side. Each
example below cites its appendix/page. QPP/QPP2 cap behaviour comes from Appendix 3;
the Quebec income-tax figure from Appendix 1; the K2Q credit anchor from the
research-confirmed CRA T4127 worked figure. The live WebRAS/WinRAS cross-check
(``tools/webras_validate``) is a separate, manual, dev-only oracle.

QPP/QPP2/QPIP/Quebec-EI parameters come from the CRA edition data at runtime; here
they are constructed directly with the confirmed 2026 values (the CRA CSVs are
Crown-copyright and gitignored, so tests never depend on them). Federal-for-Quebec
tax (K2Q + 16.5% abatement) is exercised structurally but its penny-for-penny
agreement is validated via CRA PDOC (Quebec mode) in ``tools/pdoc_validate`` — not
asserted here against a hand-keyed federal figure.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from payette.engine import interface as _interface
from payette.engine.quebec.calculator import (
    QuebecBonusNotSupportedError,
    _factor_k2q,
    calculate_quebec,
)
from payette.engine.quebec.params import (
    QuebecTaxParamsUnavailableError,
    resolve_quebec_tax_params,
)
from payette.engine.tax_config import default_formula_constants as _default_fc
from payette.engine.vendor.payroll_calc.data.schema import (
    ClaimCode,
    CppParams,
    CraData,
    EiParams,
    JurisdictionParams,
    QpipParams,
    TaxBracket,
)

# ── 2026 CRA/RQ parameters (confirmed; see the research citations in
#    engine/quebec/params.py and the module docstring). ──


def _qpp_2026() -> CppParams:
    """QPP params for 2026 (TP-1015.F-V p.7 / CRA Tables 8.3-8.6, QPP rows)."""
    return CppParams(
        ympe=Decimal("74600"),
        basic_exemption=Decimal("3500"),
        ymce=Decimal("71100"),
        total_rate=Decimal("0.0630"),
        max_total=Decimal("4479.30"),
        base_rate=Decimal("0.0530"),
        max_base=Decimal("3768.30"),
        first_additional_rate=Decimal("0.0100"),
        max_first_additional=Decimal("711.00"),
        yampe=Decimal("85000"),
        second_additional_rate=Decimal("0.0400"),
        max_second_additional=Decimal("416.00"),
    )


def _ei_qc_2026() -> EiParams:
    """Quebec (reduced-rate) EI params for 2026 (ESDC/CEIC 2026 rate notice)."""
    return EiParams(
        max_insurable=Decimal("68900"),
        employee_rate=Decimal("0.0130"),
        employer_rate=Decimal("0.0182"),
        max_employee_premium=Decimal("895.70"),
        max_employer_premium=Decimal("1253.98"),
    )


def _qpip_2026() -> QpipParams:
    """QPIP params for 2026 (TP-1015.F-V p.7 / RQ QPIP page)."""
    return QpipParams(
        max_insurable=Decimal("103000"),
        employee_rate=Decimal("0.0043"),
        employer_rate=Decimal("0.00602"),
        max_employee_premium=Decimal("442.90"),
        max_employer_premium=Decimal("620.06"),
    )


def _fake_bundle(cra: CraData | None = None) -> _interface._EditionBundle:
    """Wrap a fake CraData in an edition bundle; QC uses the in-code
    Revenu Quebec fallback via ``quebec=None`` so results match the pre-refactor path."""
    return _interface._EditionBundle(
        cra=cra if cra is not None else _fake_cra(),
        constants=_default_fc(),
        quebec=None,
    )


def _fake_cra() -> CraData:
    """A CraData carrying the confirmed 2026 QPP/Quebec-EI/QPIP + a minimal federal.

    The federal block is only enough for the federal-for-Quebec path to run (its
    figures are not asserted — see the module docstring).
    """
    cra = CraData()
    cra.qpp = _qpp_2026()
    cra.ei_qc = _ei_qc_2026()
    cra.qpip = _qpip_2026()
    cra.federal = JurisdictionParams(
        brackets=[
            TaxBracket(threshold=Decimal("0"), rate=Decimal("0.14"), constant=Decimal("0")),
        ],
        cea=Decimal("1471"),
    )
    cra.federal_claim_codes = [
        ClaimCode(code=1, tc_from=None, tc_to=None, tc=Decimal("16452"), k1=Decimal("2303.28")),
    ]
    return cra


_QC_PARAMS = resolve_quebec_tax_params(date(2026, 1, 1))


def _calc(**overrides: object) -> object:
    """Call calculate_quebec with sensible defaults, overridable per test."""
    kwargs: dict[str, object] = {
        "P": 26,
        "gross": Decimal("4000"),
        "pensionable": Decimal("4000"),
        "insurable": Decimal("4000"),
        "federal_claim_code": 1,
        "rpp": Decimal("0"),
        "union_dues": Decimal("0"),
        "prescribed_zone": Decimal("0"),
        "annual_deductions": Decimal("0"),
        "additional_tax": Decimal("0"),
        "bonus": Decimal("0"),
        "ytd_cpp": Decimal("0"),
        "ytd_cpp2": Decimal("0"),
        "ytd_ei": Decimal("0"),
        "ytd_pensionable": Decimal("0"),
        "ytd_qpip": Decimal("0"),
        "cpp_months": 12,
        "cra": _fake_cra(),
        "qc_params": _QC_PARAMS,
    }
    kwargs.update(overrides)
    return calculate_quebec(**kwargs)  # type: ignore[arg-type]


# ── Quebec income tax — Appendix 1 (TP-1015.F-V (2026-01), p.44) ──


def test_quebec_income_tax_appendix1_first_pays() -> None:
    """$4,000 biweekly, RPP $200, E=$21,830, FTQ $100/pay, Fondaction $150/pay.

    Revenu Québec Appendix 1 (p.44): the Quebec income tax to withhold is $444.51
    (I = $96,345.08, Y = $11,557.37, A = Y/26 = $444.51).
    """
    result = _calc(
        rpp=Decimal("200"),
        e_amount=Decimal("21830"),
        ftq_shares_period=Decimal("100"),
        fondaction_shares_period=Decimal("150"),
    )
    assert result.quebec_tax == Decimal("444.51")


# ── QPP / QPP2 cap behaviour — Appendix 3 (TP-1015.F-V (2026-01), pp.49-51) ──


def test_qpp_regular_pay_appendix3() -> None:
    """$4,000 biweekly, first pay: QPP = $243.52, QPP2 = $0 (below YMPE)."""
    result = _calc()
    assert result.qpp_total == Decimal("243.52")
    assert result.qpp2 == Decimal("0.00")


def test_qpp_base_cap_reached_19th_pay() -> None:
    """19th pay (YTD QPP $4,383.36, YTD pensionable $72,000): QPP $95.94, QPP2 $56."""
    result = _calc(
        ytd_cpp=Decimal("4383.36"),
        ytd_pensionable=Decimal("72000"),
    )
    assert result.qpp_total == Decimal("95.94")
    assert result.qpp2 == Decimal("56.00")


def test_qpp_base_maxed_qpp2_running_20th_pay() -> None:
    """20th pay (QPP base maxed): QPP $0, QPP2 $160."""
    result = _calc(
        ytd_cpp=Decimal("4479.30"),
        ytd_cpp2=Decimal("56.00"),
        ytd_pensionable=Decimal("76000"),
    )
    assert result.qpp_total == Decimal("0.00")
    assert result.qpp2 == Decimal("160.00")


# ── QPIP + Quebec EI + employer QPIP ──


def test_qpip_premium_and_quebec_ei() -> None:
    """$4,000 insurable: QPIP = 0.43% x 4000 = $17.20; Quebec EI = 1.30% = $52.00."""
    result = _calc()
    assert result.qpip == Decimal("17.20")
    assert result.quebec_ei == Decimal("52.00")
    # Employer QPIP is computed in the remittance path, not on QuebecCalcResult;
    # it is covered by test_quebec_employer_qpip_via_boundary (same 24.08 figure).


def test_qpip_respects_annual_maximum() -> None:
    """QPIP is capped at the annual maximum less YTD ($442.90 ceiling)."""
    result = _calc(insurable=Decimal("4000"), ytd_qpip=Decimal("442.80"))
    assert result.qpip == Decimal("0.10")  # only $0.10 of headroom left


# ── Factor K2Q (federal credit for base QPP + Quebec EI + QPIP) ──


def test_factor_k2q_worked_figure() -> None:
    """CRA T4127 worked K2Q for a $60,000/yr Quebec employee (2026) = $564.55.

    Base QPP 0.14 x $2,994.50 = $419.23; Quebec EI 0.14 x $780 = $109.20;
    QPIP 0.14 x $258 = $36.12 (all below their maximums). Evaluated at P=1 with the
    annual amounts as the per-"period" figures.
    """
    cra = _fake_cra()
    k2q = _factor_k2q(
        qpp_total=Decimal("3559.50"),  # 6.30% x (60000 - 3500)
        quebec_ei=Decimal("780.00"),  # 1.30% x 60000
        qpip=Decimal("258.00"),  # 0.43% x 60000
        P=1,
        cra=cra,
        PM=12,
    )
    assert k2q == Decimal("564.55")


# ── Federal-for-Quebec: abatement is applied (structural) ──


def test_federal_tax_is_nonnegative_and_present() -> None:
    """A high-income QC employee has a positive, abated federal tax figure.

    Penny accuracy of the federal figure is validated via CRA PDOC (Quebec mode),
    not asserted here; this only guards that the federal path runs and applies the
    abatement (federal tax stays finite and non-negative).
    """
    result = _calc(gross=Decimal("5000"))
    assert result.federal_tax >= Decimal("0")
    assert result.total_tax == result.federal_tax + result.quebec_tax


# ── Guards ──


def test_bonus_is_refused() -> None:
    """A Quebec bonus/retroactive payment is refused (not yet implemented)."""
    with pytest.raises(QuebecBonusNotSupportedError):
        _calc(bonus=Decimal("1000"))


def test_quebec_params_resolve_before_first_edition_raises() -> None:
    """Resolving Quebec params before any edition's effective date raises."""
    with pytest.raises(QuebecTaxParamsUnavailableError):
        resolve_quebec_tax_params(date(2025, 12, 31))


def test_quebec_params_2026() -> None:
    """The 2026-01 Quebec edition carries the confirmed basic personal amount."""
    params = resolve_quebec_tax_params(date(2026, 6, 30))
    assert params.label == "2026-01"
    assert params.basic_personal_amount == Decimal("18952")
    assert params.brackets[0].rate == Decimal("0.14")


def test_negative_income_still_withholds_only_l() -> None:
    """When RPP exceeds gross (I floors at 0), only the additional tax L is withheld."""
    result = _calc(
        gross=Decimal("1000"),
        rpp=Decimal("2000"),  # F > G ⇒ I floors to 0
        additional_tax=Decimal("25.00"),
    )
    assert result.quebec_tax == Decimal("25.00")  # Y=0 ⇒ A = 0 + L


# ── Boundary end-to-end: calculate() with a QC DeductionRequest ──


def test_boundary_qc_calculate_maps_all_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    """calculate() dispatches a QC request and maps QPP/QPP2/EI/QPIP/tax correctly."""
    from datetime import date as _date

    from payette.engine import interface
    from payette.engine.editions import Edition
    from payette.engine.interface import QUEBEC, DeductionRequest, calculate

    monkeypatch.setattr(interface, "_load_edition_bundle", lambda *_a, **_k: _fake_bundle())
    edition = Edition(id=1, label="2026-01", effective_start=_date(2026, 1, 1))

    resp = calculate(
        DeductionRequest(province=QUEBEC, pay_period=26, gross_pay=Decimal("4000")),
        edition,
        cra_data_dir=None,
    )
    # QPP → cpp_total, QPP2 → cpp2, Quebec EI → ei_premium, QPIP → qpip_premium.
    assert resp.cpp_total == Decimal("243.52")
    assert resp.cpp2 == Decimal("0.00")
    assert resp.ei_premium == Decimal("52.00")
    assert resp.qpip_premium == Decimal("17.20")
    assert resp.total_deductions == (
        resp.total_tax + resp.cpp_total + resp.cpp2 + resp.ei_premium + resp.qpip_premium
    )


def test_boundary_qc_personal_amount_is_carried(monkeypatch: pytest.MonkeyPatch) -> None:
    """A supplied quebec_personal_amount changes the Quebec tax (not silently ignored)."""
    from datetime import date as _date

    from payette.engine import interface
    from payette.engine.editions import Edition
    from payette.engine.interface import QUEBEC, DeductionRequest, calculate

    monkeypatch.setattr(interface, "_load_edition_bundle", lambda *_a, **_k: _fake_bundle())
    edition = Edition(id=1, label="2026-01", effective_start=_date(2026, 1, 1))

    base = calculate(
        DeductionRequest(province=QUEBEC, pay_period=26, gross_pay=Decimal("4000")),
        edition,
    )
    higher_e = calculate(
        DeductionRequest(
            province=QUEBEC,
            pay_period=26,
            gross_pay=Decimal("4000"),
            quebec_personal_amount=Decimal("40000"),
        ),
        edition,
    )
    # A larger personal amount ⇒ a larger credit ⇒ strictly less Quebec tax.
    assert higher_e.provincial_tax < base.provincial_tax


def test_boundary_qc_missing_qpip_table_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A QC request against an edition missing the QPIP table raises, never guesses."""
    from datetime import date as _date

    from payette.engine import interface
    from payette.engine.editions import Edition
    from payette.engine.interface import (
        QUEBEC,
        DeductionRequest,
        MissingAnnualMaximumsError,
        calculate,
    )

    cra = _fake_cra()
    cra.qpip = None
    monkeypatch.setattr(interface, "_load_edition_bundle", lambda *_a, **_k: _fake_bundle(cra))
    edition = Edition(id=1, label="2026-01", effective_start=_date(2026, 1, 1))

    with pytest.raises(MissingAnnualMaximumsError):
        calculate(
            DeductionRequest(province=QUEBEC, pay_period=26, gross_pay=Decimal("4000")),
            edition,
        )


def test_quebec_employer_qpip_via_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    """quebec_employer_qpip() scales the employee premium by the rate ratio (=1.4)."""
    from datetime import date as _date

    from payette.engine import interface
    from payette.engine.editions import Edition
    from payette.engine.interface import quebec_employer_qpip

    monkeypatch.setattr(interface, "_load_edition_bundle", lambda *_a, **_k: _fake_bundle())
    edition = Edition(id=1, label="2026-01", effective_start=_date(2026, 1, 1))

    assert quebec_employer_qpip(Decimal("17.20"), edition) == Decimal("24.08")
    assert quebec_employer_qpip(Decimal("0"), edition) == Decimal("0")
