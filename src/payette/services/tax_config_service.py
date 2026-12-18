# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Tax-config edition administration — register-from-disk, overwrite, scan.

The CRA edition data has two halves that can drift apart:

* the **files on disk** — ``<cra_data_dir>/<label>/`` (the CSVs and
  ``tax_config.json``) — which live under the roaming app-data root
  and are therefore **shared across every vault** (they are not per-vault);
* the **registration row** in ``cra_edition`` — which lives **inside the vault's
  database**, so it is **per-vault**.

Downloading while one vault is open writes the shared files *and* a row in that
vault. Open a *different* vault (a different ``.paydb``, or a rebuilt database) and
the row is missing even though the files are on disk — the "data on disk but
unregistered" case (the dashboard shows no edition). This module provides the
operations that reconcile the two:

* :func:`scan_on_disk_editions` / :func:`unregistered_on_disk` — find editions
  whose files are on disk, and which of them the current vault has not registered;
* :func:`register_from_disk` — register (or, with ``allow_replace``, re-register)
  an on-disk edition into the current vault, reading its metadata from
  ``tax_config.json`` when present;
* :func:`finalized_run_count` — how many *finalized* pay runs pin an edition, so a
  caller can warn before an overwrite would change already-filed historical runs.

All registration goes through
:func:`payette.engine.editions.register_or_replace_edition`, which updates an
existing row **in place** (preserving its ``id``) so ``pay_run.edition_id``
foreign keys stay valid.
"""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import httpx

from payette.config import get_settings
from payette.db import connect, fetch_one
from payette.engine.edition_index import (
    EDITION_INDEX_FILENAME,
    EditionIndexError,
    EditionOffer,
    edition_index_from_json,
)
from payette.engine.editions import (
    Edition,
    get_edition,
    register_or_replace_edition,
    validate_edition_label,
)
from payette.engine.tax_config import (
    TAX_CONFIG_FILENAME,
    TaxConfig,
    config_from_json,
    load_residue,
    load_tax_config,
    residue_labels,
    validate_config_completeness,
)
from payette.logging import get_logger
from payette.security.config_signing import (
    SIGNATURE_SUFFIX,
    STATUS_UNVERIFIED,
    STATUS_VERIFIED,
    SignatureStatus,
    edition_signature_status,
    load_bundled_public_key,
    signature_path_for,
    verify_detached,
)

if TYPE_CHECKING:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

_logger = get_logger("payette.services.tax_config_service")

# A leading ``YYYY-MM`` in an edition label (e.g. ``2026-01`` or ``2026-01-custom``),
# used to derive an effective date when no ``tax_config.json`` is present.
_LABEL_YYYY_MM = re.compile(r"^(\d{4})-(\d{2})")

# Where the app fetches signed per-year configs from. The raw
# repo path holds ``configs/<label>/tax_config.json`` (+ ``.sig``) once the
# ``build-tax-config`` Action publishes them (once the Crown-copyright sign-off
# is granted). Overridable per call so a fork/mirror can host its own configs; a
# download from here is untrusted until its Ed25519 signature verifies against the
# public key bundled in the exe.
DEFAULT_CONFIG_REPO_BASE_URL = "https://raw.githubusercontent.com/Sphexi/payette/main/configs"


class TaxConfigAdminError(Exception):
    """Base class for tax-config administration errors."""


class EditionAlreadyRegisteredError(TaxConfigAdminError):
    """Raised when registering an edition the current vault already has, without replace."""


class EditionDataMissingError(TaxConfigAdminError):
    """Raised when an edition directory has neither a config nor CRA CSV files."""


class ConfigImportError(TaxConfigAdminError):
    """Raised when a chosen file is not a valid tax-config, or the import conflicts."""


class ConfigFetchError(TaxConfigAdminError):
    """Raised when fetching a config from the repo fails (network/HTTP/not found)."""


class ConfigVerificationError(TaxConfigAdminError):
    """Raised when a config's Ed25519 signature is required, or present, but does not verify.

    A repo download is untrusted input, so it is refused rather than trusted when
    it is unsigned, tampered with, or the bundled public key is unavailable
    (fail closed — never silently drive withholding from an unverified config).
    A disk import with a *present* sibling ``.sig`` that fails verification is
    likewise refused as a tamper signal (:mod:`payette.security.config_signing`);
    only a genuinely unsigned disk import proceeds as *unverified*.
    """


@dataclass(frozen=True, slots=True)
class ImportResult:
    """The outcome of importing or fetching a tax-config file.

    Attributes:
        edition: The registered :class:`Edition`.
        label: The imported edition's label.
        has_csvs: Whether the edition directory also has the CRA CSVs. Since the
            engine reads the consolidated config directly,
            CSVs are no longer required to calculate — this is informational only.
        problems: Missing pieces in the config that would break calculation
            (from :func:`validate_config_completeness`), empty when complete. The
            UI warns the operator when this is non-empty.
        replaced: Whether an existing on-disk config / registration was replaced.
        signature_status: ``"verified"`` when the registered config has a valid
            Ed25519 signature from the project key (a repo fetch, or a disk import
            that shipped a matching ``.sig``); ``"unverified"`` otherwise (an
            unsigned disk import or a locally-built CSV download — the operator's
            own responsibility).
    """

    edition: Edition
    label: str
    has_csvs: bool
    problems: tuple[str, ...]
    replaced: bool
    signature_status: SignatureStatus = STATUS_UNVERIFIED


@dataclass(frozen=True, slots=True)
class OnDiskEdition:
    """An edition whose files are present under the CRA-data root.

    Attributes:
        label: The edition label (the directory name).
        effective_start: The date the edition takes effect (from
            ``tax_config.json`` when present, else derived from the label).
        has_config: Whether ``tax_config.json`` is present in the directory.
        has_csvs: Whether any ``*.csv`` files are present (what the engine reads
            at run time in this slice).
        registered: Whether the **current vault** has a ``cra_edition`` row for it.
    """

    label: str
    effective_start: date
    has_config: bool
    has_csvs: bool
    registered: bool


def _resolve_cra_data_dir(cra_data_dir: Path | None) -> Path:
    return cra_data_dir if cra_data_dir is not None else get_settings().cra_data_dir


def _effective_start_from_label(label: str) -> date:
    """Derive an effective date from a ``YYYY-MM``-prefixed label.

    Falls back to Jan 1 of the year, then to a hard floor, so a scan never raises
    on an oddly-named directory; a real registration prefers the config's date.
    """
    match = _LABEL_YYYY_MM.match(label)
    if match is None:
        return date(1900, 1, 1)
    year, month = int(match.group(1)), int(match.group(2))
    month = min(max(month, 1), 12)
    return date(year, month, 1)


def _edition_metadata(edition_dir: Path, label: str) -> tuple[date, str | None]:
    """Return ``(effective_start, checksum)`` for an on-disk edition directory.

    Reads them from ``tax_config.json`` when it is present and valid; otherwise
    derives the effective date from the label and returns ``None`` for the
    checksum (an older edition downloaded before configs were produced).
    """
    config_path = edition_dir / TAX_CONFIG_FILENAME
    if config_path.is_file():
        try:
            config = load_tax_config(config_path)
        except Exception as exc:
            _logger.warning("tax_config_metadata_unreadable", label=label, error=str(exc))
        else:
            return config.effective_start, config.provenance.csv_source_checksum
    return _effective_start_from_label(label), None


def scan_on_disk_editions(
    *,
    cra_data_dir: Path | None = None,
    db_path: Path | str | None = None,
) -> list[OnDiskEdition]:
    """Return every edition whose files are present under the CRA-data root.

    Args:
        cra_data_dir: CRA-data root override (defaults to the configured dir).
        db_path: Database target override.

    Returns:
        One :class:`OnDiskEdition` per valid edition directory, sorted by label.
    """
    root = _resolve_cra_data_dir(cra_data_dir)
    if not root.is_dir():
        return []

    results: list[OnDiskEdition] = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if not entry.is_dir():
            continue
        label = entry.name
        try:
            validate_edition_label(label)
        except Exception:
            continue
        has_config = (entry / TAX_CONFIG_FILENAME).is_file()
        has_csvs = any(entry.glob("*.csv"))
        if not has_config and not has_csvs:
            continue
        effective_start, _checksum = _edition_metadata(entry, label)
        registered = get_edition(label, db_path=db_path) is not None
        results.append(
            OnDiskEdition(
                label=label,
                effective_start=effective_start,
                has_config=has_config,
                has_csvs=has_csvs,
                registered=registered,
            )
        )
    return results


def unregistered_on_disk(
    *,
    cra_data_dir: Path | None = None,
    db_path: Path | str | None = None,
) -> list[OnDiskEdition]:
    """Return on-disk editions the current vault has **not** registered.

    These are the "data on disk but unregistered" editions the on-unlock prompt
    offers to register into the current vault.
    """
    return [
        e
        for e in scan_on_disk_editions(cra_data_dir=cra_data_dir, db_path=db_path)
        if not e.registered
    ]


def finalized_run_count(label: str, *, db_path: Path | str | None = None) -> int:
    """Return how many *finalized* pay runs in the current vault pin ``label``.

    A caller warns before overwriting an edition with ``> 0`` finalized runs and
    differing content, because that would change already-filed historical runs.
    Returns ``0`` when the edition is not registered in this vault.
    """
    edition = get_edition(label, db_path=db_path)
    if edition is None:
        return 0
    with connect(db_path) as conn:
        row = fetch_one(
            conn,
            "SELECT COUNT(*) AS n FROM pay_run WHERE edition_id = ? AND status = 'finalized'",
            (edition.id,),
        )
    return 0 if row is None else int(row["n"])


def register_from_disk(
    label: str,
    *,
    cra_data_dir: Path | None = None,
    db_path: Path | str | None = None,
    allow_replace: bool = False,
) -> Edition:
    """Register an on-disk edition into the current vault (the cross-vault fix).

    Reads the edition's metadata from ``<cra_data_dir>/<label>/tax_config.json``
    when present (its ``effective_start`` and CSV checksum), otherwise derives the
    effective date from the label. Registers — or, with ``allow_replace``,
    re-registers in place — the ``cra_edition`` row.

    Args:
        label: The edition label (a directory under the CRA-data root).
        cra_data_dir: CRA-data root override.
        db_path: Database target override.
        allow_replace: When ``False`` (default), raise if the current vault
            already has this edition; when ``True``, update the existing row in
            place (used by the overwrite flow, after any finalized-run warning).

    Returns:
        The persisted :class:`Edition`.

    Raises:
        EditionDataMissingError: If the edition directory has neither a config
            nor any CSV files.
        EditionAlreadyRegisteredError: If the vault already has this edition and
            ``allow_replace`` is ``False``.
    """
    validate_edition_label(label)
    edition_dir = _resolve_cra_data_dir(cra_data_dir) / label
    has_config = (edition_dir / TAX_CONFIG_FILENAME).is_file()
    has_csvs = edition_dir.is_dir() and any(edition_dir.glob("*.csv"))
    if not has_config and not has_csvs:
        raise EditionDataMissingError(
            f"No config or CRA CSV files found for edition {label!r} at {edition_dir}"
        )

    if not allow_replace and get_edition(label, db_path=db_path) is not None:
        raise EditionAlreadyRegisteredError(
            f"CRA edition {label!r} is already registered in this vault"
        )

    effective_start, checksum = _edition_metadata(edition_dir, label)
    edition = register_or_replace_edition(
        label,
        effective_start,
        source_checksum=checksum,
        downloaded_at=datetime.now(UTC),
        db_path=db_path,
    )
    _logger.info(
        "tax_config_edition_registered_from_disk",
        label=label,
        replaced=allow_replace,
        has_config=has_config,
        has_csvs=has_csvs,
    )
    return edition


def read_config_file(src_path: Path) -> TaxConfig:
    """Validate and return the :class:`TaxConfig` in ``src_path``.

    Raises:
        ConfigImportError: If the file is missing or not a valid tax-config
            (wrapping the underlying parse/validation error).
    """
    if not src_path.is_file():
        raise ConfigImportError(f"No such file: {src_path}")
    try:
        return load_tax_config(src_path)
    except Exception as exc:
        raise ConfigImportError(f"{src_path.name} is not a valid tax-config file: {exc}") from exc


def import_config_file(
    src_path: Path,
    *,
    cra_data_dir: Path | None = None,
    db_path: Path | str | None = None,
    allow_replace: bool = False,
    public_key: Ed25519PublicKey | None = None,
) -> ImportResult:
    """Import a tax-config file: place it under the CRA-data root and register it.

    Validates ``src_path`` as a :class:`TaxConfig`, copies it to
    ``<cra_data_dir>/<label>/tax_config.json`` (the label comes from the file),
    and registers the edition into the current vault.

    A sibling detached signature (``<name>.sig``) is *optional* on a disk import,
    but when one is present it must verify against the trusted (bundled) key
    **before** anything is placed or registered — a present-but-invalid signature
    is a tamper signal and the import is refused with no partial state
    (:mod:`payette.security.config_signing`). An absent signature keeps the
    operator's-own-responsibility *unverified* flow.

    In this slice the engine reads the CRA **CSVs** at run time, so a config
    imported into a directory that has no CSVs registers but is not yet
    calculable — :attr:`ImportResult.has_csvs` reports this so the UI can warn.

    Args:
        src_path: The chosen ``tax_config.json`` to import.
        cra_data_dir: CRA-data root override.
        db_path: Database target override.
        allow_replace: When ``False`` (default), refuse if the edition's config or
            registration already exists; when ``True``, overwrite the on-disk
            config and re-register in place.
        public_key: Trusted key override (tests); defaults to the bundled key.

    Returns:
        The :class:`ImportResult`.

    Raises:
        ConfigImportError: If the file is invalid, has an unsafe label, or would
            overwrite an existing edition without ``allow_replace``.
        ConfigVerificationError: If a sibling ``.sig`` file is present but does
            not verify against the trusted key (or no trusted key is available
            to check it). Nothing is copied or registered in that case.
    """
    config = read_config_file(src_path)
    label = config.label
    try:
        validate_edition_label(label)
    except Exception as exc:
        raise ConfigImportError(f"Config has an unsafe edition label {label!r}: {exc}") from exc

    # Verify a present sibling signature BEFORE any placement or registration: a
    # signature that fails verification is a tamper signal and refuses the whole
    # import, leaving no partial state behind. Only a genuinely absent signature
    # falls through to the unverified (operator's responsibility) flow.
    src_sig = signature_path_for(src_path)
    verified: tuple[bytes, bytes] | None = None  # (config bytes, signature bytes)
    if src_sig.is_file():
        key = public_key if public_key is not None else load_bundled_public_key()
        if key is None:
            raise ConfigVerificationError(
                f"A signature file was found beside {src_path.name}, but the "
                f"trusted signing key is not available in this build, so it "
                f"cannot be checked. Re-download the config, or import without "
                f"the .sig file only if you trust the source. Nothing was "
                f"imported; your existing tax data is unchanged."
            )
        try:
            config_bytes = src_path.read_bytes()
            signature = src_sig.read_bytes()
        except OSError as exc:
            raise ConfigImportError(
                f"Could not read {src_path.name} or its signature file: {exc}"
            ) from exc
        if not verify_detached(config_bytes, signature, public_key=key):
            raise ConfigVerificationError(
                f"The signature beside {src_path.name} is present but does not "
                f"verify — the file may have been tampered with. Re-download the "
                f"config, or import without the .sig file only if you trust the "
                f"source. Nothing was imported; your existing tax data is "
                f"unchanged."
            )
        verified = (config_bytes, signature)

    edition_dir = _resolve_cra_data_dir(cra_data_dir) / label
    dest = edition_dir / TAX_CONFIG_FILENAME
    already_present = dest.is_file() or get_edition(label, db_path=db_path) is not None
    if already_present and not allow_replace:
        raise ConfigImportError(
            f"Edition {label!r} already exists on disk or in this vault; "
            f"re-import with overwrite to replace it"
        )

    edition_dir.mkdir(parents=True, exist_ok=True)
    dest_sig = signature_path_for(dest)
    if verified is not None:
        # Place exactly the bytes that were verified (config + signature), so a
        # correctly-signed hand-imported config is badged "verified".
        dest.write_bytes(verified[0])
        dest_sig.write_bytes(verified[1])
    else:
        shutil.copyfile(src_path, dest)
        # Clear any stale signature from a previous import so it is not mistaken
        # for this (unsigned) file's.
        if dest_sig.exists():
            dest_sig.unlink()

    edition = register_from_disk(
        label,
        cra_data_dir=cra_data_dir,
        db_path=db_path,
        allow_replace=True,  # the file is now placed; registration must not double-refuse
    )
    has_csvs = any(edition_dir.glob("*.csv"))
    problems = tuple(validate_config_completeness(config))
    status = STATUS_VERIFIED if verified is not None else STATUS_UNVERIFIED
    _logger.info(
        "tax_config_imported",
        label=label,
        has_csvs=has_csvs,
        problem_count=len(problems),
        replaced=already_present,
        signature_status=status,
    )
    return ImportResult(
        edition=edition,
        label=label,
        has_csvs=has_csvs,
        problems=problems,
        replaced=already_present,
        signature_status=status,
    )


def edition_signature_status_for_label(
    label: str,
    *,
    cra_data_dir: Path | None = None,
    public_key: Ed25519PublicKey | None = None,
) -> SignatureStatus:
    """Return the signature badge for an on-disk edition's config.

    ``"verified"`` iff ``<cra_data_dir>/<label>/tax_config.json`` has a sibling
    ``.sig`` that verifies against the trusted (bundled) key; ``"unverified"``
    otherwise. Cheap enough to call at display time (one Ed25519 verification).

    Args:
        label: The edition label.
        cra_data_dir: CRA-data root override.
        public_key: Trusted key override (tests); defaults to the bundled key.
    """
    edition_dir = _resolve_cra_data_dir(cra_data_dir) / label
    return edition_signature_status(edition_dir, TAX_CONFIG_FILENAME, public_key=public_key)


def fetch_config_from_repo(
    label: str,
    *,
    base_url: str = DEFAULT_CONFIG_REPO_BASE_URL,
    cra_data_dir: Path | None = None,
    db_path: Path | str | None = None,
    client: httpx.Client | None = None,
    timeout_seconds: float = 30.0,
    allow_replace: bool = False,
    public_key: Ed25519PublicKey | None = None,
) -> ImportResult:
    """Fetch a signed per-year config from the repo, verify it, and register it.

    The producer half (the ``build-tax-config`` GitHub Action) publishes
    ``configs/<label>/tax_config.json`` and its detached ``.sig`` to the repo. This
    is the operator-initiated, synchronous fetch (run on a worker thread by the UI,
    mirroring the CRA-CSV downloader — no background network). A repo download is
    **untrusted input**: it is refused unless its Ed25519 signature verifies against
    the public key bundled in the exe (verify-before-load). Only after that
    does the file land under ``<cra_data_dir>/<label>/`` (config + ``.sig``) and get
    registered into the current vault.

    Args:
        label: The edition label to fetch (e.g. ``"2026-01"``).
        base_url: The base URL holding ``<label>/tax_config.json`` (+ ``.sig``);
            defaults to the project repo. A trailing slash is optional.
        cra_data_dir: CRA-data root override.
        db_path: Database target override.
        client: An :class:`httpx.Client` to use (tests inject a mock transport);
            a default client is created and closed when omitted.
        timeout_seconds: Per-request timeout for the default client.
        allow_replace: When ``False`` (default), refuse if the edition already
            exists on disk or in this vault; when ``True``, overwrite in place.
        public_key: Trusted key override (tests); defaults to the bundled key.

    Returns:
        The :class:`ImportResult` (always ``signature_status="verified"`` — an
        unverified fetch never reaches this point).

    Raises:
        ConfigFetchError: The config or its signature could not be fetched.
        ConfigVerificationError: The signature is missing, invalid, or the trusted
            public key is unavailable (fail closed).
        ConfigImportError: The fetched file is not a valid config, has an unsafe
            label, or already exists without ``allow_replace``.
    """
    validate_edition_label(label)

    root = base_url.rstrip("/")
    config_url = f"{root}/{label}/{TAX_CONFIG_FILENAME}"
    sig_url = config_url + SIGNATURE_SUFFIX

    owns_client = client is None
    http = (
        client
        if client is not None
        else httpx.Client(timeout=timeout_seconds, follow_redirects=True)
    )
    try:
        config_bytes = _fetch_bytes(
            http,
            config_url,
            not_found=ConfigFetchError(
                f"No published tax configuration was found for edition {label!r} "
                f"(the server returned 404). It may not be available yet."
            ),
        )
        # A missing signature is a *verification* refusal, not a generic fetch
        # error: an official config is always signed, so an unsigned one is
        # untrusted and rejected (fail closed).
        signature = _fetch_bytes(
            http,
            sig_url,
            not_found=ConfigVerificationError(
                f"The tax configuration for edition {label!r} is not signed "
                f"(no signature was published); refusing to use it."
            ),
        )
    finally:
        if owns_client:
            http.close()

    # Verify-before-load: refuse anything that does not verify against the trusted
    # (bundled) key, including the case where no key is available at all.
    key = public_key if public_key is not None else load_bundled_public_key()
    if key is None:
        raise ConfigVerificationError(
            "Cannot verify the downloaded tax configuration: the trusted signing "
            "key is not available in this build. Refusing to use it."
        )
    if not verify_detached(config_bytes, signature, public_key=key):
        raise ConfigVerificationError(
            f"The downloaded tax configuration for edition {label!r} failed "
            f"signature verification and was rejected. The file may be corrupt or "
            f"tampered with; your existing tax data is unchanged."
        )

    # Parse/validate the (now-trusted) config before it touches the disk.
    try:
        config = config_from_json(config_bytes.decode("utf-8"))
    except Exception as exc:
        raise ConfigImportError(
            f"The downloaded config for edition {label!r} is not a valid tax-config file: {exc}"
        ) from exc
    if config.label != label:
        raise ConfigImportError(
            f"The downloaded config declares edition {config.label!r} but was "
            f"fetched as {label!r}; refusing the mismatch."
        )

    edition_dir = _resolve_cra_data_dir(cra_data_dir) / label
    dest = edition_dir / TAX_CONFIG_FILENAME
    already_present = dest.is_file() or get_edition(label, db_path=db_path) is not None
    if already_present and not allow_replace:
        raise ConfigImportError(
            f"Edition {label!r} already exists on disk or in this vault; "
            f"re-fetch with overwrite to replace it"
        )

    edition_dir.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(config_bytes)
    signature_path_for(dest).write_bytes(signature)

    edition = register_from_disk(
        label,
        cra_data_dir=cra_data_dir,
        db_path=db_path,
        allow_replace=True,
    )
    has_csvs = any(edition_dir.glob("*.csv"))
    problems = tuple(validate_config_completeness(config))
    _logger.info(
        "tax_config_fetched_from_repo",
        label=label,
        has_csvs=has_csvs,
        problem_count=len(problems),
        replaced=already_present,
        signature_status=STATUS_VERIFIED,
    )
    return ImportResult(
        edition=edition,
        label=label,
        has_csvs=has_csvs,
        problems=problems,
        replaced=already_present,
        signature_status=STATUS_VERIFIED,
    )


def bundled_edition_offers() -> tuple[EditionOffer, ...]:
    """Return the editions whose transcribed residue ships with the app, oldest first.

    Only these can be installed from raw CRA CSVs; any other edition needs its signed
    tax configuration.
    """
    offers = []
    for label in residue_labels():
        residue = load_residue(label)
        offers.append(
            EditionOffer(
                label=label,
                effective_start=residue.effective_start,
                description=residue.source_edition or f"CRA edition {label}",
            )
        )
    return tuple(sorted(offers, key=lambda o: (o.effective_start, o.label)))


def fetch_edition_index(
    *,
    base_url: str = DEFAULT_CONFIG_REPO_BASE_URL,
    client: httpx.Client | None = None,
    timeout_seconds: float = 30.0,
    public_key: Ed25519PublicKey | None = None,
) -> tuple[EditionOffer, ...]:
    """Fetch the signed catalogue of published editions and return its entries.

    The index is untrusted network input: it is parsed only after its detached
    signature verifies against the bundled key.

    Raises:
        ConfigFetchError: The index or its signature could not be fetched.
        ConfigVerificationError: The signature is missing or invalid, or no trusted
            key is available.
        ConfigImportError: The verified index is malformed.
    """
    index_url = f"{base_url.rstrip('/')}/{EDITION_INDEX_FILENAME}"
    owns_client = client is None
    http = (
        client
        if client is not None
        else httpx.Client(timeout=timeout_seconds, follow_redirects=True)
    )
    try:
        index_bytes = _fetch_bytes(
            http,
            index_url,
            not_found=ConfigFetchError("No edition catalogue has been published yet."),
        )
        signature = _fetch_bytes(
            http,
            index_url + SIGNATURE_SUFFIX,
            not_found=ConfigVerificationError(
                "The published edition catalogue is not signed; refusing to use it."
            ),
        )
    finally:
        if owns_client:
            http.close()

    key = public_key if public_key is not None else load_bundled_public_key()
    if key is None:
        raise ConfigVerificationError(
            "Cannot verify the edition catalogue: the trusted signing key is not "
            "available in this build."
        )
    if not verify_detached(index_bytes, signature, public_key=key):
        raise ConfigVerificationError(
            "The published edition catalogue failed signature verification and was rejected."
        )
    try:
        offers = edition_index_from_json(index_bytes.decode("utf-8"))
    except (EditionIndexError, UnicodeDecodeError) as exc:
        raise ConfigImportError(f"The published edition catalogue is invalid: {exc}") from exc
    _logger.info("edition_index_fetched", count=len(offers))
    return offers


def _fetch_bytes(client: httpx.Client, url: str, *, not_found: TaxConfigAdminError) -> bytes:
    """GET ``url`` and return its body, mapping failures to typed errors.

    A 404 raises the caller-supplied ``not_found`` error (so a missing config vs. a
    missing signature can be surfaced differently); any other HTTP/transport error
    becomes a :class:`ConfigFetchError`.
    """
    try:
        response = client.get(url)
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status == 404:
            raise not_found from exc
        raise ConfigFetchError(f"Downloading {url} failed (HTTP {status}).") from exc
    except httpx.HTTPError as exc:
        raise ConfigFetchError(f"Could not reach {url}: {exc}") from exc
    return response.content
