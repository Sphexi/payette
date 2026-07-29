# Changelog

> **Note:** Payette was developed privately and open-sourced with its git history consolidated
> into a single initial commit. The dates below mark development milestones, not individual
> public commits.

All notable changes to Payette are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project aims to follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Payette is a single-tenant Canadian payroll **desktop** application (PySide6/Qt, synchronous,
SQLite, `decimal.Decimal` money) delivered as one Windows executable. Entries below are grouped by
capability.

## [Unreleased]

Screen, output-quality, and internal-fidelity work; no change to the calculation results or the
e-file XML.

### Vault file extension `.pdb` → `.paydb`
- New encrypted vaults now use the **`.paydb`** extension (**pay**ette **d**ata**b**ase) instead of
  `.pdb`, so the operator's data file no longer shows up with a Visual Studio "Program Database" icon.
  Purely cosmetic — the vault format is unchanged (whole-file AES-256-GCM-SIV). **Existing `payette.pdb`
  vaults still open** (the Open picker accepts `*.paydb *.pdb`, and launch auto-open falls back to a
  legacy `payette.pdb` beside the exe); no file is ever silently renamed.

### Tax-config residue → engine
- The PDF-transcribed residue constants (federal BPAF, provincial BPAs, Ontario Health Premium, BC/AB
  reductions, Ontario factor-Y $554, table steps, the employer EI ×1.4 multiplier, and the Quebec
  brackets/abatement/FTQ params) are now read from the **resolved edition config** instead of hardcoded
  module literals — so a future-year config drives them too. Re-validated **penny-for-penny** against
  PDOC (all 12 non-QC provinces) and WebRAS (Quebec), completing the migration of every year-specific
  constant out of code and into the downloadable tax config.

### Downloadable tax config — producer pipeline, signing & fetch
- **Signed configs.** Per-year `tax_config.json` files can now be **Ed25519-signed** (detached
  `tax_config.json.sig`). The **public key is bundled** in `payette.exe`; the private key lives only in
  CI. New *Tools → Update Tax Configuration from Repo…* fetches a signed edition and **verifies it
  before use** — an unsigned or tampered download is refused and your data is left unchanged. A
  hand-imported file may be unsigned (accepted with an *unverified* badge); the dashboard's CRA tile now
  shows a `verified` / `unofficial` badge for the active edition.
- **Producer pipeline + hosted config.** A `build-tax-config` GitHub Action + `tools/tax_config_build`
  CLI build an edition config from the CRA CSVs, gate it on completeness, and sign it. The real
  **2026-01** edition is now rolled in and committed to `configs/2026-01/` (complete, signed, verifies
  against the bundled key; ~200 CSV-auto values + 16 cited PDF-residue keys). For hands-off future
  editions the Action needs the `TAX_CONFIG_SIGNING_KEY` CI secret set; the CRA/RQ PDF-prose residue
  stays human-maintained (no machine-readable feed).
- **Config-key lockstep.** A test now fails if the config's residue keys drift from
  `documentation/tax-items-reference.md`, keeping every hosted key documented and cited.
- No change to any calculation result or e-file XML.

### Workspace sub-window title bars & icons
- A vendored per-panel icon set (+ a real application icon), a custom `QProxyStyle` title-bar treatment
  that removes the doubled/embossed active-window title, and a clear active-window indicator legible in
  every theme. Screen-only.

### Theme contrast review
- Audited every curated theme for `error` / `hint` / `accent` / `group_row_bg` legibility on the
  surfaces the dashboard now uses them on, adjusted the per-theme token values, and added a WCAG-ish
  contrast-ratio guard test.

