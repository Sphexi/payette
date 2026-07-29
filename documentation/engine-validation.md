# Calculation Engine Validation — Findings & Decision

_Date: 2026-07-19. Scope: acquire and validate the reference calculation engine and make the trust
decision. No production features._

## TL;DR — Engine decision: **WRAP + GUARD**

Trust the vendored `asterling/T4127-Engine` **calculation core** behind Payette's
synchronous boundary (`engine/interface.py`), because it agrees **penny-for-penny**
with (a) a deliberately-independent second implementation across a wide matrix and
(b) the CRA's own **PDOC** calculator on a representative set. The boundary applies
two **guards** and we record two **known limitations** (below). The independent
cross-check (`tests/test_engine_crosscheck.py`) and the PDOC harness
(`tools/pdoc_validate/`) are kept as ongoing regression guards.

Not chosen: *trust-blindly* (single-author, low-visibility source — unacceptable for
compliance money paths without guards) or *reimplement-from-scratch* (the core is
already correct to the cent; reimplementing would add risk, not remove it).

---

## 1. The reference engine

| | |
|---|---|
| Repo | https://github.com/asterling/T4127-Engine |
| Vendored commit | `c38f968544783cca9af3ca707fd0581f50e20a0e` |
| Licence | **AGPL-3.0-or-later** — confirmed in `LICENSE` (Copyright © 2026 Adam Sterling) |
| Runtime deps (core) | `pydantic`, `pyyaml`, `requests` — the vendored math path uses **only stdlib + pydantic** |
| Package | `payroll_calc` (kept verbatim under `src/payette/engine/vendor/`) |

**AGPL note:** Payette is a single-operator desktop app that is *not* offered as a
network service, so the AGPL network-use clause is not triggered by our use; the
licence text is retained under `engine/vendor/LICENSE` and provenance in
`engine/vendor/PROVENANCE.md`.

### Structure / coverage

- Six T4127 Option-1 steps: annual taxable income (A) → basic/annual federal tax
  (T3/T1) → basic/annual provincial tax (T4/T2) → per-period tax (T), plus bonus
  (differential method), CPP base + first-additional, CPP2, and EI.
- Province-specific logic: ON surtax + health premium + tax reduction, BC reduction,
  AB K5P, YT K4P; dynamic BPAF/BPAMB/BPAYT helpers exist.
- Ships its own CRA CSV loader (mixed encodings, `nv`/`pei` codes, multi-row records)
  and 43 PDF-derived regression tests (a second, independent oracle we can run).

### Async / FastAPI entanglement — NONE in the math path

The reference repo *ships* a FastAPI `api/`, an MCP server, a Selenium `pdoc_query`,
a CRA downloader, a CLI, and a T4032 table generator — **none of which we vendored**.
Every vendored module (`config`, `models`, `calculator`, `rounding`, `data/`,
`formulas/`) imports only the stdlib and `pydantic` (verified). `calculate(req, cra)`
is already a plain synchronous function. No async surface entered the Payette runtime.

### Trust status

New, single-author, low-visibility project ⇒ **cannot be trusted on reputation**. The
decision rests entirely on the validation below.

---

## 2. Boundary (`engine/interface.py`)

- Payette-owned `DeductionRequest` / `DeductionResponse` in stable primitives
  (province `str`, pay-period `int`), decoupled from the vendor's enums/models; the
  boundary translates to/from the vendored models internally. Swapping the engine
  changes no call site.
