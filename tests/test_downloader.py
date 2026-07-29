"""Tests for ``src/payette/engine/downloader.py`` — sync CRA CSV downloader.

Covers the downloader's behavior, network fully mocked via
``httpx.MockTransport`` (no real HTTP, no extra test dependency, no calls to
canada.ca):

* Calling with an empty-manifest placeholder raises
  :class:`EmptyManifestError` **before any network call is attempted**.
* A successful download writes every manifest file under
  ``cra_data/<label>/`` verbatim, computes the documented checksum, and
  registers the edition.
* Re-running an already-downloaded/registered label refuses and never
  overwrites what is on disk or in the database.
* A mid-download failure leaves no partial edition directory behind and does
  not register the edition.
* Transient (5xx / transport) failures are retried and can still succeed;
  permanent (4xx) failures are not retried.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from datetime import date
from pathlib import Path

import httpx
import pytest

from payette.db import init_db
from payette.engine.downloader import (
    DownloadCancelledError,
    DownloaderError,
    DownloadFailedError,
    EditionAlreadyExistsError,
    EmptyManifestError,
    ManifestEntry,
    download_edition,
)
from payette.engine.editions import InvalidEditionLabelError, get_edition, list_editions

_LABEL = "2026-01"
_EFFECTIVE_START = date(2026, 1, 1)

_FILE_A = b"header1,header2\nvalue1,value2\n"
_FILE_B = b"\xff\xfeUTF-16-ish garbage, deliberately not valid UTF-8 alone"

_MANIFEST: tuple[ManifestEntry, ...] = (
    ManifestEntry(filename="a.csv", url="https://example.invalid/a.csv"),
    ManifestEntry(filename="b.csv", url="https://example.invalid/b.csv"),
)


def _no_sleep(_seconds: float) -> None:
    """Backoff stand-in that never actually sleeps, so retry tests stay fast."""


def _happy_handler(request: httpx.Request) -> httpx.Response:
    """Serve the two fake manifest files; 404 for anything unexpected."""
    if request.url == httpx.URL(_MANIFEST[0].url):
        return httpx.Response(200, content=_FILE_A)
    if request.url == httpx.URL(_MANIFEST[1].url):
        return httpx.Response(200, content=_FILE_B)
    return httpx.Response(404)


def _expected_checksum(files: Sequence[tuple[str, bytes]]) -> str:
    """Recompute the combined checksum independently of the module under test.

    Matches the documented scheme: sort (filename, sha256-hex) pairs by
    filename, join as "name:digest" lines, sha256 the joined text.
    """
    pairs = sorted(
        ((name, hashlib.sha256(content).hexdigest()) for name, content in files),
        key=lambda pair: pair[0],
    )
    text = "\n".join(f"{name}:{digest}" for name, digest in pairs)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    """A path to a fresh, file-backed SQLite database for a single test."""
    return tmp_path / "payette_downloader_test.db"


@pytest.fixture
def cra_data_dir(tmp_path: Path) -> Path:
    """Root directory CRA editions are written under, not yet created."""
    return tmp_path / "cra_data"


class TestEmptyManifest:
    """The placeholder state: no manifest configured yet."""

    def test_raises_before_any_network_call(self, db_path: Path, cra_data_dir: Path) -> None:
        init_db(db_path)

        def _unreachable(request: httpx.Request) -> httpx.Response:
            raise AssertionError("network must not be called for an empty manifest")

        client = httpx.Client(transport=httpx.MockTransport(_unreachable))

        with pytest.raises(EmptyManifestError):
            download_edition(
                _LABEL,
                _EFFECTIVE_START,
                manifest=(),
                cra_data_dir=cra_data_dir,
                db_path=db_path,
                client=client,
            )
        client.close()

        assert not cra_data_dir.exists()
        assert get_edition(_LABEL, db_path=db_path) is None

    def test_unsafe_label_is_rejected_before_any_network_or_write(
        self, db_path: Path, cra_data_dir: Path
    ) -> None:
        init_db(db_path)

        def _unreachable(request: httpx.Request) -> httpx.Response:
            raise AssertionError("network must not be called for an unsafe label")

        client = httpx.Client(transport=httpx.MockTransport(_unreachable))

        with pytest.raises(InvalidEditionLabelError):
            download_edition(
                "../escape",
                _EFFECTIVE_START,
                manifest=_MANIFEST,
                cra_data_dir=cra_data_dir,
                db_path=db_path,
                client=client,
            )
        client.close()

        # No directory created outside (or inside) the data root, nothing registered.
        assert list_editions(db_path=db_path) == []


class TestCooperativeCancellation:
    """``cancel_requested`` stops the download promptly and leaves no partial state."""

    def test_cancel_before_first_file_downloads_nothing(
        self, db_path: Path, cra_data_dir: Path
    ) -> None:
        init_db(db_path)

        def _unreachable(request: httpx.Request) -> httpx.Response:
            raise AssertionError("network must not be called once cancelled up-front")

        client = httpx.Client(transport=httpx.MockTransport(_unreachable))

        with pytest.raises(DownloadCancelledError):
            download_edition(
                _LABEL,
                _EFFECTIVE_START,
                manifest=_MANIFEST,
                cra_data_dir=cra_data_dir,
                db_path=db_path,
                client=client,
                sleep=_no_sleep,
                cancel_requested=lambda: True,
            )
        client.close()

        # No edition directory and no registration — cancellation is not a partial
        # download (immutability / atomicity holds).
        assert not (cra_data_dir / _LABEL).exists()
        assert get_edition(_LABEL, db_path=db_path) is None
        # And no leftover temp download directory either.
        if cra_data_dir.exists():
            assert list(cra_data_dir.iterdir()) == []

    def test_cancel_after_first_file_leaves_no_partial_edition(
        self, db_path: Path, cra_data_dir: Path
    ) -> None:
        init_db(db_path)
        client = httpx.Client(transport=httpx.MockTransport(_happy_handler))

        # Cancel once the first file has been fetched (checked before the second).
        calls = {"n": 0}

        def _cancel_after_one() -> bool:
            calls["n"] += 1
            return calls["n"] > 1

        with pytest.raises(DownloadCancelledError):
            download_edition(
                _LABEL,
                _EFFECTIVE_START,
                manifest=_MANIFEST,
                cra_data_dir=cra_data_dir,
                db_path=db_path,
                client=client,
                sleep=_no_sleep,
                cancel_requested=_cancel_after_one,
            )
        client.close()

        assert not (cra_data_dir / _LABEL).exists()
        assert get_edition(_LABEL, db_path=db_path) is None
        if cra_data_dir.exists():
            assert list(cra_data_dir.iterdir()) == []

    def test_cancel_requested_false_downloads_normally(
        self, db_path: Path, cra_data_dir: Path
    ) -> None:
        init_db(db_path)
        client = httpx.Client(transport=httpx.MockTransport(_happy_handler))

        edition = download_edition(
            _LABEL,
            _EFFECTIVE_START,
            manifest=_MANIFEST,
            cra_data_dir=cra_data_dir,
            db_path=db_path,
            client=client,
            sleep=_no_sleep,
            cancel_requested=lambda: False,
        )
        client.close()

        assert edition.label == _LABEL
        assert (cra_data_dir / _LABEL / "a.csv").exists()
        assert get_edition(_LABEL, db_path=db_path) is not None


class TestSuccessfulDownload:
    """A clean download of every manifest entry."""

    def test_writes_every_file_verbatim_and_registers_the_edition(
        self, db_path: Path, cra_data_dir: Path
    ) -> None:
        init_db(db_path)
        client = httpx.Client(transport=httpx.MockTransport(_happy_handler))

        edition = download_edition(
            _LABEL,
            _EFFECTIVE_START,
            manifest=_MANIFEST,
            cra_data_dir=cra_data_dir,
            db_path=db_path,
            client=client,
            sleep=_no_sleep,
        )
        client.close()

        edition_dir = cra_data_dir / _LABEL
        assert (edition_dir / "a.csv").read_bytes() == _FILE_A
        assert (edition_dir / "b.csv").read_bytes() == _FILE_B
        # No leftover temp directories.
        assert {p.name for p in cra_data_dir.iterdir()} == {_LABEL}

        expected = _expected_checksum([("a.csv", _FILE_A), ("b.csv", _FILE_B)])
        assert edition.source_checksum == expected
        assert edition.label == _LABEL
        assert edition.downloaded_at is not None

        persisted = get_edition(_LABEL, db_path=db_path)
        assert persisted == edition

    def test_reports_progress_after_each_manifest_file(
        self, db_path: Path, cra_data_dir: Path
    ) -> None:
        init_db(db_path)
        client = httpx.Client(transport=httpx.MockTransport(_happy_handler))
        progress_calls: list[int] = []

        download_edition(
            _LABEL,
            _EFFECTIVE_START,
            manifest=_MANIFEST,
            cra_data_dir=cra_data_dir,
            db_path=db_path,
            client=client,
            sleep=_no_sleep,
            progress=progress_calls.append,
        )
        client.close()

        assert progress_calls == [50, 100]


class TestOverwriteProtection:
    """An edition is immutable once downloaded."""

    def test_rerun_of_a_registered_edition_refuses_and_does_not_overwrite(
        self, db_path: Path, cra_data_dir: Path
    ) -> None:
        init_db(db_path)
        client = httpx.Client(transport=httpx.MockTransport(_happy_handler))

        first = download_edition(
            _LABEL,
            _EFFECTIVE_START,
            manifest=_MANIFEST,
            cra_data_dir=cra_data_dir,
            db_path=db_path,
            client=client,
            sleep=_no_sleep,
        )

        with pytest.raises(EditionAlreadyExistsError):
            download_edition(
                _LABEL,
                _EFFECTIVE_START,
                manifest=_MANIFEST,
                cra_data_dir=cra_data_dir,
                db_path=db_path,
                client=client,
                sleep=_no_sleep,
            )
        client.close()

        # Files are exactly as the first download left them.
        edition_dir = cra_data_dir / _LABEL
        assert (edition_dir / "a.csv").read_bytes() == _FILE_A
        assert (edition_dir / "b.csv").read_bytes() == _FILE_B

        # Only one row was ever registered, unchanged from the first call.
        all_editions = list_editions(db_path=db_path)
        assert len(all_editions) == 1
        assert all_editions[0] == first

    def test_refuses_when_an_edition_directory_exists_without_a_db_row(
        self, db_path: Path, cra_data_dir: Path
    ) -> None:
        init_db(db_path)
        (cra_data_dir / _LABEL).mkdir(parents=True)
        (cra_data_dir / _LABEL / "stray.csv").write_bytes(b"pre-existing")
        client = httpx.Client(transport=httpx.MockTransport(_happy_handler))

        with pytest.raises(EditionAlreadyExistsError):
            download_edition(
                _LABEL,
                _EFFECTIVE_START,
                manifest=_MANIFEST,
                cra_data_dir=cra_data_dir,
                db_path=db_path,
                client=client,
                sleep=_no_sleep,
            )
        client.close()

        # The pre-existing directory content is untouched.
        assert (cra_data_dir / _LABEL / "stray.csv").read_bytes() == b"pre-existing"
        assert get_edition(_LABEL, db_path=db_path) is None


class TestFailureHandling:
    """Partial-failure and retry behaviour."""

    def test_mid_download_failure_leaves_no_partial_edition(
        self, db_path: Path, cra_data_dir: Path
    ) -> None:
        """If the second file 404s, nothing is left on disk or registered."""
        init_db(db_path)

        def failing_handler(request: httpx.Request) -> httpx.Response:
            if request.url == httpx.URL(_MANIFEST[0].url):
                return httpx.Response(200, content=_FILE_A)
            return httpx.Response(404)  # permanent failure for the second file

        client = httpx.Client(transport=httpx.MockTransport(failing_handler))

        with pytest.raises(DownloadFailedError):
            download_edition(
                _LABEL,
                _EFFECTIVE_START,
                manifest=_MANIFEST,
                cra_data_dir=cra_data_dir,
                db_path=db_path,
                client=client,
                max_attempts=1,
                sleep=_no_sleep,
            )
        client.close()

        # No edition directory (final or temp) survives, and nothing was registered.
        assert not (cra_data_dir / _LABEL).exists()
        if cra_data_dir.exists():
            assert list(cra_data_dir.iterdir()) == []
        assert get_edition(_LABEL, db_path=db_path) is None
        assert list_editions(db_path=db_path) == []

    def test_transient_server_error_is_retried_then_succeeds(
        self, db_path: Path, cra_data_dir: Path
    ) -> None:
        init_db(db_path)
        attempt_counts: dict[str, int] = {}

        def flaky_handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            attempt_counts[url] = attempt_counts.get(url, 0) + 1
            if url == _MANIFEST[0].url and attempt_counts[url] == 1:
                return httpx.Response(500)
            if url == _MANIFEST[0].url:
                return httpx.Response(200, content=_FILE_A)
            return httpx.Response(200, content=_FILE_B)

        client = httpx.Client(transport=httpx.MockTransport(flaky_handler))

        edition = download_edition(
            _LABEL,
            _EFFECTIVE_START,
            manifest=_MANIFEST,
            cra_data_dir=cra_data_dir,
            db_path=db_path,
            client=client,
            max_attempts=3,
            sleep=_no_sleep,
        )
        client.close()

        assert attempt_counts[_MANIFEST[0].url] == 2
        assert edition.label == _LABEL
        assert (cra_data_dir / _LABEL / "a.csv").read_bytes() == _FILE_A

    def test_permanent_client_error_is_not_retried(self, db_path: Path, cra_data_dir: Path) -> None:
        init_db(db_path)
        attempt_counts: dict[str, int] = {}

        def not_found_handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            attempt_counts[url] = attempt_counts.get(url, 0) + 1
            return httpx.Response(404)

        client = httpx.Client(transport=httpx.MockTransport(not_found_handler))

        with pytest.raises(DownloadFailedError):
            download_edition(
                _LABEL,
                _EFFECTIVE_START,
                manifest=(_MANIFEST[0],),
                cra_data_dir=cra_data_dir,
                db_path=db_path,
                client=client,
                max_attempts=5,
                sleep=_no_sleep,
            )
        client.close()

        # Only one attempt was made — 4xx is permanent, not retried.
        assert attempt_counts[_MANIFEST[0].url] == 1
        assert not (cra_data_dir / _LABEL).exists()

    def test_manifest_filename_with_path_traversal_is_rejected(
        self, db_path: Path, cra_data_dir: Path
    ) -> None:
        """A manifest entry that could escape the edition directory is refused."""
        init_db(db_path)
        unsafe_manifest = (
            ManifestEntry(filename="../escape.csv", url="https://example.invalid/x"),
        )
        client = httpx.Client(transport=httpx.MockTransport(_happy_handler))

        with pytest.raises(DownloaderError, match="Unsafe manifest filename"):
            download_edition(
                _LABEL,
                _EFFECTIVE_START,
                manifest=unsafe_manifest,
                cra_data_dir=cra_data_dir,
                db_path=db_path,
                client=client,
                sleep=_no_sleep,
            )
        client.close()

        assert get_edition(_LABEL, db_path=db_path) is None


class TestOverwrite:
    """``download_edition(overwrite=True)`` re-downloads an existing edition."""

    def test_overwrite_replaces_dir_and_reregisters_in_place(
        self, db_path: Path, cra_data_dir: Path
    ) -> None:
        init_db(db_path)
        client = httpx.Client(transport=httpx.MockTransport(_happy_handler))
        first = download_edition(
            _LABEL,
            _EFFECTIVE_START,
            manifest=_MANIFEST,
            cra_data_dir=cra_data_dir,
            db_path=db_path,
            client=client,
            sleep=_no_sleep,
        )

        # A second plain download refuses (immutable by default).
        with pytest.raises(EditionAlreadyExistsError):
            download_edition(
                _LABEL,
                _EFFECTIVE_START,
                manifest=_MANIFEST,
                cra_data_dir=cra_data_dir,
                db_path=db_path,
                client=client,
                sleep=_no_sleep,
            )

        # Overwrite succeeds and updates the row in place (same id → FKs stay valid).
        second = download_edition(
            _LABEL,
            _EFFECTIVE_START,
            manifest=_MANIFEST,
            cra_data_dir=cra_data_dir,
            db_path=db_path,
            client=client,
            sleep=_no_sleep,
            overwrite=True,
        )
        client.close()

        assert second.id == first.id
        assert (cra_data_dir / _LABEL / "a.csv").read_bytes() == _FILE_A
        # No leftover temp/old directories, and still exactly one registered edition.
        assert {p.name for p in cra_data_dir.iterdir()} == {_LABEL}
        assert len(list_editions(db_path=db_path)) == 1
