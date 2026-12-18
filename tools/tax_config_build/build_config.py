"""Build a per-edition ``tax_config.json`` and the published edition index.

DEV / CI ONLY — the producer side of the downloadable annual tax-config. The
shipped ``payette.exe`` never imports this module; it only *consumes* the config
this tool emits. The ``build-tax-config`` GitHub Action drives it.

Usage::

    # Build every edition whose residue ships but which has no configs/<label>/ yet,
    # then regenerate configs/index.json (what the Action runs on push).
    python -m tools.tax_config_build.build_config build-missing --configs-dir configs

    # Build one edition from a directory of already-downloaded CRA CSVs…
    python -m tools.tax_config_build.build_config build \
        --label 2026-01 --effective-start 2026-01-01 \
        --csv-dir path/to/csvs --out-dir configs/2026-01

    # …or fetch its CSVs from canada.ca first.
    python -m tools.tax_config_build.build_config build \
        --label 2026-07 --effective-start 2026-07-01 --download --out-dir configs/2026-07

The build **fails closed**: if the assembled config is missing any data a pay run
needs (:func:`payette.engine.tax_config.validate_config_completeness`) the command
exits non-zero and writes nothing, unless ``--allow-incomplete`` is given.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from datetime import date
from pathlib import Path

from payette.engine.downloader import (
    DownloaderError,
    combined_checksum_for_dir,
    fetch_edition_csvs,
    manifest_for_label,
)
from payette.engine.edition_index import (
    EDITION_INDEX_FILENAME,
    EditionOffer,
    edition_index_to_json,
)
from payette.engine.tax_config import (
    TAX_CONFIG_FILENAME,
    ResidueUnavailableError,
    TaxConfig,
    build_edition_config,
    load_residue,
    load_tax_config,
    residue_labels,
    validate_config_completeness,
    write_tax_config,
)


class BuildError(Exception):
    """A producer-side build failure (mapped to a non-zero exit)."""


def _obtain_csv_dir(args: argparse.Namespace, workdir: Path) -> tuple[Path, str | None]:
    """Return ``(csv_dir, checksum)`` for the build, fetching CSVs when requested."""
    if args.csv_dir:
        csv_dir = Path(args.csv_dir)
        if not csv_dir.is_dir():
            raise BuildError(f"--csv-dir not found: {csv_dir}")
        # Record the same combined checksum the live downloader would, so a config
        # built from an already-downloaded directory carries real provenance.
        return csv_dir, combined_checksum_for_dir(csv_dir)
    if args.download:
        try:
            manifest = manifest_for_label(args.label)
        except DownloaderError as exc:
            raise BuildError(str(exc)) from exc
        csv_dir = workdir / "csvs"
        print(f"Fetching {len(manifest)} CRA CSVs for {args.label}…")
        checksum = fetch_edition_csvs(csv_dir, manifest=manifest)
        return csv_dir, checksum
    raise BuildError("Provide either --csv-dir <dir> or --download.")


def build_config(args: argparse.Namespace, workdir: Path) -> tuple[TaxConfig, Path]:
    """Assemble, gate, and write the edition config.

    Returns ``(config, config_path)``. Raises :class:`BuildError` on any gate
    failure so nothing is left written.
    """
    effective_start = date.fromisoformat(args.effective_start)
    csv_dir, checksum = _obtain_csv_dir(args, workdir)

    try:
        config = build_edition_config(
            csv_dir,
            label=args.label,
            effective_start=effective_start,
            source_edition=args.source_edition or "",
            csv_source_checksum=checksum,
            builder="gh-action",
        )
    except ResidueUnavailableError as exc:
        raise BuildError(
            f"{exc}. Add src/payette/assets/residue/{args.label}.json (transcribed from "
            "the edition's T4127 and TP-1015.F-V) before building."
        ) from exc

    problems = validate_config_completeness(config)
    if problems and not args.allow_incomplete:
        listed = "\n  - ".join(problems)
        raise BuildError(
            f"Config for {args.label} is incomplete ({len(problems)} problem(s)); "
            f"refusing to publish an unusable config:\n  - {listed}\n"
            f"(re-run with --allow-incomplete only for a deliberate partial build.)"
        )
    if problems:
        print(f"WARNING: writing an incomplete config ({len(problems)} problem(s)).")

    out_dir = Path(args.out_dir) if args.out_dir else Path("configs") / args.label
    out_dir.mkdir(parents=True, exist_ok=True)
    config_path = out_dir / TAX_CONFIG_FILENAME
    write_tax_config(config, config_path)
    print(f"Wrote config -> {config_path}")

    return config, config_path


def cmd_build(args: argparse.Namespace) -> int:
    """Run a build; use a temp workdir only when downloading."""
    if args.download and not args.csv_dir:
        with tempfile.TemporaryDirectory(prefix="tax-config-build-") as tmp:
            build_config(args, Path(tmp))
    else:
        build_config(args, Path("."))
    return 0


def write_edition_index(configs_dir: Path) -> Path:
    """Regenerate ``configs/index.json`` from every hosted config.

    Raises:
        BuildError: If a hosted config's folder name disagrees with its label.
    """
    offers: list[EditionOffer] = []
    for config_path in sorted(configs_dir.glob(f"*/{TAX_CONFIG_FILENAME}")):
        config = load_tax_config(config_path)
        if config.label != config_path.parent.name:
            raise BuildError(
                f"{config_path} declares label {config.label!r}; refusing to index it."
            )
        offers.append(
            EditionOffer(
                label=config.label,
                effective_start=config.effective_start,
                description=config.source_edition or f"Tax configuration {config.label}",
            )
        )
    index_path = configs_dir / EDITION_INDEX_FILENAME
    index_path.write_bytes(edition_index_to_json(offers).encode("utf-8"))
    print(f"Wrote index ({len(offers)} edition(s)) -> {index_path}")
    return index_path


def cmd_index(args: argparse.Namespace) -> int:
    """Regenerate the published edition index."""
    write_edition_index(Path(args.configs_dir))
    return 0


def build_missing(configs_dir: Path, workdir: Path) -> list[str]:
    """Build every edition with bundled residue but no hosted config; return their labels.

    The edition index is regenerated afterwards whether or not anything was built.
    """
    built: list[str] = []
    for label in residue_labels():
        if (configs_dir / label / TAX_CONFIG_FILENAME).is_file():
            print(f"{label}: already published, skipped.")
            continue
        residue = load_residue(label)
        args = argparse.Namespace(
            label=label,
            effective_start=residue.effective_start.isoformat(),
            csv_dir=None,
            download=True,
            out_dir=str(configs_dir / label),
            source_edition=residue.source_edition,
            allow_incomplete=False,
        )
        build_config(args, workdir / label)
        built.append(label)
    write_edition_index(configs_dir)
    return built


def cmd_build_missing(args: argparse.Namespace) -> int:
    """Build the unpublished editions and refresh the index."""
    with tempfile.TemporaryDirectory(prefix="tax-config-build-") as tmp:
        built = build_missing(Path(args.configs_dir), Path(tmp))
    print(f"Built {len(built)} edition(s): {', '.join(built) or 'none'}")
    return 0


# ---------------------------------------------------------------------------
# propose (stretch) — parse PDF prose into REVIEW-ONLY suggestions.
# ---------------------------------------------------------------------------
def cmd_propose(args: argparse.Namespace) -> int:
    """Print residue-constant proposals parsed from a T4127/TP-1015 PDF.

    Proposal-only: the values are printed for a maintainer to check and
    transcribe by hand; nothing is written and nothing is trusted.
    """
    from tools.tax_config_build.pdf_propose import propose_from_pdf

    pdf_path = Path(args.pdf)
    if not pdf_path.is_file():
        raise BuildError(f"PDF not found: {pdf_path}")
    proposals = propose_from_pdf(pdf_path)
    if not proposals:
        print("No residue constants recognised (transcribe by hand as usual).")
        return 0
    print(f"{len(proposals)} PROPOSED value(s) — REVIEW each against the PDF before use:")
    for proposal in proposals:
        print(f"  {proposal.key} = {proposal.value}   [{proposal.pattern_label}]")
        print(f"      source: {proposal.source_snippet}")
    print("\nThese are UNVERIFIED suggestions. Transcribe confirmed values into")
    print("src/payette/assets/residue/<label>.json by hand; the PDOC/WebRAS gate validates them.")
    return 0


# ---------------------------------------------------------------------------
# refresh — diff PDF-proposed residue against a config, review-only.
# ---------------------------------------------------------------------------
def cmd_refresh(args: argparse.Namespace) -> int:
    """Diff PDF-proposed residue constants against a config's current residue.

    Review-only: prints a categorised diff (confirmed / changed / not-found /
    new) so the annual manual step is "review a small diff", not "transcribe 16
    numbers". Writes nothing and trusts nothing.
    """
    from tools.tax_config_build.pdf_propose import diff_against_config, propose_from_pdf

    pdf_path = Path(args.pdf)
    if not pdf_path.is_file():
        raise BuildError(f"PDF not found: {pdf_path}")
    config = load_tax_config(Path(args.config))
    entries = diff_against_config(propose_from_pdf(pdf_path), config)

    order = ("changed", "unmatched-current", "proposed-new", "confirmed")
    by_status: dict[str, list[object]] = {s: [] for s in order}
    for e in entries:
        by_status.setdefault(e.status, []).append(e)

    labels = {
        "changed": "CHANGED (proposal differs from config — review + validate)",
        "unmatched-current": "NOT FOUND in PDF (parser missed it — verify by hand)",
        "proposed-new": "PROPOSED-NEW (not in config)",
        "confirmed": "confirmed (proposal matches config)",
    }
    for status in order:
        rows = by_status.get(status, [])
        if not rows:
            continue
        print(f"\n{labels[status]}:")
        for e in rows:
            print(f"  {e.key}: config={e.current}  proposed={e.proposed}")
    print(
        "\nReview-only. Update src/payette/assets/residue/<label>.json for CHANGED/NOT-FOUND rows,"
        "\nthen re-run `build` and gate with `validate` (PDOC/WebRAS)."
    )
    return 0


# ---------------------------------------------------------------------------
# validate (trust anchor) — PDOC penny-for-penny gate over a built edition.
# ---------------------------------------------------------------------------
def cmd_validate(args: argparse.Namespace) -> int:
    """Run the PDOC worked-example battery against an edition's config/CSVs.

    The trust anchor for the whole config (however its values were obtained): if
    Payette's boundary reproduces CRA PDOC penny-for-penny across the battery, the
    edition's numbers are proven correct. Returns non-zero on any mismatch.

    Needs a browser + live CRA PDOC (Selenium), so it is a **pre-publish / dev**
    gate, not an unattended CI cron — PDOC has no API. Quebec's WebRAS oracle has no
    headless path and stays a manual pass (``tools/webras_validate``).
    """
    from tools.pdoc_validate import pdoc_harness

    edition_dir = Path(args.edition_dir)
    if not edition_dir.is_dir():
        raise BuildError(f"--edition-dir not found: {edition_dir}")
    cases = (
        [pdoc_harness.Case.parse(c) for c in args.cases]
        if args.cases
        else list(pdoc_harness.DEFAULT_CASES)
    )
    failures = pdoc_harness.run(cases, edition_dir, args.browser)
    if failures:
        print(f"\nVALIDATION GATE FAILED: {failures} case(s) mismatched PDOC.")
        return 1
    print("\nVALIDATION GATE PASSED: all cases match PDOC penny-for-penny.")
    return 0


# ---------------------------------------------------------------------------
# CLI wiring
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    """Construct the argument parser for the producer CLI."""
    parser = argparse.ArgumentParser(
        prog="tax_config_build",
        description="Build Payette annual tax-config artifacts (dev/CI only).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_build = sub.add_parser("build", help="Build an edition config.")
    p_build.add_argument("--label", required=True, help="Edition label, e.g. 2026-01.")
    p_build.add_argument(
        "--effective-start", required=True, help="ISO date the edition takes effect."
    )
    p_build.add_argument(
        "--csv-dir", default=None, help="Directory of already-downloaded CRA CSVs."
    )
    p_build.add_argument(
        "--download", action="store_true", help="Fetch the CSVs from canada.ca first."
    )
    p_build.add_argument("--out-dir", default=None, help="Output dir (default configs/<label>).")
    p_build.add_argument("--source-edition", default=None, help="Human-readable source citation.")
    p_build.add_argument(
        "--allow-incomplete",
        action="store_true",
        help="Write even if the config is missing data a pay run needs (unsafe).",
    )
    p_build.set_defaults(func=cmd_build)

    p_index = sub.add_parser("index", help="Regenerate configs/index.json.")
    p_index.add_argument("--configs-dir", default="configs", help="Hosted configs root.")
    p_index.set_defaults(func=cmd_index)

    p_missing = sub.add_parser(
        "build-missing",
        help="Build every edition with bundled residue but no hosted config, then the index.",
    )
    p_missing.add_argument("--configs-dir", default="configs", help="Hosted configs root.")
    p_missing.set_defaults(func=cmd_build_missing)

    p_propose = sub.add_parser(
        "propose", help="Parse a T4127/TP-1015 PDF into review-only residue proposals."
    )
    p_propose.add_argument("--pdf", required=True, help="Path to the source PDF.")
    p_propose.set_defaults(func=cmd_propose)

    p_refresh = sub.add_parser(
        "refresh", help="Diff PDF-proposed residue against a config (review-only)."
    )
    p_refresh.add_argument("--pdf", required=True, help="Path to the source PDF.")
    p_refresh.add_argument("--config", required=True, help="Path to the current tax_config.json.")
    p_refresh.set_defaults(func=cmd_refresh)

    p_validate = sub.add_parser(
        "validate",
        help="PDOC penny-for-penny gate over an edition dir (pre-publish trust anchor).",
    )
    p_validate.add_argument(
        "--edition-dir", required=True, help="Edition dir (tax_config.json / CRA CSVs)."
    )
    p_validate.add_argument("--browser", default="chrome", help="Selenium browser (chrome/edge).")
    p_validate.add_argument(
        "--cases",
        nargs="*",
        default=None,
        help="Case specs (province:pay_period:gross); default = the built-in battery.",
    )
    p_validate.set_defaults(func=cmd_validate)

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point. Returns a process exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = args.func(args)
        return int(result)
    except BuildError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
