"""Producer-side tooling for the downloadable annual tax-config.

DEV / CI ONLY — never bundled into ``payette.exe``. This package builds, validates,
and signs a per-edition consolidated ``tax_config.json`` (the artifact the shipped
app *consumes*; see :mod:`payette.engine.tax_config`). It is what the
``build-tax-config`` GitHub Action runs.

Contents:

* :mod:`tools.tax_config_build.build_config` — the CLI (``keygen`` / ``build`` /
  ``verify``): mint the Ed25519 project keypair, fetch/parse CRA CSVs + merge the
  cited PDF residue into a config, gate it on completeness, and produce a detached
  Ed25519 signature.

Crown-copyright note: running ``build`` fetches CRA/RQ figures and (optionally)
writes them into ``configs/``. Publishing those parsed figures from the repo is
gated on the maintainer's explicit sign-off; the tool and Action exist, but
committing figures is a deliberate, separate act.
"""
