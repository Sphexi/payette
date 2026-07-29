"""Tests for the fillable-PDF field-map builders (§26 layouts).

Pure ``{field_name: value}`` dict assertions against
:func:`~payette.output.layouts.t4_fill.t4_instance`,
:func:`~payette.output.layouts.t4sum_fill.t4_summary_instance`, and
:func:`~payette.output.layouts.rl1_fill.rl1_instance` — no PDF is rendered or
read here (that is :mod:`tests.test_form_fill`'s job). These builders map
already-validated data objects to AcroForm field names; no tax logic lives in
them, so the assertions are about *which field gets which value*,
not about the values' correctness (that is covered by
:mod:`tests.test_output_t4` / :mod:`tests.test_rl1`).
"""

from __future__ import annotations

from decimal import Decimal

from payette.formatting import format_sin
from payette.models.rl1 import RL1Slip
from payette.output.form_fill import form_money
from payette.output.layouts.rl1_fill import rl1_instance
from payette.output.layouts.t4_fill import t4_instance
from payette.output.layouts.t4sum_fill import t4_summary_instance
from payette.output.t4 import T4SlipData, T4SummaryData
from payette.output.t4_xml import OtherInfo

# ── fixtures/builders ────────────────────────────────────────────────────────


def _on_slip(**over: object) -> T4SlipData:
    base: dict[str, object] = {
        "tax_year": 2025,
        "employer_name": "Acme Widgets",
        "employer_account": "123456789RP0001",
        "employer_address_lines": ["1 Industrial Rd"],
        "employee_name": "John Smith",
        "employee_first_name": "John",
        "employee_last_name": "Smith",
        "employee_sin": "046454286",
        "employee_address_lines": ["9 Elm Ave"],
        "province_of_employment": "ON",
        "box_14_employment_income": Decimal("52000.00"),
        "box_16_employee_cpp": Decimal("3200.00"),
        "box_16a_employee_cpp2": Decimal("50.00"),
        "box_18_employee_ei": Decimal("860.00"),
        "box_22_income_tax": Decimal("8000.00"),
        "box_24_ei_insurable": Decimal("52000.00"),
        "box_26_cpp_pensionable": Decimal("52000.00"),
    }
    base.update(over)
    return T4SlipData(**base)  # type: ignore[arg-type]


def _qc_slip(**over: object) -> T4SlipData:
    base: dict[str, object] = {
        "tax_year": 2025,
        "employer_name": "Fromagerie Québécoise",
        "employee_name": "Marie Tremblay",
        "employee_first_name": "Marie",
        "employee_last_name": "Tremblay",
        "employee_sin": "046454286",
        "province_of_employment": "QC",
        "box_14_employment_income": Decimal("52000.00"),
        "box_17_employee_qpp": Decimal("3000.00"),
        "box_17a_employee_qpp2": Decimal("150.00"),
        "box_55_qpip_premiums": Decimal("120.00"),
        "box_56_qpip_insurable": Decimal("52000.00"),
    }
    base.update(over)
    return T4SlipData(**base)  # type: ignore[arg-type]


def _t4_field(slip: str, *containers: str) -> str:
    """Build the expected fully-qualified T4 field name.

    Mirrors the field-naming rule documented on
    :mod:`payette.output.layouts.t4_fill`: every leaf lives under
    ``form1[0].Page1[0].<slip>[0]...`` and is always prefixed ``Slip1`` even
    inside the ``Slip2`` container (an XFA artifact of the real form).
    """
    parts = ".".join(f"{c}[0]" for c in containers)
    return f"form1[0].Page1[0].{slip}[0].{parts}"


_SLIPS = ("Slip1", "Slip2")


# ── t4_instance ───────────────────────────────────────────────────────────────


