# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""External link constants for the About dialog and Help windows.

Centralised so the outbound URLs are maintainable in one place. Every URL points
to an authoritative government resource or the project's own source repository.
The application never *fetches* these on its own; they are opened in the
operator's system browser via ``QDesktopServices.openUrl`` only when the operator
clicks them (the only outbound action, and it moves no data).
"""

from __future__ import annotations

from typing import NamedTuple

#: Source-repository URL. No git remote is configured in the working tree, so
#: this defaults to the expected GitHub location; edit here if it moves.
REPO_URL = "https://github.com/Sphexi/payette"


class LinkGroup(NamedTuple):
    """A titled set of related external links for display in a dialog."""

    title: str
    links: tuple[tuple[str, str], ...]
    """Ordered ``(label, url)`` pairs."""


#: Canada Revenue Agency payroll resources — the authoritative source for the
#: T4127 formulas, PDOC, RC4120 (T4 guide), and T4 electronic-filing pages.
CRA_LINKS = LinkGroup(
    title="Canada Revenue Agency (CRA)",
    links=(
        (
            "Payroll — overview",
            "https://www.canada.ca/en/revenue-agency/services/tax/businesses/topics/payroll.html",
        ),
        (
            "T4127 — Payroll Deductions Formulas",
            "https://www.canada.ca/en/revenue-agency/services/forms-publications/payroll/t4127-payroll-deductions-formulas.html",
        ),
        (
            "Payroll Deductions Online Calculator (PDOC)",
            "https://www.canada.ca/en/revenue-agency/services/e-services/digital-services-businesses/payroll-deductions-online-calculator.html",
        ),
        (
            "RC4120 — Employers' Guide (Filing the T4 Slip and Summary)",
            "https://www.canada.ca/en/revenue-agency/services/forms-publications/publications/rc4120.html",
        ),
        (
            "Filing information returns electronically (T4) — what to know first",
            "https://www.canada.ca/en/revenue-agency/services/e-services/filing-information-returns-electronically-t4-t5-other-types-returns-overview/filing-information-returns-electronically-t4-t5-other-types-returns-what-you-should-know-before.html",
        ),
    ),
)

#: Revenu Québec resources — source deductions, employer contributions, and the
#: RL-1 slip / Sommaire (Quebec provincial filing).
REVENU_QUEBEC_LINKS = LinkGroup(
    title="Revenu Québec",
    links=(
        (
            "Source Deductions and Employer Contributions",
            "https://www.revenuquebec.ca/en/businesses/source-deductions-and-employer-contributions/",
        ),
        (
            "RL slips (including the RL-1 — Employment and Other Income)",
            "https://www.revenuquebec.ca/en/businesses/rl-slips-and-summaries/rl-slips/",
        ),
        (
            "TP-1015 — Source deduction tables and guide",
            "https://www.revenuquebec.ca/en/businesses/source-deductions-and-employer-contributions/calculating-source-deductions-and-employer-contributions/",
        ),
    ),
)

#: All external link groups shown in the About dialog, in display order.
LINK_GROUPS: tuple[LinkGroup, ...] = (CRA_LINKS, REVENU_QUEBEC_LINKS)
