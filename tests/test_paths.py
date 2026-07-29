"""Tests for ``src/payette/paths.py`` — ``%APPDATA%\\Payette`` layout resolution.

Covers config/paths resolution (dev override to
a temp dir): every test runs with ``PAYETTE_DATA_DIR`` already pointed at a
``tmp_path`` subdirectory by the autouse ``_isolated_data_dir`` fixture in
``conftest.py``; the fallback-resolution tests below layer additional
``monkeypatch`` calls on top of that to exercise the ``APPDATA`` / XDG fallback
paths without ever touching a real machine's application-data directory.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from payette.paths import ensure_app_dirs, get_paths


class TestGetPaths:
    """Resolution of the application-data layout."""

    def test_data_dir_override_is_used_verbatim_as_the_root(self, tmp_path: Path) -> None:
        """PAYETTE_DATA_DIR (set by the autouse fixture) becomes the root as-is."""
        paths = get_paths()
        assert paths.root == tmp_path / "app_data"

    def test_every_path_is_derived_from_the_same_root(self, tmp_path: Path) -> None:
        """db/cra_data/logs/settings all live under the resolved root."""
        paths = get_paths()
        root = tmp_path / "app_data"

        assert paths.db_path == root / "payette.db"
        assert paths.cra_data_dir == root / "cra_data"
        assert paths.logs_dir == root / "logs"
        assert paths.log_file == root / "logs" / "payette.log"
        assert paths.settings_path == root / "settings"

    def test_resolution_does_not_touch_the_filesystem(self, tmp_path: Path) -> None:
        """get_paths() is pure resolution — it never creates the root directory."""
        get_paths()
        assert not (tmp_path / "app_data").exists()

    def test_override_takes_priority_over_appdata(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """PAYETTE_DATA_DIR wins even when APPDATA is also set."""
        monkeypatch.setenv("APPDATA", str(tmp_path / "should-not-be-used"))
        override = tmp_path / "explicit-override"
        monkeypatch.setenv("PAYETTE_DATA_DIR", str(override))

        assert get_paths().root == override.resolve()

    def test_appdata_env_is_used_when_the_override_is_unset(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Falls back to %APPDATA%\\Payette when PAYETTE_DATA_DIR is unset."""
        monkeypatch.delenv("PAYETTE_DATA_DIR", raising=False)
        appdata = tmp_path / "AppData" / "Roaming"
        monkeypatch.setenv("APPDATA", str(appdata))

        assert get_paths().root == (appdata / "Payette").resolve()

    def test_xdg_fallback_when_neither_override_nor_appdata_is_set(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """On a non-Windows host with nothing else set, XDG_DATA_HOME/Payette is used."""
        monkeypatch.delenv("PAYETTE_DATA_DIR", raising=False)
        monkeypatch.delenv("APPDATA", raising=False)
        xdg = tmp_path / "xdg-data"
        monkeypatch.setenv("XDG_DATA_HOME", str(xdg))

        assert get_paths().root == (xdg / "Payette").resolve()


class TestEnsureAppDirs:
    """Directory-tree creation on first run."""

    def test_creates_root_cra_data_and_logs_directories(self) -> None:
        paths = ensure_app_dirs()

        assert paths.root.is_dir()
        assert paths.cra_data_dir.is_dir()
        assert paths.logs_dir.is_dir()

    def test_does_not_create_the_file_paths(self) -> None:
        """Only directories are created — db/log/settings files are left to their owners."""
        paths = ensure_app_dirs()

        assert not paths.db_path.exists()
        assert not paths.log_file.exists()
        assert not paths.settings_path.exists()

    def test_is_idempotent_across_repeated_calls(self) -> None:
        first = ensure_app_dirs()
        second = ensure_app_dirs()

        assert first == second
        assert second.root.is_dir()

    def test_accepts_a_pre_resolved_paths_object(self) -> None:
        resolved = get_paths()
        result = ensure_app_dirs(resolved)

        assert result is resolved
        assert resolved.root.is_dir()
