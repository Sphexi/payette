# Engine matrix — combinatorial validation harness

**Developer / validation tool. Never shipped in `payette.exe`.**

Runs thousands of per-period payroll-deduction cases through the calculation
boundary (`payette.engine.interface.calculate`) and checks each result three ways.

## What it checks

1. **Invariants (all 13 jurisdictions).** Properties that must hold for every
   result — non-negativity, whole-cent rounding, `total_deductions` equals the sum
   of its reported components, and the annual CPP/EI cap ceilings. No oracle needed,
   so this covers every province and territory.
2. **Independent oracle (Ontario).** A deliberately separate reimplementation of
   the T4127 + Ontario math (`tests/support/independent_t4127.py`) is compared
   penny-for-penny. Two independent programs computing the same statutory numbers
   is real evidence, not a tautology.
3. **CRA PDOC (sampled, optional).** `--pdoc` cross-checks a small representative
   sample against the CRA's own Payroll Deductions Online Calculator via Selenium,
   caching results in `pdoc_golden.json` so ordinary runs stay offline.

Plus a **monotonicity** sweep (tax never falls as gross rises) and a
**determinism** check (the same request twice gives an identical response).

## Requirements

- The CRA edition CSVs on disk. They are Crown copyright and never committed —
  download an edition in the app (**Tools → Download CRA Edition**), point
  `--data-dir` at a `.../cra_data/<YYYY-MM>` folder, or set `PAYETTE_TEST_CRA_DIR`.
  With none of these, the harness looks under the app-data `cra_data` folder.
- For `--pdoc`: `pip install selenium` and Chrome or Edge.

## Usage

```
python -m tools.engine_matrix                  # ~2,800 cases, offline
python -m tools.engine_matrix --scale full     # ~4,700 cases
python -m tools.engine_matrix --pdoc           # + sampled live PDOC (first run fills the cache)
python -m tools.engine_matrix --pdoc --refresh-golden
```

The exit code is the number of failing cases (0 = everything held). Run it after
any change to the calculation engine or the tax-config residue.

## Coverage notes

- The independent oracle covers the **Ontario + federal** path only — the hardest
  provincial path. Other provinces rely on the invariants and the sampled PDOC
  check ("as best we can", honestly).
- **Quebec** runs through the second (Revenu Québec) engine and is invariant-checked.
  Quebec bonus/retroactive source deductions are not yet implemented and are
  excluded from the generated cases. Quebec's authoritative cross-check is Revenu
  Québec's WebRAS (`tools/webras_validate/`), run manually.
- PDOC is slow and may throttle automated access; keep the sample small.
