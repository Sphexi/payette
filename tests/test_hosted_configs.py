"""Guard the repo-hosted tax configs under ``configs/``.

Every hosted edition must (a) parse, (b) be complete enough to run pay runs, and
(c) verify against the public key bundled in the exe — so a bad or wrongly-signed
publish fails CI rather than reaching an operator. If ``configs/`` is empty (no
edition published yet) these tests are skipped.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from payette.engine.tax_config import (
    TAX_CONFIG_FILENAME,
    load_tax_config,
    validate_config_completeness,
)
from payette.security import config_signing as cs

_CONFIGS_DIR = Path(__file__).resolve().parents[1] / "configs"


def _hosted_config_paths() -> list[Path]:
    if not _CONFIGS_DIR.is_dir():
        return []
    return sorted(_CONFIGS_DIR.glob(f"*/{TAX_CONFIG_FILENAME}"))


_HOSTED = _hosted_config_paths()


@pytest.mark.skipif(not _HOSTED, reason="no tax configs hosted under configs/ yet")
@pytest.mark.parametrize("config_path", _HOSTED, ids=lambda p: p.parent.name)
def test_hosted_config_parses_and_is_complete(config_path: Path) -> None:
    config = load_tax_config(config_path)
    # The folder name is the edition label; the file must agree.
    assert config.label == config_path.parent.name
    problems = validate_config_completeness(config)
    assert not problems, f"hosted config {config_path.parent.name} is incomplete: {problems}"


@pytest.mark.skipif(not _HOSTED, reason="no tax configs hosted under configs/ yet")
@pytest.mark.parametrize("config_path", _HOSTED, ids=lambda p: p.parent.name)
def test_hosted_config_signature_verifies_against_bundled_key(config_path: Path) -> None:
    sig_path = cs.signature_path_for(config_path)
    assert sig_path.is_file(), f"hosted config {config_path.parent.name} has no .sig"
    bundled = cs.load_bundled_public_key()
    assert bundled is not None, "bundled public key must be present to publish configs"
    assert cs.verify_detached(
        config_path.read_bytes(), sig_path.read_bytes(), public_key=bundled
    ), (
        f"hosted config {config_path.parent.name} does not verify against the bundled "
        f"public key — re-sign it with the current signing key before publishing."
    )
