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


# --- CLI: build / index / build-missing -------------------------------------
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


def test_build_allow_incomplete_writes_the_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        bc,
        "build_edition_config",
        lambda *a, **k: tc.assemble_tax_config(
            CraData(), label="2026-01", effective_start=date(2026, 1, 1)
        ),
    )
    (tmp_path / "csvs").mkdir()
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
        ]
    )
    assert rc == 0
    assert (out / "tax_config.json").is_file()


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


def _write_config(configs_dir: Path, label: str) -> None:
    edition_dir = configs_dir / label
    edition_dir.mkdir(parents=True)
    year, month = label.split("-")
    tc.write_tax_config(
        tc.assemble_tax_config(
            CraData(), label=label, effective_start=date(int(year), int(month), 1)
        ),
        edition_dir / tc.TAX_CONFIG_FILENAME,
    )


def test_index_lists_every_hosted_config(tmp_path: Path) -> None:
    _write_config(tmp_path, "2026-01")

    index_path = bc.write_edition_index(tmp_path)

    offers = edition_index_from_json(index_path.read_text(encoding="utf-8"))
    assert [o.label for o in offers] == ["2026-01"]


def test_build_missing_builds_only_unpublished_editions_and_indexes_all(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    configs = tmp_path / "configs"
    _write_config(configs, "2026-01")
    monkeypatch.setattr(bc, "residue_labels", lambda: ("2026-01", "2027-01"))
    monkeypatch.setattr(
        bc,
        "build_config",
        lambda args, _workdir: _write_config(Path(args.out_dir).parent, args.label),
    )

    built = bc.build_missing(configs, tmp_path / "work")

    index = edition_index_from_json((configs / "index.json").read_text(encoding="utf-8"))
    assert built == ["2027-01"]
    assert [o.label for o in index] == ["2026-01", "2027-01"]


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