### UI review & polish
- **A full UI review pass** over the feature-complete app, turned into a punch-list and worked
  through. Screen-only — no money, stored value, or output changed:
  - Grouped scroll-form modals (employer, employee) now size to their widest field, so they never
    show a horizontal scrollbar.
  - Group-box titles show a literal ampersand ("Identity & Remittance", "Address & Contact",
    "Payment & Banking") instead of underlining the next character as a Qt mnemonic.
  - Dropdowns show proper-cased labels (pay type, status, payment method, payment default, bank
    format, roster status) while storing their unchanged internal values.
  - **Every table's columns are operator-resizable** (a shared `ui/table_utils.py` helper): the
    year-end T4 and T4A grids, all reporting views (payroll journal/GL, register, roster,
    cost-of-labour, remittance recap, T4 reconciliation), the CRA & RQ remittance views, the pay-run
    and import tables, the employee list, and the dashboard panels. Columns size to their content
    plus padding after each load (a money column is no longer locked snug to the width of `0.00`),
    and the pay-run table re-fits when a draft fills the output cells.
- Deferred: an in-app references/attributions Help page explaining that Payette generates filings
  programmatically and does not host the CRA/RQ source documents.

### Payment-artifact numbering & register
- **EFT files no longer burn a fresh file-creation number on regeneration.** Like the cheque register
  (which already persisted its numbers), regenerating a run's CPA-005 file now **reuses** the
  file-creation number stamped the first time, so a re-print matches the file already submitted to the
  bank and the employer's rotating counter stays stable.
- **New retrospective Payment Register report** (Reports menu). Reconstructs which cheque number / EFT
  file paid whom, on which run, from the persisted assignments — closing reporting Data-Gap #3.
  Read-only, PDF/CSV/XLSX export; recomputes no money.

## [1.1.0] — 2026-07-24

Post-v1 expansion: at-rest encryption, full national T4 coverage **including Quebec** (QPP/QPP2/QPIP,
Quebec provincial tax, RL-1 + RLZ-1.S), reporting & exports, a home dashboard, themes, in-app help,
TD1 completeness, a downloadable tax-config format, and official-form-fidelity year-end PDFs. Still a
single-operator local desktop app — no server, no network service.

### Security & data-at-rest
- The database is now **encrypted at rest**: a whole-file **AES-256-GCM-SIV** vault (`payette.pdb`)
  kept beside the executable, unlocked by an **Argon2id**-derived master password. A transient
  decrypted working copy lives under `%LOCALAPPDATA%\Payette\open` only while unlocked and is
  securely wiped on close; the app launches locked (*File → Open/Close*), seals on exit, and default
  DB access **fails closed** (never auto-creates a plaintext DB). Optional idle auto-lock and key
  rotation. Adds `cryptography` + `argon2-cffi`.

### National coverage — full T4 completeness, benefits & further slips
- T4 box completeness: boxes 50/52/28/46 and 16A, the RPP-vs-group-RRSP split, and box-26 mid-year
  CPP proration.
- Taxable benefits & Other Information: per-benefit box-14/CPP/EI/tax treatment (automobile code 34,
  board & lodging code 30), `OtherInformation` ≤6 codes per slip with overflow onto continuation
  slips.
- Employment codes (box 29, codes 11–17) and special workers (self-employed fisher Other-Info).
- Amended / cancelled returns (`rpt_tcd` A/C, amendment note, amendment-only submission).
- Unincorporated employers: employer kind + proprietor SIN(s) → `PPRTR_SIN` on the T4 Summary.
- Multi-province: a separate T4 per province of employment, accelerated remitters, and a shared
  statutory-holiday calendar.
- **T4A** slips + summary + CRA XML.

### Quebec
- Quebec enabled across province constraints, models, and the engine boundary.
- A **second calculation engine** (Revenu Québec-sourced, dispatched by province) computing
  **QPP/QPP2, QPIP, and Quebec provincial income tax**.
- Quebec T4 boxes 17/17A (QPP/QPP2) and 55/56 (QPIP), with CPP/QPP mutual exclusivity.
- **RL-1** slip (boxes A–W) + **RLZ-1.S Sommaire** assembly + Revenu Québec XML.
- **Quebec remittances**: a periodic RQ source-deduction + employer-contribution schedule/tracker
  (`rq_remittance` — Québec income tax + QPP/QPP2/QPIP + FSS).
- *Remaining Quebec follow-ups*: wiring the FSS annual total and the per-remittance-period grid into
  the RLZ-1.S Sommaire PDF from the `rq_remittance` data, plus CNT/WSDRF/CNESST and
  remitter-threshold auto-classification.

