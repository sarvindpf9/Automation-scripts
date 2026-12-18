"""Unit tests for validation, checksum, and file-writing helpers."""

from __future__ import annotations

import hashlib
import stat
from pathlib import Path
from types import ModuleType

import pytest
import yaml


def _write_inventory(tmp_path: Path, inventory_path: Path, **overrides) -> Path:
    """Write a modified copy of the fake inventory."""

    data = yaml.safe_load(inventory_path.read_text(encoding="utf-8"))
    data.update(overrides)
    path = tmp_path / "inventory.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        (
            {
                "vm_host_ip": [
                    {"ip": "192.0.2.11", "ha_prio": 50},
                    {"ip": "192.0.2.12", "ha_prio": 50},
                ]
            },
            "ha_prio values must be unique",
        ),
        (
            {"vm_host_ip": [{"ip": "192.0.2.11", "ha_prio": True}]},
            "ha_prio must be an integer",
        ),
        (
            {"keepalived_ip": {"ip": "192.0.2.100", "prefix_len": 0}},
            "prefix_len must be between 1 and 32",
        ),
        (
            {"keepalived_ip": {"ip": "10.9.9.100", "prefix_len": 24}},
            "outside keepalived_ip network",
        ),
        (
            {"hypervisor_nodes": {'bad"name': ["198.51.100.11"]}},
            "may only contain",
        ),
    ],
)
def test_invalid_inventory_rejected(
    installer: ModuleType,
    inventory_path: Path,
    tmp_path: Path,
    overrides: dict,
    message: str,
) -> None:
    path = _write_inventory(tmp_path, inventory_path, **overrides)
    with pytest.raises(installer.InstallerError, match=message):
        installer.load_configuration(path)


def test_verify_sha256(installer: ModuleType, tmp_path: Path) -> None:
    archive = tmp_path / "a.tar.gz"
    archive.write_bytes(b"payload")
    good = hashlib.sha256(b"payload").hexdigest()
    sums = tmp_path / "sums.txt"
    sums.write_text(f"{good}  a.tar.gz\n", encoding="utf-8")
    installer.verify_sha256(archive, sums)

    sums.write_text(f"{'0' * 64}  a.tar.gz\n", encoding="utf-8")
    with pytest.raises(installer.InstallerError, match="mismatch"):
        installer.verify_sha256(archive, sums)

    sums.write_text(f"{good}  other.tar.gz\n", encoding="utf-8")
    with pytest.raises(installer.InstallerError, match="no checksum entry"):
        installer.verify_sha256(archive, sums)


def test_install_binary_replaces_via_rename(
    installer: ModuleType, tmp_path: Path
) -> None:
    source = tmp_path / "new-bin"
    source.write_text("new", encoding="utf-8")
    destination = tmp_path / "bin"
    destination.write_text("old", encoding="utf-8")
    old_inode = destination.stat().st_ino

    installer.install_binary(source, destination)

    assert destination.read_text(encoding="utf-8") == "new"
    assert destination.stat().st_ino != old_inode  # replaced, not rewritten in place
    assert stat.S_IMODE(destination.stat().st_mode) == 0o755
    with pytest.raises(installer.InstallerError, match="not found in archive"):
        installer.install_binary(tmp_path / "missing", destination)


def test_atomic_write_backup_and_noop(installer: ModuleType, tmp_path: Path) -> None:
    target = tmp_path / "conf.yml"
    assert installer.atomic_write(target, "one\n", 0o640) is True
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    assert installer.atomic_write(target, "one\n", 0o640) is False
    assert not (tmp_path / "conf.yml.bak").exists()
    assert installer.atomic_write(target, "two\n", 0o640) is True
    assert (tmp_path / "conf.yml.bak").read_text(encoding="utf-8") == "one\n"
    assert target.read_text(encoding="utf-8") == "two\n"


def test_component_versions_are_pinned_and_flags_removed(installer: ModuleType) -> None:
    assert installer.VICTORIAMETRICS_VERSION.startswith("v")
    assert installer.ALERTMANAGER_VERSION[0].isdigit()
    assert installer.GRAFANA_VERSION[0].isdigit()
    parser = installer.build_parser()
    for flag in ("--vm-version", "--alertmanager-version"):
        with pytest.raises(SystemExit):
            parser.parse_args([flag, "x"])
    assert not hasattr(installer, "resolve_vm_version")
    assert not hasattr(installer, "resolve_alertmanager_version")


def test_alertmanager_webhook_is_static(installer: ModuleType) -> None:
    source = next(
        path
        for path, destination in installer.RESOURCE_FILES.items()
        if destination == Path("/etc/alertmanager/alertmanager.yml")
    )
    text = source.read_text(encoding="utf-8")
    assert "url: 'http://127.0.0.1:5001'" in text
    assert "{{" not in text
    assert installer.RELOAD_ON_CHANGE["alertmanager.yml"] == "alertmanager.service"
    assert not hasattr(installer.Configuration, "alertmanager_webhook_url")


def test_grafana_install_is_pinned(installer: ModuleType, monkeypatch, tmp_path) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(installer, "run_command", lambda a: calls.append(list(map(str, a))))
    monkeypatch.setattr(installer, "ensure_system_user", lambda name: None)
    monkeypatch.setattr(installer.shutil, "copy2", lambda *a, **k: None)
    real_path = installer.Path

    class FakePath(type(real_path())):
        def mkdir(self, *a, **k):
            return None

        def write_text(self, *a, **k):
            return 0

    monkeypatch.setattr(installer, "Path", FakePath)
    installer.install_packages()
    assert ["apt-get", "install", "-y", f"grafana={installer.GRAFANA_VERSION}"] in calls
