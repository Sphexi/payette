# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Modal Qt dialogs for managing core data.

The employer profile, employee add/edit, and application-settings forms. Each
dialog is thin: it collects field values, builds the matching
:mod:`payette.models` object (surfacing validation errors inline), and persists
through :mod:`payette.services`. No business logic lives here.
"""

from __future__ import annotations

from payette.ui.dialogs.about_dialog import AboutDialog
from payette.ui.dialogs.benefit_entry_dialog import BenefitEntryDialog
from payette.ui.dialogs.complete_import_dialog import CompleteImportDialog
from payette.ui.dialogs.edition_download_dialog import EditionDownloadDialog
from payette.ui.dialogs.employee_dialog import EmployeeDialog
from payette.ui.dialogs.employer_dialog import EmployerDialog
from payette.ui.dialogs.help_window import HelpWindow
from payette.ui.dialogs.import_batches_dialog import ImportBatchesDialog
from payette.ui.dialogs.import_file_dialog import ImportFileDialog
from payette.ui.dialogs.manual_import_dialog import ManualImportDialog
from payette.ui.dialogs.pay_run_dialog import PayRunDialog
from payette.ui.dialogs.payment_prompt_dialog import PaymentPromptDialog, PaymentSelection
from payette.ui.dialogs.settings_dialog import SettingsDialog
from payette.ui.dialogs.vault_dialogs import SetupProtectionDialog, UnlockDialog

__all__ = [
    "AboutDialog",
    "BenefitEntryDialog",
    "CompleteImportDialog",
    "EditionDownloadDialog",
    "EmployeeDialog",
    "EmployerDialog",
    "HelpWindow",
    "ImportBatchesDialog",
    "ImportFileDialog",
    "ManualImportDialog",
    "PayRunDialog",
    "PaymentPromptDialog",
    "PaymentSelection",
    "SettingsDialog",
    "SetupProtectionDialog",
    "UnlockDialog",
]
