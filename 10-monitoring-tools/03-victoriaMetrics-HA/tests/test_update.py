"""Tests for the ~/.config/vm-installer state copy and the --update workflow."""

from __future__ import annotations

import argparse
from pathlib import Path
from types import ModuleType

import pytest
import yaml


NEW_IP = "192.0.2.14"
LOCAL_IP = "192.0.2.11"


@pytest.fixture()
def node(installer: ModuleType, inventory_path: Path, tmp_path: Path, monkeypatch):
    """An 'installed' node: files deployed under tmp_path and state saved."""

    root = tmp_path / "host"
    monkeypatch.setattr(
        installer,
        "RESOURCE_FILES",
        {s: root / d.name for s, d in installer.RESOURCE_FILES.items()},
    )
    monkeypatch.setattr(
        installer,
        "JINJA_FILES",
        {s: root / d.name.removesuffix(".j2") for s, d in installer.JINJA_FILES.items()},
    )
    monkeypatch.setattr(installer, "KEEPALIVED_CONF", root / "keepalived.conf")
    monkeypatch.setattr(installer.shutil, "chown", lambda *a, **k: None)
    monkeypatch.setattr(installer.socket, "gethostname", lambda: "vm-monitor-01")
    monkeypatch.setattr(installer, "ensure_root", lambda: None)
    monkeypatch.setattr(installer, "ensure_supported_platform", lambda: None)
    monkeypatch.setattr(
        installer,
        "host_interface_ipv4_addresses",
        lambda: {"ens192": (LOCAL_IP,)},
    )
    monkeypatch.setattr(installer.time, "sleep", lambda seconds: None)

    commands: list[list[str]] = []
    states: dict[str, str] = {}
    keepalived_test = {"result": (0, "")}
    monkeypatch.setattr(installer, "run_command", lambda a, **k: commands.append([str(x) for x in a]))
    monkeypatch.setattr(
        installer, "service_state", lambda unit: (states.get(unit, "active"), "enabled")
    )
    monkeypatch.setattr(installer, "run_status", lambda args: keepalived_test["result"])

    configuration = installer.load_configuration(inventory_path)
    host = configuration.vm_host_ip[0]
    installer.deploy_configuration(configuration, host, "ens192")
    installer.save_state(
        inventory_path, installer.render_jinja_templates(configuration, host, "ens192")
    )
    commands.clear()
    return {
        "root": root,
        "commands": commands,
        "states": states,
        "keepalived_test": keepalived_test,
    }


def write_inventory(path: Path, base: Path, hosts: list[dict]) -> Path:
    data = yaml.safe_load(base.read_text(encoding="utf-8"))
    data["vm_host_ip"] = hosts
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


EXISTING = [
    {"ip": "192.0.2.11", "ha_prio": 50},
    {"ip": "192.0.2.12", "ha_prio": 45},
    {"ip": "192.0.2.13", "ha_prio": 35},
]


def new_inventory(tmp_path: Path, base: Path, prio: int = 30, name: str = "fake-inventory.yaml") -> Path:
    directory = tmp_path / "supplied"
    directory.mkdir(exist_ok=True)
    return write_inventory(
        directory / name, base, [*EXISTING, {"ip": NEW_IP, "ha_prio": prio}]
    )


# ------------------------------------------------------------------ state copy


def test_save_state_creates_private_dir_and_copies_everything(
    installer: ModuleType, inventory_path: Path, isolated_state_dir: Path
) -> None:
    configuration = installer.load_configuration(inventory_path)
    rendered = installer.render_jinja_templates(
        configuration, configuration.vm_host_ip[0], "ens192"
    )
    directory = installer.save_state(inventory_path, rendered)
    assert directory == isolated_state_dir
    assert oct(directory.stat().st_mode & 0o777) == "0o700"
    expected_names = {d.name for d in rendered} | {inventory_path.name}
    assert {p.name for p in directory.iterdir()} == expected_names
    for destination, content in rendered.items():
        assert (directory / destination.name).read_text(encoding="utf-8") == content
    assert (directory / inventory_path.name).read_text() == inventory_path.read_text()


def test_save_state_reuses_existing_dir_and_keeps_one_yaml(
    installer: ModuleType, inventory_path: Path, isolated_state_dir: Path, tmp_path: Path
) -> None:
    isolated_state_dir.mkdir(parents=True, mode=0o755)
    keep = isolated_state_dir / "unrelated.txt"
    keep.write_text("keep me")
    (isolated_state_dir / "old-name.yml").write_text("stale")
    installer.save_state(inventory_path, {})
    assert keep.read_text() == "keep me"
    assert oct(isolated_state_dir.stat().st_mode & 0o777) == "0o755"  # untouched
    assert not (isolated_state_dir / "old-name.yml").exists()
    assert (isolated_state_dir / inventory_path.name).is_file()


