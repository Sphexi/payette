"""Tests for ``src/payette/engine/editions.py`` — CRA edition versioning.

Covers edition resolution:

* :func:`register_edition` persists an edition and returns it with an ``id``.
* :func:`resolve` returns the edition whose ``effective_start`` is the latest
  one on or before the pay date, including the exact boundary date.
* A pay date before any edition raises :class:`NoEditionError` — no invented
  default.
* Registering a duplicate label is refused and never overwrites — it
  raises :class:`DuplicateEditionError` and leaves the original row intact.

Fully synchronous. Each test uses an isolated file-backed SQLite database under
``tmp_path`` and drives the module's own helpers (no raw SQLite, all SQL
parameterized).
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, datetime
from pathlib import Path

import pytest

from payette.db import init_db
from payette.engine.editions import (
    DuplicateEditionError,
    Edition,
    InvalidEditionLabelError,
    NoEditionError,
    NoEditionForYearError,
    clear_edition_cache,
    get_edition,
    list_editions,
    register_edition,
    resolve,
    validate_edition_label,
)

# The two 2026 editions used across the tests: the January edition takes effect
# 2026-01-01, the July edition 2026-07-01 (T4127 is reissued each Jan and Jul).
_JAN_LABEL = "2026-01"
_JUL_LABEL = "2026-07"
_JAN_START = date(2026, 1, 1)
_JUL_START = date(2026, 7, 1)


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    """A path to a fresh, migrated SQLite database for a single test."""
    return tmp_path / "payette_editions_test.db"


@pytest.fixture(autouse=True)
def _isolate_resolve_cache() -> Iterator[None]:
    """Clear the process-local resolve cache before and after each test.

    The cache is keyed by database target, so cross-test bleed is not possible,
    but clearing keeps each test hermetic regardless of ordering.
    """
    clear_edition_cache()
    yield
    clear_edition_cache()


def _seed_two_editions(db_path: Path) -> tuple[Edition, Edition]:
    """Create the DB and register the January and July 2026 editions."""
    init_db(db_path)
    jan = register_edition(
        _JAN_LABEL,
        _JAN_START,
        source_checksum="jan-checksum",
        downloaded_at=datetime(2026, 1, 1, 8, 0, 0),
        db_path=db_path,
    )
    jul = register_edition(
        _JUL_LABEL,
        _JUL_START,
        source_checksum="jul-checksum",
        downloaded_at=datetime(2026, 7, 1, 8, 0, 0),
        db_path=db_path,
    )
    return jan, jul


class TestRegisterEdition:
    """Persisting new editions and refusing to overwrite existing ones."""

    def test_persists_and_returns_the_row_fully_populated(self, db_path: Path) -> None:
        init_db(db_path)

        edition = register_edition(
            _JAN_LABEL,
            _JAN_START,
            source_checksum="abc123",
            downloaded_at=datetime(2026, 1, 1, 12, 30, 0),
            db_path=db_path,
        )

        assert edition.id >= 1
        assert edition.label == _JAN_LABEL
        assert edition.effective_start == _JAN_START
        assert edition.source_checksum == "abc123"
        assert edition.downloaded_at == datetime(2026, 1, 1, 12, 30, 0)

        # The persisted row round-trips through a fresh read.
        fetched = get_edition(_JAN_LABEL, db_path=db_path)
        assert fetched == edition

    def test_checksum_and_downloaded_at_are_optional(self, db_path: Path) -> None:
        init_db(db_path)

        edition = register_edition(_JAN_LABEL, _JAN_START, db_path=db_path)

        assert edition.source_checksum is None
        assert edition.downloaded_at is None

    def test_duplicate_label_is_refused_and_leaves_the_original_row_untouched(
        self, db_path: Path
    ) -> None:
        init_db(db_path)
        original = register_edition(
            _JAN_LABEL, _JAN_START, source_checksum="original", db_path=db_path
        )

        # Attempt to overwrite with a different effective_start and checksum.
        with pytest.raises(DuplicateEditionError):
            register_edition(
                _JAN_LABEL,
                date(2026, 3, 1),
                source_checksum="tampered",
                db_path=db_path,
            )

        fetched = get_edition(_JAN_LABEL, db_path=db_path)
        assert fetched == original
        assert fetched is not None
        assert fetched.effective_start == _JAN_START
        assert fetched.source_checksum == "original"
        assert len(list_editions(db_path=db_path)) == 1


class TestResolve:
    """Selecting the edition in effect for a given pay date."""

    def test_before_the_boundary_returns_the_earlier_edition(self, db_path: Path) -> None:
        jan, _jul = _seed_two_editions(db_path)

        assert resolve(date(2026, 6, 30), db_path=db_path) == jan

    def test_on_the_january_boundary_is_inclusive(self, db_path: Path) -> None:
        jan, _jul = _seed_two_editions(db_path)

        assert resolve(_JAN_START, db_path=db_path) == jan

    def test_on_the_july_boundary_the_july_edition_takes_over(self, db_path: Path) -> None:
        _jan, jul = _seed_two_editions(db_path)

        assert resolve(_JUL_START, db_path=db_path) == jul

    def test_well_after_july_still_resolves_to_the_july_edition(self, db_path: Path) -> None:
        _jan, jul = _seed_two_editions(db_path)

        assert resolve(date(2026, 12, 15), db_path=db_path) == jul

    def test_before_any_edition_raises_no_edition_error(self, db_path: Path) -> None:
        _seed_two_editions(db_path)

        with pytest.raises(NoEditionError):
            resolve(date(2025, 12, 31), db_path=db_path)

    def test_with_no_editions_registered_at_all_raises_no_edition_error(
        self, db_path: Path
    ) -> None:
        init_db(db_path)

        with pytest.raises(NoEditionError):
            resolve(date(2026, 6, 1), db_path=db_path)

    def test_a_newly_registered_edition_invalidates_a_previously_cached_resolve(
        self, db_path: Path
    ) -> None:
        _jan, _jul = _seed_two_editions(db_path)

        # Prime the cache: a December date resolves to July.
        first = resolve(date(2026, 12, 15), db_path=db_path)
        assert first.label == _JUL_LABEL

        # Register a later edition covering that date; the cache must not be stale.
        register_edition("2026-10", date(2026, 10, 1), db_path=db_path)
        second = resolve(date(2026, 12, 15), db_path=db_path)

        assert second.label == "2026-10"


class TestResolveTaxYearGuard:
    """An edition never covers a pay date in a later calendar year."""

    def test_next_year_pay_date_with_only_prior_year_editions_is_refused(
        self, db_path: Path
    ) -> None:
        _seed_two_editions(db_path)

        with pytest.raises(NoEditionForYearError, match="2027-01"):
            resolve(date(2027, 1, 1), db_path=db_path)

    def test_next_year_edition_covers_its_own_first_pay_date(self, db_path: Path) -> None:
        _seed_two_editions(db_path)
        next_year = register_edition("2027-01", date(2027, 1, 1), db_path=db_path)

        assert resolve(date(2027, 1, 1), db_path=db_path) == next_year

    def test_next_year_edition_installed_early_leaves_december_on_current_year(
        self, db_path: Path
    ) -> None:
        _jan, jul = _seed_two_editions(db_path)
        register_edition("2027-01", date(2027, 1, 1), db_path=db_path)

        assert resolve(date(2026, 12, 31), db_path=db_path) == jul


class TestListEditions:
    """Listing all recorded editions."""

    def test_ordered_by_effective_start_regardless_of_registration_order(
        self, db_path: Path
    ) -> None:
        # Register out of chronological order to prove the ordering is by date.
        init_db(db_path)
        register_edition(_JUL_LABEL, _JUL_START, db_path=db_path)
        register_edition(_JAN_LABEL, _JAN_START, db_path=db_path)

        editions = list_editions(db_path=db_path)

        assert [e.label for e in editions] == [_JAN_LABEL, _JUL_LABEL]


class TestValidateEditionLabel:
    """The edition label is a filesystem path segment, so it must be traversal-safe."""

    def test_valid_labels_pass_through(self) -> None:
        for label in ("2026-01", "2026-07", "2027-01"):
            assert validate_edition_label(label) == label

    @pytest.mark.parametrize(
        "label",
        [
            "",
            "..",
            "../evil",
            "..\\evil",
            "2026/01",
            "2026\\01",
            "/abs/path",
            "C:\\Windows",
            ".hidden",
            "a/../b",
        ],
    )
    def test_unsafe_labels_are_rejected(self, label: str) -> None:
        with pytest.raises(InvalidEditionLabelError):
            validate_edition_label(label)

    def test_register_edition_rejects_unsafe_label(self, db_path: Path) -> None:
        init_db(db_path)
        with pytest.raises(InvalidEditionLabelError):
            register_edition("../escape", _JAN_START, db_path=db_path)
        # Nothing was persisted.
        assert list_editions(db_path=db_path) == []
