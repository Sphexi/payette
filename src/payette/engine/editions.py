# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""CRA rate-data edition versioning.

The CRA publishes T4127 payroll-deduction formulas twice a year (a January and a
July edition); rates change yearly. Payette models each published set of rate
data as an **edition** — an effective-date label (e.g. ``"2026-01"``) plus the
start date it takes effect, a checksum of the downloaded data, and the timestamp
of the successful fetch. Editions are recorded in the ``cra_edition`` table and
the underlying CSVs live under ``cra_data/<label>/`` (written by the downloader,
which is a separate concern from this module).

Two principles govern everything here:

* **Editions are edition-versioned and immutable.** Each pay run pins
  the edition used so historical runs reproduce exactly. New editions are
  *added, never overwritten*: :func:`register_edition` refuses to replace an
  existing label rather than mutating recorded rate data.
* **No invented tax/file logic.** :func:`resolve` returns the edition
  actually in effect for a pay date, or raises :class:`NoEditionError`. It never
  guesses, falls back to a default, or silently picks a wrong edition when no
  edition covers the date.

This module owns only edition *metadata* and its resolution — it does not read,
parse, or interpret the CRA CSV data itself (that is the loader/engine, later
sessions). All database access goes through the shared, parameterized helpers in
:mod:`payette.db`; this module never opens raw SQLite or interpolates SQL.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path
from threading import Lock

from pydantic import BaseModel, ConfigDict

from payette.db import connect, execute, fetch_all, fetch_one
from payette.logging import get_logger

_logger = get_logger("payette.engine.editions")


class EditionError(Exception):
    """Base class for all edition-versioning errors."""


class NoEditionError(EditionError):
    """Raised when no CRA edition is in effect for a requested pay date.

    Signals that :func:`resolve` found no edition whose ``effective_start`` is on
    or before the pay date. The caller must stop rather than proceed
    with an unknown or invented edition.
    """


class NoEditionForYearError(NoEditionError):
    """Raised when the only editions in effect for a pay date belong to an earlier year.

    An edition carries one calendar year's rates and annual maximums, so a pay date
    is never calculated with another year's edition.
    """

    def __init__(self, pay_date: date, latest: Edition) -> None:
        self.pay_date = pay_date
        self.tax_year = pay_date.year
        self.latest_label = latest.label
        super().__init__(
            f"No {pay_date.year} tax edition is installed for pay date "
            f"{pay_date.isoformat()} (the latest installed edition is {latest.label}). "
            f"Install the {pay_date.year}-01 tax configuration (Tools → Update Tax "
            "Configuration) before running payroll for this date."
        )


class DuplicateEditionError(EditionError):
    """Raised when registering an edition whose label already exists.

    Recorded editions are immutable and are never overwritten.
    The existing row is left untouched; the caller must choose a new label or
    treat the edition as already present.
    """


class InvalidEditionLabelError(EditionError):
    """Raised when an edition label is unsafe to use as a directory name.

    An edition label is used verbatim as a filesystem path segment
    (``cra_data/<label>/``), so it must never be able to escape that directory.
    Empty labels, absolute or drive-qualified paths, and labels containing a path
    separator or a ``..`` segment are rejected before any path is built or any row
    persisted.
    """


# An edition label must be a single safe path segment. The canonical labels are
# ``YYYY-MM`` (e.g. ``2026-01``); this allowlist (alphanumeric start, then
# alphanumerics / ``.`` ``_`` ``-``) admits those while forbidding path
# separators, leading dots, and traversal.
_EDITION_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def validate_edition_label(label: str) -> str:
    """Return ``label`` unchanged if it is a safe path segment, else raise.

    The label becomes a directory name under the CRA-data root, so this guards the
    download write-path and the engine read-path against traversal (a label such
    as ``..\\..\\Windows`` or an absolute path). Called by
    :func:`register_edition` (so a malformed label can never be persisted) and by
    the downloader before it builds ``cra_data/<label>/``.

    Args:
        label: The candidate edition label.

    Returns:
        The label unchanged when valid.

    Raises:
        InvalidEditionLabelError: If the label is empty, absolute, or contains a
            path separator or ``..`` segment.
    """
    candidate = Path(label)
    if (
        not label
        or ".." in candidate.parts
        or candidate.is_absolute()
        or candidate.name != label
        or _EDITION_LABEL_RE.match(label) is None
    ):
        raise InvalidEditionLabelError(f"Unsafe edition label: {label!r}")
    return label