def test_find_stored_yaml(installer: ModuleType, isolated_state_dir: Path, tmp_path: Path) -> None:
    other = tmp_path / "renamed.yaml"
    with pytest.raises(installer.InstallerError, match="run the installation first"):
        installer.find_stored_yaml(other)
    isolated_state_dir.mkdir(parents=True)
    only = isolated_state_dir / "a.yaml"
    only.write_text("x: 1")
    assert installer.find_stored_yaml(other) == only  # sole copy, name differs
    (isolated_state_dir / "b.yml").write_text("x: 2")
    with pytest.raises(installer.InstallerError, match="multiple inventory copies"):
        installer.find_stored_yaml(other)
    assert installer.find_stored_yaml(tmp_path / "b.yml").name == "b.yml"


# ------------------------------------------------------------------ priority rule


@pytest.mark.parametrize("prio", [50, 45, 35, 60])
def test_update_rejects_same_or_higher_priority(
    installer: ModuleType, node, inventory_path: Path, tmp_path: Path, prio: int
) -> None:
    supplied = new_inventory(tmp_path, inventory_path, prio=prio)
    with pytest.raises(installer.InstallerError) as error:
        installer.update(supplied)
    assert str(error.value) == (
        f"keepalived prio for the new host IP {NEW_IP} cannot be same, it should "
        "be less than the existing highest prio value set"
    )
    assert node["commands"] == []  # nothing was touched


def test_update_rejects_priority_clash_between_two_new_hosts(
    installer: ModuleType, node, inventory_path: Path, tmp_path: Path
) -> None:
    supplied = write_inventory(
        tmp_path / "two.yaml",
        inventory_path,
        [*EXISTING, {"ip": NEW_IP, "ha_prio": 30}, {"ip": "192.0.2.15", "ha_prio": 30}],
    )
    with pytest.raises(installer.InstallerError, match="ha_prio values must be unique"):
        installer.update(supplied)


# ------------------------------------------------------------------ drift rule


def test_contains_ip_matches_whole_addresses_only(installer: ModuleType) -> None:
    assert installer.contains_ip("peer 192.0.2.14:9094", NEW_IP)
    assert not installer.contains_ip("peer 192.0.2.140:9094", NEW_IP)
    assert not installer.contains_ip("peer 10.192.0.2.14", NEW_IP)


@pytest.mark.parametrize("where", ["live", "stored"])
def test_update_detects_drift(
    installer: ModuleType, node, inventory_path: Path, tmp_path: Path,
    isolated_state_dir: Path, where: str,
) -> None:
    target = (node["root"] if where == "live" else isolated_state_dir) / "scrape.yml"
    target.write_text(target.read_text() + f"# manual edit {NEW_IP}\n")
    supplied = new_inventory(tmp_path, inventory_path)
    with pytest.raises(installer.InstallerError) as error:
        installer.update(supplied)
    assert str(error.value) == (
        "configuration drift detected: the new IP is already found in the "
        f"current {target}"
    )
    assert node["commands"] == []


def test_update_drift_ignores_longer_address(
    installer: ModuleType, node, inventory_path: Path, tmp_path: Path
) -> None:
    target = node["root"] / "scrape.yml"
    target.write_text(target.read_text() + "# 192.0.2.140\n")
    outcome = installer.update(new_inventory(tmp_path, inventory_path))
    assert outcome.expected is not None


# ------------------------------------------------------------------ happy path


def test_update_rerenders_refreshes_state_and_reloads_services(
    installer: ModuleType, node, inventory_path: Path, tmp_path: Path,
    isolated_state_dir: Path,
) -> None:
    supplied = new_inventory(tmp_path, inventory_path)
    outcome = installer.update(supplied)

    for name in ("keepalived.conf", "vmauth.yml", "scrape.yml", "vmagent.service",
                 "vmalert.service", "alertmanager.service"):
        assert NEW_IP in (node["root"] / name).read_text(), name
        assert (isolated_state_dir / name).read_text() == (node["root"] / name).read_text()
    # --hosts is strictly scoped: the hypervisor target files are not even looked at.
    reported = {Path(r.name).name for r in outcome.file_rows}
    assert not reported & {"node-exporter.json", "libvirt-exporter.json"}
    assert yaml.safe_load((isolated_state_dir / "fake-inventory.yaml").read_text())[
        "vm_host_ip"
    ][-1]["ip"] == NEW_IP
    assert (node["root"] / "scrape.yml.bak").is_file()

    commands = node["commands"]
    assert ["systemctl", "daemon-reload"] in commands
    assert ["systemctl", "restart", "alertmanager.service"] in commands
    assert ["systemctl", "restart", "vmagent.service"] in commands
    assert ["systemctl", "restart", "vmalert.service"] in commands
    assert ["systemctl", "reload-or-restart", "vmauth.service"] in commands
    assert ["systemctl", "reload-or-restart", "keepalived.service"] in commands
    # vmagent is restarted (unit file), never also reloaded; keepalived goes last.
    assert ["systemctl", "reload-or-restart", "vmagent.service"] not in commands
    assert commands[-1] == ["systemctl", "reload-or-restart", "keepalived.service"]
    assert all(r.status == "OK" for r in outcome.service_rows)
    assert outcome.expected is not None