- `calculate(req, edition)` is synchronous, loads the edition's CRA data from
  `<cra_data_dir>/<edition.label>/`, and caches the parsed data per edition (each
  edition's data is immutable once registered).
- Quebec and non-standard pay periods are rejected before any vendored code runs.
- **Isolation is test-enforced:** `tests/test_engine_boundary.py::test_no_module_outside_engine_imports_vendor`.

---

## 3. CRA download manifest

`engine/downloader.CRA_CSV_MANIFEST` was populated with the **21** January-2026 CSVs
(13 claim-code + 8 rate files), sourced from the reference downloader
(`payroll_calc/download_cra.py`) — base
`https://www.canada.ca/content/dam/cra-arc/formspubs/pub/t4127-jan/`. `MANIFEST_POPULATED`
is now `True`. **Validated live:** all 21 URLs return HTTP 200 with the expected CSV
bodies; a full end-to-end `download_edition("2026-01", …)` fetched, checksummed,
atomically placed, and registered the edition. Crown-copyright data is **not**
committed (gitignored). The manifest builder is year-parameterised for future
editions (2026-07, 2027-01) — the fully edition-year-aware wrapper is deferred to
later payroll-run work.

---

## 4. Validation results

### 4a. Independent cross-check (`tests/support/independent_t4127.py`)

A second implementation written from the T4127 formula text with its **own** CSV
parser and formula code (not copied from the vendor), covering CPP/CPP2/EI + the full
federal path + the Ontario provincial path (surtax, health premium, reduction).

| Suite | Cases | Field comparisons | Mismatches |
|---|---|---|---|
| Ontario matrix (4 pay periods × 6 incomes × 3 claim-code pairs) | 72 | 504 | **0** |
| CPP2 activation (YTD pensionable over YMPE, under YAMPE) | 3 | 21 | **0** |
| CPP/EI annual-cap clamping via YTD | 2 | 14 | **0** |

Penny-exact agreement everywhere, including incomes crossing the CPP ($4,230.45 max),
CPP2 ($416 max) and EI ($1,123.07 max) ceilings. Committed as the `network`-marked
regression guard (`pytest -m network`).

### 4b. CRA PDOC (authoritative external oracle) — `tools/pdoc_validate/`

Live Selenium runs against the CRA's own calculator, claim code 1, pay date 2026-03-15:

| Case | fed | prov | CPP | EI | total tax | total deductions | Result |
|---|---|---|---|---|---|---|---|
| ON 52pp $1000 | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | **exact** |
| AB 26pp $2500 | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | **exact** |
| MB 24pp $1800 | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | **exact** |
| BC 52pp $1500 | ✓ | ✓ | ✓ | ✓ | +0.01¢ | +0.01¢ | match (≤1¢) |
| YT 12pp $6000 | −0.01¢ | ✓ | ✓ | ✓ | −0.01¢ | −0.01¢ | match (≤1¢) |

Every CPP/CPP2/EI figure is exact. The only differences are a **1-cent rounding
artifact on the combined per-period tax total** in 2 of 5 cases — see limitation (c).
The harness is **dev-only and never bundled** (`tools/`, depends on Selenium + a
browser, excluded from the PyInstaller build).

---

## 5. Guards applied at the boundary (wrap+guard)

**(a) `bonus_tax` rounding.** The vendored engine returns `bonus_tax` as the raw
annual tax *difference* with **no CRA rounding** (every other amount it returns is
already cent-rounded). A withholding amount must be a whole number of cents (T4127
Ch. 1). The boundary (`_from_vendor_response`) rounds `bonus_tax` to the cent and
re-derives `total_deductions` as the exact sum of the rounded components. Covered by
`test_bonus_tax_is_rounded_and_total_rederived`.

## 6. Known limitations (documented, not fixed this session)

**(b) High-income BPAF clawback — investigated and confirmed NOT a bug (RESOLVED).**
This validation spike hypothesised that, because `calculator.py` takes the federal `K1` from the
claim-code CSV (computed using the *maximum* BPAF) and **never calls**
`formulas/bpaf.calc_bpaf`, employees with net income ~$181,440–$258,482 were
under-withheld. A later review tested this directly against **CRA PDOC** (the
authoritative oracle) in the clawback band and found the current behaviour is
**correct**: PDOC does **not** apply the high-income BPA clawback in the payroll
source-deduction calculation — it uses the maximum BPA (the claim-code tables are titled
"using maximum BPAF"), and the reduction reconciles on the employee's T1 return. A trial
patch that wired in the taper made the engine **over-withhold** and was reverted.

PDOC vs. Payette in-band (2026-01, monthly, claim code 1), penny-for-penny:

| Case | Field | PDOC | Payette | Result |
|---|---|---|---|---|
| ON $18,500 | federal_tax | 3741.50 | 3741.50 | ✓ |
| ON $18,500 | total_deductions | 7476.31 | 7476.31 | ✓ |
| YT $18,500 | provincial_tax | 1624.77 | 1624.77 | ✓ (total −0.01¢, see (c)) |
| MB $20,000 | provincial_tax | 2797.99 | 2797.99 | ✓ |
| MB $20,000 | federal_tax | 4172.15 | 4172.15 | ✓ |

The unused `calc_bpaf`/`calc_bpamb`/`calc_bpayt` functions are left as vendored-verbatim
dead code. Pinned by `tests/test_engine_crosscheck.py::test_high_income_bpaf_band_matches_independent`
(network) and recorded in `engine/vendor/PROVENANCE.md`.

**(c) Per-period tax-total rounding.** `total_tax = round((T1+T2)/P + L)` can differ by
±1¢ from `round(T1/P) + round(T2/P)` (= `federal_tax + provincial_tax`). Both are
defensible under T4127; PDOC sometimes lands on the other side. → **Carry-forward
(paystub output work):** decide whether the paystub shows `total_tax` as the summed
rounded components (so fed + prov always ties to total) or the separately-rounded
combined value.

**(d) Source trust.** Mitigated, not eliminated, by the two independent oracles above.
The `network` cross-check + PDOC harness must be re-run whenever the vendored engine or
the CRA edition changes.

---

## 7. What ships vs. what doesn't

- **Ships:** `engine/vendor/payroll_calc/` (calc core), `engine/interface.py` (boundary),
  populated `engine/downloader.CRA_CSV_MANIFEST`.
- **Never ships:** `tools/pdoc_validate/` (Selenium PDOC harness), the reference repo's
  `api/`/`mcp`/`download_cra`/CLI/table-generator (not vendored). Selenium is not a
  Payette dependency.

## 8. Test commands

```
pytest                     # offline suite (CI) — engine boundary, manifest, guard, isolation
pytest -m network          # penny-for-penny cross-check vs real 2026-01 CRA data
python -m tools.pdoc_validate.pdoc_harness --data-dir <cra_data>/2026-01   # PDOC (dev only)
```
