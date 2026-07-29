# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The application-wide data-change signal bus.

Once the view screens become **modeless** MDI panels, more than one can be open
at a time and any of them — or a modal editor launched from one — may mutate
data another panel is showing. The dashboard's remittance tile, for instance,
must update when the Remittances panel marks a period remitted, and the
T4-reconciliation report must update when the Year-End panel recomputes slips.

The earlier, single-window phase needed no bus: every edit went through a modal
dialog launched from :class:`~payette.ui.main_window.MainWindow`, so the window
could call ``workspace.refresh_all()`` after each one returned. With modeless
panels that assumption no longer holds, so this module provides a tiny **signal
bus**: a process-wide singleton :class:`QObject` carrying one typed,
argument-less signal per kind of data change. Mutating code emits the matching
signal; the
:class:`~payette.ui.workspace.Workspace` connects every signal to its
:meth:`~payette.ui.workspace.Workspace.refresh_all`, so open panels refresh
live.

Design notes
------------
* **Qt stays in the UI layer.** The signals live here (``payette.ui``), never in
  the synchronous, Qt-free ``services`` layer. Mutators in the UI (panels and the
  modal dialogs the menus launch) emit; the workspace subscribes.
* **Argument-less signals.** A refresh is a cheap, read-only recompute at
  single-employer scale, so the bus carries only *that* a kind of thing changed,
  not *what* — the subscriber re-reads the database. This keeps the contract
  trivial and avoids threading payloads through every call site.
* **Singleton, auto-disconnecting.** :func:`get_event_bus` returns one bus parented
  to the ``QApplication``. Subscribers connect their own bound slots; Qt removes a
  connection automatically when either end is destroyed, so a closed workspace or
  window leaves no dangling connection.
"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QCoreApplication, QObject, Signal


class PayetteEventBus(QObject):
    """Process-wide typed signals announcing that stored data changed.

    Each signal is argument-less: it says *a* change of that kind happened, and
    subscribers re-read what they need. Emit the most specific signal that fits;
    subscribers that refresh wholesale (the workspace) connect to all of them.
    """

    #: The employer profile was saved.
    employer_changed = Signal()
    #: An employee was created, edited, or terminated.
    employees_changed = Signal()
    #: A native pay run was finalized (or an existing run changed).
    pay_run_finalized = Signal()
    #: An import batch was completed or reversed.
    import_finalized = Signal()
    #: Year-end artifacts changed — T4/T4A slips recomputed, amended, or edited.
    year_end_changed = Signal()
    #: A remittance status (CRA or Revenu Québec) was recorded.
    remittance_changed = Signal()
    #: Application settings were saved (may include a theme change).
    settings_changed = Signal()
    #: CRA edition data / tax configuration changed (download, register, import).
    tax_data_changed = Signal()

    #: Every signal name, in one place, so subscribers can wire them uniformly.
    SIGNAL_NAMES: tuple[str, ...] = (
        "employer_changed",
        "employees_changed",
        "pay_run_finalized",
        "import_finalized",
        "year_end_changed",
        "remittance_changed",
        "settings_changed",
        "tax_data_changed",
    )

    def connect_all(self, slot: Callable[[], None]) -> None:
        """Connect ``slot`` to **every** change signal.

        Used by the workspace (``slot`` = ``refresh_all``) and the main window
        (``slot`` re-tints the Windows-menu glyphs) so any data change fans out to
        a single wholesale refresh. Qt auto-disconnects when ``slot``'s owning
        object is destroyed, so callers need no teardown.

        Args:
            slot: A zero-argument callable invoked on any change signal.
        """
        for name in self.SIGNAL_NAMES:
            getattr(self, name).connect(slot)


# The process-wide bus, created lazily on first use and parented to the running
# QApplication so it lives for the application's lifetime.
_BUS: PayetteEventBus | None = None


def get_event_bus() -> PayetteEventBus:
    """Return the process-wide :class:`PayetteEventBus` singleton.

    Creates it on first call, parented to the ``QApplication`` instance (if one is
    running) so it shares the app's lifetime. Safe to call from any GUI-thread
    code; all emits and connections happen on the GUI thread.
    """
    global _BUS
    if _BUS is None:
        _BUS = PayetteEventBus(QCoreApplication.instance())
    return _BUS
