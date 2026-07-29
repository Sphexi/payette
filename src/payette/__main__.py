# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Enable ``python -m payette`` to launch the desktop application.

Delegates to :func:`payette.app.main`, mirroring the ``payette`` GUI script
entry point declared in ``pyproject.toml``.
"""

from __future__ import annotations

from payette.app import main

if __name__ == "__main__":
    raise SystemExit(main())
