# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Ordered, idempotent schema migrations for Payette's SQLite database.

The full data model is created here as a single consolidated ``initial_schema`` migration. The
project is in early development with no deployed databases, so the earlier
per-session ALTER/rebuild migrations were flattened into that one schema rather
than piled up; the versioned, idempotent migration framework is retained so
future changes append cleanly. A migration is applied at most once:
:func:`run_migrations` records each applied version in a ``schema_migrations``
bookkeeping table and skips versions already recorded, so running the runner
repeatedly is a no-op with no schema drift.

Conventions codified in this schema
------------------------------------
* **Money as TEXT.** Every monetary column stores a canonical
  ``decimal.Decimal`` string (e.g. ``"1234.56"``); never ``REAL``/float.
  Dates are ISO-8601 TEXT (SQLite has no native date
  type). Booleans, where needed, are stored in the ``app_settings`` key/value
  table as TEXT.
* **Foreign keys enforced, WAL journaling** — configured per connection in
  :mod:`payette.db.connection`.
* **Enum-like columns are guarded by CHECK constraints** using the exact value
  sets named in the technical plan (``origin``, ``status``, ``origin``/edition
  consistency on ``pay_run``, province codes, claim-code bounds, etc.).
* **Provinces** are constrained to the thirteen supported jurisdictions: the
  twelve non-Quebec provinces/territories (AB, BC, MB, NB, NL, NS, NT, NU, ON, PE,
  SK, YT) plus Quebec (QC). QC rows are accepted for
  data entry and dispatched to the Quebec engine.

Migrations are executed statement-by-statement inside an explicit transaction so
that schema changes plus the bookkeeping insert commit atomically.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime

# The bookkeeping table that records which migration versions have been applied.
# Created (idempotently) by the runner before any migration is considered.
_MIGRATIONS_TABLE = "schema_migrations"

# The set of in-scope province/territory codes, reused across CHECK constraints.
# Quebec (QC) is an accepted jurisdiction for
# data entry (employee/employer province columns), dispatched to the Quebec engine.
# Because the project has no deployed databases (flattened-migrations
# policy), QC is added directly to this base-schema constant rather than via a
# CHECK-constraint table-rebuild migration.
_PROVINCE_CODES = "'AB','BC','MB','NB','NL','NS','NT','NU','ON','PE','QC','SK','YT'"


@dataclass(frozen=True)
class Migration:
    """A single, ordered, idempotently-applied schema migration.

    Attributes:
        version: Monotonically increasing integer identifying the migration.
            Applied in ascending order; recorded in ``schema_migrations`` once
            applied so it is never reapplied.
        name: Short human-readable description, stored for auditability.
        statements: The ordered SQL statements that make up the migration. Each
            is executed individually inside the migration's transaction.
    """

    version: int
    name: str
    statements: tuple[str, ...]


# ---------------------------------------------------------------------------
# Migration 0001 — initial schema
# ---------------------------------------------------------------------------

_EMPLOYER = f"""
CREATE TABLE employer (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    legal_name TEXT NOT NULL,
    operating_name TEXT,
    business_number TEXT,
    rp_account TEXT,
    -- Physical address
    address_line1 TEXT,
    address_line2 TEXT,
    city TEXT,
    province TEXT,
    postal_code TEXT,
    country TEXT NOT NULL DEFAULT 'CA',
    -- Mailing address
    mailing_address_line1 TEXT,
    mailing_address_line2 TEXT,
    mailing_city TEXT,
    mailing_province TEXT,
    mailing_postal_code TEXT,
    mailing_country TEXT NOT NULL DEFAULT 'CA',
    -- Contact
    contact_name TEXT,
    contact_email TEXT,
    contact_phone TEXT,
    -- Remittance / jurisdiction
    remitter_type TEXT,
    -- Revenu Québec source-deduction remitter frequency label.
    -- Operator-selected, parallel to (and independent of) the CRA remitter_type:
    -- an employer may remit to the CRA monthly but to Revenu Québec twice-monthly.
    -- Mapped to an RqRemitterFrequency by services.rq_remittances.resolve_rq_frequency;
    -- NULL until the operator sets it (the RQ view then defaults to monthly). RQ
    -- frequency is NEVER auto-derived from withholding thresholds — the
    -- average-monthly-withholding threshold figures are not RQ-verbatim.
    rq_remitter_type TEXT,
    default_province TEXT CHECK (
        default_province IS NULL OR default_province IN ({_PROVINCE_CODES})
    ),
    -- EFT originator fields (used only when EFT payment output is produced)
    eft_originator_id TEXT,
    eft_settlement_institution TEXT,
    eft_settlement_transit TEXT,
    eft_settlement_account TEXT,
    eft_originator_short_name TEXT,
    eft_originator_long_name TEXT,
    -- Rotating CPA-005 file creation number (0001-9999)
    eft_file_creation_number INTEGER NOT NULL DEFAULT 1
        CHECK (eft_file_creation_number BETWEEN 1 AND 9999),
    -- T4 box 50 — RPP/DPSP registration number (7 digits the CRA issues), under
    -- which a box-20 RPP / box-52 PA is reported (RC4120). Single-employer /
    -- single-plan assumption ⇒ employer-level. Nullable; the T4 XML path refuses
    -- to file a slip with box 20/52 > 0 while this is unset.
    rpp_dpsp_registration_number TEXT
        CHECK (rpp_dpsp_registration_number IS NULL OR
               rpp_dpsp_registration_number GLOB '[0-9][0-9][0-9][0-9][0-9][0-9][0-9]'),
    -- Employer kind. NULL = unspecified (treated as incorporated
    -- for filing — an incorporated employer reports no proprietor SIN). A sole
    -- proprietorship / partnership is unincorporated and must report the
    -- proprietor(s)' SIN on the T4 Summary (PPRTR_SIN, RC4120).
    employer_kind TEXT
        CHECK (employer_kind IS NULL OR
               employer_kind IN ('incorporated', 'sole_proprietor', 'partnership')),
    -- Proprietor SIN(s) for an unincorporated employer (T4 Summary PPRTR_SIN →
    -- pprtr_1_sin / pprtr_2_sin, RC4120 / t4.xsd PropSinType). Sensitive PII —
    -- never logged; appears only on the T4 Summary it belongs to. The
    -- T4 XML path refuses to file when the employer is unincorporated but
    -- proprietor1_sin is unset (box-45-shape filing guard).
    proprietor1_sin TEXT
        CHECK (proprietor1_sin IS NULL OR
               proprietor1_sin GLOB '[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]'),
    proprietor2_sin TEXT
        CHECK (proprietor2_sin IS NULL OR
               proprietor2_sin GLOB '[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]')
)
"""