### Payroll, reporting & withholding inputs
- Pay-schedule anchor: a per-frequency rule that pre-fills the pay date + period in the New Pay Run
  dialog (always overridable); pure synchronous date calc, no scheduler.
- Reporting & exports: a read-only reporting service + `QTableView` views — payroll journal/GL,
  register, roster, cost-of-labour, remittance recap, T4 reconciliation — with PDF/CSV/XLSX/IIF
  export behind a uniform picker. Adds `openpyxl`.
- TD1 profile completeness: reason-coded CPP/EI exemptions driving **both** the period calc and T4
  box 28, prescribed-zone `HD`, authorized deductions `F1`, Ontario factor-Y, and no-withholding /
  multi-employer safeguards; optional CPT30 mid-year proration.
- Downloadable annual tax config: a versioned, cited master-config **format** + the engine-read
  consumer slice, de-hard-coding year-specific parameters.

### UX & guidance
- In-app help: field-level tooltips across every form, plus a **Help** menu — an About dialog (repo
  URL, CRA + Revenu Québec links, app version) and an offline topic-based Help window bundled in the
  exe.
- **Home dashboard**: an on-unlock read-only landing page — next pay run, remittances due/overdue,
  YTD tiles, year-end reminders, and CRA-data freshness.
- **Switchable color themes** (light / dark / high-contrast / accents) via `QPalette`/stylesheet,
  persisted in `QSettings` so the choice applies even while the vault is locked; screen-only (output
  unaffected).
- Clean shutdown: in-flight workers are cancelled/joined with a deterministic exit, so closing the app
  leaves no orphaned `payette.exe` processes.

### Output PDF fidelity
- The year-end government slips (**T4, T4 Summary, RL-1, RLZ-1.S Sommaire**) are produced by **filling
  the operator-supplied official fillable PDF** (CRA / Revenu Québec) when one is present, with a
  **coordinate-precise facsimile fallback** drawn from baked per-form layouts. The **ROE** stays a
  facsimile (ROE Web is the only electronic route — no fillable ROE PDF exists). Fillable templates are
  operator-supplied (Crown copyright), never bundled/committed.
- The paystub was redesigned into a column-based earnings statement (header bar, info row, side-by-side
  earnings/deductions panels, YTD/current totals bar).
- `pypdf` promoted to a **runtime** dependency (the fill engine). The XML e-file paths are unchanged
  (byte-for-byte frozen, with golden regression tests).

## [1.0.0] — 2026-07-20

First complete release: an operator can maintain employer/employee records, run payroll with CRA
statutory deductions, produce paystubs and payment files, track remittances, and generate year-end
T4 and ROE filings — all locally, with no server or network service.

### Foundation & platform
- Native Windows desktop app: PySide6/Qt `QApplication` + `QMainWindow`, fully synchronous, long
  tasks on `QThread`/`QThreadPool` workers.
