"""Config-key ↔ ``tax-items-reference.md`` lockstep.

The consolidated tax-config carries a bounded set of PDF-transcribed residue keys
(:data:`payette.engine.tax_config.CONFIG_KEY_INVENTORY`). Every such key must:

* appear, verbatim and backticked, in ``documentation/tax-items-reference.md`` (a
  hosted key can never exist without being documented and cited);
* cover every residue value the engine actually *consumes* (so the engine cannot
  read a residue that is not inventoried and documented);
* actually resolve in a freshly-assembled config (so the inventory cannot list a
  key the config does not produce).

These tests fail on any of those drifts, forcing the code and the doc to move
together.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from payette.engine.tax_config import (
    _REQUIRED_QUEBEC_RESIDUE,
    _REQUIRED_RESIDUE,
    CONFIG_KEY_INVENTORY,
    PROVENANCE_ONLY_CONFIG_KEYS,
    assemble_tax_config,
    load_residue,
    residue_labels,
)
from payette.engine.vendor.payroll_calc.data.schema import CraData

_DOC_PATH = Path(__file__).resolve().parents[1] / "documentation" / "tax-items-reference.md"


def _doc_text() -> str:
    return _DOC_PATH.read_text(encoding="utf-8")


def _consumed_residue_keys() -> set[str]:
    """The dotted residue keys the engine consumes (derived from the required sets)."""
    keys: set[str] = {"formula_constants.ontario_health_premium_tiers"}
    for path, _label in _REQUIRED_RESIDUE:
        keys.add(f"formula_constants.{path[0]}")
    keys.add("quebec.brackets")
    for name in _REQUIRED_QUEBEC_RESIDUE:
        keys.add(f"quebec.{name}")
    return keys


def test_inventory_has_no_duplicates() -> None:
    assert len(CONFIG_KEY_INVENTORY) == len(set(CONFIG_KEY_INVENTORY))


def test_every_inventory_key_is_documented() -> None:
    """Direction A: each config key appears backticked in the reference doc."""
    doc = _doc_text()
    missing = [key for key in CONFIG_KEY_INVENTORY if f"`{key}`" not in doc]
    assert not missing, (
        "config keys missing from documentation/tax-items-reference.md (add them "
        f"to the lockstep table): {missing}"
    )


def test_every_consumed_residue_is_inventoried() -> None:
    """Direction B: each residue the engine reads maps to an inventory key."""
    inventory = set(CONFIG_KEY_INVENTORY)
    not_inventoried = sorted(_consumed_residue_keys() - inventory)
    assert not not_inventoried, (
        "the engine consumes residue keys that are not in CONFIG_KEY_INVENTORY "
        f"(and therefore undocumented): {not_inventoried}"
    )


def test_provenance_only_keys_are_not_consumed() -> None:
    """The provenance-only keys are genuinely not among the consumed residue."""
    consumed = _consumed_residue_keys()
    assert PROVENANCE_ONLY_CONFIG_KEYS.isdisjoint(consumed)
    # …and they are part of the inventory.
    assert set(CONFIG_KEY_INVENTORY) >= PROVENANCE_ONLY_CONFIG_KEYS


def test_every_inventory_key_resolves_in_a_config() -> None:
    """Direction C: every inventory key exists in a freshly-assembled config."""
    config = assemble_tax_config(CraData(), label="2026-01", effective_start=date(2026, 1, 1))
    sections = {"formula_constants": config.formula_constants, "quebec": config.quebec}
    unresolved: list[str] = []
    for key in CONFIG_KEY_INVENTORY:
        section_name, _, leaf = key.partition(".")
        section = sections.get(section_name)
        if section is None or leaf not in section:
            unresolved.append(key)
    assert not unresolved, (
        f"CONFIG_KEY_INVENTORY lists keys a freshly-assembled config does not produce: {unresolved}"
    )


@pytest.mark.parametrize("label", residue_labels())
def test_every_bundled_residue_carries_every_inventory_key(label: str) -> None:
    """Each edition's residue file supplies every inventoried key, cited."""
    residue = load_residue(label)
    sections = {"formula_constants": residue.formula_constants, "quebec": residue.quebec}

    unresolved = [
        key
        for key in CONFIG_KEY_INVENTORY
        if key.partition(".")[2] not in sections.get(key.partition(".")[0], {})
    ]

    assert not unresolved, f"residue {label} is missing inventory keys: {unresolved}"
