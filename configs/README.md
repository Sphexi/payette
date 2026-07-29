# Hosted annual tax configurations

This folder hosts the **signed, per-edition consolidated tax configuration** the Payette desktop app
fetches (*Tools → Update Tax Configuration from Repo…*). One folder per edition label:

```
configs/<label>/tax_config.json       # the consolidated config
configs/<label>/tax_config.json.sig   # detached Ed25519 signature (raw 64 bytes) over the .json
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

By the `build-tax-config` GitHub Action driving the `tools/tax_config_build` producer CLI:
`fetch CRA CSVs → parse + merge the cited residue → fail-closed completeness gate → Ed25519 sign`.
The app **verifies the signature against the public key bundled in `payette.exe` before trusting a
download** (an unsigned or tampered file is refused).

`tests/test_hosted_configs.py` enforces that every file here parses, is complete, and verifies against
the bundled public key — so a bad or wrongly-signed publish fails CI.

## Attribution / Crown copyright

These files are **derived** from Government-of-Canada material (CRA T4127 and Revenu Québec
TP-1015.F-V) and are **not an official CRA or Revenu Québec product**. Government of Canada / Revenu
Québec material is reproduced here with attribution for this open tool; the authoritative sources are
the T4127 and TP-1015.F-V publications and the CRA PDOC / RQ WebRAS calculators. Each file records its
`source_edition` and the CSV manifest checksum (`provenance.csv_source_checksum`).