class Edition(BaseModel):
    """A single, immutable CRA rate-data edition (one ``cra_edition`` row).

    Mirrors the ``cra_edition`` table. The
    model is frozen because a persisted edition never changes: pay runs pin an
    edition so historical runs reproduce exactly.

    Attributes:
        id: The database primary key of the ``cra_edition`` row.
        label: The effective-date label identifying the edition, e.g.
            ``"2026-01"`` (January edition) or ``"2026-07"`` (July edition).
            Unique across all editions.
        effective_start: The calendar date on which this edition takes effect.
            An edition applies to every pay date on or after its
            ``effective_start`` until a later edition's ``effective_start``.
        source_checksum: Checksum of the downloaded CRA data for this edition,
            used to detect drift or re-downloads. ``None`` until recorded.
        downloaded_at: Timestamp of the successful CRA data fetch that produced
            this edition. ``None`` until recorded.
    """

    model_config = ConfigDict(frozen=True)

    id: int
    label: str
    effective_start: date
    source_checksum: str | None = None
    downloaded_at: datetime | None = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Edition:
        """Build an :class:`Edition` from a ``cra_edition`` result row.

        Parses the TEXT ISO date/timestamp columns back into ``date`` /
        ``datetime`` objects. ``effective_start`` is required; ``source_checksum``
        and ``downloaded_at`` may be ``NULL``.

        Args:
            row: A :class:`sqlite3.Row` selecting, in order, ``id``, ``label``,
                ``effective_start``, ``source_checksum``, ``downloaded_at``.

        Returns:
            The corresponding :class:`Edition`.
        """
        checksum_raw = row["source_checksum"]
        downloaded_at_raw = row["downloaded_at"]
        return cls(
            id=int(row["id"]),
            label=str(row["label"]),
            effective_start=date.fromisoformat(str(row["effective_start"])),
            source_checksum=None if checksum_raw is None else str(checksum_raw),
            downloaded_at=(
                None
                if downloaded_at_raw is None
                else datetime.fromisoformat(str(downloaded_at_raw))
            ),
        )


# Columns selected for every edition read, in the order :meth:`Edition.from_row`
# expects. Centralised so the projection and the parser never drift apart.
_EDITION_COLUMNS = "id, label, effective_start, source_checksum, downloaded_at"

# Process-local cache of resolved editions, keyed by (database target, pay date).
# resolve() is called once per pay run and again whenever a historical run is
# reproduced, so caching avoids repeat lookups. The cache holds only immutable
# Edition rows and is cleared whenever a new edition is registered (a write is
# the only thing that can change what a given pay date resolves to), so it can
# never return a stale answer. Keyed by database target as well so tests and
# environments pointing at different databases never share entries.
_resolve_cache: dict[tuple[str, str], Edition] = {}

# Guards the resolve cache. resolve() runs on the GUI thread while
# register_edition() (which clears the cache) may run on the download worker
# thread, so the read/write/clear are serialised — mirroring the deliberate lock
# on interface._cra_cache. Individual dict ops are GIL-atomic, but the lock keeps
# the two caches' concurrency stories consistent and future-proofs the invariant.
_resolve_cache_lock = Lock()


def _cache_key(db_path: Path | str | None, pay_date: date) -> tuple[str, str]:
    """Return the cache key for a resolve lookup.

    Args:
        db_path: The database target passed to :func:`resolve` (``None`` for the
            process-configured default).
        pay_date: The pay date being resolved.

    Returns:
        A ``(database-target, pay-date)`` tuple used as the cache key. The same
        ``db_path`` argument always maps to the same database within a process,
        so keying on its string form is sufficient to isolate databases.
    """
    return (repr(db_path), pay_date.isoformat())


# Callbacks run whenever an edition is registered or replaced. The engine
# boundary registers its per-edition data cache here, because it imports this
# module and so cannot be imported from it.
_edition_data_hooks: list[Callable[[], None]] = []


def on_edition_data_changed(hook: Callable[[], None]) -> None:
    """Run ``hook`` whenever an edition's registration or on-disk data changes."""
    if hook not in _edition_data_hooks:
        _edition_data_hooks.append(hook)


def clear_edition_cache() -> None:
    """Clear the process-local resolve cache and every edition-data cache.

    Called automatically by :func:`register_edition` after a successful write.
    Also exposed for tests and for any caller that mutates ``cra_edition`` out of
    band, to guarantee subsequent :func:`resolve` calls read fresh data.
    """
    with _resolve_cache_lock:
        _resolve_cache.clear()
    for hook in _edition_data_hooks:
        hook()