_EMPLOYEE = f"""
CREATE TABLE employee (
    id INTEGER PRIMARY KEY,
    employee_number TEXT NOT NULL UNIQUE,
    first_name TEXT NOT NULL,
    middle_name TEXT,
    last_name TEXT NOT NULL,
    -- Sensitive PII: never logged
    sin TEXT NOT NULL,
    date_of_birth TEXT NOT NULL,
    -- Address
    address_line1 TEXT,
    address_line2 TEXT,
    city TEXT,
    province TEXT,
    postal_code TEXT,
    country TEXT NOT NULL DEFAULT 'CA',
    email TEXT,
    phone TEXT,
    -- Department / cost-centre. Free-text label or code
    -- for reporting groupings (Cost of Labour, D1); no engine or tax effect.
    -- NULL = unassigned. Reports join pay_line -> employee for the current value.
    department TEXT,
    -- Payroll parameters
    province_of_employment TEXT NOT NULL CHECK (province_of_employment IN ({_PROVINCE_CODES})),
    pay_period INTEGER NOT NULL CHECK (pay_period IN (52, 26, 24, 12)),
    pay_rate TEXT NOT NULL,                                   -- money (TEXT decimal)
    pay_type TEXT NOT NULL CHECK (pay_type IN ('salary', 'hourly')),
    td1_federal_claim_code INTEGER NOT NULL
        CHECK (td1_federal_claim_code BETWEEN 0 AND 10),
    td1_provincial_claim_code INTEGER NOT NULL
        CHECK (td1_provincial_claim_code BETWEEN 0 AND 10),
    additional_tax TEXT NOT NULL DEFAULT '0',                 -- money
    -- money (RPP and/or group RRSP, factor F)
    rpp_default TEXT NOT NULL DEFAULT '0',
    -- money: group-RRSP portion of rpp_default (excluded from T4 box 20)
    group_rrsp_default TEXT NOT NULL DEFAULT '0',
    -- money: payroll charitable donations (T4 box 46)
    charitable_donations_default TEXT NOT NULL DEFAULT '0',
    union_dues_default TEXT NOT NULL DEFAULT '0',             -- money
    -- CPP/QPP and EI exemption reasons. Drive BOTH the per-period
    -- calculation and the T4 box 28 indicator (RC4120). 'none' = contributes; 'age'
    -- is informational (the 18/70 rule is handled from date_of_birth). A CPT30
    -- election prorates by cpt30_effective_date; other reasons are full-year.
    cpp_exempt_reason TEXT NOT NULL DEFAULT 'none'
        CHECK (cpp_exempt_reason IN
            ('none', 'age', 'cpt30_election', 'excluded_employment', 'other')),
    ei_exempt_reason TEXT NOT NULL DEFAULT 'none'
        CHECK (ei_exempt_reason IN
            ('none', 'controlling_shareholder', 'non_arms_length', 'excluded_employment', 'other')),
    -- CPT30 election effective date (first of the month after Part C is signed);
    -- only meaningful when cpp_exempt_reason = 'cpt30_election'.
    cpt30_effective_date TEXT,
    -- TD1 additional engine inputs:
    -- HD — annual prescribed-zone (northern) deduction (TD1 "Deduction for living
    -- in a prescribed zone").
    prescribed_zone_deduction TEXT NOT NULL DEFAULT '0',      -- money
    -- F1 — annual deductions authorised by a CRA letter of authority (TD1
    -- "Reduction in tax deductions" / Form T1213).
    authorized_annual_deductions TEXT NOT NULL DEFAULT '0',   -- money
    -- Y — Ontario tax-reduction dependant counts (used only for ON employees):
    -- dependent children under 19, and dependants with a mental/physical infirmity.
    on_dependants_count INTEGER NOT NULL DEFAULT 0 CHECK (on_dependants_count >= 0),
    on_disabled_dependants_count INTEGER NOT NULL DEFAULT 0
        CHECK (on_disabled_dependants_count >= 0),
    -- TD1 "Total income is less than the total claim amount" — deduct no income tax
    -- (CPP/EI still apply).
    no_income_tax INTEGER NOT NULL DEFAULT 0 CHECK (no_income_tax IN (0, 1)),
    -- TD1 "More than one employer or payer at the same time" — data-entry aid only
    -- (no engine effect; the claim codes carry the rule).
    multiple_employers INTEGER NOT NULL DEFAULT 0 CHECK (multiple_employers IN (0, 1)),
    hire_date TEXT,
    termination_date TEXT,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'terminated')),
    payment_method TEXT NOT NULL DEFAULT 'cheque'
        CHECK (payment_method IN ('eft', 'cheque')),
    -- T4 box 45 — employer-offered dental-benefits code (1-5), or NULL until
    -- recorded (mandatory reporting 2023+; no silent default — the T4 refuses
    -- to file until set).
    dental_benefit_code INTEGER
        CHECK (dental_benefit_code IS NULL OR dental_benefit_code BETWEEN 1 AND 5),
    -- T4 box 29 — employment code for a special-worker category (RC4120 Rev.25):
    -- 11 placement/agency, 12 taxi & passenger-vehicle drivers, 13 barbers/
    -- hairdressers, 14 prescribed salary-deferral withdrawal, 15 Seasonal
    -- Agricultural Workers Program, 16 detached employee (social-security
    -- agreement), 17 self-employed fishers. NULL = standard employment (box 29
    -- blank); emitted as ``empt_cd`` only when set.
    employment_code INTEGER
        CHECK (employment_code IS NULL OR employment_code BETWEEN 11 AND 17),
    -- EFT banking details: sensitive PII, never logged
    bank_institution TEXT,
    bank_transit TEXT,
    bank_account TEXT
)
"""

