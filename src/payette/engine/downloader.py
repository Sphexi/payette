# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""CRA CSV downloader for a rate-data edition.

Fetches the CRA's payroll-deductions CSVs for one edition (e.g. ``"2026-01"``)
into ``cra_data/<edition-label>/`` and records the edition via
:func:`payette.engine.editions.register_edition`. This module owns only the
*mechanism* — fetching, checksumming, atomic placement, and registration. It
does not parse or interpret CSV contents (that is the engine loader, a later
session) and it does not know the real canada.ca URLs (see the manifest note
below).

**Fully synchronous** (no ``async def``, no asyncio, no
async HTTP anywhere in the app). :func:`download_edition` is a plain blocking
call; the GUI wires it onto a :class:`~payette.ui.workers.Worker` /
``QThreadPool`` so the main window stays responsive during the fetch (see
``src/payette/ui/main_window.py``).

URL manifest
------------
The authoritative list of the 21 CRA CSV URLs comes from the
``asterling/T4127-Engine`` reference implementation's downloader (vendored under
``engine/vendor/``). Every URL traces to that source (no invented tax/file
logic); all 21 were validated live against canada.ca (see
``documentation/engine-validation.md``).
:data:`CRA_CSV_MANIFEST` is populated with the January 2026 edition's 21
``(filename, url)`` entries and :data:`MANIFEST_POPULATED` is ``True``.

Callers download the default (2026-01) edition by omitting ``manifest=``; a
different edition (e.g. 2026-07) is downloaded by passing its own manifest via
``download_edition(..., manifest=...)`` (see the manifest builder below). If a
caller ever passes an *empty* manifest,
:func:`download_edition` raises :class:`EmptyManifestError` before any network
call is attempted.

Overwrite protection & atomicity
---------------------------------
An edition is immutable once downloaded. :func:`download_edition`:

1. Refuses outright if the edition is already registered in ``cra_edition`` or
   if ``cra_data/<label>/`` already exists on disk — no partial or full
   re-download is ever allowed to touch an existing edition.
2. Downloads every manifest entry into a private temporary directory alongside
   the target (so the final move is same-filesystem and atomic).
3. Only once *every* file has downloaded successfully does it atomically
   rename the temporary directory into place as ``cra_data/<label>/``.
4. On any failure — a download error, or a race where another process
   registered the same label concurrently — all temporary/partial state is
   removed and no ``cra_edition`` row is written.

Checksum scheme
----------------
``source_checksum`` is computed deterministically from the *set* of
downloaded files, independent of download order: each file's raw bytes are
SHA-256 hashed, the ``(filename, hex digest)`` pairs are sorted by filename,
joined as ``"filename:digest"`` lines, and that joined text is itself
SHA-256'd. This changes if any file's content changes, if a file is renamed,
or if the set of files present changes — while remaining deterministic
regardless of the order files happened to download in.

