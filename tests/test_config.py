"""Tests for ``src/payette/config.py`` — desktop ``Settings`` resolution.

Covers config/paths resolution (dev override to
a temp dir) from the settings-model side: :func:`get_settings` mirrors the
``PAYETTE_DATA_DIR``-overridden layout from :mod:`payette.paths`, honours the
``PAYETTE_LOG_LEVEL`` dev override, is cached, and is immutable once built.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from payette.config import Settings, get_settings
from payette.paths import get_paths


class TestGetSettings:
    """Resolution, defaults, and caching of the process-wide Settings."""

    def test_settings_mirror_the_resolved_app_paths(self) -> None:
        settings = get_settings()
        paths = get_paths()

        assert settings.data_dir == paths.root
        assert settings.db_path == paths.db_path
        assert settings.cra_data_dir == paths.cra_data_dir
        assert settings.logs_dir == paths.logs_dir
        assert settings.log_file == paths.log_file
        assert settings.settings_path == paths.settings_path

    def test_default_log_level_is_info_when_unset(self) -> None:
        """The autouse fixture already clears PAYETTE_LOG_LEVEL for every test."""
        assert get_settings().log_level == "INFO"

    def test_log_level_env_override_is_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PAYETTE_LOG_LEVEL", "DEBUG")
        get_settings.cache_clear()

        assert get_settings().log_level == "DEBUG"

    def test_settings_are_cached_as_a_process_wide_singleton(self) -> None:
        assert get_settings() is get_settings()

    def test_cache_clear_forces_settings_to_re_resolve_from_the_environment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        first = get_settings()

        relocated = tmp_path / "relocated"
        monkeypatch.setenv("PAYETTE_DATA_DIR", str(relocated))
        get_settings.cache_clear()
        second = get_settings()

        assert first.data_dir != second.data_dir
        assert second.data_dir == relocated.resolve()


class TestSettingsModel:
    """The ``Settings`` pydantic model itself."""

    def test_settings_is_frozen(self) -> None:
        settings = get_settings()

        with pytest.raises(ValidationError):
            settings.log_level = "DEBUG"  # type: ignore[misc]

    def test_from_paths_builds_a_matching_settings_instance(self) -> None:
        paths = get_paths()
        settings = Settings.from_paths(paths, log_level="WARNING")

        assert settings.data_dir == paths.root
        assert settings.db_path == paths.db_path
        assert settings.cra_data_dir == paths.cra_data_dir
        assert settings.logs_dir == paths.logs_dir
        assert settings.log_file == paths.log_file
        assert settings.settings_path == paths.settings_path
        assert settings.log_level == "WARNING"