def test_update_dry_run_reports_changes_without_mutation(
    installer: ModuleType,
    node,
    inventory_path: Path,
    tmp_path: Path,
    isolated_state_dir: Path,
) -> None:
    supplied = new_inventory(tmp_path, inventory_path)
    live_scrape = node["root"] / "scrape.yml"
    stored_inventory = isolated_state_dir / inventory_path.name
    live_before = live_scrape.read_text(encoding="utf-8")
    stored_before = stored_inventory.read_text(encoding="utf-8")

    outcome = installer.update(supplied, dry_run=True)

    assert node["commands"] == []
    assert live_scrape.read_text(encoding="utf-8") == live_before
    assert stored_inventory.read_text(encoding="utf-8") == stored_before
    assert any(row.status == "PLAN" for row in outcome.steps)
    assert any(row.status == "PLAN" for row in outcome.file_rows)
    assert all("would run:" in row.output for row in outcome.service_rows)
    assert outcome.expected is not None


def test_update_stores_yaml_under_new_name_without_duplicates(
    installer: ModuleType, node, inventory_path: Path, tmp_path: Path,
    isolated_state_dir: Path,
) -> None:
    supplied = new_inventory(tmp_path, inventory_path, name="renamed.yaml")
    installer.update(supplied)  # sole stored copy is found despite the name
    stored = installer.stored_yaml_files(isolated_state_dir)
    assert [p.name for p in stored] == ["renamed.yaml"]
    # A second update with the same file finds nothing new.
    again = installer.update(supplied)
    assert again.steps[0].status == "INFO" and again.expected is None


def test_update_without_new_host_changes_nothing(
    installer: ModuleType, node, inventory_path: Path
) -> None:
    outcome = installer.update(inventory_path)
    assert outcome.steps[0].status == "INFO"
    assert "nothing changed" in outcome.steps[0].output
    assert node["commands"] == []


def test_update_requires_stored_inventory(
    installer: ModuleType, inventory_path: Path, isolated_state_dir: Path, monkeypatch
) -> None:
    monkeypatch.setattr(installer, "ensure_root", lambda: None)
    monkeypatch.setattr(installer, "ensure_supported_platform", lambda: None)
    with pytest.raises(installer.InstallerError, match="run the installation first"):
        installer.update(inventory_path)


def test_update_skips_inactive_units_and_guards_keepalived(
    installer: ModuleType, node, inventory_path: Path, tmp_path: Path
) -> None:
    node["states"]["vmagent.service"] = "inactive"  # BACKUP node
    node["keepalived_test"]["result"] = (1, "bad config")
    outcome = installer.update(new_inventory(tmp_path, inventory_path))
    rows = {r.name: r for r in outcome.service_rows}
    assert rows["vmagent.service"].status == "INFO"
    assert ["systemctl", "restart", "vmagent.service"] not in node["commands"]
    assert rows["keepalived.service"].status == "FAIL"
    assert ["systemctl", "reload-or-restart", "keepalived.service"] not in node["commands"]


def test_update_reports_failed_restart(
    installer: ModuleType, node, inventory_path: Path, tmp_path: Path, monkeypatch
) -> None:
    def run(arguments, **kwargs):
        if list(arguments)[:2] == ["systemctl", "restart"]:
            raise installer.InstallerError("boom")

    monkeypatch.setattr(installer, "run_command", run)
    outcome = installer.update(new_inventory(tmp_path, inventory_path))
    assert any(r.status == "FAIL" and r.output == "boom" for r in outcome.service_rows)


