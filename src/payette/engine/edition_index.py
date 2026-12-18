# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The published catalogue of tax-config editions (``configs/index.json``)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date

from payette.engine.editions import EditionError, validate_edition_label

EDITION_INDEX_FILENAME = "index.json"
EDITION_INDEX_SCHEMA_VERSION = 1


class EditionIndexError(ValueError):
    """Raised when an edition index is malformed."""


@dataclass(frozen=True)
class EditionOffer:
    """One edition an operator can install."""

    label: str
    effective_start: date
    description: str


def edition_index_to_json(offers: list[EditionOffer]) -> str:
    """Serialize ``offers`` as the canonical index document, oldest first."""
    ordered = sorted(offers, key=lambda o: (o.effective_start, o.label))
    doc = {
        "schema_version": EDITION_INDEX_SCHEMA_VERSION,
        "editions": [
            {
                "label": o.label,
                "effective_start": o.effective_start.isoformat(),
                "description": o.description,
            }
            for o in ordered
        ],
    }
    return json.dumps(doc, indent=2, ensure_ascii=False) + "\n"


def edition_index_from_json(text: str) -> tuple[EditionOffer, ...]:
    """Parse an index document, oldest edition first.

    Raises:
        EditionIndexError: If the document is not a valid index, a label is not a
            safe path segment, or a label repeats.
    """
    try:
        doc = json.loads(text)
        if doc["schema_version"] != EDITION_INDEX_SCHEMA_VERSION:
            raise EditionIndexError(f"Unsupported edition index schema {doc['schema_version']!r}")
        offers = tuple(
            EditionOffer(
                label=validate_edition_label(str(entry["label"])),
                effective_start=date.fromisoformat(str(entry["effective_start"])),
                description=str(entry["description"]),
            )
            for entry in doc["editions"]
        )
    except EditionIndexError:
        raise
    except (ValueError, KeyError, TypeError, EditionError) as exc:
        raise EditionIndexError(f"Malformed edition index: {exc}") from exc
    labels = [o.label for o in offers]
    if len(labels) != len(set(labels)):
        raise EditionIndexError("Edition index lists a label more than once")
    return tuple(sorted(offers, key=lambda o: (o.effective_start, o.label)))
