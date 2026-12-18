# Vendored engine provenance

## Source

| Field | Value |
|---|---|
| Upstream project | **T4127-Engine** (part of "Canada Pay Freedom") |
| Repository | https://github.com/asterling/T4127-Engine |
| Author / copyright | Copyright (C) 2026 Adam Sterling |
| Licence | **AGPL-3.0-or-later** (see `LICENSE` in this directory) |
| Vendored commit | `c38f968544783cca9af3ca707fd0581f50e20a0e` |
| Vendored on | 2026-07-19 (Session 2) |
| Upstream package | `payroll_calc` (kept as-is under `vendor/payroll_calc/`) |

The upstream package name `payroll_calc` is preserved unchanged so the vendored
modules' internal relative imports (`from .config import ...`,
`from ..data.schema import ...`) work verbatim — no rewriting of upstream source,
which keeps future re-vendoring a clean copy operation.

## What was vendored (calculation core only)

Only the synchronous calculation core is included:

```
payroll_calc/__init__.py
payroll_calc/config.py           # enums, province-code maps, BPAF/BPAMB constants
payroll_calc/models.py           # upstream DeductionRequest / DeductionResponse (Pydantic)
payroll_calc/calculator.py       # calculate(req, cra) — the six T4127 steps orchestrator
payroll_calc/rounding.py         # CRA rounding (round_tax / truncate_2dp)
payroll_calc/data/loader.py      # CRA CSV loader -> CraData
payroll_calc/data/schema.py      # CraData dataclasses (brackets, CPP/EI params, claim codes)
payroll_calc/formulas/*.py       # cpp, ei, credits, annual_income, federal_tax,
                                 # provincial_tax, per_period_tax, bonus, bpaf, province_specific
```

Verified: every module above imports **only** the Python stdlib and `pydantic`.
No FastAPI, asyncio, requests, selenium, mcp, or pyyaml in the vendored math path.

## What was deliberately EXCLUDED (never enters the Payette runtime)

Per CLAUDE.md ("Do not carry any FastAPI/async surface into the runtime"; the app
is fully synchronous, no server, no browser):

| Excluded | Why |
|---|---|
| `api/` (FastAPI routes) | Web surface — Payette is a desktop app, not a service |
| `mcp_server.py` | MCP/AI-agent server — out of scope |
| `pdoc_query.py` (Selenium) | PDOC scraping is dev-only; lives under `tools/pdoc_validate/`, never shipped |
| `download_cra.py` | Payette has its own sync downloader (`engine/downloader.py`); URLs sourced from here |
| `main.py`, `__main__.py` | Upstream CLI entrypoints — not used |
| `tables/t4032_generator.py` | Lookup-table generator — Payette uses formulas (Option 1), not tables |
| `schemas/openai_tool.json` | AI tool schema — out of scope |
| `tests/` | Upstream test suite (needs pdfplumber/requests); our validation lives in `tests/` + `tools/` |

## Boundary rule (CLAUDE.md Rule 2)

No module outside `payette.engine` may import from `payette.engine.vendor`. The
application calls `payette.engine.interface.calculate(req, edition)` only. This is
enforced by a test in `tests/test_engine_boundary.py`.

## Payette local corrections (post-vendoring patches)

The vendored calculation core is otherwise kept verbatim (byte-for-byte as of the
vendored commit). Each compliance patch to this directory is recorded here with its
authoritative-source basis. **On re-vendoring, re-apply each patch below (or confirm
it landed upstream).**

### Patch 1 — low-income bonus rate sourced from the edition (Session 13)

