"""Offline tests for the CRA CSV download manifest.

Assert the manifest's shape and invariants without hitting the network — the live
validation against canada.ca is recorded in
``documentation/engine-validation.md``; ``tests/test_downloader.py`` covers the
download mechanism with a mock transport.
"""

from __future__ import annotations

from urllib.parse import urlparse

from payette.engine.downloader import (
    CRA_CSV_MANIFEST,
    MANIFEST_POPULATED,
    _build_t4127_manifest,
)


def test_manifest_is_populated() -> None:
    assert MANIFEST_POPULATED is True
    assert bool(CRA_CSV_MANIFEST) is True


def test_manifest_has_21_entries() -> None:
    assert len(CRA_CSV_MANIFEST) == 21


def test_manifest_covers_13_claim_codes_and_8_rate_files() -> None:
    names = [e.filename for e in CRA_CSV_MANIFEST]
    claim_codes = [n for n in names if n.startswith("cc-")]
    rates = [n for n in names if not n.startswith("cc-")]
    assert len(claim_codes) == 13
    assert len(rates) == 8
    # CRA's non-standard jurisdiction codes must be present (fidelity to the source data).
    assert "cc-nv-01-26e.csv" in claim_codes  # Nunavut, not 'nu'
    assert "cc-pei-01-26e.csv" in claim_codes  # PEI, not 'pe'
    assert "cc-fd-01-26e.csv" in claim_codes  # Federal


def test_manifest_filenames_are_unique_and_bare() -> None:
    names = [e.filename for e in CRA_CSV_MANIFEST]
    assert len(set(names)) == len(names)
    for name in names:
        assert "/" not in name and "\\" not in name and ".." not in name


def test_manifest_urls_are_https_canada_ca() -> None:
    for entry in CRA_CSV_MANIFEST:
        parsed = urlparse(entry.url)
        assert parsed.scheme == "https"
        assert parsed.netloc == "www.canada.ca"
        assert entry.url.endswith(entry.filename)


def test_manifest_builder_is_year_parameterised() -> None:
    """The builder produces the same 21-file shape for a different two-digit year."""
    m27 = _build_t4127_manifest("27")
    assert len(m27) == 21
    assert all(e.filename.endswith("-27e.csv") for e in m27)
    assert m27[0].filename == "cc-fd-01-27e.csv"
