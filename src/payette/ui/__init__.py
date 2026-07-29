# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""PySide6 (Qt) desktop UI layer for Payette.

This package holds the native Windows GUI — the main window, dialogs, views, and
reusable widgets — plus the worker wrappers used to keep long-running tasks off
the GUI thread. UI code is deliberately thin: it calls into ``services/``,
``engine/``, and ``output/`` for all logic and never embeds business rules
itself.
"""

from __future__ import annotations