_APP_SETTINGS = """
CREATE TABLE app_settings (
    key TEXT PRIMARY KEY,
    value TEXT
)
"""

_CRA_EDITION = """
CREATE TABLE cra_edition (
    id INTEGER PRIMARY KEY,
    label TEXT NOT NULL UNIQUE,        -- e.g. '2026-01', '2026-07'
    effective_start TEXT NOT NULL,     -- ISO date this edition takes effect
    source_checksum TEXT,              -- checksum of downloaded CRA data
    downloaded_at TEXT                 -- ISO timestamp of successful fetch
)
"""

_IMPORT_BATCH = """
CREATE TABLE import_batch (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL CHECK (source IN ('csv', 'quickbooks', 'manual')),
    tax_year INTEGER NOT NULL,
    imported_at TEXT NOT NULL,
    row_count INTEGER NOT NULL DEFAULT 0,
    notes TEXT
)
"""

_PAY_RUN = """
CREATE TABLE pay_run (
    id INTEGER PRIMARY KEY,
    pay_date TEXT NOT NULL,
    period_start TEXT NOT NULL,
    period_end TEXT NOT NULL,
    pay_period INTEGER NOT NULL CHECK (pay_period IN (52, 26, 24, 12)),
    -- Pinned CRA edition; NULL for imported runs (they are not recomputed).
    edition_id INTEGER REFERENCES cra_edition(id),
    origin TEXT NOT NULL CHECK (origin IN ('native', 'imported')),
    -- Provenance of imported runs; NULL for native runs.
    import_batch_id INTEGER REFERENCES import_batch(id),
    status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'finalized')),
    created_at TEXT NOT NULL,
    -- Native runs carry no import batch; imported runs pin no edition.
    CHECK (
        (origin = 'native' AND import_batch_id IS NULL)
        OR (origin = 'imported' AND edition_id IS NULL)
    )
)
"""

