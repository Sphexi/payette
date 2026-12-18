"""Offline tests for the CRA CSV download manifest.

Assert the manifest's shape and invariants without hitting the network — the live
validation against canada.ca is recorded in
``documentation/engine-validation.md``; ``tests/test_downloader.py`` covers the
download mechanism with a mock transport.
"""

from __future__ import annotations

from urllib.parse import urlparse

import pytest

from payette.engine.downloader import DownloaderError, manifest_for_label

_JAN_2026 = manifest_for_label("2026-01")


def test_manifest_covers_13_claim_codes_and_8_rate_files() -> None:
    names = [e.filename for e in _JAN_2026]

    claim_codes = [n for n in names if n.startswith("cc-")]
    rates = [n for n in names if not n.startswith("cc-")]

    assert len(claim_codes) == 13
    assert len(rates) == 8
    # CRA's non-standard jurisdiction codes must be present (fidelity to the source data).
    assert "cc-nv-01-26e.csv" in claim_codes  # Nunavut, not 'nu'
    assert "cc-pei-01-26e.csv" in claim_codes  # PEI, not 'pe'
    assert "cc-fd-01-26e.csv" in claim_codes  # Federal


def test_manifest_filenames_are_unique_and_bare() -> None:
    names = [e.filename for e in _JAN_2026]

    assert len(set(names)) == len(names)
    assert not [n for n in names if "/" in n or "\\" in n or ".." in n]


def test_manifest_urls_are_https_canada_ca() -> None:
    parsed = [urlparse(e.url) for e in _JAN_2026]

    assert {p.scheme for p in parsed} == {"https"}
    assert {p.netloc for p in parsed} == {"www.canada.ca"}
    assert all(e.url.endswith(e.filename) for e in _JAN_2026)


@pytest.mark.parametrize(
    ("label", "suffix"), [("2026-01", "-01-26e.csv"), ("2027-01", "-01-27e.csv")]
)
def test_manifest_for_a_january_label_uses_the_january_files_of_its_year(
    label: str, suffix: str
) -> None:
    manifest = manifest_for_label(label)

    assert len(manifest) == 21
    assert all("/t4127-jan/" in e.url and e.filename.endswith(suffix) for e in manifest)


def test_manifest_for_july_2026_maps_the_reissued_tables_onto_loader_names() -> None:
    urls = {e.filename: e.url for e in manifest_for_label("2026-07")}

    assert len(urls) == 21
    assert urls["rtsncmtrshldcnstnt-07-26e.csv"].endswith(
        "/t4127-jul/rates-income-thresholds-constants-26e.csv"
    )
    assert urls["thrrtsmnts-07-26e.csv"].endswith("/t4127-jul/other-rates-amounts-26e.csv")
    assert urls["cc-bc-07-26e.csv"].endswith("/t4127-jul/cc-bc-07-26e.csv")
    assert urls["ei-01-26e.csv"].endswith("/t4127-jan/ei-01-26e.csv")
    assert "cc-bc-01-26e.csv" not in urls


def test_manifest_for_an_unlisted_july_edition_is_refused() -> None:
    with pytest.raises(DownloaderError, match="2027-07"):
        manifest_for_label("2027-07")


@pytest.mark.parametrize("label", ["2026-04", "2026-01-custom", "26-01", "abcd-01"])
def test_manifest_for_label_refuses_non_cra_labels(label: str) -> None:
    with pytest.raises(DownloaderError):
        manifest_for_label(label)
