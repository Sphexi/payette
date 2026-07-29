"""Vendored third-party calculation engine — **do not import from outside ``engine/``**.

This package holds the vendored *calculation core* of
`asterling/T4127-Engine <https://github.com/asterling/T4127-Engine>`_ (AGPL-3.0),
the reference implementation of the CRA T4127 payroll-deduction formulas. It is
the swappable implementation behind Payette's calculation boundary.

**CLAUDE.md Rule 2 — the boundary is sacrosanct.** No module outside the
:mod:`payette.engine` package may import anything from
:mod:`payette.engine.vendor`. The rest of the application calls the synchronous
boundary in :mod:`payette.engine.interface` (``DeductionRequest`` /
``DeductionResponse`` / :func:`~payette.engine.interface.calculate`) and never
touches vendor code directly. This keeps the Session 2 trust decision reversible:
the vendored core can be replaced without changing a single call site.

Only the calculation core is vendored (``config``, ``models``, ``calculator``,
``rounding``, ``data/``, ``formulas/``). The reference engine's FastAPI ``api/``,
``mcp_server``, Selenium ``pdoc_query``, ``download_cra``, CLI ``main``/``__main__``,
``tables/`` generator, and its own test suite are **not** vendored — no async or
web surface enters the Payette runtime. See ``PROVENANCE.md`` in this directory for
the exact source commit, licence, and the included/excluded manifest.
"""

from __future__ import annotations
