"""Tests for the repo fetch of tax configs and the edition catalogue."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import httpx
import pytest

from payette.db import init_db
from payette.engine import tax_config as tc
from payette.engine.edition_index import EditionOffer, edition_index_to_json
from payette.engine.editions import get_edition
from payette.engine.tax_config import load_residue
from payette.engine.vendor.payroll_calc.data.schema import CraData
from payette.services import tax_config_service as svc

_RESIDUE_2026_01 = load_residue("2026-01")

BASE_URL = "https://example.test/configs"


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "vault.db"
    init_db(path)
    return path


@pytest.fixture
def cra_data_dir(tmp_path: Path) -> Path:
    root = tmp_path / "cra_data"
    root.mkdir()
    return root


def _config_bytes(label: str) -> bytes:
    config = tc.assemble_tax_config(
        CraData(), residue=_RESIDUE_2026_01, label=label, effective_start=date(2026, 1, 1)
    )
    return tc.config_to_json(config).encode("utf-8")


def _server(config_bytes: bytes | None) -> httpx.Client:
    """A mock-transport client serving the given config (404 if None)."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("tax_config.json") and config_bytes is not None:
            return httpx.Response(200, content=config_bytes)
        return httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(handler))


def _fetch(
    label: str, client: httpx.Client, db_path: Path, cra_data_dir: Path, **kwargs: bool
) -> svc.ImportResult:
    return svc.fetch_config_from_repo(
        label,
        base_url=BASE_URL,
        cra_data_dir=cra_data_dir,
        db_path=db_path,
        client=client,
        **kwargs,
    )


def test_fetch_good_config_is_registered(db_path: Path, cra_data_dir: Path) -> None:
    client = _server(_config_bytes("2026-01"))

    result = _fetch("2026-01", client, db_path, cra_data_dir)

    assert result.label == "2026-01"
    assert get_edition("2026-01", db_path=db_path) is not None
    assert (cra_data_dir / "2026-01" / "tax_config.json").is_file()


def test_fetch_missing_config_raises_fetch_error(db_path: Path, cra_data_dir: Path) -> None:
    client = _server(None)

    with pytest.raises(svc.ConfigFetchError):
        _fetch("2026-01", client, db_path, cra_data_dir)


def test_fetch_malformed_config_is_refused_and_leaves_nothing(
    db_path: Path, cra_data_dir: Path
) -> None:
    client = _server(b"{not json")

    with pytest.raises(svc.ConfigImportError):
        _fetch("2026-01", client, db_path, cra_data_dir)

    assert get_edition("2026-01", db_path=db_path) is None
    assert not (cra_data_dir / "2026-01").exists()


def test_fetch_label_mismatch_is_refused(db_path: Path, cra_data_dir: Path) -> None:
    client = _server(_config_bytes("2027-01"))

    with pytest.raises(svc.ConfigImportError):
        _fetch("2026-01", client, db_path, cra_data_dir)


def test_fetch_overwrite_requires_allow_replace(db_path: Path, cra_data_dir: Path) -> None:
    client = _server(_config_bytes("2026-01"))
    _fetch("2026-01", client, db_path, cra_data_dir)

    with pytest.raises(svc.ConfigImportError):
        _fetch("2026-01", client, db_path, cra_data_dir)
    replaced = _fetch("2026-01", client, db_path, cra_data_dir, allow_replace=True)

    assert replaced.replaced is True


def test_import_from_disk_registers_and_removes_stale_signature(
    db_path: Path, cra_data_dir: Path, tmp_path: Path
) -> None:
    config = tc.assemble_tax_config(
        CraData(), residue=_RESIDUE_2026_01, label="2029-01", effective_start=date(2029, 1, 1)
    )
    src = tmp_path / "tax_config.json"
    tc.write_tax_config(config, src)
    stale = cra_data_dir / "2029-01" / "tax_config.json.sig"
    stale.parent.mkdir()
    stale.write_bytes(b"old")

    result = svc.import_config_file(
        src, cra_data_dir=cra_data_dir, db_path=db_path, allow_replace=True
    )

    assert result.label == "2029-01"
    assert get_edition("2029-01", db_path=db_path) is not None
    assert not stale.exists()


# ── Published edition catalogue (configs/index.json) ────────────────────────
_INDEX_OFFERS = [
    EditionOffer("2027-01", date(2027, 1, 1), "January 2027"),
    EditionOffer("2026-01", date(2026, 1, 1), "January 2026"),
]


def _index_server(index: bytes | None) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=index) if index is not None else httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_fetch_edition_index_returns_entries_oldest_first() -> None:
    client = _index_server(edition_index_to_json(_INDEX_OFFERS).encode("utf-8"))

    offers = svc.fetch_edition_index(base_url=BASE_URL, client=client)

    assert [o.label for o in offers] == ["2026-01", "2027-01"]


def test_fetch_edition_index_missing_raises_fetch_error() -> None:
    client = _index_server(None)

    with pytest.raises(svc.ConfigFetchError):
        svc.fetch_edition_index(base_url=BASE_URL, client=client)


def test_fetch_edition_index_refuses_a_catalogue_with_an_unsafe_label() -> None:
    client = _index_server(
        b'{"schema_version": 1, "editions": [{"label": "../x", '
        b'"effective_start": "2026-01-01", "description": "x"}]}'
    )

    with pytest.raises(svc.ConfigImportError):
        svc.fetch_edition_index(base_url=BASE_URL, client=client)