Encoding
--------
CRA CSVs use mixed/messy encodings (UTF-8 BOM, Windows-1252, etc.). This
module writes the exact raw bytes as downloaded — no transcoding — so no
information is lost before the engine's loader decides how to
interpret each file.
"""

from __future__ import annotations

import hashlib
import shutil
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

import httpx

from payette.config import get_settings
from payette.engine.editions import (
    DuplicateEditionError,
    Edition,
    get_edition,
    register_edition,
    register_or_replace_edition,
    validate_edition_label,
)
from payette.logging import get_logger

_logger = get_logger("payette.engine.downloader")

# Type of the injectable backoff-sleep function, so tests can pass a no-op and
# real callers get true delays between retries.
_SleepFn = Callable[[float], None]

# Type of an optional progress callback: an integer percentage (0-100),
# reported after each manifest file finishes. Matches the ``progress`` keyword
# argument that ``payette.ui.workers.Worker(..., report_progress=True)``
# injects, so this function is directly compatible with that worker wrapper.
_ProgressFn = Callable[[int], None]

# Type of an optional cancellation predicate: returns True once the caller wants
# the download to stop. Matches the ``cancel_requested`` keyword argument that
# ``payette.ui.workers.Worker(..., report_cancel=True)`` injects, so it is
# directly compatible with that worker wrapper.
_CancelFn = Callable[[], bool]


class DownloaderError(Exception):
    """Base class for all CRA data downloader errors."""


class EditionAlreadyExistsError(DownloaderError):
    """Raised when the target edition is already downloaded or registered.

    Enforces immutability: raised when ``cra_data/<label>/`` already
    exists on disk, when a ``cra_edition`` row for ``label`` already exists, or
    when a concurrent registration is detected after this download completed.
    In every case, no existing data is touched.
    """


class EmptyManifestError(DownloaderError):
    """Raised when :func:`download_edition` is called with no manifest entries.

    The default :data:`CRA_CSV_MANIFEST` is populated, so this only fires when a
    caller passes an explicitly empty ``manifest=``. Raised before any network
    call.
    """


class DownloadFailedError(DownloaderError):
    """Raised when fetching or placing an edition's files fails.

    Raised after all retries for a manifest entry are exhausted, or if the
    atomic move into place fails. No partial edition directory or
    ``cra_edition`` row is left behind when this is raised.
    """


class DownloadCancelledError(DownloaderError):
    """Raised when a caller-supplied ``cancel_requested`` asks the fetch to stop.

    Cooperative cancellation: the download polls ``cancel_requested``
    between files so a shutdown can stop it promptly instead of running all 21
    fetches to completion. As with any other failure the temporary download
    directory is removed first, so no partial edition is left on disk and no
    ``cra_edition`` row is written.
    """


@dataclass(frozen=True, slots=True)
class ManifestEntry:
    """One CRA CSV to fetch for an edition.

    Attributes:
        filename: The bare destination filename, written under
            ``cra_data/<edition-label>/``. Must not contain path separators or
            ``..`` segments — validated by :func:`download_edition` so a
            manifest entry can never write outside the edition directory.
        url: The source URL to fetch the file's raw bytes from.
    """

    filename: str
    url: str


# The 21 CRA T4127 CSVs for the January 2026 edition, sourced from the
# asterling/T4127-Engine downloader (`payroll_calc/download_cra.py`, vendored
# under engine/vendor/). Every URL traces to
# that cited source and was validated live against canada.ca (all 21 return HTTP
# 200 with the expected CSV bodies — see documentation/engine-validation.md).
#
# Source layout (from the reference downloader):
#   base   = https://www.canada.ca/content/dam/cra-arc/formspubs/pub/t4127-jan
#   claim-code files: cc-<prov>-01-<YR>e.csv for each of 13 jurisdiction codes
#                     (fd federal + 12 provinces/territories; CRA uses the
#                     non-standard codes `nv` for Nunavut and `pei` for PEI)
#   rate files:       8 CPP/EI/threshold CSVs
# where <YR> is the two-digit year ("26" for 2026).
#
# NOTE (edition/year): the filenames embed the
# two-digit year and the base path embeds "-jan". This manifest is the 2026-01
# edition. A later edition (2026-07, 2027-01, ...) has its own manifest built
# from the same pattern with the right year/half; the edition-aware wrapper
# generalises this. Callers download a specific edition by passing the
# matching manifest to :func:`download_edition`.
_T4127_CSV_BASE = "https://www.canada.ca/content/dam/cra-arc/formspubs/pub/t4127-jan"

# Jurisdiction codes as they appear in CRA claim-code CSV filenames (order is
# federal first, then provinces/territories). `nv` = Nunavut, `pei` = PEI.
_CLAIM_CODE_JURISDICTIONS: tuple[str, ...] = (
    "fd",
    "ab",
    "bc",
    "mb",
    "nb",
    "nl",
    "ns",
    "nt",
    "nv",
    "on",
    "pei",
    "sk",
    "yt",
)

# The 8 rate/threshold CSV base names (before the `-01-<YR>e.csv` suffix).
_RATE_CSV_STEMS: tuple[str, ...] = (
    "cpp-qpp-br",  # CPP/QPP base rates
    "cpp-qpp-ttl",  # CPP/QPP total rates
    "cpp-qpp-addntl",  # CPP/QPP first additional
    "cpp-qpp-scnd-addntl",  # CPP/QPP second additional
    "ei",  # Employment Insurance
    "qpip",  # Quebec Parental Insurance Plan (loaded, not used for calc)
    "rtsncmtrshldcnstnt",  # Rates, thresholds & constants (Table 8.1)
    "thrrtsmnts",  # Other rates and amounts (Table 8.2)
)


def _build_t4127_manifest(year_two_digit: str) -> tuple[ManifestEntry, ...]:
    """Build the 21-entry T4127 CSV manifest for a two-digit year.

    Args:
        year_two_digit: The two-digit year embedded in CRA filenames (e.g.
            ``"26"`` for 2026).

    Returns:
        The 13 claim-code CSVs followed by the 8 rate CSVs as
        :class:`ManifestEntry` values, each with a bare ``filename`` and its
        canada.ca ``url``.
    """
    names = [f"cc-{code}-01-{year_two_digit}e.csv" for code in _CLAIM_CODE_JURISDICTIONS]
    names += [f"{stem}-01-{year_two_digit}e.csv" for stem in _RATE_CSV_STEMS]
    return tuple(ManifestEntry(filename=n, url=f"{_T4127_CSV_BASE}/{n}") for n in names)


def manifest_for_edition(half: str, year_two_digit: str) -> tuple[ManifestEntry, ...]:
    """Return the 21-entry T4127 CSV manifest for an edition half + two-digit year.

    The producer-side counterpart to :data:`CRA_CSV_MANIFEST`: the
    ``build-tax-config`` pipeline builds a specific edition (e.g. the July reissue)
    by naming its ``half`` and year. CRA changes the ``-jan``/``-jul`` base path
    between the two half-year issues, so the half selects the base segment.

    Args:
        half: ``"jan"`` or ``"jul"`` — the CRA half-year base-path segment.
        year_two_digit: The two-digit year in CRA filenames (e.g. ``"26"``).

    Returns:
        The 13 claim-code CSVs followed by the 8 rate CSVs.

    Raises:
        DownloaderError: If ``half`` is not ``"jan"`` or ``"jul"``.
    """
    if half not in ("jan", "jul"):
        raise DownloaderError(f"Unknown CRA edition half {half!r}; expected 'jan' or 'jul'")
    base = f"https://www.canada.ca/content/dam/cra-arc/formspubs/pub/t4127-{half}"
    names = [f"cc-{code}-01-{year_two_digit}e.csv" for code in _CLAIM_CODE_JURISDICTIONS]
    names += [f"{stem}-01-{year_two_digit}e.csv" for stem in _RATE_CSV_STEMS]
    return tuple(ManifestEntry(filename=n, url=f"{base}/{n}") for n in names)


# The active default manifest: the January 2026 edition (21 CSVs).
CRA_CSV_MANIFEST: tuple[ManifestEntry, ...] = _build_t4127_manifest("26")

# Explicit flag mirroring ``bool(CRA_CSV_MANIFEST)``, kept as its own module
# constant so callers have a single obvious name to check for "is the real
# manifest in place yet". Populated alongside :data:`CRA_CSV_MANIFEST`.
MANIFEST_POPULATED: bool = True


def _validate_filename(filename: str) -> None:
    """Reject a manifest filename that could escape the edition directory.

    Args:
        filename: The candidate destination filename.

    Raises:
        DownloaderError: If ``filename`` is empty, absolute, or contains a
            path separator or ``..`` segment.
    """
    candidate = Path(filename)
    if (
        not filename
        or candidate.is_absolute()
        or candidate.name != filename
        or ".." in candidate.parts
    ):
        raise DownloaderError(f"Unsafe manifest filename: {filename!r}")


def _default_sleep(seconds: float) -> None:
    """Real backoff delay used when no ``sleep`` override is supplied."""
    time.sleep(seconds)


def _fetch_with_retry(
    client: httpx.Client,
    url: str,
    *,
    max_attempts: int,
    backoff_seconds: float,
    sleep: _SleepFn,
) -> bytes:
    """Fetch ``url`` and return its raw bytes, retrying transient failures.

    Transport-level errors (connection/timeout) and HTTP 5xx responses are
    treated as transient and retried with exponential backoff, up to
    ``max_attempts`` total tries. HTTP 4xx responses are treated as permanent
    (bad URL, moved/removed resource) and raised immediately without retry.

    Args:
        client: The open httpx client to fetch with.
        url: The URL to GET.
        max_attempts: Total attempts, including the first (must be >= 1).
        backoff_seconds: Base delay for exponential backoff between attempts.
        sleep: Delay function invoked between retries (real ``time.sleep`` in
            production; a fast/no-op stand-in in tests).

    Returns:
        The response body as raw bytes, unmodified.

    Raises:
        httpx.HTTPStatusError: If the final attempt returns 4xx or exhausts
            retries on 5xx.
        httpx.TransportError: If the final attempt fails at the transport
            level (e.g. connection refused, timeout).
    """
    response: httpx.Response | None = None
    transport_exc: httpx.TransportError | None = None

    for attempt in range(1, max_attempts + 1):
        transport_exc = None
        response = None
        try:
            response = client.get(url)
        except httpx.TransportError as exc:
            transport_exc = exc
            _logger.warning(
                "cra_download_transport_error",
                url=url,
                attempt=attempt,
                max_attempts=max_attempts,
                error=str(exc),
            )
        else:
            if response.status_code < 500:
                # 2xx/3xx succeed here; 4xx raises immediately (permanent).
                response.raise_for_status()
                return response.content
            _logger.warning(
                "cra_download_server_error",
                url=url,
                attempt=attempt,
                max_attempts=max_attempts,
                status=response.status_code,
            )

        if attempt < max_attempts:
            sleep(backoff_seconds * (2 ** (attempt - 1)))

    if response is not None:
        response.raise_for_status()
    assert transport_exc is not None  # internal invariant: one branch always sets this
    raise transport_exc


def _combined_checksum(file_hashes: Sequence[tuple[str, str]]) -> str:
    """Compute the edition's ``source_checksum`` from per-file digests.

    See the module docstring ("Checksum scheme") for the exact algorithm.

    Args:
        file_hashes: ``(filename, sha256-hex-digest)`` pairs, one per
            downloaded file, in any order.

    Returns:
        A single SHA-256 hex digest representing the whole downloaded set.
    """
    sorted_hashes = sorted(file_hashes, key=lambda pair: pair[0])
    manifest_text = "\n".join(f"{name}:{digest}" for name, digest in sorted_hashes)
    return hashlib.sha256(manifest_text.encode("utf-8")).hexdigest()


def download_edition(
    label: str,
    effective_start: date,
    *,
    manifest: Sequence[ManifestEntry] | None = None,
    cra_data_dir: Path | None = None,
    db_path: Path | str | None = None,
    client: httpx.Client | None = None,
    timeout_seconds: float = 30.0,
    max_attempts: int = 3,
    backoff_seconds: float = 1.0,
    sleep: _SleepFn | None = None,
    progress: _ProgressFn | None = None,
    cancel_requested: _CancelFn | None = None,
    overwrite: bool = False,
) -> Edition:
    """Download a CRA edition's CSVs and register it. Synchronous; blocking.

    Fetches every entry in ``manifest`` into a temporary directory, computes
    the combined checksum, atomically moves the directory into place as
    ``cra_data_dir/<label>/`` only once every file has succeeded, and then
    calls :func:`payette.engine.editions.register_edition` to persist the
    edition row. See the module docstring for the overwrite-protection and
    atomicity guarantees.

    This call blocks the calling thread for the duration of the download.
    Callers on the GUI thread must run it via
    :class:`payette.ui.workers.Worker` on a ``QThreadPool`` rather than calling
    it directly (see ``src/payette/ui/main_window.py``).

    Args:
        label: The effective-date label for the edition, e.g. ``"2026-01"``.
        effective_start: The date the edition takes effect.
        manifest: The ``(filename, url)`` entries to fetch. Defaults to
            :data:`CRA_CSV_MANIFEST` when omitted; pass an explicit manifest in
            tests or when a caller needs a different manifest.
        cra_data_dir: Root directory CRA editions are stored under. Defaults to
            ``get_settings().cra_data_dir``.
        db_path: Optional database target, forwarded to
            :func:`payette.engine.editions.register_edition` and
            :func:`payette.engine.editions.get_edition`.
        client: An optional pre-built ``httpx.Client`` (e.g. one configured
            with a mock transport in tests). When omitted, a client is created
            and closed internally for the duration of the download.
        timeout_seconds: Per-request timeout used when this function creates
            its own client (ignored if ``client`` is supplied).
        max_attempts: Maximum attempts per file, including the first, for
            transient failures (5xx / transport errors).
        backoff_seconds: Base delay for exponential backoff between retry
            attempts.
        sleep: Delay function used between retries. Defaults to
            ``time.sleep``; tests may inject a fast/no-op function.
        progress: Optional callback invoked with an integer percentage
            (0-100) after each manifest file finishes downloading. Matches the
            ``progress`` keyword :class:`payette.ui.workers.Worker` injects
            when constructed with ``report_progress=True``, so this function
            can be passed straight to ``Worker`` for GUI progress reporting.
        cancel_requested: Optional predicate polled before each manifest file
            is fetched; when it returns ``True`` the download stops promptly,
            removes its temporary directory, and raises
            :class:`DownloadCancelledError`. Matches the ``cancel_requested``
            keyword :class:`payette.ui.workers.Worker` injects when constructed
            with ``report_cancel=True``, so cooperative shutdown cancellation
            works end to end.
        overwrite: When ``False`` (default) the edition is immutable — the
            download refuses if it is already on disk or registered
            (:class:`EditionAlreadyExistsError`). When ``True`` — an explicit
            operator "re-download and replace" — the existing edition directory
            is removed and the ``cra_edition`` row is re-registered **in place**
            (its ``id`` preserved so ``pay_run.edition_id`` foreign keys remain
            valid). Callers protect finalized historical runs by warning before
            passing ``overwrite=True`` (see the UI's overwrite prompt).

    Returns:
        The newly persisted :class:`~payette.engine.editions.Edition`.

    Raises:
        EmptyManifestError: If an explicitly empty ``manifest=`` is supplied
            (the default :data:`CRA_CSV_MANIFEST` is populated). Raised
            immediately, before any network call.
        EditionAlreadyExistsError: If ``label`` is already registered, if
            ``cra_data_dir/<label>/`` already exists, or if a concurrent
            registration is detected after a successful download.
        DownloadFailedError: If fetching any file fails after retries, or the
            atomic move into place fails. No partial state is left behind.
        DownloadCancelledError: If ``cancel_requested`` returns ``True`` before
            all files are fetched. No partial state is left behind.
    """
    active_manifest = CRA_CSV_MANIFEST if manifest is None else manifest
    if not active_manifest:
        raise EmptyManifestError(
            "No CRA download manifest configured (CRA_CSV_MANIFEST is empty); "
            "pass manifest= explicitly to download an edition."
        )
    # The label becomes a directory name (and a temp-dir prefix) under the CRA-data
    # root, so validate it for path safety before any path is built (immutability
    # is enforced below; this guards against traversal from an unsafe label).
    validate_edition_label(label)
    for entry in active_manifest:
        _validate_filename(entry.filename)

    resolved_cra_data_dir = (
        cra_data_dir if cra_data_dir is not None else get_settings().cra_data_dir
    )
    _sleep: _SleepFn = sleep if sleep is not None else _default_sleep

    target_dir = resolved_cra_data_dir / label

    # By default an edition is immutable: refuse if it already exists on
    # disk or is registered. ``overwrite=True`` (an explicit operator "re-download
    # and replace") skips these guards and re-registers the row in place below.
    if not overwrite:
        existing_row = get_edition(label, db_path=db_path)
        if existing_row is not None:
            _logger.warning("cra_edition_download_refused_existing_row", label=label)
            raise EditionAlreadyExistsError(
                f"CRA edition {label!r} is already registered; refusing to re-download"
            )
        if target_dir.exists():
            _logger.warning(
                "cra_edition_download_refused_existing_dir", label=label, path=str(target_dir)
            )
            raise EditionAlreadyExistsError(
                f"CRA edition directory {target_dir} already exists; refusing to overwrite"
            )

    resolved_cra_data_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix=f".download-{label}-", dir=resolved_cra_data_dir))

    own_client = client is None
    http_client = client if client is not None else httpx.Client(timeout=timeout_seconds)

    _logger.info("cra_edition_download_started", label=label, file_count=len(active_manifest))

    try:
        try:
            file_hashes: list[tuple[str, str]] = []
            total = len(active_manifest)
            for index, entry in enumerate(active_manifest, start=1):
                # Cooperative cancellation checkpoint: honour a stop request
                # before starting each fetch so shutdown is prompt.
                if cancel_requested is not None and cancel_requested():
                    raise DownloadCancelledError(
                        f"CRA edition {label!r} download cancelled after "
                        f"{index - 1} of {total} files"
                    )
                content = _fetch_with_retry(
                    http_client,
                    entry.url,
                    max_attempts=max_attempts,
                    backoff_seconds=backoff_seconds,
                    sleep=_sleep,
                )
                (tmp_dir / entry.filename).write_bytes(content)
                file_hashes.append((entry.filename, hashlib.sha256(content).hexdigest()))
                if progress is not None:
                    progress(int(index * 100 / total))
        except DownloadCancelledError:
            # Cancellation is not a failure: clean up the temp dir and re-raise
            # as-is so the worker can tell it apart from a real download error.
            shutil.rmtree(tmp_dir, ignore_errors=True)
            _logger.info("cra_edition_download_cancelled", label=label)
            raise
        except Exception as exc:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            _logger.error("cra_edition_download_failed", label=label, error=str(exc))
            raise DownloadFailedError(
                f"Failed to download CRA edition {label!r}: {exc}; "
                "no partial edition was left on disk"
            ) from exc
    finally:
        if own_client:
            http_client.close()

    checksum = _combined_checksum(file_hashes)

    # Assemble the consolidated tax-config artifact from the just-downloaded CSVs
    # and write it into the edition directory. Best-effort: if the
    # CSV format has drifted and parsing fails, log and continue — the engine
    # still reads the CSVs at run time in this slice, so a missing config never
    # blocks a download (the config becomes the engine's input in a later phase).
    # Written into the temp dir so it moves into place atomically with the CSVs.
    try:
        from payette.engine.tax_config import build_and_write_edition_config

        build_and_write_edition_config(
            tmp_dir,
            label=label,
            effective_start=effective_start,
            csv_source_checksum=checksum,
            builder="downloader",
        )
        _logger.info("cra_edition_config_assembled", label=label)
    except Exception as exc:
        _logger.warning("cra_edition_config_assembly_skipped", label=label, error=str(exc))

    # On overwrite, a non-empty ``target_dir`` blocks the atomic rename (Windows),
    # so remove the old edition directory first. The replacement files are already
    # complete in ``tmp_dir``, so the window with no edition on disk is momentary.
    if overwrite and target_dir.exists():
        shutil.rmtree(target_dir, ignore_errors=True)

    try:
        tmp_dir.replace(target_dir)
    except OSError as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        _logger.error("cra_edition_download_move_failed", label=label, error=str(exc))
        raise DownloadFailedError(
            f"Failed to place downloaded CRA edition {label!r} into {target_dir}: {exc}"
        ) from exc

    downloaded_at = datetime.now(UTC)
    if overwrite:
        # Re-register in place (updates the existing row, preserving its id so
        # pay_run.edition_id foreign keys stay valid); never a race-refuse.
        edition = register_or_replace_edition(
            label,
            effective_start,
            source_checksum=checksum,
            downloaded_at=downloaded_at,
            db_path=db_path,
        )
    else:
        try:
            edition = register_edition(
                label,
                effective_start,
                source_checksum=checksum,
                downloaded_at=downloaded_at,
                db_path=db_path,
            )
        except DuplicateEditionError as exc:
            # Lost a race: another process registered this label between our
            # pre-check and now. Discard our download rather than leaving an
            # unregistered directory or touching the winning registration.
            shutil.rmtree(target_dir, ignore_errors=True)
            _logger.error("cra_edition_register_race_detected", label=label)
            raise EditionAlreadyExistsError(
                f"CRA edition {label!r} was registered concurrently; discarded this download"
            ) from exc

    _logger.info(
        "cra_edition_download_succeeded",
        label=label,
        file_count=len(active_manifest),
        checksum=checksum,
    )
    return edition


def combined_checksum_for_dir(csv_dir: Path) -> str:
    """Return the combined checksum over the ``*.csv`` files in ``csv_dir``.

    Uses the same scheme as :func:`download_edition` (so a config built from an
    already-downloaded edition directory records the same ``csv_source_checksum``
    as one built by the live fetch). Producer-side provenance helper.

    Args:
        csv_dir: An edition directory of CRA CSVs.

    Returns:
        The combined SHA-256 checksum; empty-safe (an empty dir yields the
        checksum of an empty file list).
    """
    file_hashes = [
        (p.name, hashlib.sha256(p.read_bytes()).hexdigest())
        for p in sorted(csv_dir.glob("*.csv"), key=lambda p: p.name)
    ]
    return _combined_checksum(file_hashes)


def fetch_edition_csvs(
    dest_dir: Path,
    *,
    manifest: Sequence[ManifestEntry],
    client: httpx.Client | None = None,
    timeout_seconds: float = 30.0,
    max_attempts: int = 3,
    backoff_seconds: float = 1.0,
    sleep: _SleepFn | None = None,
) -> str:
    """Fetch an edition's CRA CSVs into ``dest_dir``; return their combined checksum.

    A database-free, registration-free fetch for the ``build-tax-config`` producer
    pipeline. Unlike :func:`download_edition` it does not touch
    any vault, does not assemble a config, and writes directly into ``dest_dir``
    (created if absent) — the caller (the producer CLI) then runs
    :func:`payette.engine.tax_config.build_edition_config` over the directory. It is
    **never** used by the shipped app (the app fetches an already-built, signed
    config from the repo); it exists for CI and dev tooling.

    Args:
        dest_dir: Directory the CSVs are written into (created if needed).
        manifest: The edition's CSV manifest (see :func:`manifest_for_edition`).
        client: An optional pre-built ``httpx.Client``; one is created and closed
            when omitted.
        timeout_seconds: Per-request timeout for a created client.
        max_attempts: Retry attempts per file.
        backoff_seconds: Base backoff between retries.
        sleep: Injectable sleep (tests pass a no-op).

    Returns:
        The combined checksum over the fetched files (same scheme as
        :func:`download_edition`), suitable for the config's ``csv_source_checksum``.

    Raises:
        EmptyManifestError: If ``manifest`` is empty.
        DownloadFailedError: If any file cannot be fetched.
    """
    if not manifest:
        raise EmptyManifestError("Cannot fetch an edition with an empty manifest.")
    for entry in manifest:
        _validate_filename(entry.filename)

    dest_dir.mkdir(parents=True, exist_ok=True)
    _sleep = sleep if sleep is not None else _default_sleep
    own_client = client is None
    http_client = client if client is not None else httpx.Client(timeout=timeout_seconds)
    try:
        file_hashes: list[tuple[str, str]] = []
        for entry in manifest:
            try:
                content = _fetch_with_retry(
                    http_client,
                    entry.url,
                    max_attempts=max_attempts,
                    backoff_seconds=backoff_seconds,
                    sleep=_sleep,
                )
            except Exception as exc:
                raise DownloadFailedError(
                    f"Failed to fetch CRA CSV {entry.filename!r} from {entry.url}: {exc}"
                ) from exc
            (dest_dir / entry.filename).write_bytes(content)
            file_hashes.append((entry.filename, hashlib.sha256(content).hexdigest()))
    finally:
        if own_client:
            http_client.close()
    return _combined_checksum(file_hashes)
