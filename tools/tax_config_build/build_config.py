"""Build / sign / verify a per-edition ``tax_config.json``.

DEV / CI ONLY — the producer side of the downloadable annual tax-config. The
shipped ``payette.exe`` never imports this module; it only *consumes* the signed
config this tool emits. The ``build-tax-config`` GitHub Action drives it.

Usage::

    # Mint the project signing keypair (public → bundle in the exe; private →
    # the Action's TAX_CONFIG_SIGNING_KEY secret; NEVER commit the private key).
    python -m tools.tax_config_build.build_config keygen --out-dir keys/

    # Build an edition config from a directory of already-downloaded CRA CSVs,
    # gate it on completeness, and sign it.
    python -m tools.tax_config_build.build_config build \
        --label 2026-01 --effective-start 2026-01-01 \
        --csv-dir path/to/csvs --out-dir configs/2026-01 --sign --key keys/priv.pem

    # …or fetch the CSVs from canada.ca first (the watch/rebuild path):
    python -m tools.tax_config_build.build_config build \
        --label 2026-07 --effective-start 2026-07-01 --download \
        --out-dir configs/2026-07 --sign            # key from $TAX_CONFIG_SIGNING_KEY

    # Verify a built config against a public key (bundled key by default).
    python -m tools.tax_config_build.build_config verify --config configs/2026-01/tax_config.json

The build **fails closed**: if the assembled config is missing any data a pay run
needs (:func:`payette.engine.tax_config.validate_config_completeness`) the command
exits non-zero and writes nothing, unless ``--allow-incomplete`` is given.
"""

from __future__ import annotations

import argparse
import os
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
    load_tax_config,
    validate_config_completeness,
    write_tax_config,
)
from payette.security.config_signing import (
    ConfigSignatureError,
    generate_keypair,
    load_private_key_pem,
    load_public_key_pem,
    private_key_to_pem,
    public_key_to_pem,
    sign_bytes,
    signature_path_for,
    verify_bytes,
)

# The environment variable the GitHub Action exposes the signing key through
# (secrets live in environment variables only). Holds the private-key PEM text.
SIGNING_KEY_ENV = "TAX_CONFIG_SIGNING_KEY"


class BuildError(Exception):
    """A producer-side build/sign/verify failure (mapped to a non-zero exit)."""


# ---------------------------------------------------------------------------
# keygen
# ---------------------------------------------------------------------------
def cmd_keygen(args: argparse.Namespace) -> int:
    """Generate an Ed25519 keypair and print or write the PEMs."""
    private_key, public_key = generate_keypair()
    priv_pem = private_key_to_pem(private_key)
    pub_pem = public_key_to_pem(public_key)

    out_dir: str | None = args.out_dir
    if out_dir:
        directory = Path(out_dir)
        directory.mkdir(parents=True, exist_ok=True)
        priv_path = directory / "tax_config_signing_key.pem"
        pub_path = directory / "tax_config_signing_key.pub"
        priv_path.write_bytes(priv_pem)
        pub_path.write_bytes(pub_pem)
        print(f"Wrote private key -> {priv_path}")
        print(f"Wrote public  key -> {pub_path}")
        print(
            "\nNEXT STEPS:\n"
            "  1. Add the PRIVATE key PEM as the GitHub Action secret "
            f"'{SIGNING_KEY_ENV}'.\n"
            "  2. Commit the PUBLIC key to "
            "src/payette/assets/keys/tax_config_signing_key.pub (bundled in the exe).\n"
            "  3. Delete the local private-key file once the secret is set - it "
            "is gitignored but should not linger."
        )
    else:
        print("# PUBLIC KEY (commit to src/payette/assets/keys/tax_config_signing_key.pub):")
        print(pub_pem.decode("ascii"))
        print(f"# PRIVATE KEY (set as the '{SIGNING_KEY_ENV}' GitHub secret; never commit):")
        print(priv_pem.decode("ascii"))
    return 0


# ---------------------------------------------------------------------------
# build
# ---------------------------------------------------------------------------
def _resolve_signing_key(args: argparse.Namespace) -> bytes | None:
    """Return the private-key PEM bytes for signing, or ``None`` if not signing.

    Prefers ``--key <file>``; falls back to the ``TAX_CONFIG_SIGNING_KEY`` env var
    (the CI secret). Raises when ``--sign`` is set but no key is available.
    """
    if not args.sign:
        return None
    key_path: str | None = args.key
    if key_path:
        path = Path(key_path)
        if not path.is_file():
            raise BuildError(f"Signing key file not found: {path}")
        return path.read_bytes()
    env_pem = os.environ.get(SIGNING_KEY_ENV)
    if env_pem:
        return env_pem.encode("utf-8")
    raise BuildError(
        f"--sign requires a key: pass --key <file> or set the {SIGNING_KEY_ENV} "
        f"environment variable (the CI signing secret)."
    )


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
    """Assemble, gate, write, and (optionally) sign the edition config.

    Returns ``(config, config_path)``. Raises :class:`BuildError` on any gate
    failure so nothing is left written.
    """
    key_pem = _resolve_signing_key(args)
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

    if key_pem is not None:
        private_key = load_private_key_pem(key_pem)
        signature = sign_bytes(private_key, config_path.read_bytes())
        sig_path = signature_path_for(config_path)
        sig_path.write_bytes(signature)
        print(f"Wrote signature -> {sig_path}")
        # Verify our own output before declaring success (defence in depth).
        if not verify_bytes(private_key.public_key(), config_path.read_bytes(), signature):
            raise BuildError("Self-verification of the freshly-written signature failed.")
        print("Signature self-verified OK.")
    else:
        print("Not signed (no --sign): the app will treat this config as unverified.")

    return config, config_path