class TestT4Instance:
    def test_on_slip_has_box14_and_cpp_boxes(self) -> None:
        data = _on_slip()
        values = t4_instance(data)
        for slip in _SLIPS:
            assert values[_t4_field(slip, "Box14", "Slip1Box14")] == form_money(
                data.box_14_employment_income
            )
            assert values[_t4_field(slip, "Box16", "Slip1Box16")] == form_money(
                data.box_16_employee_cpp
            )
            assert values[_t4_field(slip, "Box16A", "Slip1Box16A")] == form_money(
                data.box_16a_employee_cpp2
            )

    def test_on_slip_omits_qpip_boxes(self) -> None:
        values = t4_instance(_on_slip())
        for slip in _SLIPS:
            assert _t4_field(slip, "Box17", "Slip1Box17") not in values
            assert _t4_field(slip, "Box17A", "Slip1Box17A") not in values
            assert _t4_field(slip, "Box55", "Slip1Box55") not in values
            assert _t4_field(slip, "Box56", "Slip1Box56") not in values

    def test_qc_slip_has_qpp_and_qpip_boxes(self) -> None:
        data = _qc_slip()
        values = t4_instance(data)
        for slip in _SLIPS:
            assert values[_t4_field(slip, "Box17", "Slip1Box17")] == form_money(
                data.box_17_employee_qpp
            )
            assert values[_t4_field(slip, "Box17A", "Slip1Box17A")] == form_money(
                data.box_17a_employee_qpp2
            )
            assert values[_t4_field(slip, "Box55", "Slip1Box55")] == form_money(
                data.box_55_qpip_premiums
            )
            assert values[_t4_field(slip, "Box56", "Slip1Box56")] == form_money(
                data.box_56_qpip_insurable
            )

    def test_qc_slip_omits_federal_cpp_boxes(self) -> None:
        values = t4_instance(_qc_slip())
        for slip in _SLIPS:
            assert _t4_field(slip, "Box16", "Slip1Box16") not in values
            assert _t4_field(slip, "Box16A", "Slip1Box16A") not in values

    def test_box28_cpp_checkbox_present_only_when_exempt(self) -> None:
        cpp_key = _t4_field("Slip1", "Box28", "CPP_CheckBox", "Slip1CPP")
        ei_key = _t4_field("Slip1", "Box28", "EI_CheckBox", "Slip1EI")

        exempt = t4_instance(_on_slip(box_28_cpp_exempt=True))
        assert exempt[cpp_key] == "/1"
        assert ei_key not in exempt

        not_exempt = t4_instance(_on_slip())
        assert cpp_key not in not_exempt
        assert ei_key not in not_exempt

    def test_box28_ei_checkbox_present_only_when_exempt(self) -> None:
        ei_key = _t4_field("Slip1", "Box28", "EI_CheckBox", "Slip1EI")
        exempt = t4_instance(_on_slip(box_28_ei_exempt=True))
        assert exempt[ei_key] == "/1"

    def test_box45_dental_code_present_as_code_string_when_set(self) -> None:
        key = _t4_field("Slip1", "Box45", "DropDownList")
        values = t4_instance(_on_slip(dental_benefit_code=2))
        assert values[key] == "2"

        no_dental = t4_instance(_on_slip())
        assert key not in no_dental

    def test_other_information_code_amount_pairs_present(self) -> None:
        info = OtherInfo(code=30, amount=Decimal("600.00"))
        values = t4_instance(_on_slip(other_information=[info]))
        for slip in _SLIPS:
            code_key = _t4_field(slip, "OtherInformation", "Box1", "Slip1Box1")
            amount_key = _t4_field(slip, "OtherInformation", "Amount1", "Slip1Amount1")
            assert values[code_key] == "30"
            assert values[amount_key] == form_money(Decimal("600.00"))

    def test_no_other_information_omits_the_pair(self) -> None:
        values = t4_instance(_on_slip())
        code_key = _t4_field("Slip1", "OtherInformation", "Box1", "Slip1Box1")
        assert code_key not in values

    def test_employee_name_and_sin_present(self) -> None:
        values = t4_instance(_on_slip())
        last_key = _t4_field("Slip1", "Employee", "LastName", "Slip1LastName")
        first_key = _t4_field("Slip1", "Employee", "FirstName", "Slip1FirstName")
        sin_key = _t4_field("Slip1", "Box12", "Slip1Box12")
        assert values[last_key] == "Smith"
        assert values[first_key] == "John"
        assert values[sin_key] == format_sin("046454286")

    def test_values_duplicated_across_both_slip_containers(self) -> None:
        data = _on_slip()
        values = t4_instance(data)
        key1 = _t4_field("Slip1", "Box14", "Slip1Box14")
        key2 = _t4_field("Slip2", "Box14", "Slip1Box14")
        assert key1 in values
        assert key2 in values
        assert key1 != key2
        assert values[key1] == values[key2] == form_money(data.box_14_employment_income)