def test_run_update_prints_post_change_report(
    installer: ModuleType, node, inventory_path: Path, tmp_path: Path, monkeypatch, capsys
) -> None:
    monkeypatch.setattr(installer, "listening_ports", lambda: {8428, 8427, 8429, 8880, 9093, 9094})
    monkeypatch.setattr(installer, "unit_installed", lambda unit: True)
    # MASTER: this node holds the VIP, so active vmagent/vmalert are correct.
    monkeypatch.setattr(
        installer, "interface_ipv4_addresses", lambda iface: (LOCAL_IP, "192.0.2.100")
    )
    monkeypatch.setattr(installer, "http_get", lambda url, timeout=5.0: (200, "OK"))
    supplied = new_inventory(tmp_path, inventory_path)
    arguments = argparse.Namespace(yaml=supplied)
    code = installer.run_update(arguments)
    out = capsys.readouterr().out
    assert code == 0, out
    for title in ("UPDATE", "UPDATED FILES", "SERVICE RELOAD / RESTART", "SERVICE PORTS",
                  "SERVICES", "FILE STATE", "INVENTORY RENDER COMPARISON"):
        assert title in out
    # Rich folds long cells mid-word, so assert on statuses: after the update every
    # managed file matches the render. (FILE STATE legitimately WARNs here: the
    # tmp files are not owned by root.)
    assert "FAIL" not in out
    comparison = out.split("INVENTORY RENDER COMPARISON")[1]
    assert "WARN" not in comparison


# ------------------------------------------------------------------ CLI dispatch


def test_main_update_flag_validation_and_dispatch(installer: ModuleType, monkeypatch) -> None:
    seen: list[argparse.Namespace] = []
    monkeypatch.setattr(installer, "run_update", lambda a: seen.append(a) or 0)
    argv = installer.sys
    monkeypatch.setattr(argv, "argv", ["prog", "--update"])
    assert installer.main() == 2
    monkeypatch.setattr(argv, "argv", ["prog", "--update", "--yaml", "x.yaml"])
    assert installer.main() == 0 and seen[-1].update
    monkeypatch.setattr(
        argv,
        "argv",
        ["prog", "--update", "--dry-run", "--yaml", "x.yaml"],
    )
    assert installer.main() == 0 and seen[-1].dry_run
    monkeypatch.setattr(
        argv, "argv", ["prog", "--update", "--yaml", "x.yaml", "--check"]
    )
    assert installer.main() == 2

    def fail(arguments):
        raise installer.InstallerError("drift")

    monkeypatch.setattr(installer, "run_update", fail)
    monkeypatch.setattr(argv, "argv", ["prog", "--update", "--yaml", "x.yaml"])
    assert installer.main() == 1


# ============================================================ install guard
# --install on a node that is already installed must never reinstall: identical
# inventory -> "no changes"; different inventory -> direct the user to --update.

ALREADY_APPLIED = "Installation is already applied and running. No changes done"
USE_UPDATE = "to update the configuration, use --update --hosts flag"


def variant(
    path: Path,
    base: Path,
    *,
    hosts: list[dict] | None = None,
    hypervisors: dict | None = None,
) -> Path:
    """Write a copy of the base inventory with the given sections replaced."""

    data = yaml.safe_load(base.read_text(encoding="utf-8"))
    if hosts is not None:
        data["vm_host_ip"] = hosts
    if hypervisors is not None:
        data["hypervisor_nodes"] = hypervisors
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def forbid_installation_work(installer: ModuleType, monkeypatch) -> None:
    for name in (
        "install_packages",
        "create_directories",
        "install_victoriametrics_binaries",
        "install_alertmanager_binary",
        "deploy_configuration",
        "save_state",
    ):
        monkeypatch.setattr(
            installer,
            name,
            lambda *a, operation=name, **k: pytest.fail(f"reinstall ran {operation}"),
        )


def test_install_identical_inventory_reports_already_applied(
    installer: ModuleType, node, inventory_path: Path, monkeypatch
) -> None:
    forbid_installation_work(installer, monkeypatch)
    steps = installer.install(inventory_path)
    assert [(s.name, s.status, s.output) for s in steps] == [
        ("Installation", "INFO", ALREADY_APPLIED)
    ]
    assert node["commands"] == []


def test_install_ignores_formatting_only_differences(
    installer: ModuleType, node, inventory_path: Path, tmp_path: Path, monkeypatch
) -> None:
    forbid_installation_work(installer, monkeypatch)
    data = yaml.safe_load(inventory_path.read_text(encoding="utf-8"))
    data["vm_host_ip"].reverse()  # same hosts, different order and quoting
    reordered = tmp_path / "reordered.yaml"
    reordered.write_text("# a comment\n" + yaml.safe_dump(data), encoding="utf-8")
    assert installer.install(reordered)[0].output == ALREADY_APPLIED


