"""Tests for repo fetch + signature trust of tax configs."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import httpx
import pytest

from payette.db import init_db
from payette.engine import tax_config as tc
from payette.engine.editions import get_edition
from payette.engine.vendor.payroll_calc.data.schema import CraData
from payette.security import config_signing as cs
from payette.services import tax_config_service as svc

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


@pytest.fixture
def keypair() -> tuple[object, object]:
    return cs.generate_keypair()


def _config_bytes(label: str) -> bytes:
    config = tc.assemble_tax_config(CraData(), label=label, effective_start=date(2026, 1, 1))
    return tc.config_to_json(config).encode("utf-8")


def _server(
    config_bytes: bytes | None,
    signature: bytes | None,
) -> httpx.Client:
    """A mock-transport client serving the given config / signature (404 if None)."""

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("tax_config.json.sig"):
            return (
                httpx.Response(200, content=signature)
                if signature is not None
                else httpx.Response(404)
            )
        if path.endswith("tax_config.json"):
            return (
                httpx.Response(200, content=config_bytes)
                if config_bytes is not None
                else httpx.Response(404)
            )
        return httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(handler))


def _sign(priv: object, data: bytes) -> bytes:
    return cs.sign_bytes(priv, data)  # type: ignore[arg-type]


def test_fetch_good_config_is_verified_and_registered(
    db_path: Path, cra_data_dir: Path, keypair: tuple[object, object]
) -> None:
    priv, pub = keypair
    body = _config_bytes("2026-01")
    client = _server(body, _sign(priv, body))

    result = svc.fetch_config_from_repo(
        "2026-01",
        base_url=BASE_URL,
        cra_data_dir=cra_data_dir,
        db_path=db_path,
        client=client,
        public_key=pub,  # type: ignore[arg-type]
    )
    assert result.signature_status == cs.STATUS_VERIFIED
    assert result.label == "2026-01"
    assert get_edition("2026-01", db_path=db_path) is not None
    assert (cra_data_dir / "2026-01" / "tax_config.json").is_file()
    assert (cra_data_dir / "2026-01" / "tax_config.json.sig").is_file()
    assert (
        svc.edition_signature_status_for_label(
            "2026-01",
            cra_data_dir=cra_data_dir,
            public_key=pub,  # type: ignore[arg-type]
        )
        == cs.STATUS_VERIFIED
    )


def test_fetch_tampered_config_is_refused_and_leaves_nothing(
    db_path: Path, cra_data_dir: Path, keypair: tuple[object, object]
) -> None:
    priv, pub = keypair
    body = _config_bytes("2026-01")
    signature = _sign(priv, body)  # signature over the *original* bytes
    client = _server(body + b" ", signature)  # served body is tampered

    with pytest.raises(svc.ConfigVerificationError):
        svc.fetch_config_from_repo(
            "2026-01",
            base_url=BASE_URL,
            cra_data_dir=cra_data_dir,
            db_path=db_path,
            client=client,
            public_key=pub,  # type: ignore[arg-type]
        )
    assert get_edition("2026-01", db_path=db_path) is None
    assert not (cra_data_dir / "2026-01").exists()


def test_fetch_unsigned_config_is_refused(
    db_path: Path, cra_data_dir: Path, keypair: tuple[object, object]
) -> None:
    _priv, pub = keypair
    body = _config_bytes("2026-01")
    client = _server(body, None)  # no signature published (404 on .sig)
    with pytest.raises(svc.ConfigVerificationError):
        svc.fetch_config_from_repo(
            "2026-01",
            base_url=BASE_URL,
            cra_data_dir=cra_data_dir,
            db_path=db_path,
            client=client,
            public_key=pub,  # type: ignore[arg-type]
        )


def test_fetch_missing_config_raises_fetch_error(
    db_path: Path, cra_data_dir: Path, keypair: tuple[object, object]
) -> None:
    _priv, pub = keypair
    client = _server(None, None)  # 404 on the config itself
    with pytest.raises(svc.ConfigFetchError):
        svc.fetch_config_from_repo(
            "2026-01",
            base_url=BASE_URL,
            cra_data_dir=cra_data_dir,
            db_path=db_path,
            client=client,
            public_key=pub,  # type: ignore[arg-type]
        )


def test_fetch_label_mismatch_is_refused(
    db_path: Path, cra_data_dir: Path, keypair: tuple[object, object]
) -> None:
    priv, pub = keypair
    body = _config_bytes("2027-01")  # declares a different label than requested
    client = _server(body, _sign(priv, body))
    with pytest.raises(svc.ConfigImportError):
        svc.fetch_config_from_repo(
            "2026-01",
            base_url=BASE_URL,
            cra_data_dir=cra_data_dir,
            db_path=db_path,
            client=client,
            public_key=pub,  # type: ignore[arg-type]
        )


def test_fetch_without_trusted_key_fails_closed(
    db_path: Path,
    cra_data_dir: Path,
    keypair: tuple[object, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    priv, _pub = keypair
    body = _config_bytes("2026-01")
    client = _server(body, _sign(priv, body))
    # No explicit key, and no bundled key available → refuse.
    monkeypatch.setattr(svc, "load_bundled_public_key", lambda: None)
    with pytest.raises(svc.ConfigVerificationError):
        svc.fetch_config_from_repo(
            "2026-01",
            base_url=BASE_URL,
            cra_data_dir=cra_data_dir,
            db_path=db_path,
            client=client,
        )


def test_fetch_overwrite_protection(
    db_path: Path, cra_data_dir: Path, keypair: tuple[object, object]
) -> None:
    priv, pub = keypair
    body = _config_bytes("2026-01")

    def fetch(allow_replace: bool) -> svc.ImportResult:
        return svc.fetch_config_from_repo(
            "2026-01",
            base_url=BASE_URL,
            cra_data_dir=cra_data_dir,
            db_path=db_path,
            client=_server(body, _sign(priv, body)),
            public_key=pub,  # type: ignore[arg-type]
            allow_replace=allow_replace,
        )

    fetch(allow_replace=False)
    with pytest.raises(svc.ConfigImportError):
        fetch(allow_replace=False)
    replaced = fetch(allow_replace=True)
    assert replaced.replaced is True


def test_import_with_valid_sibling_signature_is_verified(
    db_path: Path, cra_data_dir: Path, tmp_path: Path, keypair: tuple[object, object]
) -> None:
    """A disk import whose sibling .sig verifies is accepted and badged verified."""
    priv, pub = keypair
    config = tc.assemble_tax_config(CraData(), label="2028-01", effective_start=date(2028, 1, 1))
    src = tmp_path / "tax_config.json"
    tc.write_tax_config(config, src)
    cs.signature_path_for(src).write_bytes(_sign(priv, src.read_bytes()))

    result = svc.import_config_file(
        src,
        cra_data_dir=cra_data_dir,
        db_path=db_path,
        public_key=pub,  # type: ignore[arg-type]
    )
    assert result.signature_status == cs.STATUS_VERIFIED
    assert get_edition("2028-01", db_path=db_path) is not None
    assert (cra_data_dir / "2028-01" / "tax_config.json").is_file()
    assert (cra_data_dir / "2028-01" / "tax_config.json.sig").is_file()
    assert (
        svc.edition_signature_status_for_label(
            "2028-01",
            cra_data_dir=cra_data_dir,
            public_key=pub,  # type: ignore[arg-type]
        )
        == cs.STATUS_VERIFIED
    )


def test_import_with_invalid_signature_is_refused_and_leaves_nothing(
    db_path: Path, cra_data_dir: Path, tmp_path: Path, keypair: tuple[object, object]
) -> None:
    """A present-but-invalid .sig is a tamper signal: refuse, no partial state."""
    priv, pub = keypair
    config = tc.assemble_tax_config(CraData(), label="2028-01", effective_start=date(2028, 1, 1))
    src = tmp_path / "tax_config.json"
    tc.write_tax_config(config, src)
    # Signature over *different* bytes than the file — verification must fail.
    cs.signature_path_for(src).write_bytes(_sign(priv, src.read_bytes() + b" "))

    with pytest.raises(svc.ConfigVerificationError):
        svc.import_config_file(
            src,
            cra_data_dir=cra_data_dir,
            db_path=db_path,
            public_key=pub,  # type: ignore[arg-type]
        )
    # Nothing was registered and nothing was left on disk.
    assert get_edition("2028-01", db_path=db_path) is None
    assert not (cra_data_dir / "2028-01").exists()


def test_import_with_signature_but_no_trusted_key_fails_closed(
    db_path: Path,
    cra_data_dir: Path,
    tmp_path: Path,
    keypair: tuple[object, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A .sig that cannot be checked (no trusted key) refuses rather than trusts."""
    priv, _pub = keypair
    config = tc.assemble_tax_config(CraData(), label="2028-01", effective_start=date(2028, 1, 1))
    src = tmp_path / "tax_config.json"
    tc.write_tax_config(config, src)
    cs.signature_path_for(src).write_bytes(_sign(priv, src.read_bytes()))

    monkeypatch.setattr(svc, "load_bundled_public_key", lambda: None)
    with pytest.raises(svc.ConfigVerificationError):
        svc.import_config_file(src, cra_data_dir=cra_data_dir, db_path=db_path)
    assert get_edition("2028-01", db_path=db_path) is None
    assert not (cra_data_dir / "2028-01").exists()


def test_import_without_signature_is_unverified(
    db_path: Path, cra_data_dir: Path, tmp_path: Path
) -> None:
    config = tc.assemble_tax_config(CraData(), label="2029-01", effective_start=date(2029, 1, 1))
    src = tmp_path / "tax_config.json"
    tc.write_tax_config(config, src)
    result = svc.import_config_file(src, cra_data_dir=cra_data_dir, db_path=db_path)
    assert result.signature_status == cs.STATUS_UNVERIFIED
    assert not (cra_data_dir / "2029-01" / "tax_config.json.sig").exists()