# ── t4_summary_instance ──────────────────────────────────────────────────────


class TestT4SummaryInstance:
    def _summary(self, **over: object) -> T4SummaryData:
        base: dict[str, object] = {
            "tax_year": 2025,
            "employer_name": "Acme Widgets",
            "employer_account": "123456789RP0001",
            "slip_count": 3,
            "total_employment_income": Decimal("156000.00"),
            "total_employee_cpp": Decimal("9600.00"),
            "total_income_tax": Decimal("24000.00"),
            "employer_cpp": Decimal("9600.00"),
            "employer_ei": Decimal("3612.00"),
            "total_reported_deductions": Decimal("48000.00"),
        }
        base.update(over)
        return T4SummaryData(**base)  # type: ignore[arg-type]

    def test_line88_is_the_slip_count_as_a_string(self) -> None:
        values = t4_summary_instance(self._summary(slip_count=3))
        assert values["form1[0].Page1[0].Border[0].LeftFields[0].Line88[0].Box88[0]"] == "3"

    def test_money_lines_render_through_form_money(self) -> None:
        data = self._summary()
        values = t4_summary_instance(data)
        line14 = "form1[0].Page1[0].Border[0].LeftFields[0].Line14[0].Box14[0]"
        line16 = "form1[0].Page1[0].Border[0].MiddleFields[0].Line16[0].Box16[0]"
        assert values[line14] == form_money(data.total_employment_income)
        assert values[line16] == form_money(data.total_employee_cpp)

    def test_proprietor_sin_present_when_set(self) -> None:
        values = t4_summary_instance(self._summary(proprietor_sins=["046454286"]))
        key = "form1[0].Page1[0].Border[0].SIN[0].Box74[0].Box74[0]"
        # Raw nine digits, not spaced (a comb field, unlike the T4 slip's box 12).
        assert values[key] == "046454286"

    def test_second_proprietor_sin_present_when_two_set(self) -> None:
        values = t4_summary_instance(self._summary(proprietor_sins=["046454286", "193456787"]))
        key75 = "form1[0].Page1[0].Border[0].SIN[0].Box75[0].Box74[0]"
        assert values[key75] == "193456787"

    def test_proprietor_sin_absent_when_empty(self) -> None:
        values = t4_summary_instance(self._summary(proprietor_sins=[]))
        key74 = "form1[0].Page1[0].Border[0].SIN[0].Box74[0].Box74[0]"
        key75 = "form1[0].Page1[0].Border[0].SIN[0].Box75[0].Box74[0]"
        assert key74 not in values
        assert key75 not in values


# ── rl1_instance ──────────────────────────────────────────────────────────────