_PAY_LINE = """
CREATE TABLE pay_line (
    id INTEGER PRIMARY KEY,
    pay_run_id INTEGER NOT NULL REFERENCES pay_run(id) ON DELETE CASCADE,
    employee_id INTEGER NOT NULL REFERENCES employee(id),
    origin TEXT NOT NULL CHECK (origin IN ('native', 'imported')),
    -- All monetary columns are TEXT canonical decimal strings.
    gross TEXT NOT NULL,
    bonus TEXT NOT NULL DEFAULT '0',
    federal_tax TEXT NOT NULL,
    provincial_tax TEXT NOT NULL,
    cpp TEXT NOT NULL,
    cpp2 TEXT NOT NULL,
    ei TEXT NOT NULL,
    rpp TEXT NOT NULL DEFAULT '0',
    -- group-RRSP portion of rpp (excluded from T4 box 20)
    group_rrsp TEXT NOT NULL DEFAULT '0',
    union_dues TEXT NOT NULL DEFAULT '0',
    charitable_donations TEXT NOT NULL DEFAULT '0', -- payroll charitable donations (T4 box 46)
    other_deductions TEXT NOT NULL DEFAULT '0',
    net TEXT NOT NULL,
    -- Reduced CPP-pensionable / EI-insurable base for a non-full period (RC4120
    -- box 24/26 exclusion). NULL = "same as gross + bonus".
    cpp_pensionable_earnings TEXT,
    ei_insurable_earnings TEXT,
    -- Quebec Parental Insurance Plan (QPIP) figures for a QC line.
    -- ``qpip`` is the employee QPIP premium (T4 box 55, RL-1 box H); ``employer_qpip``
    -- is the employer QPIP premium (remittance path). Both '0' for a
    -- non-Quebec line (QPIP is Quebec-only). ``qpip_insurable_earnings`` is the QPIP
    -- insurable base (T4 box 56); NULL = "same as gross + bonus", mirroring
    -- ``ei_insurable_earnings``.
    qpip TEXT NOT NULL DEFAULT '0',
    employer_qpip TEXT NOT NULL DEFAULT '0',
    qpip_insurable_earnings TEXT,
    -- Insurable hours retained for ROE block 15A/15C (NULL = not recorded, e.g.
    -- a salaried line or a line written before hours were retained).
    insurable_hours TEXT,
    -- Employer-side amounts (computed in the remittance path).
    employer_cpp TEXT NOT NULL DEFAULT '0',
    employer_cpp2 TEXT NOT NULL DEFAULT '0',
    employer_ei TEXT NOT NULL DEFAULT '0',
    -- Snapshot of the inputs used for this line.
    td1_federal_claim_code INTEGER NOT NULL,
    td1_provincial_claim_code INTEGER NOT NULL,
    province_of_employment TEXT NOT NULL
)
"""

_REMITTANCE = """
CREATE TABLE remittance (
    id INTEGER PRIMARY KEY,
    tax_year INTEGER NOT NULL,
    period_label TEXT NOT NULL,
    due_date TEXT NOT NULL,
    -- All monetary columns are TEXT canonical decimal strings.
    total_tax TEXT NOT NULL,
    cpp_employee TEXT NOT NULL,
    cpp_employer TEXT NOT NULL,
    cpp2_employee TEXT NOT NULL,
    cpp2_employer TEXT NOT NULL,
    ei_employee TEXT NOT NULL,
    ei_employer TEXT NOT NULL,
    total_remittance TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
)
"""

# Revenu Québec periodic remittance. A sibling of ``remittance``
# because the RQ components differ from the CRA/PD7A ones: a single RQ periodic
# remittance (form TPZ-1015.R) combines Québec income tax withheld + QPP
# (employee + employer) + QPP2 (employee + employer) + QPIP (employee + employer)
# + the health-services fund (FSS, employer-only). Source: Revenu Québec
# TP-1015.G ("Guide for Employers — Source Deductions and Contributions") and the
# RQ remittance-frequency pages. Employer QPP = employee QPP and
# employer QPP2 = employee QPP2 (matched); employer QPIP differs from employee
# QPIP (its own rate, stored per pay line). FSS is the operator-configured
# employer contribution (fss_rate app setting); it is 0 when the rate is unset.
# Out of the periodic tracker (documented in services.rq_remittances): the
# labour-standards contribution (CNT), the workforce-skills contribution (WSDRF),
# and CNESST — CNT/WSDRF are year-end RL-1-Summary items and CNESST is a separate
# filing. All monetary columns are TEXT canonical decimal strings.
_RQ_REMITTANCE = """
CREATE TABLE rq_remittance (
    id INTEGER PRIMARY KEY,
    tax_year INTEGER NOT NULL,
    period_label TEXT NOT NULL,
    due_date TEXT NOT NULL,
    quebec_income_tax TEXT NOT NULL,
    qpp_employee TEXT NOT NULL,
    qpp_employer TEXT NOT NULL,
    qpp2_employee TEXT NOT NULL,
    qpp2_employer TEXT NOT NULL,
    qpip_employee TEXT NOT NULL,
    qpip_employer TEXT NOT NULL,
    fss TEXT NOT NULL,
    total_remittance TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
)
"""