- All state under `%APPDATA%\Payette` — `payette.db` (SQLite, WAL, foreign keys on), `cra_data\`,
  rotating `logs\`, and a settings bootstrap; resolved in `paths.py`.
- Idempotent SQLite schema + migrations via stdlib `sqlite3` with raw parameterized SQL (no ORM).
- structlog rotating-file logging with PII redaction (SIN, DOB, banking fields scrubbed
  recursively, including in rendered tracebacks).
- PyInstaller single-file `payette.exe` build (`payette.spec`) and GitHub Actions CI
  (ruff + mypy + pytest headless; tagged builds produce the executable on a Windows runner).

### Calculation engine
- Vendored [asterling/T4127-Engine] behind a swappable boundary (`engine/interface.py`); no module
  outside `engine/` imports the vendored implementation.
- Synchronous `DeductionRequest`/`DeductionResponse` wrapper implementing the CRA **T4127** formulas
  for federal/provincial income tax, CPP, CPP2, and EI.
- Edition-versioned CRA rate data (`engine/editions.py`): each pay run pins the edition in effect
  for its pay date; historical runs reproduce exactly. New editions are added, never overwritten.
- Synchronous, operator-initiated CRA CSV downloader (`engine/downloader.py`) with TLS
  verification, filename validation, and atomic writes; the January 2026 (122nd edition) 21-CSV
  manifest is configured.
- Engine validated penny-for-penny against CRA PDOC; see
  [`documentation/engine-validation.md`](documentation/engine-validation.md).

### Records & settings (UI)
- Full employer profile, employee profiles (identity, SIN, TD1 claim codes, banking), and
  application settings including payment defaults — native Qt dialogs/forms with Decimal/SIN
  widgets.

### Payroll & YTD
- Native pay runs: edition-aware calculation, run/line storage, and year-to-date tracking with
  correct CPP/CPP2/EI annual-maximum cap handling mid-year.
- Historical / imported entries: manual entry, generic-CSV import, and a QuickBooks export parser.
  Imported figures are transcribed (not recomputed), feed YTD and T4, and are excluded from the
  remittance tracker by default.

### Outputs
- Paystub PDF and employer-side figures (employer CPP/CPP2 = employee amounts; employer EI =
  employee EI × 1.4, computed in the remittance path).
- Cheque register report and optional cheque PDF (with amount-in-words).
- Pluggable payment-file interface and a **CPA-005** (1464-byte fixed-width) EFT credit file,
  ASCII-clamped and validated against the bank file spec.
- Source-deduction remittances: PD7A-style calculation, remitter-frequency handling, and tracking
  (imported entries excluded by default).

### Year-end filing
- **T4** slip box mapping, T4 Summary, and schema-valid CRA year-end **XML**
  (`T4Container` → `T619` + `T4Slip` + `T4Summary`), validated against the CRA XSD.
- **Records of Employment (ROE)** with Service Canada field mapping and serialization.

### Documentation
- `README.md`, this changelog, a [Packaging & Installer Guide](documentation/packaging.md), and an
  [Operator Guide](documentation/operator-guide.md). Public types and functions carry docstrings.

### Fixed
- **CRA edition download wired up.** *Tools → Download CRA Edition…* now opens an edition-selection
  dialog and dispatches the (already-complete) downloader on a worker thread, skipping editions
  already installed — previously the menu action was an unwired placeholder.
- **Low-income bonus tax rate corrected.** The T4127 ≤ $5,000 bonus shortcut sourced a stale
  hard-coded 15% (the pre-2026 lowest federal rate); it now reads the edition's lowest federal
  bracket rate (14% for 2026) and self-corrects across editions. Local vendored patch documented in
  `src/payette/engine/vendor/PROVENANCE.md`; covered by new offline tests.
- **ROE default filename sanitized.** The pre-filled save-dialog name derived from the employee name
  is now stripped to a filename-safe character set (defense-in-depth).

### Reviews
- Two internal code and security review passes during development, plus a final whole-project code
  and security review with packaging verification before release.

### Known limitations
- **Quebec is out of scope** (no QPP/QPP2/QPIP, Quebec tax, or RL-1). Provinces covered: AB, BC,
  MB, NB, NL, NS, NT, NU, ON, PE, SK, YT.
  *(Resolved in 1.1.0 — Quebec is now supported.)*
- **`payette.db` is stored unencrypted.** At-rest encryption and an unlock mechanism are planned;
  until then, protect the Windows account and any backups.
  *(Resolved in 1.1.0 — the database is now an encrypted vault.)*
- The bundled CRA download manifest serves the **January 2026 (122nd) edition** only; future
  editions are added alongside their manifest. Native pay runs require the covering edition to be
  installed first (they raise `NoEditionError` otherwise — by design, never a guessed rate).
- No money moves through the app — it writes artifacts (paystubs, EFT/cheque files, remittance
  figures, T4/ROE files) the operator submits or prints. By design: no bank/CRA API, no e-payment.

[asterling/T4127-Engine]: https://github.com/asterling/T4127-Engine
[1.1.0]: https://github.com/Sphexi/payette/releases/tag/v1.1.0
[1.0.0]: https://github.com/Sphexi/payette/releases/tag/v1.0.0