**File:** `payroll_calc/calculator.py`, `_calc_bonus`.
**Change:** the T4127 low-income bonus shortcut (annual taxable income including the
bonus `A_with <= $5,000`) previously hard-coded `Decimal("0.15") * req.bonus`. It now
reads the edition's lowest federal bracket rate,
`round_tax(cra.federal.brackets[0].rate * req.bonus)`.
**Why:** the T4127 note reads *"If the result above is less than or equal to $5,000,
deduct 15% tax (10% in Quebec) from the bonus or retroactive pay increase."* That flat
federal rate has tracked the lowest federal bracket rate, which the **2026 122nd
edition cut from 15% to 14%** (confirmed: CRA states the lowest federal rate is 14% for
2026 and later). The hard-coded `0.15` was therefore stale for the 2026 edition and, as
a literal, violated Rule 11 (rates trace to the edition, never invented). Sourcing from
`cra.federal.brackets[0].rate` yields 0.14 for 2026 and self-corrects across editions.
Quebec (the "10%" variant) is out of scope for Payette. Only the `A_with <= $5,000`
branch is affected; the differential-method path was already edition-sourced.
**Validation:** covered by `tests/test_engine_boundary.py` (low-income-plus-bonus
branch asserts the edition's lowest federal rate is applied). A live PDOC penny-for-
penny check of this branch against the 122nd edition remains the gold standard and is
recommended if/when the network cross-check set is extended.

### Patch 2 — CSVs located by stem, not by a fixed `-01-26e` name (Session 34)

`data/loader.py` no longer builds filenames from `config.YR`. `_find_csv(data_path, stem)` finds the
single `<stem>-MM-YYe.csv` in the edition directory, because a July edition reissues only the
tables that changed (`-07-26e`) beside the unchanged January files (`-01-26e`), and each new tax year
changes `YY`. `load_cra_data` refuses a directory where a table has more than one file or the files
span more than one `YY`. `config.YEAR`/`YR` remain only for the upstream default `CRA_DATA_PATH`,
which Payette never uses. **Re-vendoring:** re-apply this patch (or confirm upstream now detects the
filename year) before replacing `loader.py`.

### Patch 3 — Table 8.1 brackets parsed column by column (Session 34)

`data/loader.py` `_load_brackets` used to drop blank and unparseable cells from each of the A, V/R
and K/KP rows independently and zip what was left. Two real CRA files broke that: the 2026 table
(re-issued May 2026) marks Prince Edward Island's top threshold and constant with a `*` footnote, so
the 19% bracket over $142,520 was silently dropped; the 2027 table leaves the first threshold blank
for Alberta and Newfoundland and Labrador, which shifted every threshold down a bracket and dropped
the top band. `_bracket_columns` now reads each bracket as one column, treats a blank *first*
threshold as `0` (the first bracket always starts at $0), refuses any other incomplete column, and
`_parse_decimal` strips a trailing `*`. **Re-vendoring:** re-apply this patch.

### Resolved: the BPAF "high-income clawback" carry-forward is NOT a bug (Session 6)

Session 2 flagged that `formulas/bpaf.py`'s dynamic-BPA functions (`calc_bpaf` /
`calc_bpamb` / `calc_bpayt`) are unused — the calculator takes `K1`/`K1P` from the
claim-code CSVs, which are computed *using the maximum BPA* — and hypothesised
that high earners (federal ~$181,440–$258,482 band; Yukon/Manitoba analogues) were
under-withheld. In the Session 6 review gate this was **validated against CRA PDOC
(the authoritative oracle, Rule 4)** and found to be **correct as-is**: PDOC does
*not* apply the high-income BPA clawback in the payroll source-deduction
calculation — it uses the maximum BPA (matching the "using maximum BPAF" claim-code
tables), and the reduction reconciles on the employee's T1 return. A trial patch
wiring in the taper made the engine *over-withhold* (e.g. ON monthly $18,500:
engine 3750.93 vs PDOC 3741.50) and was reverted. The unused `calc_bpaf*` functions
are left in place as vendored-verbatim dead code. Evidence and PDOC figures:
`docs/engine-validation-session-02.md`.

## Known adaptation notes (carry-forward)

- Upstream hard-codes `YEAR = 2026` / `YR = "26"` in `config.py`. Since Patch 2 the loader does not
  read them; the PDF-prose residue comes from the edition's config (`engine/tax_config.py`), so the
  vendored core carries no year-specific values on Payette's paths.
- `basic_federal_tax`/`annual_*` fields in `DeductionResponse` are exposed as
  audit values through the boundary for paystub/remittance transparency.