# T4 slip. One slip per (tax_year, employee, province of employment, sequence):
# RC4120 requires a separate slip per province of employment, and the ``sequence``
# disambiguator lets an Other-Information overflow slip or a Quebec
# QPP/QPIP slip add a second slip for the same (employee, province). The
# full box list is confirmed against CRA RC4120 Rev.25.
_T4_SLIP = """
CREATE TABLE t4_slip (
    id INTEGER PRIMARY KEY,
    tax_year INTEGER NOT NULL,
    employee_id INTEGER NOT NULL REFERENCES employee(id),
    province_of_employment TEXT NOT NULL,
    sequence INTEGER NOT NULL DEFAULT 0,
    box_14_employment_income TEXT NOT NULL DEFAULT '0',
    box_16_employee_cpp TEXT NOT NULL DEFAULT '0',
    box_16a_employee_cpp2 TEXT NOT NULL DEFAULT '0',
    -- Quebec boxes. Box 17 employee QPP (t4.xsd qpp_cntrb_amt) and
    -- box 17A employee second QPP / QPP2 (qppe_cntrb_amt) are mutually exclusive
    -- with boxes 16/16A per slip (a slip reports CPP or QPP, never both). Both '0'
    -- on a non-Quebec slip. Confirmed against RC4120 / t4.xsd.
    box_17_employee_qpp TEXT NOT NULL DEFAULT '0',
    box_17a_employee_qpp2 TEXT NOT NULL DEFAULT '0',
    box_18_employee_ei TEXT NOT NULL DEFAULT '0',
    box_20_rpp TEXT NOT NULL DEFAULT '0',
    box_22_income_tax TEXT NOT NULL DEFAULT '0',
    box_24_ei_insurable TEXT NOT NULL DEFAULT '0',
    box_26_cpp_pensionable TEXT NOT NULL DEFAULT '0',
    box_44_union_dues TEXT NOT NULL DEFAULT '0',
    box_46_charitable_donations TEXT NOT NULL DEFAULT '0',
    -- Quebec QPIP boxes. Box 55 employee QPIP premiums (t4.xsd
    -- prov_pip_amt) and box 56 QPIP insurable earnings (prov_insu_ern_amt); both
    -- '0' on a non-Quebec slip. QPIP is remitted to Revenu Québec (RL-1), so these
    -- are NOT summed on the CRA T4 Summary. Confirmed against RC4120 / t4.xsd.
    box_55_qpip_premiums TEXT NOT NULL DEFAULT '0',
    box_56_qpip_insurable TEXT NOT NULL DEFAULT '0',
    -- Box 52 (pension adjustment): operator/plan-administrator-supplied, dollars
    -- only; preserved across a year-end recompute (never set by compute).
    box_52_pension_adjustment TEXT NOT NULL DEFAULT '0',
    -- Self-employed fisher (box 29 code 17). Operator-entered gross income
    -- (Other Information code 78) and fisher type (1 → code 79 net partnership,
    -- 2 → code 80 shareperson); codes 79/80 report the same amount as box 24 and
    -- are derived at assembly. Both NULL = not a fisher. Preserved across a
    -- recompute like box 52.
    fisher_gross_income TEXT,
    fisher_type INTEGER CHECK (fisher_type IS NULL OR fisher_type IN (1, 2)),
    -- Report type code (RC4120 / t4.xsd slipDataType): 'O' original, 'A' amended,
    -- 'C' cancelled. Default 'O'; the summary's rpt_tcd is derived
    -- (otherDataType has no 'C' — a correction submission carries an amended
    -- summary). Operator-set and preserved across a year-end recompute (compute
    -- never writes it, like box 52 / the fisher fields).
    report_type_code TEXT NOT NULL DEFAULT 'O' CHECK (report_type_code IN ('O', 'A', 'C')),
    -- Optional per-slip amendment note (RC4120): why this slip was amended/
    -- cancelled. Joined into the summary's single fileramendmentnote (char2000Type)
    -- at amendment assembly. NULL when the slip is original.
    amendment_note TEXT,
    UNIQUE (tax_year, employee_id, province_of_employment, sequence)
)
"""