class TestRl1Instance:
    def _slip(self, **over: object) -> RL1Slip:
        base: dict[str, object] = {
            "slip_type_code": "R",
            "last_name": "Tremblay",
            "first_name": "Marie",
            "sin": "046454286",
            "address_line1": "9 Rue Principale",
            "city": "Montréal",
            "province_code": "QC",
            "postal_code": "H2X1Y4",
            "box_a_employment_income": Decimal("50000.00"),
            "box_ba_qpp_contribution": Decimal("3000.00"),
            "box_bb_qpp2_contribution": Decimal("150.00"),
            "box_c_ei_premium": Decimal("800.00"),
            "box_d_rpp_contribution": Decimal("500.00"),
            "box_e_quebec_income_tax": Decimal("4000.00"),
            "box_f_union_dues": Decimal("250.00"),
            "box_g_qpp_pensionable_salary": Decimal("50000.00"),
            "box_h_qpip_premium": Decimal("220.00"),
            "box_i_qpip_eligible_salary": Decimal("50000.00"),
            "box_n_charitable_donations": Decimal("100.00"),
            "box_v_meals_lodging": Decimal("600.00"),
            "box_w_motor_vehicle": Decimal("450.00"),
        }
        base.update(over)
        return RL1Slip(**base)  # type: ignore[arg-type]

    def test_nas_is_raw_nine_digit_sin_not_spaced(self) -> None:
        values = rl1_instance(self._slip(sin="046454286"), employer_name="Fromagerie")
        assert values["nas"] == "046454286"
        # Not the T4-style grouped format — the RL-1 nas field is a comb field.
        assert values["nas"] != format_sin("046454286")

    def test_boxes_a_through_w_render_via_form_money(self) -> None:
        data = self._slip()
        values = rl1_instance(data, employer_name="Fromagerie")
        assert values["caseA"] == form_money(data.box_a_employment_income)
        assert values["caseB-A"] == form_money(data.box_ba_qpp_contribution)
        assert values["caseB-B"] == form_money(data.box_bb_qpp2_contribution)
        assert values["caseC"] == form_money(data.box_c_ei_premium)
        assert values["caseD"] == form_money(data.box_d_rpp_contribution)
        assert values["caseE"] == form_money(data.box_e_quebec_income_tax)
        assert values["caseF"] == form_money(data.box_f_union_dues)
        assert values["caseG"] == form_money(data.box_g_qpp_pensionable_salary)
        assert values["caseH"] == form_money(data.box_h_qpip_premium)
        assert values["caseI"] == form_money(data.box_i_qpip_eligible_salary)
        assert values["caseN"] == form_money(data.box_n_charitable_donations)
        assert values["caseV"] == form_money(data.box_v_meals_lodging)
        assert values["caseW"] == form_money(data.box_w_motor_vehicle)

    def test_code_releve_is_the_slip_type(self) -> None:
        values = rl1_instance(self._slip(slip_type_code="A"), employer_name="Fromagerie")
        assert values["codeReleve"] == "A"

    def test_recipient_and_employer_name_fields_present(self) -> None:
        values = rl1_instance(
            self._slip(last_name="Tremblay", first_name="Marie"),
            employer_name="Fromagerie Québécoise Inc",
        )
        assert values["nom1"] == "Tremblay"
        assert values["prenom1"] == "Marie"
        assert values["nom2"] == "Fromagerie Québécoise Inc"

    def test_rep_mirror_of_boxes_present(self) -> None:
        data = self._slip()
        values = rl1_instance(data, employer_name="Fromagerie")
        assert values["rep_caseA"] == values["caseA"] == form_money(data.box_a_employment_income)
        assert values["rep_caseE"] == values["caseE"] == form_money(data.box_e_quebec_income_tax)
        assert values["rep_nas"] == values["nas"] == "046454286"
        assert values["rep_codeReleve"] == values["codeReleve"] == "R"

    def test_employer_address_fields_present_when_given(self) -> None:
        values = rl1_instance(
            self._slip(),
            employer_name="Fromagerie",
            employer_line1="1 Rue de l'Usine",
            employer_city="Québec",
            employer_province="QC",
            employer_postal="G1A1A1",
        )
        assert values["rue2"] == "1 Rue de l'Usine"
        assert values["ville2"] == "Québec"
        assert values["province2"] == "QC"
        assert values["cp2"] == "G1A1A1"

    def test_employer_address_fields_absent_when_not_given(self) -> None:
        values = rl1_instance(self._slip(), employer_name="Fromagerie")
        assert "rue2" not in values
        assert "ville2" not in values
        assert "province2" not in values
        assert "cp2" not in values
