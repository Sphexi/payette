# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Centralised field-level help text for Payette's forms.

Every input field across the dialogs and views gets a short, plain-language
tooltip explaining what it is and what to enter. Keeping the strings here — one
mapping per form — makes them maintainable and testable in one place instead of
scattered inline in the widget code.

Conventions
-----------
* Each form has a ``dict[str, str]`` mapping a stable field key to its tooltip.
* Tooltips are one line, plain language, and static text (no value interpolation
  and no logging — PII-field help *describes* the field, it never echoes a
  value).
* :data:`WHATS_THIS` holds the handful of longer "What's This?" explanations for
  fields where a single line is genuinely insufficient (claim codes, remitter
  frequency, exempt flags).

The dialog/view code imports these and calls ``widget.setToolTip(...)`` (and, for
the longer strings, ``widget.setWhatsThis(...)``).
"""

from __future__ import annotations

# --------------------------------------------------------------------------- #
# Employer profile  (ui/dialogs/employer_dialog.py)
# --------------------------------------------------------------------------- #
EMPLOYER: dict[str, str] = {
    "legal_name": "The employer's full legal name, exactly as registered with the CRA.",
    "operating_name": "The trade or operating name, if different from the legal name. Optional.",
    "business_number": "The 9-digit CRA Business Number (BN). Digits only.",
    "rp_account": "The payroll (RP) program account suffix, e.g. RP0001, that follows the BN.",
    "remitter_type": "How often you must remit source deductions to the CRA (regular, quarterly, or an accelerated tier). Set by the CRA based on your average monthly withholding.",
    "rpp_dpsp_registration_number": "The 7-digit CRA registration number for a Registered Pension Plan (RPP) or DPSP, required on T4s that report a pension adjustment.",
    "default_province": "The province or territory used as the default when adding new employees.",
    "employer_kind": "Whether the employer is an incorporated business or an unincorporated one (sole proprietor / partnership). Determines whether a proprietor SIN is reported on the T4 Summary.",
    "proprietor1_sin": "For an unincorporated employer, the proprietor's Social Insurance Number (9 digits). Reported only on the T4 Summary. Leave blank for a corporation.",
    "proprietor2_sin": "For a partnership, the second proprietor's Social Insurance Number (9 digits). Optional.",
    "address_line1": "The employer's street address (line 1).",
    "address_line2": "The employer's street address (line 2). Optional.",
    "city": "The employer's city or town.",
    "province": "The employer's address province or territory.",
    "postal_code": "The employer's postal code, e.g. A1A 1A1.",
    "country": "The employer's country. Defaults to Canada.",
    "mailing_address_line1": "Mailing address (line 1), if different from the street address. Optional.",
    "mailing_address_line2": "Mailing address (line 2). Optional.",
    "mailing_city": "Mailing address city or town. Optional.",
    "mailing_province": "Mailing address province or territory. Optional.",
    "mailing_postal_code": "Mailing address postal code. Optional.",
    "mailing_country": "Mailing address country. Optional.",
    "contact_name": "Name of the payroll contact person for this employer.",
    "contact_email": "Email address of the payroll contact. Optional.",
    "contact_phone": "Phone number of the payroll contact. Optional.",
    "eft_originator_id": "Your bank-assigned originator ID for EFT (CPA-005) payment files. Provided by your financial institution.",
    "eft_settlement_institution": "The 3-digit institution number of the account that funds EFT payments.",
    "eft_settlement_transit": "The 5-digit transit (branch) number of the account that funds EFT payments.",
    "eft_settlement_account": "The account number that funds EFT payments. Banking detail — kept only in the vault and the EFT file.",
    "eft_originator_short_name": "The short originator name (max 15 characters) that appears in the EFT file.",
    "eft_originator_long_name": "The long originator name (max 30 characters) that appears in the EFT file.",
    "eft_file_creation_number": "A counter that increments each time you generate an EFT file, so the bank can tell files apart. The app manages this for you.",
}

# --------------------------------------------------------------------------- #
# Employee profile  (ui/dialogs/employee_dialog.py)
# --------------------------------------------------------------------------- #
EMPLOYEE: dict[str, str] = {
    "employee_number": "Your internal payroll number for this employee. Optional but handy for sorting.",
    "first_name": "The employee's first (given) name.",
    "middle_name": "The employee's middle name or initial. Optional.",
    "last_name": "The employee's last (family) name.",
    "sin": "The employee's 9-digit Social Insurance Number. Appears only on the T4 and ROE. Format: 000000000.",
    "dob": "The employee's date of birth. Used for CPP start/stop age rules.",
    "address_line1": "The employee's street address (line 1).",
    "address_line2": "The employee's street address (line 2). Optional.",
    "city": "The employee's city or town.",
    "province": "The employee's home-address province or territory.",
    "postal_code": "The employee's postal code, e.g. A1A 1A1.",
    "country": "The employee's country. Defaults to Canada.",
    "email": "The employee's email address. Optional.",
    "phone": "The employee's phone number. Optional.",
    "province_of_employment": "The province or territory where the employee reports to work. This drives which provincial tax table and rules apply — it is not necessarily the home-address province.",
    "pay_period": "How often this employee is paid (weekly = 52, bi-weekly = 26, semi-monthly = 24, monthly = 12). Sets the number of pay periods per year.",
    "pay_rate": "The employee's base pay rate — hourly rate or per-period salary, depending on the pay type below.",
    "pay_type": "Whether the pay rate is an hourly wage or a fixed salary amount per pay period.",
    "td1_federal": "The federal claim code (0-10) from the employee's federal TD1 form. It selects the federal basic personal amount used to calculate income tax.",
    "td1_provincial": "The provincial/territorial claim code (0-10) from the employee's provincial TD1 form. It selects the provincial basic personal amount.",
    "additional_tax": "Extra income tax to withhold each pay, if the employee requested it on their TD1. Leave 0.00 if none.",
    "rpp_default": "Default Registered Pension Plan (RPP) contribution deducted each pay. Reduces taxable income and creates a pension adjustment (box 20/52).",
    "group_rrsp_default": "Default group RRSP contribution deducted each pay. Unlike an RPP it does not create a pension adjustment; it is reported differently at year-end.",
    "charitable_donations_default": "Default charitable donation deducted each pay through payroll. Optional.",
    "union_dues_default": "Default union dues deducted each pay. Reported in box 44 on the T4.",
    "cpp_exempt_reason": "Why the employee is exempt from CPP/QPP. 'Not exempt' is normal. Leave the 18/70 age rule to the app (it prorates automatically from the date of birth) — only choose 'Age' as a note. A CPT30 election or an excluded/other exemption stops CPP for the period AND sets T4 box 28. Most employees are NOT exempt.",
    "ei_exempt_reason": "Why the employee's earnings are not insurable for EI. 'Not exempt' is normal. A non-'Not exempt' reason (e.g. controls more than 40% of the voting shares, or non-arm's-length employment) stops EI for the whole year and sets T4 box 28. Most employees are NOT exempt.",
    "cpt30_effective_date": "The date the CPT30 election takes effect — the first day of the month after the employee signed Part C of Form CPT30. CPP stops from this date; months before it still contribute (prorated). Use January 1 (or earlier) if the election was already in effect for the whole year.",
    "prescribed_zone_deduction": "Annual northern-residents deduction from the employee's TD1 ('Deduction for living in a prescribed zone'). Reduces income tax at source (T4127 factor HD). Enter the annual dollar amount the employee calculated on the TD1; leave 0 if none.",
    "authorized_annual_deductions": "Annual deductions the CRA authorised via a letter of authority (TD1 'Reduction in tax deductions' / Form T1213) — e.g. RRSP, child care, support payments. Requires the CRA letter; do not enter an amount the employee has not had approved. Reduces income tax at source (T4127 factor F1).",
    "on_dependants_count": "Ontario only: number of dependent children under 19 for the Ontario tax reduction (factor Y). Increases the Ontario tax reduction, lowering provincial tax. Leave 0 if none.",
    "on_disabled_dependants_count": "Ontario only: number of dependants with a mental or physical infirmity for the Ontario tax reduction (factor Y). A child who is both under 19 and infirm is counted here as well as in the children count.",
    "no_income_tax": "TD1 'Total income is less than the total claim amount' — tick when the employee's total income for the year will be below their total claim amount. The employer then deducts NO income tax; CPP and EI still apply.",
    "multiple_employers": "TD1 'More than one employer or payer at the same time' — tick when the employee has another concurrent job and has already claimed their personal amounts there. They must enter claim code 0 on this TD1 (the app will prompt to set both claim codes to 0). Data-entry aid only.",
    "dental_benefit": "The dental-coverage code reported in box 45 on the T4 (the level of dental access offered to the employee).",
    "employment_code": "A special employment code (box 29), used only for certain worker types such as placement agency, seasonal, or fisher. Leave blank for ordinary employees.",
    "hire_date_check": "Tick to record a hire date for this employee.",
    "hire_date": "The employee's first day of work. Used on the ROE.",
    "status": "Whether the employee is currently active or terminated.",
    "termination_date_check": "Tick to record a termination date (marks the employee as terminated).",
    "termination_date": "The employee's last day of work. Used on the ROE and to stop payroll.",
    "payment_method": "How this employee is paid — direct deposit (EFT) or cheque. Determines which payment output is generated.",
    "bank_institution": "The 3-digit institution number for direct deposit. Banking detail — kept only in the vault and the EFT file.",
    "bank_transit": "The 5-digit transit (branch) number for direct deposit.",
    "bank_account": "The account number for direct deposit. Banking detail — kept only in the vault and the EFT file.",
}

# --------------------------------------------------------------------------- #
# App settings  (ui/dialogs/settings_dialog.py)
# --------------------------------------------------------------------------- #
SETTINGS: dict[str, str] = {
    "payment_default": "Which payment outputs are pre-selected when you finalize a pay run. You can still change the choice on each run.",
    "default_bank_format": "The default EFT (CPA-005) file layout to generate. Some banks use a variant; pick the one your bank accepts.",
    "cheque_start_number": "The cheque number the register starts from when printing cheques.",
    "next_cheque_number": "The next cheque number to be used. The app increments this as cheques are issued.",
    "default_province": "The province or territory used as the default for new employees and new pay runs.",
    "paystub_show_ytd": "Show year-to-date totals on each paystub as well as the current pay period.",
    "fss_rate": "The Quebec Health Services Fund (FSS) employer contribution rate (%), used only for Quebec employers.",
    "form_templates_dir": "Folder holding the official fillable government forms (CRA T4 / T4 Summary, Revenu Québec RL-1) you downloaded. Year-end PDFs are filled onto the real forms from here. Leave blank to use the default folder under %APPDATA%\\Payette. If a form is missing, Payette prints its own facsimile instead.",
    "current_password": "Your current master password. Required to change it. Nothing is echoed anywhere.",
    "new_password": "The new master password that will encrypt the vault. Choose something strong — if you lose it, the data cannot be recovered.",
    "confirm_password": "Re-enter the new master password to confirm it matches.",
    "idle_lock": "Automatically lock the vault after a period of inactivity, so an unattended session re-locks itself.",
    "idle_lock_minutes": "How many idle minutes before the vault auto-locks.",
    "theme": "The color theme for the app window (screen only — it never changes paystubs, T4s, or other output). 'System' follows the Windows light/dark setting. The choice applies immediately and is remembered between launches, including the unlock screen.",
}

# --------------------------------------------------------------------------- #
# Pay-schedule tab  (ui/dialogs/schedule_tab.py)
# --------------------------------------------------------------------------- #
SCHEDULE: dict[str, str] = {
    "enabled": "Turn on a pay-schedule rule that pre-fills the pay date and period in the New Pay Run dialog. Always overridable; it never runs payroll on its own.",
    "rule_kind": "How the pay date is chosen — a fixed weekday-of-month (e.g. 3rd Monday) or a fixed interval from an anchor date.",
    "weekday": "The weekday the pay date falls on (used by the weekday-of-month rule).",
    "ordinal": "Which occurrence of that weekday in the period (1st, 2nd, 3rd, 4th, or last).",
    "anchor_date": "A known past pay date the interval rule counts forward from.",
    "period_rule": "How the pay period start and end dates are derived relative to the pay date.",
    "frequency": "The pay frequency this schedule rule applies to (weekly, bi-weekly, semi-monthly, monthly).",
}

# --------------------------------------------------------------------------- #
# New pay run  (ui/dialogs/pay_run_dialog.py) — header fields
# --------------------------------------------------------------------------- #
PAY_RUN: dict[str, str] = {
    "pay_date": "The date employees are paid. This determines which CRA rate edition applies and which tax year the run falls in.",
    "period_start": "The first day of the pay period being paid.",
    "period_end": "The last day of the pay period being paid.",
    "pay_period": "The pay frequency for this run (weekly, bi-weekly, semi-monthly, monthly). Sets the periods-per-year used in the calculation.",
}

# Per-employee amount columns in the pay-run and manual-import tables, keyed by
# the exact column header text. Shared: the two tables overlap heavily. Missing
# keys simply get no tooltip.
TABLE_COLUMNS: dict[str, str] = {
    "Employee #": "The employee's internal payroll number.",
    "Name": "The employee's name.",
    "Type": "Whether the employee is paid hourly or by salary.",
    "Hours": "Hours worked this period (for hourly employees).",
    "Gross": "Gross earnings for this period before any deductions.",
    "Bonus": "A bonus or one-time payment this period. Taxed using the CRA bonus method.",
    "Federal tax": "Federal income tax. Calculated by the app on a pay run; transcribed as-is on an import.",
    "Provincial tax": "Provincial/territorial income tax. Calculated on a pay run; transcribed on an import.",
    "CPP": "Canada Pension Plan contribution (or QPP in Quebec). Stops at the annual maximum.",
    "CPP2": "Second additional CPP/QPP contribution on earnings above the first ceiling.",
    "EI": "Employment Insurance premium. Stops at the annual maximum.",
    "RPP": "Registered Pension Plan contribution deducted this period.",
    "Group RRSP": "Group RRSP contribution deducted this period.",
    "Union dues": "Union dues deducted this period.",
    "Charitable (46)": "Charitable donation deducted through payroll (T4 box 46).",
    "Other": "Any other deduction transcribed for this entry.",
    "Net": "Net pay — gross less all deductions.",
    "Benefits": "Taxable benefits added for this employee this period. Use the Benefits button to edit.",
}

# --------------------------------------------------------------------------- #
# Manual / historical import  (ui/dialogs/manual_import_dialog.py)
# --------------------------------------------------------------------------- #
MANUAL_IMPORT: dict[str, str] = {
    "pay_date": "The pay date of this historical entry. Recorded as transcribed — it is not recalculated.",
    "period_start": "The first day of the historical pay period.",
    "period_end": "The last day of the historical pay period.",
}

# --------------------------------------------------------------------------- #
# Record of Employment  (ui/views/roe_view.py)
# --------------------------------------------------------------------------- #
ROE: dict[str, str] = {
    "employee": "The employee this Record of Employment is for.",
    "reason": "The reason for issuing the ROE (block 16 code) — e.g. shortage of work, quit, dismissal.",
    "first_day": "The employee's first day worked in the period the ROE covers (block 10).",
    "last_day": "The last day for which the employee was paid (block 11).",
    "final_pe": "The end date of the final pay period the ROE covers (block 12).",
    "occupation": "The employee's occupation or job title (block 15).",
    "recall": "Tick if the employee is expected to be recalled to work.",
    "recall_date": "The expected recall date, if known.",
    "hours": "Total insurable hours in the ROE period (block 15A).",
    "vacation": "Vacation pay included, if reported separately (block 17A).",
    "stat": "Statutory holiday pay included, if reported (block 17B).",
    "other": "Other monies (block 17C), such as severance or a bonus.",
    "comment": "Free-text comments for Service Canada (block 18). Optional.",
    "serial": "The serial number of an ROE this one amends or replaces. Optional.",
    "language": "The language of communication for this ROE (English or French).",
}

# --------------------------------------------------------------------------- #
# Year-end (T4)  (ui/views/yearend_view.py)
# --------------------------------------------------------------------------- #
YEAR_END: dict[str, str] = {
    "year": "The tax year to generate T4 slips, the T4 Summary, and the CRA filing XML for.",
    "psw_income": "Eligible personal support worker income (Other Information code 96): the part of box 14 that qualifies. Cannot exceed box 14; preserved when slips are recomputed.",
    "fisher_gross": "Gross earnings for a self-employed fisher, reported in the fisher Other-Information boxes.",
    "fisher_type": "The category of fisher earnings being recorded.",
    "amendment_report_type": "Whether this slip is an Original, an Amended (correcting a filed slip), or Cancelled slip.",
    "amendment_note": "A short note describing what changed on this amended or cancelled slip.",
}

# --------------------------------------------------------------------------- #
# T4A slip  (ui/views/t4a_view.py)
# --------------------------------------------------------------------------- #
T4A: dict[str, str] = {
    "year": "The tax year for the T4A slips and Summary.",
    "type": "The recipient type — an individual or a business/estate.",
    "last_name": "The recipient's last name (for an individual).",
    "first_name": "The recipient's first name (for an individual).",
    "initial": "The recipient's middle initial. Optional.",
    "sin": "The recipient's 9-digit Social Insurance Number (for an individual). Appears only on the slip.",
    "business_name": "The recipient's business or operating name (for a business recipient).",
    "bn": "The recipient's 9-digit Business Number, if a business.",
    "account_number": "The recipient's account or reference number. Optional.",
    "address_line1": "The recipient's street address (line 1).",
    "address_line2": "The recipient's street address (line 2). Optional.",
    "city": "The recipient's city or town.",
    "province": "The recipient's province or territory.",
    "postal_code": "The recipient's postal code.",
    "country": "The recipient's country.",
    "box_016": "Box 016 — Pension or superannuation.",
    "box_018": "Box 018 — Lump-sum payments.",
    "box_020": "Box 020 — Self-employed commissions.",
    "box_022": "Box 022 — Income tax deducted.",
    "box_024": "Box 024 — Annuities.",
    "box_048": "Box 048 — Fees for services (paid to a business).",
}

# --------------------------------------------------------------------------- #
# Remittances  (ui/views/remittance_view.py, ui/views/rq_remittance_view.py)
# --------------------------------------------------------------------------- #
REMITTANCE: dict[str, str] = {
    "year": "The year to show source-deduction remittances for.",
    "frequency": "The remitter frequency to group remittance periods by (regular monthly, quarterly, or an accelerated tier).",
    "include_imported": "Include imported (historical) entries in the remittance figures. Off by default: imported periods are treated as already remitted. When on, imported entries add their transcribed figures to the totals; imported lines carry no stored employer-side amounts, so the CRA employer CPP/EI portions for them are zero.",
}

# --------------------------------------------------------------------------- #
# Tax editions panel  (ui/views/tax_editions_view.py)
# --------------------------------------------------------------------------- #
TAX_EDITIONS: dict[str, str] = {
    "table": "Installed tax editions grouped by tax year. An edition covers pay dates in its own calendar year only. Verified means the tax configuration carries a valid project signature; Unofficial means it was built locally or imported unsigned.",
    "gap": "A tax year with no installed edition. Pay runs dated in that year cannot be calculated until an edition is downloaded or imported.",
}

# --------------------------------------------------------------------------- #
# Benefit entry  (ui/dialogs/benefit_entry_dialog.py)
# --------------------------------------------------------------------------- #
BENEFIT: dict[str, str] = {
    "type": "The kind of taxable benefit (e.g. group life insurance, employer-paid parking). Each type has its own tax/CPP/EI treatment and T4 box.",
    "amount": "The dollar value of the benefit for this pay period.",
}

# --------------------------------------------------------------------------- #
# CRA edition download  (ui/dialogs/edition_download_dialog.py)
# --------------------------------------------------------------------------- #
EDITION: dict[str, str] = {
    "edition": "Which CRA T4127 edition (by effective date) to download. Editions are reissued in January and July each year.",
}

# --------------------------------------------------------------------------- #
# Payment prompt  (ui/dialogs/payment_prompt_dialog.py)
# --------------------------------------------------------------------------- #
PAYMENT_PROMPT: dict[str, str] = {
    "paystubs": "Generate a paystub PDF for each employee in this run.",
    "cheque_register": "Generate a cheque register listing the cheque payments in this run.",
    "printable_cheques": "Generate a printable cheque PDF for cheque-paid employees.",
    "eft": "Generate a CPA-005 EFT file for direct-deposit employees. You submit the file to your bank yourself; the app never moves money.",
}

# --------------------------------------------------------------------------- #
# Vault unlock / setup  (ui/dialogs/vault_dialogs.py)
# --------------------------------------------------------------------------- #
VAULT: dict[str, str] = {
    "setup_password": "Choose a master password to encrypt your payroll vault. If you lose it, the data cannot be recovered — store it safely.",
    "setup_confirm": "Re-enter the master password to confirm it matches.",
    "unlock_password": "Enter your master password to unlock the vault. Nothing is echoed or logged.",
}

# --------------------------------------------------------------------------- #
# Longer "What's This?" explanations for the few fields that need more than a
# line (setWhatsThis). Keyed as "<form>.<field>".
# --------------------------------------------------------------------------- #
WHATS_THIS: dict[str, str] = {
    "employee.td1_federal": (
        "The federal claim code comes from the employee's federal TD1 form. "
        "Code 1 corresponds to the basic personal amount only; higher codes (up "
        "to 10) reflect additional credits the employee claimed; code 0 means no "
        "claim (maximum tax). The CRA maps the total claim amount on the TD1 to a "
        "code — enter the code, not the dollar amount. It selects the federal tax "
        "credit used in the T4127 formula."
    ),
    "employee.td1_provincial": (
        "The provincial/territorial claim code comes from the employee's "
        "provincial TD1 form and works the same way as the federal code (0-10). "
        "It selects the provincial basic personal amount for the employee's "
        "province of employment. It is set independently of the federal code."
    ),
    "employee.cpp_exempt": (
        "CPP/QPP exemption is uncommon. Contributions normally start the month "
        "after the employee turns 18 and stop at the end of the month they turn "
        "70 — the app handles those age rules automatically from the date of "
        "birth, so leave the reason 'Not exempt' for age alone. Choose a reason "
        "only when the employee is genuinely exempt: a CPT30 election (they filed "
        "the form to stop contributing — enter its effective date so the app "
        "prorates the year), or an excluded/other confirmed exemption. The reason "
        "now drives BOTH the per-pay calculation (no CPP is deducted) AND the T4 "
        "box 28 indicator — box 28 is set only when the exemption covers the whole "
        "year (a mid-year CPT30 stop leaves box 28 blank and reports the CPP that "
        "was contributed before the election)."
    ),
    "employee.ei_exempt": (
        "EI exemption is uncommon. Choose a reason only when the employee's "
        "earnings are not insurable — for example a person who controls more than "
        "40% of the corporation's voting shares, or certain non-arm's-length "
        "employment. Any reason other than 'Not exempt' stops the EI premium for "
        "the whole year AND excludes the earnings from insurable earnings on the "
        "T4 (box 28) and ROE — it drives both the calculation and the slip, not "
        "just the box."
    ),
    "employer.remitter_type": (
        "Your remitter type is assigned by the CRA and sets how soon after paying "
        "employees you must remit the withheld deductions. Regular remitters remit "
        "monthly; quarterly remitters (small, compliant employers) remit four "
        "times a year; accelerated Threshold 1 and Threshold 2 remitters (larger "
        "payrolls) remit more frequently, up to several times a month. It also "
        "sets the remittance due dates the app calculates. Check your CRA "
        "remittance notice if unsure."
    ),
}