def cmd_build(args: argparse.Namespace) -> int:
    """Run a build; use a temp workdir only when downloading."""
    if args.download and not args.csv_dir:
        with tempfile.TemporaryDirectory(prefix="tax-config-build-") as tmp:
            build_config(args, Path(tmp))
    else:
        build_config(args, Path("."))
    return 0


def write_edition_index(configs_dir: Path, key_pem: bytes | None) -> Path:
    """Regenerate ``configs/index.json`` from every hosted config (and sign it).

    When signing, every listed config must carry a signature that verifies against
    the same key, so the signed index never advertises an edition the app would refuse.

    Raises:
        BuildError: If a hosted config's folder name disagrees with its label, or
            (when signing) its signature is missing or invalid.
    """
    private_key = load_private_key_pem(key_pem) if key_pem is not None else None
    offers: list[EditionOffer] = []
    for config_path in sorted(configs_dir.glob(f"*/{TAX_CONFIG_FILENAME}")):
        config = load_tax_config(config_path)
        if config.label != config_path.parent.name:
            raise BuildError(
                f"{config_path} declares label {config.label!r}; refusing to index it."
            )
        if private_key is not None:
            sig_path = signature_path_for(config_path)
            if not sig_path.is_file() or not verify_bytes(
                private_key.public_key(), config_path.read_bytes(), sig_path.read_bytes()
            ):
                raise BuildError(
                    f"{config_path} has no valid signature for the signing key; refusing to "
                    "index it."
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
    if private_key is not None:
        signature = sign_bytes(private_key, index_path.read_bytes())
        signature_path_for(index_path).write_bytes(signature)
        if not verify_bytes(private_key.public_key(), index_path.read_bytes(), signature):
            raise BuildError("Self-verification of the index signature failed.")
        print("Index signature self-verified OK.")
    return index_path


def cmd_index(args: argparse.Namespace) -> int:
    """Regenerate (and optionally sign) the published edition index."""
    write_edition_index(Path(args.configs_dir), _resolve_signing_key(args))
    return 0


# ---------------------------------------------------------------------------
# verify
# ---------------------------------------------------------------------------
def cmd_verify(args: argparse.Namespace) -> int:
    """Verify a config file against a public key (default: the bundled key)."""
    config_path = Path(args.config)
    if not config_path.is_file():
        raise BuildError(f"Config file not found: {config_path}")
    sig_path = signature_path_for(config_path)
    if not sig_path.is_file():
        raise BuildError(f"No signature file beside the config: {sig_path}")

    if args.pubkey:
        public_key = load_public_key_pem(Path(args.pubkey).read_bytes())
    else:
        from payette.security.config_signing import load_bundled_public_key

        bundled = load_bundled_public_key()
        if bundled is None:
            raise BuildError("No public key given and no bundled key is available.")
        public_key = bundled

    ok = verify_bytes(public_key, config_path.read_bytes(), sig_path.read_bytes())
    # Sanity-check the config parses too (a valid signature over garbage is still
    # useless — though the schema gate at build time already prevents that).
    try:
        load_tax_config(config_path)
    except Exception as exc:
        raise BuildError(f"Signature aside, the config does not parse: {exc}") from exc

    print(f"{config_path}: signature {'VALID' if ok else 'INVALID'}")
    return 0 if ok else 1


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
    print("engine/tax_config.py by hand; the PDOC/WebRAS gate then validates them.")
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
        "\nReview-only. Update engine/tax_config.py by hand for CHANGED/NOT-FOUND rows,"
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
        description="Build, sign, and verify Payette annual tax-config artifacts (dev/CI only).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_keygen = sub.add_parser("keygen", help="Generate an Ed25519 signing keypair.")
    p_keygen.add_argument(
        "--out-dir", default=None, help="Write key files here (else print to stdout)."
    )
    p_keygen.set_defaults(func=cmd_keygen)

    p_build = sub.add_parser("build", help="Build (and optionally sign) an edition config.")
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
    p_build.add_argument("--sign", action="store_true", help="Sign the built config (Ed25519).")
    p_build.add_argument(
        "--key", default=None, help=f"Private-key PEM file (else ${SIGNING_KEY_ENV})."
    )
    p_build.add_argument(
        "--allow-incomplete",
        action="store_true",
        help="Write even if the config is missing data a pay run needs (unsafe).",
    )
    p_build.set_defaults(func=cmd_build)

    p_index = sub.add_parser("index", help="Regenerate (and sign) configs/index.json.")
    p_index.add_argument("--configs-dir", default="configs", help="Hosted configs root.")
    p_index.add_argument("--sign", action="store_true", help="Sign the index (Ed25519).")
    p_index.add_argument(
        "--key", default=None, help=f"Private-key PEM file (else ${SIGNING_KEY_ENV})."
    )
    p_index.set_defaults(func=cmd_index)

    p_verify = sub.add_parser("verify", help="Verify a config's signature.")
    p_verify.add_argument("--config", required=True, help="Path to tax_config.json.")
    p_verify.add_argument("--pubkey", default=None, help="Public-key PEM (default: bundled key).")
    p_verify.set_defaults(func=cmd_verify)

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
    except (BuildError, ConfigSignatureError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
