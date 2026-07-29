"""Proposal-only PDF-constant parser for the tax-config residue.

DEV / CI ONLY — the stretch phase of the downloadable annual tax-config. The CRA
and Revenu Québec publish the ~handful of formula constants that are **not** in the
21 machine-readable CSVs (BPAF, Ontario Health Premium, the Quebec parameters, …)
only in T4127 / TP-1015 **PDF prose**. Today those are transcribed by hand into
``engine/tax_config.py`` (``_build_formula_constants`` / ``_build_quebec_params``).

This module is a **proposal-only** aid: it extracts a PDF's text and runs a small
table of labelled regexes to *suggest* values for a maintainer to review. It is
deliberately conservative and **never trusted automatically** — a
:class:`ProposedConstant` is always ``trusted=False`` and this module never writes a
config. A maintainer reads the proposals, checks each against the source PDF, and
edits ``_build_formula_constants`` / ``_build_quebec_params`` by hand; the same
PDOC/WebRAS penny-for-penny gate then validates the resulting config.

PDF layouts are fragile, so the pattern table is intentionally tiny and only covers
a few high-signal, stably-worded constants; misses are expected and harmless (the
maintainer still transcribes the rest by hand). This scaffold exists to establish
the human-in-the-loop shape, not to fully automate transcription.
"""

from __future__ import annotations

import re
from contextlib import suppress
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path


@dataclass(frozen=True, slots=True)
class ProposedConstant:
    """A *suggested* residue value parsed from PDF prose — never auto-trusted.

    Attributes:
        key: The dotted config key the value would map to (e.g.
            ``"formula_constants.bpaf.max"``).
        value: The parsed :class:`~decimal.Decimal` value.
        source_snippet: The exact matched text, kept as provenance for review.
        pattern_label: A short label for the pattern that matched.
        trusted: Always ``False`` — a proposal is reviewed by a human before use.
    """

    key: str
    value: Decimal
    source_snippet: str
    pattern_label: str
    trusted: bool = False


# Each pattern captures a numeric in a named ``value`` group. Kept small and
# high-signal on purpose; the labels double as documentation of what to eyeball.
_PROPOSAL_PATTERNS: tuple[tuple[str, str, str], ...] = (
    (
        "formula_constants.bpaf.max",
        "BPAF maximum",
        r"basic\s+personal\s+amount.{0,40}?maximum.{0,20}?\$?\s*(?P<value>[\d,]+(?:\.\d+)?)",
    ),
    (
        "formula_constants.bpaf.min",
        "BPAF minimum",
        r"basic\s+personal\s+amount.{0,40}?minimum.{0,20}?\$?\s*(?P<value>[\d,]+(?:\.\d+)?)",
    ),
    (
        "formula_constants.employer_ei_multiplier",
        "employer EI multiplier",
        r"employer.{0,30}?EI.{0,30}?(?P<value>1\.4)\b",
    ),
    (
        "quebec.federal_abatement",
        "Quebec federal abatement",
        r"(?:Quebec|Québec).{0,40}?abatement.{0,20}?(?P<value>16\.5)\s*%",
    ),
)


def _to_decimal(raw: str) -> Decimal | None:
    """Parse a matched numeric (``$16,452`` / ``1.4`` / ``16.5``) to a Decimal."""
    cleaned = raw.replace(",", "").replace("$", "").strip()
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return None


def propose_from_text(text: str) -> list[ProposedConstant]:
    """Return the residue proposals found in ``text`` (each ``trusted=False``)."""
    proposals: list[ProposedConstant] = []
    for key, label, pattern in _PROPOSAL_PATTERNS:
        match = re.search(pattern, text, flags=re.IGNORECASE | re.DOTALL)
        if match is None:
            continue
        value = _to_decimal(match.group("value"))
        if value is None:
            continue
        snippet = " ".join(match.group(0).split())
        proposals.append(
            ProposedConstant(key=key, value=value, source_snippet=snippet, pattern_label=label)
        )
    return proposals


def extract_text(pdf_path: Path) -> str:
    """Extract all text from a PDF (via ``pypdf``) as one string."""
    from pypdf import PdfReader

    reader = PdfReader(str(pdf_path))
    return "\n".join(page.extract_text() or "" for page in reader.pages)


def propose_from_pdf(pdf_path: Path) -> list[ProposedConstant]:
    """Extract ``pdf_path``'s text and return residue proposals (never trusted)."""
    return propose_from_text(extract_text(pdf_path))


# ---------------------------------------------------------------------------
# Refresh / diff: compare PDF proposals against the current config residue so the
# annual manual step collapses to "review a small diff", not "transcribe from
# scratch". The diff degrades gracefully — a value the parser cannot find lands in
# ``unmatched-current`` (verify by hand), so a partial parser is still useful.
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class ResidueDiffEntry:
    """One key's comparison between a PDF proposal and the current config value.

    Attributes:
        key: The dotted residue key (e.g. ``"formula_constants.bpaf.max"``).
        proposed: The PDF-proposed value, or ``None`` if the parser found none.
        current: The current config value, or ``None`` if the config lacks it.
        status: ``"confirmed"`` (proposal == current), ``"changed"`` (differ),
            ``"unmatched-current"`` (config has it, the parser did not — verify by
            hand), or ``"proposed-new"`` (parser found a key not in the config).
    """

    key: str
    proposed: Decimal | None
    current: Decimal | None
    status: str


def flatten_residue(config: object) -> dict[str, Decimal]:
    """Return a flat ``{dotted-key: Decimal}`` of a config's scalar residue leaves.

    Walks ``formula_constants`` and ``quebec``; a ``{"value": ...}`` cited leaf
    becomes one entry keyed by its dotted path (e.g.
    ``formula_constants.bc_tax_reduction.low``). Tiered *lists* (Ontario Health
    Premium tiers, Quebec brackets) are skipped — the proposer does not propose
    those. ``config`` is any object exposing ``formula_constants`` / ``quebec``
    mappings (a :class:`payette.engine.tax_config.TaxConfig`).
    """
    out: dict[str, Decimal] = {}

    def walk(node: object, prefix: str) -> None:
        if isinstance(node, dict):
            if "value" in node:
                with suppress(InvalidOperation):
                    out[prefix] = Decimal(str(node["value"]))
                return
            for name, child in node.items():
                if name == "cite":
                    continue
                walk(child, f"{prefix}.{name}" if prefix else str(name))
        # lists / scalars are ignored (not scalar cited leaves)

    walk(getattr(config, "formula_constants", {}), "formula_constants")
    walk(getattr(config, "quebec", {}), "quebec")
    return out


def diff_against_config(
    proposals: list[ProposedConstant], config: object
) -> list[ResidueDiffEntry]:
    """Categorise PDF proposals against the current config's scalar residue."""
    current = flatten_residue(config)
    proposed = {p.key: p.value for p in proposals}
    entries: list[ResidueDiffEntry] = []

    for key, cur in sorted(current.items()):
        if key in proposed:
            status = "confirmed" if proposed[key] == cur else "changed"
            entries.append(ResidueDiffEntry(key, proposed[key], cur, status))
        else:
            entries.append(ResidueDiffEntry(key, None, cur, "unmatched-current"))
    for key, prop in sorted(proposed.items()):
        if key not in current:
            entries.append(ResidueDiffEntry(key, prop, None, "proposed-new"))
    return entries