# T4A slip (RC4157 / t4a.xsd). A T4A recipient is NOT a payroll
# employee — it is a pensioner or a self-employed payee (fees for services /
# self-employed commissions), so each slip is operator-entered and carries the
# recipient's identity inline (transcribed, not recomputed). The six
# numbered amount boxes map one-for-one to ``T4aAmtType`` in ``t4a.xsd`` (box 016
# pension/superannuation, 018 lump-sum, 020 self-employed commissions, 022 income
# tax deducted, 024 annuities, 048 fees for services). Recipient is either an
# individual (surname + SIN) or a business (corporate name + BN); the serializer
# fills the schema-mandatory counterpart identifier with the CRA all-zeros
# placeholder. ``report_type_code`` mirrors the T4 (O/A/C). No invented boxes —
# the full box list is confirmed against RC4157 / t4a.xsd.
_T4A_SLIP = """
CREATE TABLE t4a_slip (
    id INTEGER PRIMARY KEY,
    tax_year INTEGER NOT NULL,
    recipient_type TEXT NOT NULL CHECK (recipient_type IN ('individual', 'business')),
    -- Individual recipient (RCPNT_NM, t4a.xsd NameType): surname required, given
    -- name + initial optional. NULL for a business recipient.
    recipient_last_name TEXT,
    recipient_first_name TEXT,
    recipient_initial TEXT,
    -- Business recipient (RCPNT_CORP_NM, t4a.xsd Line2Type). NULL for an individual.
    recipient_business_name TEXT,
    -- Recipient identifier: SIN (individual, t4a.xsd sinType) or 15-char BN
    -- (business, t4a.xsd bnType). Exactly one is set; the serializer emits the
    -- CRA all-zeros placeholder for the schema-mandatory counterpart. Sensitive PII.
    recipient_sin TEXT,
    recipient_bn TEXT,
    -- Recipient's own account/reference number (rcpnt_nbr, char20Type), optional.
    recipient_account_number TEXT,
    -- Recipient mailing address (RCPNT_ADDR, CanadaAddressType), all optional.
    address_line1 TEXT,
    address_line2 TEXT,
    city TEXT,
    province TEXT,
    postal_code TEXT,
    country TEXT,
    -- The six numbered T4A amount boxes (t4a.xsd T4aAmtType). Money as TEXT decimal.
    box_016_pension TEXT NOT NULL DEFAULT '0',
    box_018_lump_sum TEXT NOT NULL DEFAULT '0',
    box_020_self_employed_commissions TEXT NOT NULL DEFAULT '0',
    box_022_income_tax TEXT NOT NULL DEFAULT '0',
    box_024_annuities TEXT NOT NULL DEFAULT '0',
    box_048_fees_for_services TEXT NOT NULL DEFAULT '0',
    -- Report type (t4a.xsd slipDataType): 'O' original, 'A' amended, 'C' cancelled.
    report_type_code TEXT NOT NULL DEFAULT 'O' CHECK (report_type_code IN ('O', 'A', 'C')),
    amendment_note TEXT
)
"""

# ROE scalar fields. The per-pay-period insurable-earnings breakdown
# (block 15C) is multi-valued and lives in ``roe_pay_period``.
_ROE = """
CREATE TABLE roe (
    id INTEGER PRIMARY KEY,
    employee_id INTEGER NOT NULL REFERENCES employee(id),
    serial_number TEXT UNIQUE,
    first_day_worked TEXT,
    last_day_paid TEXT,
    final_pay_period_end TEXT,
    reason_code TEXT,                        -- ROE block 16
    pay_period_type TEXT,                    -- ROE block 6
    total_insurable_hours TEXT,             -- ROE block 15A (numeric, TEXT decimal)
    total_insurable_earnings TEXT,          -- ROE block 15B (money)
    final_earnings TEXT,                    -- money
    occupation TEXT,                        -- ROE block 13
    comment TEXT,                           -- ROE block 18 (required when reason is K00)
    expected_recall_date TEXT,              -- ROE block 14
    vacation_pay TEXT,                      -- ROE block 17A (money)
    stat_holiday_pay TEXT,                  -- ROE block 17B (money)
    other_monies TEXT,                      -- ROE block 17C (money)
    created_at TEXT,                        -- audit timestamp
    status TEXT NOT NULL DEFAULT 'draft'
)
"""

# ROE block 15C — per-pay-period insurable earnings (period 1 = the most recent
# period containing the block-11 last day paid). Insurable hours per period are
# kept for audit/proof-of-math.
_ROE_PAY_PERIOD = """
CREATE TABLE roe_pay_period (
    id INTEGER PRIMARY KEY,
    roe_id INTEGER NOT NULL REFERENCES roe(id) ON DELETE CASCADE,
    period_number INTEGER NOT NULL,          -- 1 = most recent (contains block-11 last day paid)
    period_end TEXT,                         -- pay-period end date (ISO, for readability/audit)
    insurable_earnings TEXT NOT NULL,        -- block 15C amount this period (money, TEXT decimal)
    insurable_hours TEXT,                    -- audit: insurable hours this period (nullable)
    UNIQUE (roe_id, period_number)
)
"""