def resolve(pay_date: date, *, db_path: Path | str | None = None) -> Edition:
    """Return the CRA edition in effect for ``pay_date``.

    The in-effect edition is the one with the latest ``effective_start`` that is
    on or before ``pay_date`` — i.e. the most recent edition that had taken
    effect by that date. Results are cached per database target and pay date
    (see :data:`_resolve_cache`); the cache is invalidated on every registration.

    Args:
        pay_date: The pay date to resolve an edition for.
        db_path: Optional database target, forwarded to
            :func:`payette.db.connect`. Defaults to the process-configured
            database when omitted.

    Returns:
        The :class:`Edition` in effect for ``pay_date``.

    Raises:
        NoEditionError: If no edition's ``effective_start`` is on or before
            ``pay_date`` — never guess or fall back to a default.
        NoEditionForYearError: If the best match took effect in an earlier calendar
            year than ``pay_date``.
    """
    key = _cache_key(db_path, pay_date)
    with _resolve_cache_lock:
        cached = _resolve_cache.get(key)
    if cached is not None:
        return cached

    # effective_start is stored as a zero-padded ISO date (YYYY-MM-DD), so a
    # lexical string comparison is equivalent to a chronological one.
    with connect(db_path) as conn:
        row = fetch_one(
            conn,
            f"SELECT {_EDITION_COLUMNS} FROM cra_edition "
            "WHERE effective_start <= ? "
            "ORDER BY effective_start DESC, id DESC LIMIT 1",
            (pay_date.isoformat(),),
        )

    if row is None:
        _logger.warning("cra_edition_unresolved", pay_date=pay_date.isoformat())
        raise NoEditionError(f"No CRA edition is in effect for pay date {pay_date.isoformat()}")

    edition = Edition.from_row(row)
    if edition.effective_start.year != pay_date.year:
        _logger.warning(
            "cra_edition_wrong_year",
            pay_date=pay_date.isoformat(),
            latest_label=edition.label,
        )
        raise NoEditionForYearError(pay_date, edition)
    with _resolve_cache_lock:
        _resolve_cache[key] = edition
    _logger.debug(
        "cra_edition_resolved",
        pay_date=pay_date.isoformat(),
        label=edition.label,
        effective_start=edition.effective_start.isoformat(),
    )
    return edition


def list_editions(*, db_path: Path | str | None = None) -> list[Edition]:
    """Return all recorded editions, oldest effective date first.

    Args:
        db_path: Optional database target, forwarded to
            :func:`payette.db.connect`. Defaults to the process-configured
            database when omitted.

    Returns:
        Every :class:`Edition` in ``cra_edition``, ordered by ``effective_start``
        ascending (ties broken by ``id``). Empty if none are recorded.
    """
    with connect(db_path) as conn:
        rows = fetch_all(
            conn,
            f"SELECT {_EDITION_COLUMNS} FROM cra_edition ORDER BY effective_start ASC, id ASC",
        )
    return [Edition.from_row(row) for row in rows]


def get_edition(label: str, *, db_path: Path | str | None = None) -> Edition | None:
    """Return the edition with ``label``, or ``None`` if it is not recorded.

    Args:
        label: The edition label to look up, e.g. ``"2026-01"``.
        db_path: Optional database target, forwarded to
            :func:`payette.db.connect`. Defaults to the process-configured
            database when omitted.

    Returns:
        The matching :class:`Edition`, or ``None`` when no edition has that label.
    """
    with connect(db_path) as conn:
        row = fetch_one(
            conn,
            f"SELECT {_EDITION_COLUMNS} FROM cra_edition WHERE label = ?",
            (label,),
        )
    return None if row is None else Edition.from_row(row)


