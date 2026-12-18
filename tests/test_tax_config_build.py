"""Tests for the producer CLI + PDF proposal scaffold."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import httpx
import pytest
from tools.tax_config_build import build_config as bc
from tools.tax_config_build import pdf_propose

from payette.engine import downloader
from payette.engine import tax_config as tc
from payette.engine.downloader import ManifestEntry
from payette.engine.edition_index import edition_index_from_json
from payette.engine.vendor.payroll_calc.data.schema import CraData
from payette.security import config_signing as cs


# --- fetch_edition_csvs ----------------------------------------------------
def test_fetch_edition_csvs_writes_files_and_checksum(tmp_path: Path) -> None:
    manifest = (
        ManifestEntry(filename="a.csv", url="https://x.test/a.csv"),
        ManifestEntry(filename="b.csv", url="https://x.test/b.csv"),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=f"data:{request.url.path}".encode())

    client = httpx.Client(transport=httpx.MockTransport(handler))
    dest = tmp_path / "csvs"
    checksum = downloader.fetch_edition_csvs(
        dest, manifest=manifest, client=client, sleep=lambda _s: None
    )
    assert (dest / "a.csv").is_file() and (dest / "b.csv").is_file()
    assert isinstance(checksum, str) and len(checksum) == 64


def test_fetch_edition_csvs_empty_manifest(tmp_path: Path) -> None:
    with pytest.raises(downloader.EmptyManifestError):
        downloader.fetch_edition_csvs(tmp_path / "x", manifest=())


# --- CLI: keygen / build / verify ------------------------------------------
def test_keygen_writes_keypair(tmp_path: Path) -> None:
    rc = bc.main(["keygen", "--out-dir", str(tmp_path / "keys")])
    assert rc == 0
    priv = (tmp_path / "keys" / "tax_config_signing_key.pem").read_bytes()
    pub = (tmp_path / "keys" / "tax_config_signing_key.pub").read_bytes()
    # The written pair interoperates.
    private_key = cs.load_private_key_pem(priv)
    public_key = cs.load_public_key_pem(pub)
    data = b"x"
    assert cs.verify_bytes(public_key, data, cs.sign_bytes(private_key, data))


def test_build_gates_on_completeness(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # An empty CraData assembles an incomplete config → build refuses (exit 2).
    monkeypatch.setattr(
        bc,
        "build_edition_config",
        lambda *a, **k: tc.assemble_tax_config(
            CraData(), label="2026-01", effective_start=date(2026, 1, 1)
        ),
    )
    (tmp_path / "csvs").mkdir()
    rc = bc.main(
        [
            "build",
            "--label",
            "2026-01",
            "--effective-start",
            "2026-01-01",
            "--csv-dir",
            str(tmp_path / "csvs"),
            "--out-dir",
            str(tmp_path / "out"),
        ]
    )
    assert rc == 2
    assert not (tmp_path / "out" / "tax_config.json").exists()


def test_build_allow_incomplete_and_sign(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        bc,
        "build_edition_config",
        lambda *a, **k: tc.assemble_tax_config(
            CraData(), label="2026-01", effective_start=date(2026, 1, 1)
        ),
    )
    (tmp_path / "csvs").mkdir()
    # Mint a signing key and sign the (deliberately incomplete) build.
    bc.main(["keygen", "--out-dir", str(tmp_path / "keys")])
    key = tmp_path / "keys" / "tax_config_signing_key.pem"
    out = tmp_path / "out"
    rc = bc.main(
        [
            "build",
            "--label",
            "2026-01",
            "--effective-start",
            "2026-01-01",
            "--csv-dir",
            str(tmp_path / "csvs"),
            "--out-dir",
            str(out),
            "--allow-incomplete",
            "--sign",
            "--key",
            str(key),
        ]
    )
    assert rc == 0
    config_path = out / "tax_config.json"
    sig_path = out / "tax_config.json.sig"
    assert config_path.is_file() and sig_path.is_file()

    # The verify subcommand accepts it against the matching public key.
    pub = tmp_path / "keys" / "tax_config_signing_key.pub"
    assert bc.main(["verify", "--config", str(config_path), "--pubkey", str(pub)]) == 0


def test_build_sign_without_key_errors(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv(bc.SIGNING_KEY_ENV, raising=False)
    monkeypatch.setattr(
        bc,
        "build_edition_config",
        lambda *a, **k: tc.assemble_tax_config(
            CraData(), label="2026-01", effective_start=date(2026, 1, 1)
        ),
    )
    (tmp_path / "csvs").mkdir()
    rc = bc.main(
        [
            "build",
            "--label",
            "2026-01",
            "--effective-start",
            "2026-01-01",
            "--csv-dir",
            str(tmp_path / "csvs"),
            "--out-dir",
            str(tmp_path / "out"),
            "--allow-incomplete",
            "--sign",
        ]
    )
    assert rc == 2  # BuildError: --sign needs a key


def test_verify_detects_invalid_signature(tmp_path: Path) -> None:
    config = tc.assemble_tax_config(CraData(), label="2026-01", effective_start=date(2026, 1, 1))
    config_path = tmp_path / "tax_config.json"
    tc.write_tax_config(config, config_path)
    priv, _pub = cs.generate_keypair()
    _other_priv, other_pub_key = cs.generate_keypair()
    # Sign with one key…
    cs.signature_path_for(config_path).write_bytes(cs.sign_bytes(priv, config_path.read_bytes()))
    # …verify against a different key → INVALID → exit 1.
    other_pub = tmp_path / "other.pub"
    other_pub.write_bytes(cs.public_key_to_pem(other_pub_key))
    assert bc.main(["verify", "--config", str(config_path), "--pubkey", str(other_pub)]) == 1


# --- PDF proposal scaffold ---------------------------------------------------
def test_propose_from_text_finds_and_never_trusts() -> None:
    from decimal import Decimal

    text = (
        "The federal basic personal amount (BPAF) has a maximum of $16,452 and a "
        "minimum of $14,829. The employer's EI premium is the employee EI premium "
        "multiplied by 1.4. The Quebec federal abatement is 16.5 % of basic federal tax."
    )
    proposals = pdf_propose.propose_from_text(text)
    by_key = {p.key: p for p in proposals}
    assert by_key["formula_constants.bpaf.max"].value == Decimal("16452")
    assert by_key["formula_constants.bpaf.min"].value == Decimal("14829")
    assert by_key["formula_constants.employer_ei_multiplier"].value == Decimal("1.4")
    assert by_key["quebec.federal_abatement"].value == Decimal("16.5")
    # A proposal is NEVER auto-trusted.
    assert all(p.trusted is False for p in proposals)


def test_propose_from_empty_text_returns_nothing() -> None:
    assert pdf_propose.propose_from_text("nothing relevant here") == []


def test_propose_from_pdf_round_trip(tmp_path: Path) -> None:
    reportlab_canvas = pytest.importorskip("reportlab.pdfgen.canvas")
    pdf_path = tmp_path / "sample.pdf"
    c = reportlab_canvas.Canvas(str(pdf_path))
    c.drawString(72, 720, "basic personal amount maximum of $16,452 for the year")
    c.save()
    proposals = pdf_propose.propose_from_pdf(pdf_path)
    keys = {p.key for p in proposals}
    assert "formula_constants.bpaf.max" in keys


# --- residue refresh / diff --------------------------------------------------
def _sample_config() -> object:
    return tc.assemble_tax_config(CraData(), label="2026-01", effective_start=date(2026, 1, 1))


def test_flatten_residue_covers_scalar_leaves() -> None:
    flat = pdf_propose.flatten_residue(_sample_config())
    assert "formula_constants.bpaf.max" in flat
    assert "formula_constants.employer_ei_multiplier" in flat
    assert "quebec.federal_abatement" in flat
    # Tiered lists are not scalar leaves.
    assert not any(k.startswith("formula_constants.ontario_health_premium_tiers") for k in flat)
    assert "quebec.brackets" not in flat


def test_diff_against_config_categorises() -> None:
    from decimal import Decimal

    config = _sample_config()
    flat = pdf_propose.flatten_residue(config)
    props = [
        pdf_propose.ProposedConstant(
            "formula_constants.bpaf.max", flat["formula_constants.bpaf.max"], "s", "l"
        ),
        pdf_propose.ProposedConstant(
            "formula_constants.employer_ei_multiplier", Decimal("1.5"), "s", "l"
        ),
        pdf_propose.ProposedConstant("formula_constants.brand_new", Decimal("9"), "s", "l"),
    ]
    by_key = {e.key: e for e in pdf_propose.diff_against_config(props, config)}
    assert by_key["formula_constants.bpaf.max"].status == "confirmed"
    assert by_key["formula_constants.employer_ei_multiplier"].status == "changed"
    assert by_key["formula_constants.brand_new"].status == "proposed-new"
    # A residue key the parser did not find is flagged for manual verification.
    assert by_key["formula_constants.alberta_k5p.rate"].status == "unmatched-current"


def test_refresh_command_is_review_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    config_path = tmp_path / "tax_config.json"
    tc.write_tax_config(_sample_config(), config_path)
    pdf = tmp_path / "src.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    monkeypatch.setattr(pdf_propose, "propose_from_pdf", lambda _p: [])
    rc = bc.main(["refresh", "--pdf", str(pdf), "--config", str(config_path)])
    assert rc == 0  # review-only, always succeeds; writes nothing


# --- validate (PDOC trust gate) wiring -------------------------------------
def test_validate_passes_when_no_mismatches(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from tools.pdoc_validate import pdoc_harness

    monkeypatch.setattr(pdoc_harness, "run", lambda cases, data_dir, browser: 0)
    (tmp_path / "2026-01").mkdir()
    rc = bc.main(["validate", "--edition-dir", str(tmp_path / "2026-01")])
    assert rc == 0


def test_validate_fails_on_mismatch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from tools.pdoc_validate import pdoc_harness

    monkeypatch.setattr(pdoc_harness, "run", lambda cases, data_dir, browser: 3)
    (tmp_path / "2026-01").mkdir()
    rc = bc.main(["validate", "--edition-dir", str(tmp_path / "2026-01")])
    assert rc == 1  # gate failed


def test_validate_missing_edition_dir_errors(tmp_path: Path) -> None:
    rc = bc.main(["validate", "--edition-dir", str(tmp_path / "nope")])
    assert rc == 2  # BuildError


def test_index_lists_every_hosted_config_and_signs_it(tmp_path: Path) -> None:
    priv, pub = cs.generate_keypair()
    edition_dir = tmp_path / "2026-01"
    edition_dir.mkdir()
    config_path = edition_dir / tc.TAX_CONFIG_FILENAME
    tc.write_tax_config(
        tc.assemble_tax_config(CraData(), label="2026-01", effective_start=date(2026, 1, 1)),
        config_path,
    )
    cs.signature_path_for(config_path).write_bytes(cs.sign_bytes(priv, config_path.read_bytes()))

    index_path = bc.write_edition_index(tmp_path, cs.private_key_to_pem(priv))

    offers = edition_index_from_json(index_path.read_text(encoding="utf-8"))
    assert [o.label for o in offers] == ["2026-01"]
    assert cs.verify_detached(
        index_path.read_bytes(), cs.signature_path_for(index_path).read_bytes(), public_key=pub
    )


def test_signed_index_refuses_a_config_without_a_valid_signature(tmp_path: Path) -> None:
    priv, _ = cs.generate_keypair()
    edition_dir = tmp_path / "2026-01"
    edition_dir.mkdir()
    tc.write_tax_config(
        tc.assemble_tax_config(CraData(), label="2026-01", effective_start=date(2026, 1, 1)),
        edition_dir / tc.TAX_CONFIG_FILENAME,
    )

    with pytest.raises(bc.BuildError, match="no valid signature"):
        bc.write_edition_index(tmp_path, cs.private_key_to_pem(priv))


def test_build_refuses_a_label_with_no_bundled_residue(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    args = bc.build_parser().parse_args(
        ["build", "--label", "2099-01", "--effective-start", "2099-01-01", "--csv-dir", "."]
    )
    monkeypatch.setattr(bc, "_obtain_csv_dir", lambda *_a: (tmp_path, None))
    monkeypatch.setattr(
        bc,
        "build_edition_config",
        lambda _dir, **k: tc.assemble_tax_config(
            CraData(), label=k["label"], effective_start=k["effective_start"]
        ),
    )

    with pytest.raises(bc.BuildError, match="2099-01"):
        bc.build_config(args, tmp_path)