# Per-pay-line taxable benefit (T4130/RC4120). Each row records the
# operator-entered benefit (type + taxable amount) and the CRA treatment resolved
# at line build: the Other-Information code, box-14 inclusion, and the
# pensionable (CPP) / insurable (EI) determinations. The insurable flag is
# period-dependent (a non-cash benefit is insurable only if cash earnings are
# also paid that period, T4130 footnote 9), so it is pinned per line. Keyed to
# ``pay_line`` ON DELETE CASCADE so a native draft recompute rebuilds the rows.
_PAY_BENEFIT = """
CREATE TABLE pay_benefit (
    id INTEGER PRIMARY KEY,
    pay_line_id INTEGER NOT NULL REFERENCES pay_line(id) ON DELETE CASCADE,
    benefit_type TEXT NOT NULL CHECK (benefit_type IN ('automobile', 'housing_board_lodging')),
    amount TEXT NOT NULL DEFAULT '0',
    oi_code INTEGER NOT NULL,
    in_box14 INTEGER NOT NULL DEFAULT 1 CHECK (in_box14 IN (0, 1)),
    pensionable INTEGER NOT NULL DEFAULT 1 CHECK (pensionable IN (0, 1)),
    insurable INTEGER NOT NULL DEFAULT 0 CHECK (insurable IN (0, 1))
)
"""

# Pay-schedule rule. One row per pay
# frequency (``pay_period`` UNIQUE): a rule that lets the New Pay Run dialog
# pre-fill the suggested pay date + period. Dates only, no money. Only the
# columns relevant to ``rule_kind`` are set; the rest stay NULL. Sentinels are
# kept inside the nullable integer columns (no extra columns): ``ordinal`` -1 =
# last; a day column -1 = last calendar day, -2 = last business day. The typed
# view + full validation live in models.pay_schedule.PaySchedule.
_PAY_SCHEDULE = """
CREATE TABLE pay_schedule (
    id INTEGER PRIMARY KEY,
    pay_period INTEGER NOT NULL UNIQUE CHECK (pay_period IN (52, 26, 24, 12)),
    rule_kind TEXT NOT NULL CHECK (
        rule_kind IN ('nth_weekday', 'day_of_month', 'two_days', 'anchor_cycle', 'weekday_anchor')
    ),
    weekday INTEGER CHECK (weekday IS NULL OR weekday BETWEEN 0 AND 6),
    ordinal INTEGER,               -- nth_weekday: 1-4, or -1 (last)
    day_of_month INTEGER,          -- 1-31, or -1 (last day) / -2 (last business day)
    second_day_of_month INTEGER,   -- two_days second anchor (same encoding)
    anchor_date TEXT,              -- anchor_cycle: ISO date the 14-day cycle repeats from
    period_rule TEXT NOT NULL DEFAULT 'prior_period' CHECK (
        period_rule IN ('period_ends_on_pay_date', 'calendar_month', 'prior_period')
    ),
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    created_at TEXT NOT NULL
)
"""

# Persisted cheque-number assignment per pay run. The cheque
# register draws sequential numbers from ``app_settings.next_cheque_number`` and
# advances the counter on the FIRST generation; this records the (first number,
# count) it assigned so a later regeneration reuses the same numbers instead of
# burning fresh ones (and does not re-advance the counter). One row per run.
_CHEQUE_ASSIGNMENT = """
CREATE TABLE cheque_assignment (
    pay_run_id INTEGER PRIMARY KEY REFERENCES pay_run(id) ON DELETE CASCADE,
    first_cheque_number INTEGER NOT NULL,
    cheque_count INTEGER NOT NULL,
    assigned_at TEXT NOT NULL
)
"""

# Persisted EFT file-creation-number assignment per pay run.
# ``generate_eft`` stamps the employer's rotating
# ``eft_file_creation_number`` (1-9999) on the file and advances that counter on
# the FIRST generation; this records the number it assigned so a later
# regeneration reuses the same number instead of burning a fresh one (and does
# not re-advance the counter). ``format_key`` records the payment-file format the
# file was written with. One row per run.
_EFT_ASSIGNMENT = """
CREATE TABLE eft_assignment (
    pay_run_id INTEGER PRIMARY KEY REFERENCES pay_run(id) ON DELETE CASCADE,
    file_creation_number INTEGER NOT NULL,
    format_key TEXT NOT NULL,
    assigned_at TEXT NOT NULL
)
"""

