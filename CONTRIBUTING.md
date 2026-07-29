# Contributing to Payette

Thanks for your interest in improving Payette. This is compliance software that handles real money
and tax filings, so the calculation and file-serialization paths are held to a high bar. Small fixes
and documentation improvements are welcome; for larger changes, please open an issue to discuss the
approach first.

## License and origin of contributions

Payette is licensed under the **GNU AGPL-3.0-or-later**. By contributing, you agree your
contributions are licensed under the same terms.

Contributions use the **Developer Certificate of Origin** (DCO). Sign off each commit:

    git commit -s

This appends a `Signed-off-by: Your Name <you@example.com>` line certifying you have the right to
submit the work under the project license. See <https://developercertificate.org/>.

The payroll calculation core under `src/payette/engine/vendor/` is a vendored copy of the upstream
**T4127-Engine** (AGPL-3.0-or-later). If you improve that core, please also consider offering the
change upstream, and record any change to the vendored files in its
[`PROVENANCE.md`](src/payette/engine/vendor/PROVENANCE.md).

## Development setup

Requires Python 3.12+ on Windows.

    python -m venv .venv
    .\.venv\Scripts\Activate.ps1
    pip install -e ".[dev]" -c constraints.txt
    python -m payette

`constraints.txt` pins the full dependency closure to the exact versions CI runs,
so local checks and CI cannot drift apart. To upgrade dependencies, refresh the
lock deliberately and commit it with the change that needed it:

    pip install -e ".[dev]" --upgrade
    pip freeze --exclude-editable > constraints.txt
    # re-run all checks before committing the refreshed lock

## Checks before opening a pull request

All of the following must be clean:

    ruff check
    ruff format --check
    mypy src/payette
    $env:QT_QPA_PLATFORM = "offscreen"; pytest

GUI tests run headless via `QT_QPA_PLATFORM=offscreen`. The engine cross-check against live CRA data
is network-gated and off by default; run it with `pytest -m network` (it downloads CRA rate CSVs).

## Design rules a pull request must respect

- **Money is `decimal.Decimal`** everywhere, with CRA rounding — never `float`.
- **The calculation engine stays behind its boundary** (`engine/interface.py`); no code outside
  `engine/` imports the vendored implementation directly.
- **CRA/RQ rate data is edition-versioned** — new editions are added, never overwritten, so
  historical pay runs reproduce exactly.
- **Every rate, threshold, box, XML tag, and file field traces to a cited authoritative source**
  (CRA T4127/T4032/T4001, the CRA and Revenu Québec XML specifications, Payments Canada CPA-005, the
  Service Canada ROE specification). No invented tax or file logic — if a source is unclear, stop and
  flag it.
- **SIN, date of birth, and banking details are PII** — never logged, and written only to the
  artifact they belong in.
