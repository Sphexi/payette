# Hosted annual tax configurations

This folder hosts the **per-edition consolidated tax configuration** the Payette desktop app fetches
over HTTPS (*Tools → Update Tax Configuration from Repo…*), plus `index.json`, the list of published
editions the app offers. One folder per edition label:

```
configs/<label>/tax_config.json       # the consolidated config
configs/index.json                    # label, effective date and description of each edition
```

## What's in each file

Every year-specific parameter Payette's withholding calculation needs, in one validated JSON file:

- **`cra`** — parsed **programmatically** from the 21 CRA T4127 CSVs (`canada.ca`): the federal + 12
  provincial tax brackets and claim-code tables, and the CPP/CPP2/EI and QPP/QPP2/QPIP/Quebec-EI
  rates, caps, and maximums. (~200 values.)
- **`formula_constants`** / **`quebec`** — the bounded residue the CRA/Revenu Québec publish **only in
  T4127/TP-1015 PDF prose** (BPAF, Ontario Health Premium, BC/AB/YT credits, the Ontario factor-Y
  amount, the employer-EI ×1.4 multiplier, and the Quebec brackets/BPA/abatement/FTQ/Fondaction). Each
  carries an authoritative-source **citation**. These are human-maintained (there is no
  machine-readable feed) and merged into the same file.

The formula *logic* (the T4127 algorithm) lives in versioned engine code behind the boundary — it is
stable across years and legally defined; the config carries only the year-specific *parameters* it
consumes.

## How they are built

By the `build-tax-config` GitHub Action driving the `tools/tax_config_build` producer CLI. On a push
to `main` that touches the residue, engine or producer code, it builds every edition whose residue
ships in `src/payette/assets/residue/<label>.json` but has no folder here yet:
`fetch CRA CSVs → parse + merge the cited residue → fail-closed completeness gate → commit`, then
regenerates `index.json`. Published editions are never rebuilt; delete a folder to rebuild it.

The app parses and validates a download (label, schema, completeness) before using it.
`tests/test_hosted_configs.py` enforces that every file here parses, is complete, matches its bundled
residue, and is listed in `index.json` — so a bad publish fails CI.

## Attribution / Crown copyright

These files are **derived** from Government-of-Canada material (CRA T4127 and Revenu Québec
TP-1015.F-V) and are **not an official CRA or Revenu Québec product**. Government of Canada / Revenu
Québec material is reproduced here with attribution for this open tool; the authoritative sources are
the T4127 and TP-1015.F-V publications and the CRA PDOC / RQ WebRAS calculators. Each file records its
`source_edition` and the CSV manifest checksum (`provenance.csv_source_checksum`).