@pytest.mark.parametrize("section", ["hosts", "hypervisors"])
def test_install_different_inventory_directs_to_update(
    installer: ModuleType, node, inventory_path: Path, tmp_path: Path, monkeypatch,
    section: str,
) -> None:
    forbid_installation_work(installer, monkeypatch)
    if section == "hosts":
        supplied = new_inventory(tmp_path, inventory_path)
    else:
        supplied = variant(
            tmp_path / "t.yaml", inventory_path,
            hypervisors={"cluster-alpha": ["198.51.100.11"]},
        )
    with pytest.raises(installer.InstallerError, match=USE_UPDATE):
        installer.install(supplied)
    assert node["commands"] == []


def test_install_guard_is_skipped_for_fresh_or_partial_installs(
    installer: ModuleType, node, inventory_path: Path, isolated_state_dir: Path
) -> None:
    configuration = installer.load_configuration(inventory_path)
    # All files and the stored copy are present: installed.
    assert installer.existing_installation_outcome(inventory_path, configuration)
    # A deployed file is gone (partial install): a repeat --install may repair it.
    (node["root"] / "scrape.yml").unlink()
    assert installer.existing_installation_outcome(inventory_path, configuration) is None
    # No stored inventory: fresh node.
    (node["root"] / "scrape.yml").write_text("x")
    (isolated_state_dir / inventory_path.name).unlink()
    assert installer.existing_installation_outcome(inventory_path, configuration) is None


def test_install_treats_unreadable_stored_copy_as_different(
    installer: ModuleType, node, inventory_path: Path, isolated_state_dir: Path
) -> None:
    (isolated_state_dir / inventory_path.name).write_text("not: [valid", encoding="utf-8")
    with pytest.raises(installer.InstallerError, match=USE_UPDATE):
        installer.install(inventory_path)