# Supporting indexes for common access paths, plus the idempotency guard:
# at most one finalized native run may exist per pay date.
_INDEXES = (
    "CREATE INDEX idx_pay_line_pay_run ON pay_line(pay_run_id)",
    "CREATE INDEX idx_pay_line_employee ON pay_line(employee_id)",
    "CREATE INDEX idx_pay_run_pay_date ON pay_run(pay_date)",
    "CREATE UNIQUE INDEX idx_pay_run_native_finalized ON pay_run(pay_date) "
    "WHERE origin = 'native' AND status = 'finalized'",
    "CREATE INDEX idx_t4_slip_tax_year ON t4_slip(tax_year)",
    "CREATE INDEX idx_t4a_slip_tax_year ON t4a_slip(tax_year)",
    "CREATE INDEX idx_remittance_tax_year ON remittance(tax_year)",
    "CREATE UNIQUE INDEX idx_remittance_period ON remittance(tax_year, period_label)",
    "CREATE INDEX idx_rq_remittance_tax_year ON rq_remittance(tax_year)",
    "CREATE UNIQUE INDEX idx_rq_remittance_period ON rq_remittance(tax_year, period_label)",
    "CREATE INDEX idx_roe_employee ON roe(employee_id)",
    "CREATE INDEX idx_roe_pay_period_roe ON roe_pay_period(roe_id)",
    "CREATE INDEX idx_pay_benefit_pay_line ON pay_benefit(pay_line_id)",
)

_MIGRATION_0001 = Migration(
    version=1,
    name="initial_schema",
    statements=(
        _EMPLOYER,
        _EMPLOYEE,
        _APP_SETTINGS,
        _CRA_EDITION,
        _IMPORT_BATCH,
        _PAY_RUN,
        _PAY_LINE,
        _REMITTANCE,
        _RQ_REMITTANCE,
        _T4_SLIP,
        _T4A_SLIP,
        _ROE,
        _ROE_PAY_PERIOD,
        _PAY_BENEFIT,
        _PAY_SCHEDULE,
        _CHEQUE_ASSIGNMENT,
        _EFT_ASSIGNMENT,
        *_INDEXES,
    ),
)

_MIGRATION_0002 = Migration(
    version=2,
    name="t4_slip_eligible_psw_income",
    statements=("ALTER TABLE t4_slip ADD COLUMN eligible_psw_income TEXT NOT NULL DEFAULT '0'",),
)

# The initial schema is a single consolidated migration. The project is in early
# development with no deployed databases, so the historical per-session ALTER/
# rebuild migrations (boxes 20/44/45/50/52/28/46, the per-province slip-identity
# rebuild, ROE support, taxable benefits, employment codes & fishers, the
# employer ``rq_remitter_type`` column and the ``rq_remittance`` table, and the
# ``pay_schedule`` table) were flattened into the ``initial_schema`` above rather
# than piled up. The migration
# framework (versioned, idempotent, recorded in ``schema_migrations``) is kept so
# future schema changes append cleanly; a fresh database gets the full schema in
# one step. Never edit an applied migration in place once a database ships — add a
# new one (CRA editions and history must remain reproducible).
MIGRATIONS: tuple[Migration, ...] = (_MIGRATION_0001, _MIGRATION_0002)


def _ensure_bookkeeping_table(conn: sqlite3.Connection) -> None:
    """Create the ``schema_migrations`` tracking table if it does not exist.

    Args:
        conn: An open connection in autocommit mode.
    """
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {_MIGRATIONS_TABLE} ("
        "    version INTEGER PRIMARY KEY,"
        "    name TEXT NOT NULL,"
        "    applied_at TEXT NOT NULL"
        ")"
    )


def _applied_versions(conn: sqlite3.Connection) -> set[int]:
    """Return the set of migration versions already recorded as applied.

    Args:
        conn: An open connection.

    Returns:
        A set of applied migration version numbers.
    """
    cursor = conn.execute(f"SELECT version FROM {_MIGRATIONS_TABLE}")
    try:
        rows = cursor.fetchall()
    finally:
        cursor.close()
    return {int(row[0]) for row in rows}


def run_migrations(conn: sqlite3.Connection) -> list[int]:
    """Apply all pending migrations in order and return the versions applied.

    Idempotent: each migration is recorded in ``schema_migrations`` once applied
    and skipped thereafter, so calling this repeatedly against an up-to-date
    database changes nothing and returns an empty list. Each migration's DDL and
    its bookkeeping insert run inside a single explicit transaction, so a failed
    migration leaves no partial schema.

    Args:
        conn: An open connection from :func:`payette.db.connection.connect`
            (autocommit mode, so ``BEGIN``/``COMMIT`` here are explicit).

    Returns:
        The list of migration versions applied by this call, in ascending order
        (empty if the database was already current).

    Raises:
        Exception: Re-raises any error from a migration statement after rolling
            back that migration's transaction.
    """
    _ensure_bookkeeping_table(conn)
    already = _applied_versions(conn)

    newly_applied: list[int] = []
    for migration in sorted(MIGRATIONS, key=lambda m: m.version):
        if migration.version in already:
            continue

        conn.execute("BEGIN")
        try:
            for statement in migration.statements:
                conn.execute(statement)
            conn.execute(
                f"INSERT INTO {_MIGRATIONS_TABLE} (version, name, applied_at) VALUES (?, ?, ?)",
                (migration.version, migration.name, datetime.now(UTC).isoformat()),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

        newly_applied.append(migration.version)

    return newly_applied