def register_edition(
    label: str,
    effective_start: date,
    *,
    source_checksum: str | None = None,
    downloaded_at: datetime | None = None,
    db_path: Path | str | None = None,
) -> Edition:
    """Record a new CRA edition and return the persisted row.

    Intended to be called by the CRA data downloader after a successful fetch, to
    persist the edition's metadata. An edition is immutable once
    written, so a ``label`` that already exists is **never** overwritten — this
    raises :class:`DuplicateEditionError` and leaves the existing row untouched.

    Args:
        label: The effective-date label for the edition, e.g. ``"2026-07"``. Must
            be unique.
        effective_start: The date on which the edition takes effect. Stored as a
            zero-padded ISO date string.
        source_checksum: Optional checksum of the downloaded CRA data.
        downloaded_at: Optional timestamp of the successful fetch. Stored as an
            ISO-8601 string when provided.
        db_path: Optional database target, forwarded to
            :func:`payette.db.connect`. Defaults to the process-configured
            database when omitted.

    Returns:
        The persisted :class:`Edition`, including its assigned ``id``.

    Raises:
        DuplicateEditionError: If an edition with ``label`` already exists. The
            existing edition is not modified.
        InvalidEditionLabelError: If ``label`` is not a safe path segment.
    """
    validate_edition_label(label)
    downloaded_at_text = None if downloaded_at is None else downloaded_at.isoformat()

    with connect(db_path) as conn:
        try:
            cursor = execute(
                conn,
                "INSERT INTO cra_edition (label, effective_start, source_checksum, downloaded_at) "
                "VALUES (?, ?, ?, ?)",
                (label, effective_start.isoformat(), source_checksum, downloaded_at_text),
            )
        except sqlite3.IntegrityError as exc:
            # The UNIQUE constraint on `label` fired: the edition already exists.
            # Never overwrite recorded rate data.
            raise DuplicateEditionError(
                f"CRA edition {label!r} already exists and is immutable; not overwriting"
            ) from exc

        new_id = cursor.lastrowid
        row = fetch_one(
            conn,
            f"SELECT {_EDITION_COLUMNS} FROM cra_edition WHERE id = ?",
            (new_id,),
        )

    # A row inserted moments ago in the same connection must be readable back.
    if row is None:  # pragma: no cover - internal invariant
        raise EditionError(f"CRA edition {label!r} vanished immediately after insert")
    edition = Edition.from_row(row)

    # A new edition can change what future pay dates resolve to; drop cached
    # answers so the next resolve() reflects it.
    clear_edition_cache()

    _logger.info(
        "cra_edition_registered",
        label=edition.label,
        effective_start=edition.effective_start.isoformat(),
        has_checksum=edition.source_checksum is not None,
    )
    return edition


def register_or_replace_edition(
    label: str,
    effective_start: date,
    *,
    source_checksum: str | None = None,
    downloaded_at: datetime | None = None,
    db_path: Path | str | None = None,
) -> Edition:
    """Register ``label``, or update its existing row in place, and return it.

    Unlike :func:`register_edition` (which enforces immutability by
    refusing a duplicate label), this **re-registers** an edition into the
    current database: if a row with ``label`` already exists it is **updated in
    place** (its ``id`` is preserved so any ``pay_run.edition_id`` foreign keys
    stay valid); otherwise a new row is inserted.

    This is the primitive behind the overwrite / register-from-disk
    flows — e.g. registering CRA data that is present on disk (shared across
    vaults) but not yet recorded in *this* vault (the cross-vault "data on disk
    but unregistered" case), or refreshing an edition's checksum after a
    re-download. Callers that must protect finalized historical runs from a
    silent content change should check the finalized-run count first (see
    ``services.tax_config_service``) — this function itself does not guard.

    Args:
        label: The edition label (must be a safe path segment).
        effective_start: The date the edition takes effect.
        source_checksum: Optional checksum of the edition's data.
        downloaded_at: Optional timestamp of the fetch/registration.
        db_path: Optional database target.

    Returns:
        The persisted :class:`Edition` (new or updated).

    Raises:
        InvalidEditionLabelError: If ``label`` is not a safe path segment.
    """
    validate_edition_label(label)
    downloaded_at_text = None if downloaded_at is None else downloaded_at.isoformat()

    with connect(db_path) as conn:
        existing = fetch_one(
            conn,
            "SELECT id FROM cra_edition WHERE label = ?",
            (label,),
        )
        if existing is None:
            execute(
                conn,
                "INSERT INTO cra_edition (label, effective_start, source_checksum, downloaded_at) "
                "VALUES (?, ?, ?, ?)",
                (label, effective_start.isoformat(), source_checksum, downloaded_at_text),
            )
            action = "inserted"
        else:
            execute(
                conn,
                "UPDATE cra_edition "
                "SET effective_start = ?, source_checksum = ?, downloaded_at = ? "
                "WHERE label = ?",
                (effective_start.isoformat(), source_checksum, downloaded_at_text, label),
            )
            action = "updated"

        row = fetch_one(
            conn,
            f"SELECT {_EDITION_COLUMNS} FROM cra_edition WHERE label = ?",
            (label,),
        )

    if row is None:  # pragma: no cover - internal invariant
        raise EditionError(f"CRA edition {label!r} vanished immediately after upsert")
    edition = Edition.from_row(row)

    clear_edition_cache()
    _logger.info(
        "cra_edition_registered_or_replaced",
        label=edition.label,
        action=action,
        effective_start=edition.effective_start.isoformat(),
        has_checksum=edition.source_checksum is not None,
    )
    return edition