def test_preview_install_reports_existing_installation(
    installer: ModuleType, node, inventory_path: Path, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(installer, "ensure_supported_platform", lambda: None)
    steps, files = installer.preview_install(inventory_path)
    assert files == [] and steps[0].output == ALREADY_APPLIED
    with pytest.raises(installer.InstallerError, match=USE_UPDATE):
        installer.preview_install(new_inventory(tmp_path, inventory_path))


def test_main_install_exit_codes_for_existing_installation(
    installer: ModuleType, node, inventory_path: Path, tmp_path: Path, monkeypatch, capsys,
    caplog,
) -> None:
    forbid_installation_work(installer, monkeypatch)
    caplog.set_level("INFO")
    monkeypatch.setattr(installer.sys, "argv", ["prog", "--install", "--yaml", str(inventory_path)])
    assert installer.main() == 0
    assert ALREADY_APPLIED in caplog.text  # the table cell wraps; the log line does not
    assert "INSTALLATION" in capsys.readouterr().out
    changed = new_inventory(tmp_path, inventory_path)
    monkeypatch.setattr(installer.sys, "argv", ["prog", "--install", "--yaml", str(changed)])
    assert installer.main() == 1
    assert USE_UPDATE in caplog.text


# ============================================================ --update --hosts

LOCAL_PRIO_CHANGED = [
    {"ip": "192.0.2.11", "ha_prio": 60},
    {"ip": "192.0.2.12", "ha_prio": 45},
    {"ip": "192.0.2.13", "ha_prio": 35},
]
TARGET_FILES = ("node-exporter.json", "libvirt-exporter.json")
NEW_HYPERVISORS = {
    "cluster-alpha": ["198.51.100.11", "198.51.100.12", "198.51.100.13", "198.51.100.14"],
    "cluster-beta": ["203.0.113.11", "203.0.113.12", "203.0.113.13"],
}


def test_hosts_update_applies_ha_prio_change(
    installer: ModuleType, node, inventory_path: Path, tmp_path: Path, isolated_state_dir: Path
) -> None:
    supplied = variant(tmp_path / "s" / "fake-inventory.yaml", inventory_path, hosts=LOCAL_PRIO_CHANGED)
    outcome = installer.update(supplied, scope="hosts")
    assert "priority 60" in (node["root"] / "keepalived.conf").read_text()
    assert outcome.steps[0].output == "ha_prio changed: 192.0.2.11 50 -> 60"
    assert ["systemctl", "reload-or-restart", "keepalived.service"] in node["commands"]
    stored = yaml.safe_load((isolated_state_dir / "fake-inventory.yaml").read_text())
    assert stored["vm_host_ip"][0]["ha_prio"] == 60


def test_hosts_update_peer_ha_prio_change_updates_state_only(
    installer: ModuleType, node, inventory_path: Path, tmp_path: Path, isolated_state_dir: Path
) -> None:
    hosts = [EXISTING[0], {"ip": "192.0.2.12", "ha_prio": 40}, EXISTING[2]]
    supplied = variant(tmp_path / "s" / "fake-inventory.yaml", inventory_path, hosts=hosts)
    outcome = installer.update(supplied)
    # A peer's priority is not rendered on this node: no file or service action.
    assert outcome.service_rows == [] and node["commands"] == []
    stored = yaml.safe_load((isolated_state_dir / "fake-inventory.yaml").read_text())
    assert stored["vm_host_ip"][1]["ha_prio"] == 40
    assert installer.update(supplied).expected is None  # now nothing is pending


def test_hosts_update_rejects_duplicate_priority_after_change(
    installer: ModuleType, node, inventory_path: Path, tmp_path: Path
) -> None:
    hosts = [EXISTING[0], {"ip": "192.0.2.12", "ha_prio": 50}, EXISTING[2]]
    supplied = variant(tmp_path / "s.yaml", inventory_path, hosts=hosts)
    with pytest.raises(installer.InstallerError, match="ha_prio values must be unique"):
        installer.update(supplied)
    assert node["commands"] == []


def test_hosts_update_removes_a_host(
    installer: ModuleType, node, inventory_path: Path, tmp_path: Path
) -> None:
    supplied = variant(tmp_path / "s.yaml", inventory_path, hosts=EXISTING[:2])
    outcome = installer.update(supplied)
    assert outcome.steps[0].output == "removed: 192.0.2.13"
    assert "192.0.2.13" not in (node["root"] / "scrape.yml").read_text()


def test_hosts_update_ignores_hypervisor_changes_and_keeps_them_pending(
    installer: ModuleType, node, inventory_path: Path, tmp_path: Path, isolated_state_dir: Path
) -> None:
    supplied = variant(
        tmp_path / "s" / "fake-inventory.yaml", inventory_path,
        hosts=[*EXISTING, {"ip": NEW_IP, "ha_prio": 30}], hypervisors=NEW_HYPERVISORS,
    )
    before = {n: (node["root"] / n).read_text() for n in TARGET_FILES}
    outcome = installer.update(supplied, scope="hosts")
    assert {n: (node["root"] / n).read_text() for n in TARGET_FILES} == before
    assert not {Path(r.name).name for r in outcome.file_rows} & set(TARGET_FILES)
    stored = yaml.safe_load((isolated_state_dir / "fake-inventory.yaml").read_text())
    assert stored["vm_host_ip"][-1]["ip"] == NEW_IP
    assert "198.51.100.14" not in stored["hypervisor_nodes"]["cluster-alpha"]
    # The hypervisor change is still pending for --targets.
    targets = installer.update(supplied, scope="targets")
    assert "198.51.100.14" in (node["root"] / "node-exporter.json").read_text()
    assert "198.51.100.14" in targets.steps[0].output


def test_hosts_update_hypervisor_only_change_is_nothing_to_do(
    installer: ModuleType, node, inventory_path: Path, tmp_path: Path
) -> None:
    supplied = variant(tmp_path / "s.yaml", inventory_path, hypervisors=NEW_HYPERVISORS)
    outcome = installer.update(supplied, scope="hosts")
    assert outcome.steps[0].status == "INFO" and "nothing changed" in outcome.steps[0].output
    assert outcome.expected is None and node["commands"] == []


def test_hosts_update_rejects_ip_moved_between_sections(
    installer: ModuleType, node, inventory_path: Path, tmp_path: Path
) -> None:
    # 198.51.100.11 leaves the hypervisors in the supplied file but the stored
    # hypervisors still hold it; --hosts must not render that duplicate.
    supplied = variant(
        tmp_path / "s.yaml", inventory_path,
        hosts=[*EXISTING, {"ip": "198.51.100.11", "ha_prio": 30}],
        hypervisors={"cluster-alpha": ["198.51.100.12"], "cluster-beta": ["203.0.113.11"]},
    )
    with pytest.raises(installer.InstallerError, match="outside keepalived_ip network|duplicate IP"):
        installer.update(supplied, scope="hosts")


# ============================================================ --update --targets


def test_targets_update_rewrites_only_the_exporter_files(
    installer: ModuleType, node, inventory_path: Path, tmp_path: Path, isolated_state_dir: Path
) -> None:
    supplied = variant(
        tmp_path / "s" / "fake-inventory.yaml", inventory_path,
        hosts=[*EXISTING, {"ip": NEW_IP, "ha_prio": 30}], hypervisors=NEW_HYPERVISORS,
    )
    untouched = {
        p.name: p.read_text() for p in node["root"].iterdir()
        if p.is_file() and p.name not in TARGET_FILES
    }
    outcome = installer.update(supplied, scope="targets")

    for name in TARGET_FILES:
        assert "198.51.100.14" in (node["root"] / name).read_text()
        assert (node["root"] / f"{name}.bak").is_file()
    assert {
        p.name: p.read_text() for p in node["root"].iterdir()
        if p.is_file() and p.name not in TARGET_FILES and not p.name.endswith(".bak")
    } == untouched
    assert {Path(r.name).name for r in outcome.file_rows} == set(TARGET_FILES)
    # No unit file changed: only vmagent is told to re-read its targets.
    assert node["commands"] == [["systemctl", "reload-or-restart", "vmagent.service"]]
    assert [r.name for r in outcome.service_rows] == ["vmagent.service"]
    assert outcome.service_rows[0].status == "OK"
    stored = yaml.safe_load((isolated_state_dir / "fake-inventory.yaml").read_text())
    assert [h["ip"] for h in stored["vm_host_ip"]] == [h["ip"] for h in EXISTING]
    assert "198.51.100.14" in stored["hypervisor_nodes"]["cluster-alpha"]
    assert "192.0.2.14" not in (isolated_state_dir / "scrape.yml").read_text()


def test_targets_update_new_cluster_and_removed_ip(
    installer: ModuleType, node, inventory_path: Path, tmp_path: Path
) -> None:
    hypervisors = {
        "cluster-alpha": ["198.51.100.11", "198.51.100.12"],
        "cluster-gamma": ["198.18.0.11"],
    }
    outcome = installer.update(
        variant(tmp_path / "s.yaml", inventory_path, hypervisors=hypervisors), scope="targets"
    )
    detail = outcome.steps[0].output
    assert "cluster cluster-gamma added: 198.18.0.11" in detail
    assert "cluster cluster-beta removed" in detail
    assert "cluster-alpha removed: 198.51.100.13" in detail
    assert "198.18.0.11" in (node["root"] / "libvirt-exporter.json").read_text()


def test_targets_update_host_only_change_is_nothing_to_do(
    installer: ModuleType, node, inventory_path: Path, tmp_path: Path
) -> None:
    outcome = installer.update(new_inventory(tmp_path, inventory_path), scope="targets")
    assert outcome.steps[0].status == "INFO" and "nothing changed" in outcome.steps[0].output
    assert outcome.expected is None and node["commands"] == []


def test_targets_update_inactive_vmagent_is_info(
    installer: ModuleType, node, inventory_path: Path, tmp_path: Path
) -> None:
    node["states"]["vmagent.service"] = "inactive"  # BACKUP node
    supplied = variant(tmp_path / "s.yaml", inventory_path, hypervisors=NEW_HYPERVISORS)
    outcome = installer.update(supplied, scope="targets")
    assert outcome.service_rows[0].status == "INFO"
    assert node["commands"] == []


def test_targets_update_dry_run_plans_without_mutation(
    installer: ModuleType, node, inventory_path: Path, tmp_path: Path, isolated_state_dir: Path
) -> None:
    supplied = variant(tmp_path / "s.yaml", inventory_path, hypervisors=NEW_HYPERVISORS)
    before = {p.name: p.read_text() for p in node["root"].iterdir()}
    stored_before = {p.name: p.read_text() for p in isolated_state_dir.iterdir()}
    outcome = installer.update(supplied, dry_run=True, scope="targets")
    assert {p.name: p.read_text() for p in node["root"].iterdir()} == before
    assert {p.name: p.read_text() for p in isolated_state_dir.iterdir()} == stored_before
    assert node["commands"] == []
    planned = [r for r in outcome.file_rows if r.status == "PLAN"]
    assert {Path(r.name).name for r in planned} == set(TARGET_FILES)
    assert all("lines)" in r.output for r in planned)  # shows how much changes
    assert [(r.name, r.status) for r in outcome.service_rows] == [("vmagent.service", "PLAN")]
    assert "would run: systemctl reload-or-restart vmagent.service" in outcome.service_rows[0].output


def test_hosts_dry_run_lists_hosts_scope_files_only(
    installer: ModuleType, node, inventory_path: Path, tmp_path: Path
) -> None:
    outcome = installer.update(new_inventory(tmp_path, inventory_path), dry_run=True, scope="hosts")
    names = {Path(r.name).name for r in outcome.file_rows}
    assert "scrape.yml" in names and not names & set(TARGET_FILES)
    assert node["commands"] == []


def test_update_rejects_unknown_scope(installer: ModuleType, node, inventory_path: Path) -> None:
    with pytest.raises(installer.InstallerError, match="unknown update scope"):
        installer.update(inventory_path, scope="everything")


def test_hosts_then_targets_apply_independently_from_one_yaml(
    installer: ModuleType, node, inventory_path: Path, tmp_path: Path, isolated_state_dir: Path
) -> None:
    supplied = variant(
        tmp_path / "s" / "fake-inventory.yaml", inventory_path,
        hosts=[*EXISTING, {"ip": NEW_IP, "ha_prio": 30}], hypervisors=NEW_HYPERVISORS,
    )
    installer.update(supplied, scope="hosts")
    installer.update(supplied, scope="targets")
    stored = installer.load_configuration(isolated_state_dir / "fake-inventory.yaml")
    assert stored == installer.load_configuration(supplied)
    # Both scopes are now satisfied.
    assert installer.update(supplied, scope="hosts").expected is None
    assert installer.update(supplied, scope="targets").expected is None
    # ...and an identical --install is "already applied".
    assert installer.install(supplied)[0].output == ALREADY_APPLIED


# ============================================================ CLI


@pytest.mark.parametrize(
    "extra",
    [["--hosts"], ["--targets"], ["--install", "--hosts"], ["--update", "--hosts", "--targets"]],
)
def test_main_rejects_invalid_hosts_targets_usage(
    installer: ModuleType, monkeypatch, extra: list[str]
) -> None:
    monkeypatch.setattr(installer, "run_update", lambda a: pytest.fail("must not run"))
    monkeypatch.setattr(installer.sys, "argv", ["prog", "--yaml", "x.yaml", *extra])
    assert installer.main() == 2


@pytest.mark.parametrize(
    "flags, scope",
    [
        ([], "hosts"),  # backwards compatible default
        (["--hosts"], "hosts"),
        (["--targets"], "targets"),
        (["--targets", "--dry-run"], "targets"),
    ],
)
def test_main_dispatches_update_scope(
    installer: ModuleType, monkeypatch, flags: list[str], scope: str
) -> None:
    seen: list[dict] = []

    def fake_update(path, *, dry_run=False, scope="hosts"):
        seen.append({"dry_run": dry_run, "scope": scope})
        return installer.UpdateOutcome([], [], [], None)

    monkeypatch.setattr(installer, "update", fake_update)
    monkeypatch.setattr(installer, "ensure_python_dependencies", lambda **k: None)
    monkeypatch.setattr(
        installer.sys, "argv", ["prog", "--update", "--yaml", "x.yaml", *flags]
    )
    assert installer.main() == 0
    assert seen == [{"dry_run": "--dry-run" in flags, "scope": scope}]


def test_help_documents_scoped_update_flags(installer: ModuleType, capsys) -> None:
    with pytest.raises(SystemExit):
        installer.build_parser().parse_args(["--help"])
    out = " ".join(capsys.readouterr().out.split())
    for text in ("--hosts", "--targets", "--update --hosts --dry-run", "--update --targets"):
        assert text in out
    assert "--hosts" in installer.format_flag_help(None)
    assert "--targets" in installer.format_flag_help(None)


def test_run_update_targets_prints_post_change_report(
    installer: ModuleType, node, inventory_path: Path, tmp_path: Path, monkeypatch, capsys
) -> None:
    monkeypatch.setattr(installer, "listening_ports", lambda: {8428, 8427, 8429, 8880, 9093, 9094})
    monkeypatch.setattr(installer, "unit_installed", lambda unit: True)
    monkeypatch.setattr(
        installer, "interface_ipv4_addresses", lambda iface: (LOCAL_IP, "192.0.2.100")
    )
    monkeypatch.setattr(installer, "http_get", lambda url, timeout=5.0: (200, "OK"))
    supplied = variant(tmp_path / "s.yaml", inventory_path, hypervisors=NEW_HYPERVISORS)
    code = installer.run_update(argparse.Namespace(yaml=supplied, targets=True))
    out = capsys.readouterr().out
    assert code == 0, out
    assert "update --targets" in out and "UPDATED FILES" in out
    comparison = out.split("INVENTORY RENDER COMPARISON")[1]
    assert "WARN" not in comparison and "FAIL" not in out


def test_run_update_dry_run_prints_plan_only(
    installer: ModuleType, node, inventory_path: Path, tmp_path: Path, capsys
) -> None:
    supplied = variant(tmp_path / "s.yaml", inventory_path, hypervisors=NEW_HYPERVISORS)
    code = installer.run_update(argparse.Namespace(yaml=supplied, targets=True, dry_run=True))
    out = capsys.readouterr().out
    assert code == 0
    assert "PLANNED FILE CHANGES" in out and "PLANNED SERVICE ACTIONS" in out
    assert "INVENTORY RENDER COMPARISON" not in out and node["commands"] == []
