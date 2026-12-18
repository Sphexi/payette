# Payette — Tax Items Reference (coverage · limits · provenance)

**Purpose.** A single running tally of every tax item Payette lets the operator enter or calculate,
what the app does with it (calculate vs. collect vs. not-handled), the limits/caps in force, the
**tax-code version** it traces to, the **province** it applies to, and — most importantly — the
**authoritative source** (document + URL) each item comes from. Two goals:

1. **Seed for a future in-app Help / tutorials feature** — plain-language coverage the operator
   can read.
2. **A year-to-year audit + source library** — the figures below change as CRA/other authorities
   reissue rates and limits (T4127 is reissued every January and July). The
   [Year-to-year change watch](#year-to-year-change-watch) section is the annual checklist; the
   [Sources library](#sources-library) is the list of pages to re-check (a future updater could poll
   these programmatically).

**No invented tax logic.** Every rate, threshold, box, tag, and field below traces to a
cited source, matching the code. Where the code cites no source, this doc says so. **This doc is a
convenience index — the code and its cited sources are authoritative.** When a figure here disagrees
with the live CRA edition, the edition wins; fix this doc.

**How to maintain.** Whenever a change adds or alters a tax item, this doc should be updated: add the
item to the right table, record its source + version, and (if it is an annually-changing figure) add
it to the change-watch list. The [Schema-item history](#schema-item-history) section ties schema
changes to the feature area that introduced them.

**Handling legend.** **Calc** = the app computes it (engine/aggregation). **Collect** = the operator
enters a value the app does not compute (the app owns only its treatment/reporting/validation).
**Manual/OOS** = out of scope; the operator handles it entirely outside Payette.

---

## Current version anchors

The editions/versions in force in the codebase today. **These are the first things to re-verify each
year.**

| Area | Version in use | Where pinned | Notes |
|---|---|---|---|
| Payroll deduction formulas | **T4127 124th edition, eff. Jan 1 2027** (123rd, July 2026; 122nd, Jan 1 2026) | CRA data editions `2027-01`, `2026-07`, `2026-01` | Reissued **every January and July**; each pay run pins the edition resolved by its pay date. The 2027 figures below are the 124th-edition values; the per-item tables still show 2026 limits unless a 2027 value is stated. |
| CRA rate data (21 CSVs) | editions **`2026-01`**, **`2026-07`**, **`2027-01`** (label `YYYY-MM`) | `cra_edition` table; `engine/editions.py` | Immutable once registered. `editions.resolve` raises `NoEditionForYearError` when the best edition took effect in an earlier calendar year than the pay date (no cross-year fallback). Data gitignored (Crown copyright). |
| PDF-transcribed residue | one cited file per edition: `2026-01`, `2026-07`, `2027-01` | `src/payette/assets/residue/<label>.json`; `engine/tax_config.py` (`load_residue`, `residue_labels`) | A label with no file is refused (`ResidueUnavailableError`); residue is never applied to another label. |
| Signed edition catalogue | `configs/index.json` (+ `.sig`) | `engine/edition_index.py`; `services/tax_config_service.fetch_edition_index` | Regenerated and signed by the `build-tax-config` Action on publish; read by *Tools → Update Tax Configuration from Repo…*. |
| T4 slip/summary XML schema | **1.27 / 2027V2** (`t4.xsd`, `T619` 2027V1) — returns filed from 2027-01-11 (tax year 2026) | vendored `t4.xsd` (provenance tracked internally) | Vendored XSD is the acceptance-gate oracle. 1.27 widened box 56 to `decimal8Type` and added Other Information code 96. |
| T4 slip & summary box rules | **RC4120 Rev.25** (archived by CRA; content now on the canada.ca payroll topic pages) | `db/migrations.py`, `services/yearend.py` | Governs conditional-mandatory boxes + filing rules. |
| T4A slip/summary XML schema | **1.27 / 2027V1** (`t4a.xsd`, `T619_T4A`) | `output/t4a_xml.py` | Vendored XSD is the acceptance-gate oracle. |
| T4A slip & summary box rules | **RC4157** | `services/yearend_t4a.py`, `models/t4a.py` | Six numbered boxes (016/018/020/022/024/048); OTH_INFO/ADD_INFO deferred. |
| Remittances / due dates | **T4001 Rev.25** (archived by CRA; content now on the canada.ca payroll topic pages) | `services/remittances.py`, `holidays.py` | Remitter tiers, due-date roll-forward, statutory holidays. |
| Taxable benefits | **T4130** (no revision pinned in code) | `models/benefit.py` | Treatment only; valuations collected, not computed. |
| EFT credit file | **Payments Canada Standard 005** (TD *EFT Customer Guide* layout) | `output/eft/cpa005.py` | 1464-byte fixed-width; per-bank value edits. |
| ROE electronic file | **ROE Web Payroll-Extract v2.0** — ⚠ **XSD PROVISIONAL, not yet vendored** | `output/roe_xml.py` | Block/element names provisional until the official XSD is validated. |
| Calculation engine | vendored **asterling/T4127-Engine** (AGPL, private use) | `engine/vendor/` behind `engine/interface.py` | Swappable behind the boundary. |
| **Quebec** source-deduction formulas | **TP-1015.F-V (2027-01)**; 2026-01 and 2026-07 (no Quebec revision in July 2026, so 2026-07 equals 2026-01) | `assets/residue/<label>.json` (`quebec` section); models in `engine/quebec/params.py` | Revenu Québec; reissued Jan + Jul. QPP/QPP2/QPIP/Quebec-EI read from the CRA edition CSVs. |
| **Quebec** T4 boxes / RL-1 boxes | **RC4120 Rev.25** (T4 17/17A/55/56) · **RL-1.G-V / RLZ-1.S.G-V** (RL-1) | `services/yearend.py`, `output/rl1*.py` | RL-1 XML XSD is **partner-gated (SW-10-V)** → provisional tags, gate skips. |
| **Quebec** remittances / FSS | **TP-1015.G** / RQ FSS rate pages | `services/rq_remittances.py`, `holidays.py` (`for_quebec=True`) | FSS rate operator-configured; frequency operator-selected. |

**Supported provinces (income tax + CPP/EI):** AB, BC, MB, NB, NL, NS, NT, NU, ON, PE, SK, YT — **plus
Quebec (QC)**, added as a second engine behind the same boundary. A QC pay run is dispatched by
`engine/interface.calculate()` to the **Quebec engine** (`engine/quebec/`) — QPP/QPP2, QPIP, Quebec
provincial income tax, and federal tax with the 16.5% abatement — never to the T4127 core.
QPP/QPP2/QPIP/Quebec-EI come from the CRA edition data (`CraData.qpp/ei_qc/qpip`); Quebec provincial
income tax is transcribed from **Revenu Québec TP-1015.F-V** into the edition's residue file (`assets/residue/<label>.json`). The Quebec
T4 boxes (17/17A/55/56) are covered in §C; the RL-1 slip + Sommaire and the T4 box-22 fix are covered
below; QC remittances (incl. FSS) are covered below too.
See the [Quebec (QC)](#z-quebec-qc) section below.

---

## A. Income tax (federal & provincial)

Engine = vendored T4127 through `engine/interface.calculate()`. All CALC unless noted.

| Item | Handling | Limit / cap (2026) | Version | Province | Source |
|---|---|---|---|---|---|
| Federal income tax (T1/T3) | Calc | claim codes 0–10; pay periods 52/26/24/12 | T4127 122nd | Federal | T4127 |
| Provincial income tax | Calc | per-province tables 8.1/8.2 | T4127 122nd | 12 non-QC | T4127 |
| Basic personal amount (BPAF, dynamic + clawback) | Calc | max **$16,452**, min **$14,829**; clawback $181,440→$258,482 | T4127 Ch.2 | Federal | Config residue `bpaf` — **provenance only**, not applied at source (the CSV claim-code K1 already carries the max BPA) |
| Manitoba BPA (BPAMB) | Calc | max **$15,780**; clawback $200,000→$400,000 | T4127 | MB | Config residue `bpamb` — provenance only |
| Yukon BPA (BPAYT) | Calc | — | T4127 | YT | T4127 |
| Ontario surtax (V1) | Calc | 20% over $5,818; 36% over $7,446 | T4127 Step 5 | ON | T4127 |
| Ontario Health Premium (V2) | Calc | tiers $20k–$200k, cap $900 | T4127 | ON | Config residue `ontario_health_premium_tiers`, threaded into `province_specific.ontario_v2` |
| Ontario tax reduction (S) | Calc | S2 base **$300** (2026, CSV Table 8.2); S = min(T4+V1, 2×(S2+Y)−(T4+V1)) | T4127 | ON | T4127 (S2 ✅ CSV) |
| Ontario tax-reduction dependants (Y) | Collect (counts) → Calc | Y = **$554** × (children under 19 + infirm dependants) — same figure for both, per-dependant, from Form TD1ON (2026, browser-confirmed vs live T4127); config residue `ontario_tax_reduction_per_dependant`, applied at the boundary (`interface._ontario_y`). **Indexed annually.** | T4127 122nd | ON | Config residue; profile `on_dependants_count` / `on_disabled_dependants_count` |
| BC tax reduction (S) | Calc | breakpoints $25,570 / $41,722; 3.56% | T4127 | BC | Config residue `bc_tax_reduction`, threaded into `province_specific.bc_s` |
| Alberta supplemental credit (K5P) | Calc | max(0,(K1P+K2P−$4,896)×0.25) | T4127 | AB | Config residue `alberta_k5p`, threaded into `credits.calc_k5p_alberta` |
| Yukon Canada Employment Amount (K4P) | Calc | 0.064 × min(A, CEA) | T4127 | YT | Config residue `yukon_k4p`, threaded into `credits.calc_k4p_yukon` |
| Federal credits K1/K2/K4 | Calc | K2/K4 rate R1 = lowest federal rate (0.14) | T4127 Steps 2–5 | Federal | R1 ✅ CSV (federal brackets[0].rate) |
| Provincial credits K1P/K2P | Calc | province lowest rate | T4127 | 12 non-QC | T4127 |
| Additional tax per period (factor L) | Collect | — | T4127 | all | T4127 |
| RPP/RRSP factor F, union dues U1 | Collect | — | T4127 | all | T4127 |
| Prescribed-zone / northern deduction (HD) | Collect → Calc | annual $ from TD1 "Deduction for living in a prescribed zone" ($11/$22 per day); reduces tax at source | T4127 | all | TD1 (2026) p2; profile `prescribed_zone_deduction` |
| Authorized annual deductions (F1) | Collect → Calc | annual $ authorised by a CRA letter of authority (TD1 "Reduction in tax deductions" / Form T1213) — requires the CRA letter | T4127 | all | TD1 (2026) p2 / T1213; profile `authorized_annual_deductions` |
| No income tax (TD1 total income < total claim) | Collect → Calc | zeroes federal+provincial income tax for the period; CPP/EI unaffected | — | all | TD1 (2026) p2; profile `no_income_tax` |
| Bonus / non-periodic (factor B) + bonus tax | Calc | wrap+guard re-rounds bonus tax to the cent (an engine-boundary decision, validated against CRA PDOC) | T4127 Ch.1 | all | T4127; [engine-validation.md](engine-validation.md) |
| Per-period rounding | Calc (guard) | ROUND_HALF_UP to cent | T4127 Ch.1 | all | T4127 |

---

## B. CPP / CPP2 / EI (employee & employer)

| Item | Handling | Limit / cap (2026) | Version | Province | Source |
|---|---|---|---|---|---|
| CPP contribution (base + first additional) | Calc | **YMPE $74,600**, basic exemption **$3,500** | T4127 Ch.6 | 12 non-QC | T4127 Ch.6 |
| CPP2 (second additional) | Calc | **YAMPE $85,000** (applies above YMPE) | T4127 Ch.6 | 12 non-QC | T4127 |
| EI premium (employee) | Calc | EI max insurable earnings + max premium (edition CSV) | T4127 Ch.7 | Federal EI | T4127 Ch.7 |
| Employer CPP (= employee CPP) | Calc (remittance path) | — | §3.3 / CRA employer guide | all | `engine/employer_side.py` |
| Employer CPP2 (= employee CPP2) | Calc | — | §3.3 | all | `engine/employer_side.py` |
| Employer EI (= employee EI **× 1.4**) | Calc | multiplier **1.4** | §3.3 | all | Config residue `employer_ei_multiplier` → `interface.employer_ei_multiplier` → `engine/employer_side.py` |
| CPP exemption flag / months (PM 1–12) / YTD carries (D, D1, D2, PIYTD) | Collect | PM 1–12 | T4127 | all | T4127 |
| CPP/EI annual maximums (box 24/26 caps) | Calc | YMPE/YAMPE/exemption/EI-MIE — refuses to guess if edition data missing | T4127 | all | T4127 (`engine/interface.annual_maximums`) |

> **All CPP/CPP2/EI limits are edition-pinned** — the figures above are the 2026 values; the app reads
> them from the resolved edition's CSVs, never hard-codes them into a calculation.

### 2027 anchors (T4127 124th ed., eff. Jan 1 2027; label `2027-01`)

| Item | Handling | Limit / cap (2027) | Version | Province | Source |
|---|---|---|---|---|---|
| CPP base rate / total rate / first additional | Calc | base **4.75%** (2026: 4.95%); total **5.75%**; first additional **1%** | T4127 124th | 12 non-QC | T4127 Ch.6 / CRA CSV |
| CPP YMPE / basic exemption (YBE) | Calc | **$76,700** / **$3,500** | T4127 124th | 12 non-QC | CRA CSV |
| CPP maximums | Calc | base **$3,477**; total **$4,209** | T4127 124th | 12 non-QC | CRA CSV |
| CPP2 | Calc | YAMPE **$87,400**; rate 4%; max **$428** | T4127 124th | 12 non-QC | CRA CSV |
| EI | Calc | MIE **$70,800**; rate **1.64%** (QC **1.29%**); employer ×1.4 | T4127 124th | all | CRA CSV; residue `employer_ei_multiplier` |
| Federal brackets | Calc | thresholds **0 / 60,044 / 120,088 / 186,157 / 265,203** | T4127 124th | federal | CRA CSV (Table 8.1) |
| Federal BPAF | Provenance only | max **$16,879**; min **$15,214**; clawback **$186,157–$265,203** (amount $1,665, range $79,046) | T4127 124th p.9 | federal | Config residue `bpaf` |
| Manitoba BPAMB | Provenance only | **$15,780**; clawback $200,000–$400,000 | T4127 124th p.9 | MB | Config residue `bpamb` |
| Ontario Health Premium tiers | Calc | unchanged from 2026 (cap $900) | T4127 124th p.21 | ON | Config residue `ontario_health_premium_tiers` |
| BC tax reduction | Calc | low **$25,570**; high **$44,952**; rate **3.56%** (basic reduction $690) | T4127 124th p.20 | BC | Config residue `bc_tax_reduction` (basic amount: CRA CSV) |
| Alberta K5P | Calc | threshold **$4,993.92** × 0.25 | T4127 124th | AB | Config residue `alberta_k5p` |
| Yukon K4P | Calc | rate **0.064** | T4127 124th | YT | Config residue `yukon_k4p` |
| Ontario tax-reduction per-dependant (Y) | Calc | **$566** (2026: $554) | T4127 124th p.22 | ON | Config residue `ontario_tax_reduction_per_dependant` |

**July 2026 (T4127 123rd ed., label `2026-07`).** BC lowest rate prorated to **6.14%** and basic
reduction prorated to **$805**, with Option 1 high threshold **$44,952**; NL basic personal amount
prorated to **$15,000**; PE gains a bracket over **$200,000** at **21%** (Table 8.1 shows the July
figure). Quebec has no July 2026 revision: `2026-07` Quebec residue equals `2026-01`.

**Table 8.1 parsing.** The loader (`engine/vendor/payroll_calc/data/loader.py`, Patch 3) reads each
bracket as one column: a blank *first* threshold is `0` (the 2027 table leaves the AB and NL first
thresholds blank), a trailing `*` footnote marker is stripped (the May-2026 reissue of the 2026 table
marks PE's top bracket), and any other incomplete bracket is refused. Before Patch 3 the PE 19% bracket
over $142,520 was silently dropped from the published `2026-01` config, which is left as published
because it covers only January–June 2026 (before the app was in use); `2026-07` onward is correct.

---

## C. T4 slip & summary boxes

Aggregated from stored `pay_line` figures; XML tags trace to the vendored `t4.xsd`; box rules to
**RC4120 Rev.25**.

| Box | Item | Handling | Cap / rule | Source (XML tag) |
|---|---|---|---|---|
| 10 | Province of employment | Calc/Collect (per-line snapshot; separate slip per province) | 12 non-QC | `empt_prov_cd` |
| 12 | Employee SIN | Collect (printed on the T4 — sensitive PII, never logged elsewhere) | 9 digits | `sin` |
| 14 | Employment income | Calc | includes taxable benefits (§D) | `empt_incamt` |
| 16 | Employee CPP | Calc | 0.00 on a QC slip (QPP in box 17 instead) | `cpp_cntrb_amt` |
| 16A | Employee CPP2 | Calc | 0.00 on a QC slip (QPP2 in box 17A instead) | `cppe_cntrb_amt` |
| 17 | Employee QPP (Quebec) | Calc | QC slip only; **mutually exclusive with box 16** (refuse-to-file if both > 0) | `qpp_cntrb_amt` |
| 17A | Employee QPP2 (Quebec) | Calc | QC slip only; mutually exclusive with box 16A | `qppe_cntrb_amt` |
| 18 | Employee EI | Calc | reported for QC too (EI rolls into the T4 Summary) | `empe_eip_amt` |
| 20 | RPP contributions | Calc | **RPP only** — group-RRSP portion excluded (RC4120) | `rpp_cntrb_amt` |
| 22 | Income tax deducted | Calc | fed + prov (non-QC); **federal only on a QC slip** (Quebec tax → RL-1 box E, below) | `itx_ddct_amt` |
| 24 | EI insurable earnings | Calc | capped at **EI MIE**; always emitted (0.00 when nil) | `ei_insu_ern_amt` |
| 26 | CPP pensionable earnings | Calc | capped at **YAMPE** (RC4120 Rev.25 — not YMPE); part-year via exclusion method; always emitted | `cpp_qpp_ern_amt` |
| 28 | CPP/EI full-year exempt codes | Collect (reason-coded) → Calc + report | reason-coded `employee.cpp_exempt_reason` / `ei_exempt_reason` now drive **both** the period calc (zero the pensionable/insurable base) **and** box 28; box 28 set only for a WHOLE-year exemption — a mid-year CPT30 stop leaves it blank (real prorated box 16 via `PM`); forces box 26/24 to 0.00; refuse-to-file guard unreachable for a correctly-wired exemption | `cpp_qpp_xmpt_cd`, `ei_xmpt_cd` |
| 29 | Employment code (special workers) | Collect (`employee.employment_code`) | **11–17** or blank; codes 11/12/13/17 force box 14 blank (refuse-to-file if box 14 > 0); code 17 → fisher OI §D | `empt_cd` |
| 44 | Union dues | Calc | — | `unn_dues_amt` |
| 45 | Employer-offered dental benefits | Collect (`employee.dental_benefit_code`) | code **1–5**; **mandatory 2023+** — XML refuses slip if unset | `empr_dntl_ben_rpt_cd` |
| 46 | Charitable donations | Calc | payroll-deducted | `chrty_dons_amt` |
| 55 | Employee QPIP premiums (Quebec) | Calc | QC slip only; refuse-to-file if > 0 on a non-QC slip | `prov_pip_amt` |
| 56 | QPIP insurable earnings (Quebec) | Calc | QC slip only; capped at **QPIP max insurable** (`AnnualMaximums.qpip_max_insurable`, `cra.qpip.max_insurable`) | `prov_insu_ern_amt` |
| 50 | RPP/DPSP registration number | Collect (`employer.…`) | **7 digits**; required when box 20 or 52 > 0 (refuse-to-file) | `rpp_dpsp_rgst_nbr` |
| 52 | Pension adjustment (PA) | **Collect** (plan-administrator-supplied, dollars only) | preserved across recompute | `padj_amt` |
| 54 | Payroll account (on slip) | Collect | `\d{9}RP\d{4}` | `bn` |
| — | **Other Information** codes | Calc/Collect | ≤6 per slip, overflow → continuation slip (§D) | `OTH_INFO` |

**T4 Summary:** boxes 14/16/16A/18/20/22/24/26/44/46/**52** (`tot_padj_amt`), **27** employer CPP,
**27A** employer CPP2, **19** employer EI, **80** total deductions reported; **`PPRTR_SIN`** proprietor
SIN(s) for an unincorporated employer (see below); T619 transmitter (BN15, submission ref ≤8 alnum,
lang E/F). Keyref: every slip `bn` must equal the summary `bn`. **The T4 Summary has no QPP/QPP2/QPIP
totals** (t4.xsd `T4SummaryType`): QPP/QPIP are remitted to Revenu Québec (RL-1), not the CRA — so a
QC slip's box 16/16A are 0.00 and the summary's CPP total naturally excludes QPP.

**Unincorporated employers — proprietor SIN (RC4120 / t4.xsd `PropSinType`).**
`employer.employer_kind` (nullable, CHECK `incorporated`/`sole_proprietor`/`partnership`; NULL =
unspecified, treated as incorporated) + `employer.proprietor1_sin` / `proprietor2_sin` (9-digit,
sensitive PII — never logged, redacted, value-free errors). A **sole proprietor /
partnership** must report the proprietor(s)' SIN on the T4 Summary; emitted as `PPRTR_SIN` →
`pprtr_1_sin` (+ optional `pprtr_2_sin` for a second partner), schema slot after `slp_cnt` before
`rpt_tcd`. Omitted entirely for an incorporated/unspecified employer. **Refuse-to-file guard:** an
unincorporated employer with no proprietor SIN set is rejected at assembly (value-free error), on both
the original and amendment paths. Confirmed vs the vendored 2026V4 `t4.xsd` (unchanged in 2027V2) (two proprietors supported).

**Box 29 employment codes (RC4120 Rev.25 "Box 29 — Employment code").** `empt_cd` is
`range11to17Type` (`t4.xsd`); `employee.employment_code` (nullable, CHECK 11–17), blank = standard
employment. Codes: **11** placement/employment-agency workers · **12** taxi & other passenger-
carrying-vehicle drivers · **13** barbers and hairdressers · **14** withdrawal from a prescribed
salary-deferral-arrangement plan · **15** Seasonal Agricultural Workers Program · **16** detached
employee (social-security agreement) · **17** self-employed fishers. **Box-14-blank rule:** codes
**11/12/13/17** require box 14 blank — the remuneration still feeds boxes 24/26 but not box 14; a
contradiction (box 14 > 0 with such a code, e.g. a box-14 taxable benefit) is refused at filing.
Code 16 blanks box 14 only conditionally (detached-CPP-only) → not hard-guarded.

**Amended / cancelled returns (RC4120 "Amending, cancelling … slips").** Per-slip
`t4_slip.report_type_code` (CHECK `O`/`A`/`C`, default `O`) + optional `amendment_note`; operator-set
and preserved across a recompute (compute never writes them). Slip `rpt_tcd` is `slipDataType`
(**O/A/C**); summary `rpt_tcd` is `otherDataType` (**O/A only — no C**: a correction submission
carries an *amended* summary even when its slips are cancelled). Amendment note element is
`fileramendmentnote` (`char2000Type`, 1–2000 chars) on the **summary**; Payette joins the distinct
per-slip notes into it. `assemble_t4_amendment_xml` builds an **amendment-only** submission (stored
slips marked A/C only, no recompute; summary `A`; totals + employer portions reconciled to the
included slips). The `T4XmlReturn` validator refuses any file mixing `O` with `A`/`C` (RC4120). The
original annual return forces every slip/summary to `O` regardless of marks.

**Quebec T4 boxes 17/17A/55/56** — see the box rows above and §Z. A QC slip
reports QPP/QPP2 in 17/17A (not CPP 16/16A), QPIP in 55/56, and its box 22 is federal-tax-only.

---

## C2. T4A slip & summary boxes

The **T4A** (*Statement of Pension, Retirement, Annuity, and Other Income*) is a separate slip type
from the T4, filed for **recipients who are not payroll employees** — pensioners and self-employed
payees (fees for services / self-employed commissions). Each slip is **operator-entered and
transcribed as filed** (no engine, no pay-run aggregation); the recipient identity is stored
inline in `t4a_slip` (a recipient is not an `employee` row). The **six numbered amount boxes** ship;
the T4A `OTH_INFO` (~65 Other-Information codes) and `ADD_INFO` (spousal-plan) groups are a
**separately-scoped follow-up** (see [Schema-item history](#schema-item-history)). Box
list confirmed against **RC4157** and the vendored `t4a.xsd`; the generated XML is validated
against `T619_T4A.xsd` as the acceptance gate.

| Box | Item | Handling | Cap / rule | Source (XML tag) |
|---|---|---|---|---|
| 012 | Recipient SIN | Collect (printed on the T4A — sensitive PII, never logged elsewhere) | 1–9 digits (`sinType`) | `sin` |
| — | Recipient BN (business recipient) | Collect | 15-char `bnType` (`\d{9}\p{L}{2}\d{4}`) | `rcpnt_bn` |
| 016 | Pension or superannuation | Collect | — | `pens_spran_amt` |
| 018 | Lump-sum payments | Collect | — | `lsp_amt` |
| 020 | Self-employed commissions | Collect | — | `self_empl_cmsn_amt` |
| 022 | Income tax deducted | Collect | — | `itx_ddct_amt` |
| 024 | Annuities | Collect | — | `annty_amt` |
| 048 | Fees for services | Collect | reported before GST/HST (RC4157); most common small-employer T4A | `fee_or_oth_srvc_amt` |
| — | Payer payroll account (on slip) | Collect (employer profile) | `\d{9}RP\d{4}` (`bnRPType`) | `bn` |
| — | Report type | Collect (`report_type_code`, default `O`) | O/A/C (`slipDataType`) | `rpt_tcd` |

**Recipient identity.** A slip is for an **individual** (surname + SIN → `RCPNT_NM`/`sin`) or a
**business** (corporate name + BN → `RCPNT_CORP_NM`/`rcpnt_bn`); the model refuses a slip that mixes
them or lacks the applicable identifier (refuse-to-file guard). `t4a.xsd` marks **both** `sin` and
`rcpnt_bn` mandatory, so the serializer emits the provided identifier and the **CRA all-zeros
placeholder** for the inapplicable counterpart (`sin` `000000000` / `rcpnt_bn` `000000000RP0000`).
⚠ The exact placeholder convention is flagged to re-confirm against RC4157.

**Refuse-to-file guards (T4A-mandatory data):** recipient identity (above); **at least one
amount box > 0** (an all-zero slip reports nothing); payer RP account + contact name/phone valid
(reuses the T4 filing helpers, so a data problem is reported against the employer profile). SIN/BN are
sensitive PII, never logged.

**T4A Summary:** totals for the six boxes — `tot_pens_spran_amt` (016), `tot_lsp_amt` (018),
`tot_self_cmsn_amt` (020), `tot_annty_incamt` (024), `tot_itx_dedn_amt` (022), `rpt_tot_fee_srvc_amt`
(048); `PAYR_NM` (payer name, ≤3 lines), `CNTC` (ContactType2 — **no email**, unlike the T4 summary),
`tx_yr`, `slp_cnt`, `rpt_tcd` (O/A). Keyref: every slip `bn` equals the summary `bn`. The shared T619
transmitter is reused from the T4 path. **UI:** *Year-End → T4A Slips & XML* (add/edit/delete slips;
generate slips PDF / summary PDF / CRA XML on a worker thread). The app writes the file; the operator
uploads it via CRA Internet File Transfer — Payette never submits.

---

## D. Taxable benefits & Other Information

Table `pay_benefit` (migration 0008). **Key limitation:** Payette **collects** the benefit's taxable
dollar value (the operator computes it per T4130 / Form RC18 / CRA's Automobile Benefits Online
Calculator) and **owns only the treatment** — it does **not** compute the automobile standby-charge
formula (mirrors box-52 PA collection). Only the two types below are selectable (no silent extras).

| Benefit | OI code | Box 14 | CPP (pensionable) | EI (insurable) | Income tax | Source |
|---|---|---|---|---|---|---|
| **Automobile** (personal use of employer's vehicle) | **34** (`prsnl_vhcl_amt`) | yes | yes | **no** (non-cash never insurable) | yes | T4130; RC4120 |
| **Housing / board & lodging** | **30** (`hm_brd_lodg_amt`) | yes | yes | **only if cash earnings also paid that period** (T4130 fn 9) | yes | T4130; RC4120 |

**Other Information group (`OTH_INFO`):** at most **6** code/amount pairs per slip, no duplicate code
(`t4.xsd` `OtherInformationType maxOccurs="6"`); **>6 codes spill to a continuation slip** reusing the
`(tax_year, employee_id, province, sequence)` identity with zeroed boxes (split slips still total YTD).
Mapped codes (code→`t4.xsd` element): 30, 31 special work site, 32 prescribed-zone travel, 34, 40
other taxable benefits, 42 employment commissions, 66 eligible / 67 non-eligible retiring allowances,
and the **self-employed-fisher** codes **78** gross (`fish_gro_ern_amt`) / **79** net partnership
(`fish_net_ptnr_amt`) / **80** shareperson (`fish_shr_prsn_amt`). The framework currently
**produces** 30/34 (benefits) and 78/79/80 (fishers); others are mappable for the serializer.

**Self-employed fishers (box 29 code 17, RC4120).** Operator enters gross income
(code 78, `t4_slip.fisher_gross_income`) and a type (`fisher_type` 1 → code 79 net partnership, 2 →
code 80 shareperson); codes 79/80 report **the same amount as box 24** (EI insurable) and are
**derived** at filing (reconciliation by construction). Fishing income is **not** in box 14. Stored
per-slip and preserved across a recompute (like box 52). Refuse-to-file if code 17 has no gross, if
fisher amounts sit on a non-code-17 slip, or if a gross has no type.

**Not shipped / manual:** standby-charge & operating-cost valuation (the operator computes it — the
2026 operating rate 34¢/km is *not* in the code); further benefit families (group-term life,
low-interest loans, cash allowance → code 40, special-work-site exclusion → code 31, security
options); taxable benefits on imported historical entries (imported box 14 already carries them);

**Shipped:** **code 96 eligible personal support worker (PSW) income** (`elg_prsnl_spprt_wrkr_inc_amt`,
new in T4 2027V2, tax years 2026–2030, a portion of box 14) — operator-entered per slip
(`t4_slip.eligible_psw_income`, added by forward migration 0002, preserved across recompute, editable
in the Year-End view), validated 0 ≤ amount ≤ box 14 (`services/yearend.py`), and emitted through the
generic Other Information assembly (6-code limit and overflow slip apply). CRA does not accept code 96
in e-filed returns before 2027-01-11.

---

## E. Remittances & due dates

`services/remittances.py`; **T4001 Rev.25**. Calculates per remittance period over **finalized native**
lines only (imported lines excluded by default). Total = Σ income tax + employee & employer
CPP/CPP2/EI.

| Remitter tier | Handling | Due date | Threshold (AMWA) | Source |
|---|---|---|---|---|
| Regular (monthly) | Calc | 15th of following month | < $25,000 | T4001 Rev.25 |
| Quarterly | Calc | 15th after quarter-end | eligible small employers | T4001 |
| Threshold 1 (accelerated) | Calc | days 1–15 → 25th; 16–end → 10th next month | **$25,000–$99,999.99** | T4001 |
| Threshold 2 (accelerated) | Calc | 3rd **working day** after each of 4 sub-monthly periods | **≥ $100,000** (2 years prior) | T4001 |

Bare "accelerated" (tier unnamed) is **rejected**. Due dates roll forward past weekends/holidays.

### E2. Statutory-holiday calendar (`holidays.py`)

Calc — 13 CRA-recognized federal holidays (fixed + floating: Easter via computus, Monday-rule
holidays), used for next-business-day roll-forward. Regional flags: Saint-Jean-Baptiste (QC only),
Civic Holiday (excl. QC). **Source:** CRA *Public holidays* page + **T4001 Rev.25**.

---

## F. EFT payment file (CPA-005)

`output/eft/`. Generates the file only — **never moves money**. Validate byte-for-byte against
each bank's spec.

| Item | Handling | Geometry / cap | Source |
|---|---|---|---|
| CPA-005 1464-byte credit file | Generate | 1464 chars/record; 6 payment segments × 240 + 24 leader | Payments Canada Standard 005; TD *EFT Customer Guide* |
| Header A / Credit C / Trailer Z records | Generate | trailer totals reconcile (TD reject reason 20) | TD guide |
| Transaction code | Constant | **200** = payroll/direct deposit | TD guide |
| File-creation number | Collect (rotating) | **0001–9999** | CPA-005 |
| TD bank profile | Built-in | data centre 00420 (Toronto); data centres 00400/10/20/30/70/90 | TD guide |
| Other banks / generic | Pluggable `BankProfile` + registry | — | per-bank spec |

Also: **cheque register / cheque PDF** (`output/cheque.py`) — output artifact, no integration.
**Out of scope:** declarative multi-format engine, TD 80-byte EFT80, ISO 20022 `pain.001`, CSV.

---

## G. ROE (Record of Employment — Service Canada)

`output/roe_xml.py`. Generates a data-entry PDF + ROE Web payroll-extract XML; never submits.
**⚠ The payroll-extract XSD is PROVISIONAL / not yet vendored** — element names + block-6/16 codes are
provisional until validated against the official XSD (login-gated). File version **2.0**.

| Item | Handling | Cap / rule | Source |
|---|---|---|---|
| Blocks 1/3/5/6/8/9/10/11/12/13/14/15A/15B/15C/16/17A/17B/17C/18/20/21/22 | Calc/Collect | — | Service Canada *How to complete the ROE* + *ROE Web User Requirements — Appendix D* |
| Block 15C per-period earnings window | Calc | weekly **53**, biweekly **27**, semi-monthly **25**, monthly **13** | Service Canada |
| Block 16 reason codes | Collect | A,B,D,E,F,G,H,J,K,M,N,P; **K (Other) requires a block-18 comment**; SAT code `{letter}00` | Service Canada |

---

## H. CRA rate data & editions

- **21 CSVs** fetched from canada.ca. Manifest base URL:
  `https://www.canada.ca/content/dam/cra-arc/formspubs/pub` (`engine/downloader.py`,
  `manifest_for_label(label)`).
  = 13 claim-code CSVs (`cc-<juris>-01-<YR>e.csv`, federal + 12 jurisdictions; CRA codes `nv`=Nunavut,
  `pei`=PEI) + 8 rate CSVs (`cpp-qpp-br`, `cpp-qpp-ttl`, `cpp-qpp-addntl`, `cpp-qpp-scnd-addntl`, `ei`,
  `qpip`, `rtsncmtrshldcnstnt` Table 8.1, `thrrtsmnts` Table 8.2).

### H1. Download URL manifest (pipeline-ready)

The complete, machine-buildable list of the 21 canada.ca CSV URLs, mirrored here from
`engine/downloader.py` (`_T4127_BASE`, `_CLAIM_CODE_JURISDICTIONS`, `_RATE_CSV_STEMS`,
`_january_files`, `_JULY_REISSUES`, `manifest_for_label`) so a tax-config build pipeline can consume it
without re-reading the code. Each URL is `<base>/<path>`.

- **Base URL:** `https://www.canada.ca/content/dam/cra-arc/formspubs/pub`. A **January** label
  (`YYYY-01`) takes every file from `t4127-jan/<stem>-01-<YR>e.csv`, with `<YR>` the two-digit year of
  the label. A **July** label (`YYYY-07`) is listed explicitly in `_JULY_REISSUES`: CRA reissues only
  the changed tables beside the January files and has renamed the reissued rate tables. For `2026-07`,
  `cc-bc-07-26e.csv` and `cc-nl-07-26e.csv` come from `t4127-jul/`, as do
  `rates-income-thresholds-constants-26e.csv` and `other-rates-amounts-26e.csv` (saved locally as
  `rtsncmtrshldcnstnt-07-26e.csv` and `thrrtsmnts-07-26e.csv`); everything else comes from `t4127-jan`
  (`-01-26e`). A July label that is not listed is refused — add its entry each July.
- **Filename patterns** (January files; all end `-01-<YR>e.csv`):
  - **13 claim-code CSVs:** `cc-<juris>-01-<YR>e.csv` for `<juris>` in
    `fd, ab, bc, mb, nb, nl, ns, nt, nv, on, pei, sk, yt`
    (federal `fd`; CRA's non-standard `nv`=Nunavut, `pei`=PEI).
  - **8 rate/threshold CSVs:** `<stem>-01-<YR>e.csv` for `<stem>` in
    `cpp-qpp-br` (base rates), `cpp-qpp-ttl` (total, Table 8.3), `cpp-qpp-addntl` (first additional,
    8.5), `cpp-qpp-scnd-addntl` (second additional, 8.6), `ei` (8.7), `qpip` (8.8),
    `rtsncmtrshldcnstnt` (Table 8.1 brackets), `thrrtsmnts` (Table 8.2 other rates/amounts).
- **Provenance:** URL list from `asterling/T4127-Engine`, validated live vs canada.ca (see
  [engine-validation.md](engine-validation.md)). Crown copyright → CSVs gitignored (§ below). ⚠
  **Watch point for the pipeline:** CRA has renamed reissued tables between editions before — the
  watcher must confirm the URL set per edition, not assume it.
- **Provenance:** the 21-URL list comes from `asterling/T4127-Engine`, validated live vs canada.ca
  (see [engine-validation.md](engine-validation.md)). Data gitignored (Crown copyright), stored under
  `%APPDATA%\Payette\cra_data\<label>\`.
- **Editions** (`engine/editions.py`): label `YYYY-MM` (e.g. `2026-01`, `2026-07`) + `effective_start`
  + SHA-256 checksum. `resolve(pay_date)` = latest edition with `effective_start ≤ pay_date`, else
  raises `NoEditionError` (never guesses); if that edition's `effective_start` year differs from the
  pay date's year it raises `NoEditionForYearError` (the New Pay Run dialog shows a warning and disables
  Compute). Immutable / never overwritten.
- **Download:** synchronous `download_edition()` — fetch to temp, checksum, atomic rename, register.
  The in-app CSV download is offered only for labels whose residue ships in the exe
  (`bundled_edition_offers()`).
- **Catalogue:** the signed `configs/index.json` (+ `.sig`; `engine/edition_index.py`) lists the
  published editions. *Tools → Update Tax Configuration from Repo…* fetches and verifies it (worker
  thread) before listing editions; offline or on a 404 it offers the installed and bundled editions, and
  a catalogue that fails verification is refused with no fallback.
- **PDOC** = validation oracle only (dev `tools/`, never shipped). **Automated new-edition detection
  is out of scope for the app** — the operator downloads a new edition each January/July, or fetches a
  signed config from the repository, or lets the CI `build-tax-config` watcher rebuild it.

### H2. Config-key inventory (lockstep)

Every **PDF-transcribed residue** key the consolidated `tax_config.json` carries is listed here. The
values live per edition in `src/payette/assets/residue/<label>.json`, each with a `cite` (edition,
page, step). This is the doc half of the **config-key ↔ tax-items lockstep**: the canonical key list
lives in code as `engine/tax_config.CONFIG_KEY_INVENTORY`, and `tests/test_tax_config_lockstep.py`
**fails** if any key drifts — a key added to the config but not documented here, a residue the engine
consumes that is not inventoried, or an inventoried key the config no longer produces; it covers every
residue file. **When you add or remove a residue key, edit both this table and `CONFIG_KEY_INVENTORY` in
the same change.**

| Config key | Handling | Source |
|---|---|---|
| `formula_constants.bpaf` | Provenance only (clawback not applied at source) | T4127, Ch.2 (BPAF formula; edition cited per file) |
| `formula_constants.bpamb` | Provenance only | T4127 (Manitoba BPA; edition cited per file) |
| `formula_constants.ontario_health_premium_tiers` | Consumed (ON Step-5 graduated schedule) | T4127 Step 5 |
| `formula_constants.bc_tax_reduction` | Consumed (BC tax-reduction breakpoints) | T4127 Step 5 |
| `formula_constants.alberta_k5p` | Consumed (Alberta supplemental credit K5P) | T4127 Step 5 |
| `formula_constants.yukon_k4p` | Consumed (Yukon CEA credit K4P rate) | T4127 (Yukon K4P) |
| `formula_constants.ontario_tax_reduction_per_dependant` | Consumed (ON factor-Y per-dependant amount: $554 in 2026, $566 in 2027) | T4127 ON tax reduction (Form TD1ON) |
| `formula_constants.employer_ei_multiplier` | Consumed (employer EI ×1.4) | CRA employer guide |
| `quebec.brackets` | Consumed (Quebec income-tax brackets) | Revenu Québec TP-1015.F-V |
| `quebec.basic_personal_amount` | Consumed | TP-1015.F-V |
| `quebec.credit_rate` | Consumed | TP-1015.F-V |
| `quebec.worker_deduction_rate` | Consumed | TP-1015.F-V |
| `quebec.worker_deduction_annual_max` | Consumed | TP-1015.F-V |
| `quebec.federal_abatement` | Consumed (16.5% Quebec abatement) | T4127 (Quebec) |
| `quebec.ftq_rate` | Consumed | TP-1015.F-V (FTQ credit) |
| `quebec.fondaction_rate` | Consumed | TP-1015.F-V (Fondaction credit) |

The **CSV-auto `cra.*` tree** (federal + 12 provincial bracket/claim-code tables, CPP/CPP2/EI,
QPP/QPP2/QPIP/Quebec-EI) is **not** enumerated key-by-key here — it is provenance-cited as a whole by
the CSV manifest SHA-256 in the config's `provenance` block (it came from the canada.ca feed, not PDF
prose), and its per-jurisdiction completeness is enforced by `validate_config_completeness`.

### H3. Signing & trust

- Official configs are **Ed25519-signed**; the detached signature sits beside the file as
  `tax_config.json.sig` (raw 64 bytes over the exact config bytes).
- The **public** key is bundled in `payette.exe` (`assets/keys/tax_config_signing_key.pub`); the
  **private** key lives only in the `build-tax-config` Action's `TAX_CONFIG_SIGNING_KEY` secret.
- **Repo fetch** (*Tools → Update Tax Configuration from Repo…*) **must verify** against the bundled
  key before load, or it is refused (fail closed). **Disk import** may be unsigned — it is accepted
  with an *unverified* badge (the operator's responsibility). A **CSV download** builds the config
  locally and is likewise *unverified*.

---

## Z. Quebec (QC)

Quebec is a **second engine** (`engine/quebec/`), reached only through
`engine/interface.calculate()`. A QC pay run computes QPP/QPP2 (instead of CPP), QPIP,
Quebec provincial income tax, and **federal** tax with the Quebec Factor K2Q + 16.5% abatement. All
figures are `Decimal` with CRA/RQ rounding. **QPP/QPP2/QPIP/Quebec-EI come from the CRA
edition data** (`CraData.qpp/ei_qc/qpip`, the T4127 CSV Tables 8.3-8.8 already downloaded); **Quebec
provincial income tax is transcribed from Revenu Québec** into the edition's residue file
(`assets/residue/<label>.json`, `quebec` section).

| Item | Handling | Value / cap (2026) | Version | Source |
|---|---|---|---|---|
| QPP (base + first additional) | Calc | rate 6.30% (5.30 + 1.00); MPE $74,600; exemption $3,500; max $4,479.30; base max $3,768.30 | TP-1015.F-V (2026-01) p.7 / CRA Tables 8.3-8.5 | Revenu Québec / CRA edition data |
| QPP2 (second additional) | Calc | rate 4%; AMPE $85,000; band $10,400; max $416.00 | TP-1015.F-V p.7 / CRA Table 8.6 | Revenu Québec / CRA edition data |
| QPIP employee | Calc | rate 0.430%; max insurable $103,000; max premium $442.90; **no exemption** | TP-1015.F-V p.7 §4.1 | Revenu Québec / CRA edition data |
| QPIP employer | Calc | rate 0.602%; max premium $620.06 (= employee × employer_rate/employee_rate) | TP-1015.F-V §4.2 | `quebec_employer_qpip()` |
| Quebec EI (reduced rate) | Calc | employee 1.30%; MIE $68,900; max $895.70; employer ×1.4 | ESDC/CEIC 2026 rate notice / CRA `ei_qc` | CRA edition data |
| Quebec provincial income tax | Calc | brackets 14% / 19% (K $2,717) / 24% (K $8,151) / 25.75% (K $10,465); thresholds $54,345 / $108,680 / $132,245 | TP-1015.F-V (2026-01) p.5 | Config residue `quebec.brackets` |
| Quebec basic personal amount (E) | Calc | $18,952 (default); credit rate 14% | TP-1015.F-V p.5 / §2.1.1 p.16 | Config residue `quebec.*` |
| Deduction for workers (H) | Calc | 6% of period gross, annual max $1,450 | TP-1015.F-V p.6 / §2.1.1 p.13 | Config residue `quebec.worker_deduction_*` |
| Factor K2Q (federal credit) | Calc | R1 × [min(base QPP, $3,768.30) + min(Quebec EI, $895.70) + min(QPIP, $442.90)] | CRA T4127 (2026) "Factor K2 — Quebec" | `engine/quebec/calculator.py` (R1 + caps ✅ CSV) |
| Quebec federal abatement / FTQ / Fondaction | Calc | 16.5% of T3 / 15% / 15% | CRA T4127 (2026) T1 step; TP-1015.F-V | Config residue `quebec.federal_abatement`/`ftq_rate`/`fondaction_rate` → `engine/quebec/calculator.py` |
| FSS (health-services fund) employer contribution | **Collect** (operator rate) | floor 1.65% (services/other) / 1.25% (primary & manufacturing) for total payroll ≤ $1,000,000; ceiling 4.26% at ≥ $7,800,000; sliding interpolation between the thresholds **not RQ-verbatim → not computed** | TP-1015.G / RQ FSS rate pages (floor/ceiling/thresholds only) | `app_settings.fss_rate` → `services/rq_remittances.py` |

**Quebec 2027 (TP-1015.F-V 2027-01; T4127 124th ed. for the CRA-sourced rows).**

| Item | Handling | Value / cap (2027) | Source |
|---|---|---|---|
| QPP total rate | Calc | **6.30%** | CRA edition data |
| QPIP | Calc | MIE **$106,000**; employee **0.43%**; employer **0.602%** | CRA edition data (`qpip`) |
| Quebec EI | Calc | rate **1.29%**; MIE $70,800; employer ×1.4 | CRA edition data (`ei_qc`) |
| Quebec provincial income tax | Calc | brackets 14% / 19% / 24% / 25.75% at thresholds **$0 / $56,055 / $112,105 / $136,410** (constants $0 / $2,802 / $8,408 / $10,795) | Config residue `quebec.brackets` |
| Quebec basic personal amount (E) | Calc | **$19,549**; credit rate 14% | Config residue `quebec.basic_personal_amount` |
| Deduction for workers (H) | Calc | 6%, annual max **$1,495** | Config residue `quebec.worker_deduction_*` |
| Federal abatement / FTQ / Fondaction | Calc | 16.5% / 15% / 15% | Config residue `quebec.*` |

**Revenu Québec periodic remittance.** The RQ source-deduction + employer-contribution
remittance (form **TPZ-1015.R**) is tracked in the sibling **`rq_remittance`** table — a parallel to
the CRA `remittance`/PD7A tracker over **QC native finalized** pay lines (imported excluded).
A period combines: Québec income tax (`pay_line.provincial_tax`) + QPP employee & employer
(`cpp`; employer = employee) + QPP2 employee & employer (`cpp2`) + QPIP employee (`qpip`) & employer
(`employer_qpip`) + **FSS** (`fss_rate/100 × Σ(gross+bonus)`, or 0 when the rate is unset). **Remitter
frequency is operator-selected** via `employer.rq_remitter_type` (annual / quarterly / monthly /
twice-monthly / weekly) → `resolve_rq_frequency` — never auto-derived from withholding thresholds
(the $25k/$100k-style figures are not RQ-verbatim). Due dates roll forward on the **Quebec**
holiday calendar (`for_quebec=True`, includes Saint-Jean-Baptiste June 24, excludes the Civic
Holiday). **Out of the periodic tracker (documented, not computed):** CNT (labour-standards, 0.06%)
and WSDRF (workforce-skills, 1% > $2M) are year-end RL-1-Summary items; CNESST is a separate filing.
Source: **TP-1015.G** / RQ "Frequency of Remittances".

**Finding #I (RQ parameter availability):** Revenu Québec publishes these parameters **only** in PDF
guides (TP-1015.F-V / TP-1015.TI-V) and the interactive **WebRAS** / downloadable **WinRAS**
calculators — there is **no machine-readable feed**, so no downloader is feasible for the Quebec
provincial-tax params; they are transcribed by hand into one cited residue file per edition and
WebRAS/WinRAS is used as an interactive validation oracle (`tools/webras_validate/`, dev-only).

**Validation:** the engine reproduces the **worked examples printed in TP-1015.F-V** penny-for-penny
(`tests/test_quebec_engine.py`: Quebec tax $444.51, QPP caps, K2Q $564.55). The federal-for-Quebec
tax figure's penny-for-penny agreement is validated via CRA PDOC in Quebec mode (dev-only oracle,
like the non-Quebec engine). **Quebec support is fully built:** the calculation engine, T4 boxes
17/17A/55/56 (§C), the RL-1 slip + Sommaire (below), and the RQ periodic remittance tracker incl. FSS
(the FSS row above + the note below). **Carry-forward (not yet built):** Quebec
**bonus/retroactive** source deductions (TP-1015.F-V §2.1.2) — the engine refuses rather than guess;
wiring the per-employee Quebec personal amount (E) into the pay-run request (the boundary carries it,
but it defaults to the basic amount); the RL-1 amend/cancel workflow + PDF facsimile; the FSS sliding
interpolation and the CNT/WSDRF year-end RL-1-Summary computation.

### RL-1 (Relevé 1) output

The RL-1 slip + RL-1 Sommaire (RLZ-1.S) are **assembled** from the SAME stored QC T4/pay-line data
(`output/rl1.py` → `models/rl1.py` → `output/rl1_xml.py`); nothing new is computed. Each
box maps from a stored figure per Revenu Québec guide **RL-1.G-V** / **RLZ-1.S.G-V**:

| RL-1 box | Source (stored) | Note |
|---|---|---|
| A Employment income | T4 box 14 | |
| B.A / B.B QPP / QPP2 | T4 box 17 / 17A | |
| C EI premium | T4 box 18 | |
| D RPP | T4 box 20 | |
| **E Québec income tax** | QC pay-line `provincial_tax` | the **Quebec** tax — see box-22 fix below |
| F Union dues | T4 box 44 | |
| G QPP pensionable salary | T4 box 26 | always completed (0 if none) |
| H / I QPIP premium / eligible salary | T4 box 55 / 56 | I always completed (0 if none) |
| N Charitable donations | T4 box 46 | |
| V / W Meals & lodging / motor vehicle | `pay_benefit` `housing_board_lodging` / `automobile` | |
| Slip type (R/A/D) | T4 `report_type_code` (O→R, A→A, C→D) | |
| Sommaire employer QPP/QPP2 | = employee (matched) | RLZ-1.S.G |
| Sommaire employer QPIP | Σ QC `pay_line.employer_qpip` | |
| Sommaire FSS / labour-standards / WSDRF | **0 in RL-1 output** | FSS is now operator-configured (`fss_rate`) and totalled in the periodic remittance tracker (`rq_remittance`), but is not yet carried into the RL-1 Sommaire; CNT/WSDRF remain out of scope |

**T4 box-22 fix (a real correctness change):** for a **Quebec** slip, T4 **box 22** is now
**federal income tax only** — the Quebec provincial tax is reported on **RL-1 box E**, never on the
T4 (RL-1.G / RC4120). The 12 non-Quebec jurisdictions are unchanged (box 22 = federal + provincial).
The accumulator tracks `federal_tax`/`provincial_tax` separately (`services/yearend.py`).

**RL-1 XML is PROVISIONAL:** Revenu Québec's RL-1 XML XSD + element names are **registration-gated**
(SW-10-V partner registration), so `output/rl1_xml.py` emits **provisional** tag names derived from
the box letters and the XSD acceptance-gate test **skips** until the official `.xsd` is vendored
internally — same pattern as the ROE schema.

---

## Year-to-year change watch

The figures/versions that change when CRA (or another authority) reissues. **Re-verify each January
and July** (T4127 is reissued twice a year). Most CPP/EI/tax figures update automatically when the
operator downloads the new edition (the app reads them from the edition's CSVs) — the **audit** is
confirming the operator has the current edition and that any code-side constants/doc values still match.

| Figure | 2026 value | 2027 value | Auto from edition? | Re-check source |
|---|---|---|---|---|
| T4127 edition number / effective date | 122nd, Jan 1 2026 (123rd, July 2026) | 124th, Jan 1 2027 | n/a (operator downloads or fetches the signed config) | canada.ca T4127 |
| CPP base rate | 4.95% | **4.75%** (total 5.75%; first additional 1%) | ✅ CSV | T4127 Ch.6 |
| CPP YMPE | $74,600 | $76,700 | ✅ CSV | T4127 Ch.6 |
| CPP basic exemption | $3,500 | $3,500 | ✅ CSV | T4127 Ch.6 |
| CPP2 YAMPE | $85,000 | $87,400 (max $428) | ✅ CSV | T4127 Ch.6 |
| EI max insurable earnings + rate + max premium | edition CSV | MIE $70,800; 1.64% | ✅ CSV | T4127 Ch.7 |
| Employer EI multiplier | 1.4 | 1.4 | ✅ config residue (`formula_constants.employer_ei_multiplier`) | CRA employer guide |
| Federal BPAF max/min + clawback band | $16,452 / $14,829 / $181,440–$258,482 | $16,879 / $15,214 / $186,157–$265,203 | ✅ config residue `bpaf` — **provenance only** (not applied at source) | T4127 Ch.2 |
| MB / other provincial BPA + clawbacks | $15,780 (MB) | $15,780 (MB; clawback $200,000–$400,000) | ✅ config residue `bpamb` — **provenance only** (not applied at source) | T4127 |
| ON surtax / Health Premium tiers | 20%/36%; cap $900 | tiers unchanged | ✅ config residue `ontario_health_premium_tiers` (OHP); surtax V1 ✅ CSV | T4127 Step 5 |
| ON tax-reduction S2 base | $300 | — | ✅ CSV (Table 8.2) | T4127 |
| **ON tax-reduction per-dependant amount (Y)** | **$554** | **$566** | ✅ config residue (`ontario_tax_reduction_per_dependant`) | T4127, Ontario tax reduction (Form TD1ON) — **indexed annually** |
| Prescribed-zone per-day rate (HD basis) | $11 / $22 per day | — | ❌ operator computes annual $ on TD1 | Income Tax Act (stable); TD1 p2 |
| BC reduction (low / high / rate) | $25,570 / $41,722 (Jan), $44,952 (July) / 3.56% | $25,570 / $44,952 / 3.56% | ✅ config residue `bc_tax_reduction` | T4127 Step 5 |
| AB K5P threshold | $4,896 (×0.25) | $4,993.92 (×0.25) | ✅ config residue `alberta_k5p` | T4127 Step 5 |
| YT K4P rate | 0.064 | 0.064 | ✅ config residue `yukon_k4p` | T4127 |
| Federal lowest rate (K2/K4 factor R1) | 14% | — | ✅ CSV (federal brackets[0].rate) | T4127 Ch.5 |
| Federal bracket thresholds | — | 0 / 60,044 / 120,088 / 186,157 / 265,203 | ✅ CSV (Table 8.1) | T4127 Ch.5 |
| Claim-code range | 0–10 | 0–10 | ❌ constant | T4127 |
| Automobile operating-cost rate | 34¢/km | **not yet published (2026-12-17)** | ❌ **not in code** (benefit collected) | T4130 / Dept. of Finance annual auto-rate release |
| Federal TD1 | 2026 | **not yet published (2026-12-17)** | ❌ not in code | CRA TD1 |
| Remitter AMWA thresholds | $25,000 / $100,000 | — | ❌ constant | T4001 (archived Rev.25; canada.ca payroll topic pages) |
| Statutory-holiday dates (floating) | computed | computed | ✅ computed | CRA *Public holidays* |
| T4 XML schema version | 1.27 / 2027V2 | nothing newer than 1.27 (1-27-1) | ❌ vendored XSD | CRA T4/T619 XSD bundle |
| T4 Other Information code 96 | emitted | CRA accepts in e-filed returns from 2027-01-11 | ✅ operator-entered per slip | RC4120 (archived Rev.25; canada.ca payroll topic pages) |
| RC4120 / T4001 revision | Rev.25 (archived) | Rev.25 (archived; content on the canada.ca payroll topic pages) | ❌ doc | canada.ca payroll topic pages |
| **QC** — QPP MPE / exemption / rate | $74,600 / $3,500 / 6.30% | $76,700 / $3,500 / 6.30% | ✅ CSV (`ei_qc`/`qpp`) | TP-1015.F-V p.7 |
| **QC** — QPP2 AMPE / rate | $85,000 / 4% | $87,400 / 4% | ✅ CSV | TP-1015.F-V p.7 |
| **QC** — QPIP MIE / ee rate / er rate | $103,000 / 0.430% / 0.602% | $106,000 / 0.43% / 0.602% | ✅ CSV (`qpip`) | TP-1015.F-V p.7 |
| **QC** — Quebec EI rate / max | 1.30% / $895.70 | 1.29% (MIE $70,800) | ✅ CSV (`ei_qc`) | ESDC/CEIC rate notice |
| **QC** — provincial tax brackets / BPA | 14/19/24/25.75% at $0/54,345/108,680/132,245; $18,952 | 14/19/24/25.75% at $0/56,055/112,105/136,410; $19,549 | ✅ config residue `quebec.*` | TP-1015.F-V p.5 (re-transcribe each RQ edition) |
| **QC** — deduction for workers (H) max | 6% / $1,450 | 6% / $1,495 | ✅ config residue `quebec.worker_deduction_*` | TP-1015.F-V p.6 |
| **QC** — federal abatement / FTQ / Fondaction | 16.5% / 15% / 15% | 16.5% / 15% / 15% | ✅ config residue `quebec.federal_abatement`/`ftq_rate`/`fondaction_rate`; K2Q caps ✅ CSV | CRA T4127 (Quebec) / TP-1015.F-V |
| **QC** — FSS floor / ceiling / thresholds | 1.65%·1.25% / 4.26% / $1M·$7.8M | — | ❌ operator rate; doc only | RQ FSS rate page |
| **QC** — CNT max insurable / rate | — | $106,000 / 0.06% — **watch item, not in the app** | ❌ doc only | Revenu Québec |
| **QC** — CNESST max insurable | — | $106,000 — **watch item, not in the app** | ❌ doc only | CNESST |

> ✅ **config residue** = a PDF-transcribed value that travels **in the edition's
> `tax_config.json`** (`formula_constants` / `quebec` sections) and is threaded into the engine at the
> boundary, so a future-year config recalculates faithfully and `validate_config_completeness` flags a
> config that omits it. The cited values live per edition in `src/payette/assets/residue/<label>.json`
> (`engine/tax_config.py`: `load_residue` / `residue_labels`); a label with no file is refused and no
> edition borrows another's values.
> ⚠ = a value that lives in code/vendored defaults rather than the downloadable edition CSVs, so it
> must be re-checked against source when the authority updates it. ❌ = a fixed constant/rule. Items
> flagged with **no source in code**: the ROE payroll-extract XSD (provisional); the automobile
> operating-cost per-km rate (benefit is collected, not computed); the T4130 revision number (cited
> generically, not pinned).

---

## Out of scope / manual boundaries

The operator handles these outside Payette:

- **Quebec is now fully in scope**: QPP/QPP2,
  QPIP, Quebec provincial tax + federal abatement (engine), T4 boxes 17/17A/55/56,
  RL-1 slip + Sommaire, and the RQ periodic remittance tracker incl. FSS — see §Z.
  *Still* out of scope within Quebec: bonus/retroactive source deductions (engine refuses), the RL-1
  amend/cancel workflow + PDF, the FSS sliding-rate interpolation, and the CNT/WSDRF year-end
  computation.
- **Automobile standby-charge / operating-cost valuation** — collected, not computed.
- **Further taxable-benefit families** beyond codes 34/30; **further slip types** (T5, T5018, NR4).
- **T4 box 52 pension adjustment** — collected (plan administrator supplies it).
- **Summary proprietor SIN** (`PPRTR_SIN`) — planned, not in v1. (**Amended/cancelled T4**
  `rpt_tcd` A/C and **box 29 employment codes** are now built.)
- **Direct API submission** to CRA / Service Canada — the app writes files the operator uploads.
- **Imported entries in remittance tracking**; **money movement / e-payment**; **automated
  new-edition fetch**; **multiple employer entities**; **multi-user / networked operation**.

---

## Sources library

The authoritative documents behind everything above — the list to re-check each year (a future
updater could poll these).

| Tag | Document | Used for | Where |
|---|---|---|---|
| **T4127** | *Payroll Deductions Formulas* (124th ed., Jan 1 2027; 123rd, July 2026; 122nd, Jan 1 2026) | Federal + provincial tax, CPP/CPP2/EI, credits, bonus | canada.ca T4127; reissued Jan + Jul |
| **T4032** | *Payroll Deductions Tables* | lookup tables (reference only) | canada.ca T4032 |
| **RC4120** (Rev.25, archived) | *Employers' Guide — Filing the T4 Slip and Summary* | every T4 box, filing rules, Other Information codes | canada.ca payroll topic pages (CRA archived RC4120; content moved there) |
| **T4130** | *Employers' Guide — Taxable Benefits and Allowances* | benefit taxability, box-14/CPP/EI treatment | canada.ca T4130 |
| **T4001** (Rev.25, archived) | *Employers' Guide — Payroll Deductions and Remittances* | remitter tiers, due dates | canada.ca payroll topic pages (CRA archived T4001; content moved there) |
| **Dept. of Finance auto-rate release** | annual automobile deduction limits & per-km rates | auto operating-cost rate (34¢/km 2026) | canada.ca Finance news (annual, mid-January) |
| **CRA T4/T619 XSD** (1.27 / 2027V2) | T4 e-filing schema | XML acceptance gate | vendored `t4.xsd` (provenance tracked internally) |
| **CRA CSV manifest** | 21 rate/claim-code CSVs | engine rate data | `https://www.canada.ca/content/dam/cra-arc/formspubs/pub/t4127-jan…` and, for July reissues, `t4127-jul…` (`engine/downloader.py`: `manifest_for_label`, `_JULY_REISSUES`) |
| **PDOC** | Payroll Deductions Online Calculator | validation oracle (dev only) | canada.ca PDOC; `tools/pdoc_validate/` |
| **Payments Canada Standard 005** | CPA-005 EFT file spec | EFT file structure | Payments Canada; TD *EFT Customer Guide* |
| **Service Canada ROE guides** | *How to complete the ROE* + *ROE Web User Requirements Appendix D* | ROE blocks/codes | Service Canada; ROE payroll-extract XSD ⚠ not yet vendored |
| **asterling/T4127-Engine** | vendored engine + CSV URL list | calculation + data provenance | `https://github.com/asterling/T4127-Engine` |
| **TP-1015.F-V** (2027-01; 2026-01) | Revenu Québec *Formulas to Calculate Source Deductions and Contributions* | Quebec provincial tax, QPP/QPP2/QPIP formula + params | revenuquebec.ca; reissued Jan + Jul; `assets/residue/<label>.json` |
| **TP-1015.G** | Revenu Québec *Guide for Employers* | Quebec remittance frequencies + due dates | revenuquebec.ca |
| **RL-1.G-V / RLZ-1.S.G-V** | Revenu Québec *Guide to Filing the RL-1 Slip* / *…RL-1 Summary* | RL-1 boxes A–W + Sommaire | revenuquebec.ca; `output/rl1*.py` |
| **RQ RL-1 XML spec / XSD** | RL-1 electronic-filing schema | RL-1 XML acceptance gate | **partner-gated (form SW-10-V)** — provisional tags until the official XSD is vendored |
| **WebRAS / WinRAS** | RQ online / desktop source-deduction calculators | Quebec engine validation oracle (dev only) | revenuquebec.ca; `tools/webras_validate/` |

---

## Parsing provenance — CSV-auto vs. prose-transcribed

Not every figure the engine needs is machine-readable. The 21 CRA CSVs (`thrrtsmnts` Table 8.2 etc.)
carry rates/amounts as columns the loader parses directly (✅ CSV in the change-watch). A second class
of values lives **only in the T4127/TP-1015 prose** (formula text, not a table) and must be
**transcribed** into a cited residue — the downloadable-annual-tax-config pipeline treats these as a
**curated residue step**, not a CSV parse. The values live in one cited file per edition,
`src/payette/assets/residue/<label>.json`, merged into the edition's config
(`formula_constants`/`quebec`) by `engine/tax_config.py`; the engine reads them from the resolved
edition config. Known prose-transcribed items and how each was obtained:

| Value | In CSV? | How obtained | Locator (for the annual re-transcribe) |
|---|---|---|---|
| Ontario tax-reduction **per-dependant amount (Y) = $554** (2026), **$566** (2027) | ❌ **No** | **Manually read from the live T4127 Ontario "tax reduction" formula and confirmed in a browser** — canada.ca **403s automated WebFetch**, so no scripted parse is possible; a human (or authenticated fetch) must read it | T4127 122nd, Ontario section: `S = lesser of (i) T4+V1; (ii) [2 × ($300 + Y)] − [T4+V1]`, where **Y = $554 × disabled dependants + $554 × dependants under 19** (from Form **TD1ON**). Base $300 = CSV S2. Config residue `ontario_tax_reduction_per_dependant`. **Indexed annually.** |
| Federal **BPAF** max/min + clawback band; **BPAMB** (MB) | ❌ No | transcribed from T4127 Ch.2 into config residue `bpaf`/`bpamb` — **provenance only** (not applied at source — the CSV claim-code K1 already carries the max BPA) | T4127 Ch.2 (BPAF dynamic formula) |
| Quebec provincial brackets / K / BPA / worker deduction / abatement / FTQ / Fondaction | ❌ No | transcribed from TP-1015.F-V into config residue `quebec.*` (`assets/residue/<label>.json`) | TP-1015.F-V p.5–6 |
| Ontario Health Premium tiers; BC/AB/YT credit constants (bc_s / K5P / K4P); employer EI ×1.4 | ❌ No | transcribed from T4127 Step 5 / CRA employer guide into config residue (`ontario_health_premium_tiers`/`bc_tax_reduction`/`alberta_k5p`/`yukon_k4p`/`employer_ei_multiplier`), threaded into the vendored formulas at the boundary | T4127 Step 5 |

**Pipeline implication.** The build pipeline cannot obtain the Ontario Y amount (or the
other prose items) from the CSV manifest. It carries the curated per-edition residue file, re-verified
against the T4127/TP-1015 prose each January/July (canada.ca blocks anonymous WebFetch, so a human
reads the PDF). Each prose value needs **manual re-confirmation per edition** — they change on the
annual indexation and there is no CSV to catch a drift. The PDOC/WebRAS gate is the proof. This table
is the checklist of what to re-read.

---

## Schema-item history

**Migrations.** `0001 initial_schema` in `db/migrations.py` is the flattened history of the earlier
incremental migrations. Changes since then are forward migrations (`0002` adds
`t4_slip.eligible_psw_income`). The table below is the **logical** history — which feature area each
tax item originated in — not a live list of migration files.

| Feature area | Tax items |
|---|---|
| Core payroll engine, T4 & ROE (initial build) | pay_line tax/CPP/CPP2/EI/RPP/union/employer portions; `cra_edition`; `t4_slip` boxes 14/16/16A/18/22/24/26; remittance; roe |
| Remittances | remittance upsert key `(tax_year, period_label)` |
| T4 Slips, Summary & Year-End XML | box 20 (RPP), box 44 (union dues); box 45 dental (1–5, mandatory 2023+) |
| Records of Employment | insurable hours; ROE pay periods + blocks 13/14/17A–C/18 |
| T4 Slip Completeness | boxes 50/52/28/46; RPP-vs-group-RRSP split; box-26 base; CPP/EI exempt |
| Multi-Province & Due-Date Accuracy | per-province slip identity `(year, employee, province, sequence)` |
| Taxable Benefits & Other Information | `pay_benefit` (automobile/housing; oi_code; box14/pensionable/insurable) |
| Employment Codes & Special Workers | `employee.employment_code` (box 29, 11–17); `t4_slip.fisher_gross_income` + `fisher_type` (fisher OI 78/79/80) |
| Amended / Cancelled Returns | `t4_slip.report_type_code` (O/A/C) + `amendment_note` |
| Unincorporated Employers | `employer.employer_kind` + `proprietor1_sin` / `proprietor2_sin` (PPRTR_SIN) |
| Quebec — Enablement | `QC` added to `_PROVINCE_CODES` (employee/employer province) + `SUPPORTED_PROVINCES` |
| Quebec — Calculation Engine | (engine only, no schema) `DeductionResponse.qpip_premium`, `DeductionRequest.ytd_qpip`/`quebec_personal_amount`/FTQ/Fondaction, `EmployerContribution.employer_qpip` |
| Quebec — T4 Boxes | `t4_slip` boxes 17/17A/55/56; `pay_line.qpip` / `employer_qpip` / `qpip_insurable_earnings` |
| Quebec — RL-1 Output | (output only) `models/rl1.py`, `output/rl1*.py`; T4 box-22 federal/Quebec split |
| Quebec — Remittances | `rq_remittance` table + indexes; `employer.rq_remitter_type`; `app_settings.fss_rate` |
| T4 Other Information code 96 | `t4_slip.eligible_psw_income` (forward migration 0002; eligible personal support worker income, ≤ box 14) |
| Further Slip Types (T4A) | `t4a_slip` table (T4A slip type — recipient identity + boxes 016/018/020/022/024/048, `report_type_code`) |
| Pay-Schedule Anchor | `pay_schedule` table — **no tax item.** Pay-date scheduling rules only (dates: rule kind, weekday/ordinal/day-of-month anchors, period-derivation). No rate, threshold, box, tag, cap, benefit, code, or remitter rule; nothing touches money or the calculation/serialization paths. |
| TD1 Profile Completeness | `employee.cpp_exempt_reason` / `ei_exempt_reason` (replace the `cpp_exempt`/`ei_exempt` booleans — now drive the period calc **and** box 28) + `cpt30_effective_date`; `prescribed_zone_deduction` (HD), `authorized_annual_deductions` (F1), `on_dependants_count` / `on_disabled_dependants_count` (Ontario factor Y), `no_income_tax`, `multiple_employers`; `DeductionRequest.on_dependants_children`/`on_dependants_disabled` (replace `dependants_for_reduction`); the Ontario per-dependant amount (Y) as the cited residue key `ontario_tax_reduction_per_dependant` ($554 in 2026) |

---

_Last updated: 2026-12-17 — 2027 anchors (T4127 124th ed., label `2027-01`) and the July 2026 (123rd) changes; residue moved to per-edition cited files under `assets/residue/`; July CSV manifest, tax-year guard, signed edition catalogue; T4 Other Information code 96 shipped. Prior: 2026-07-27 — Tax-Config Producer Pipeline. Added §H2 (the config-key ↔
`CONFIG_KEY_INVENTORY` lockstep, enforced by `tests/test_tax_config_lockstep.py`) and §H3 (Ed25519
signing / trust model). No tax figure changed. Prior: 2026-07-22 — TD1 Profile Completeness.
Reclassified the CPP/EI exemptions from a manual box-28 flag to reason-coded inputs that drive **both**
the period calc and box 28 (box 28 now whole-year-only; mid-year CPT30 prorates via `PM`); wired the
previously-never-populated engine inputs HD (prescribed zone), F1 (authorized deductions) and the
Ontario factor Y (dependant counts → per-dependant $ = **$554**, browser-confirmed vs live T4127, in
the residue key `ontario_tax_reduction_per_dependant`); added the "no income tax" and "multiple employers" TD1
flags. Corrects an earlier caption error: the F1 TD1 line is **"Reduction in tax deductions"** (not
"Additional deductions"). Prior: Downloadable Annual Tax Config work (no tax item changed). Update
this doc whenever a tax item is added or changed._
