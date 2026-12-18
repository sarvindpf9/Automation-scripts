"""Shared fixtures for the VictoriaMetrics installer tests."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest


PROJECT_DIR = Path(__file__).resolve().parents[1]
INSTALLER_PATH = PROJECT_DIR / "install-VictoriaMetrics.py"


@pytest.fixture(scope="session")
def installer() -> ModuleType:
    """Load the hyphenated installer filename as a Python module."""

    spec = importlib.util.spec_from_file_location(
        "install_victoriametrics", INSTALLER_PATH
    )
    if spec is None or spec.loader is None:
        pytest.fail(f"could not load installer module: {INSTALLER_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    module.ensure_python_dependencies()
    return module


@pytest.fixture(scope="session")
def inventory_path() -> Path:
    """Return the representative, valid test inventory."""

    return Path(__file__).parent / "fixtures" / "fake-inventory.yaml"


@pytest.fixture(autouse=True)
def isolated_state_dir(installer: ModuleType, tmp_path: Path, monkeypatch) -> Path:
    """Point ~/.config/vm-installer at tmp_path so no test touches the real home."""

    directory = tmp_path / "home" / ".config" / "vm-installer"
    monkeypatch.setattr(installer, "state_dir", lambda: directory)
    return directory
