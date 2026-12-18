"""Functional tests for VictoriaMetrics configuration rendering."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import ModuleType

import pytest
import yaml


VM_HOST_IPS = ("192.0.2.11", "192.0.2.12", "192.0.2.13")
EXPECTED_EXPORTER_TARGETS = {
    "cluster-alpha": {
        "198.51.100.11",
        "198.51.100.12",
        "198.51.100.13",
    },
    "cluster-beta": {
        "203.0.113.11",
        "203.0.113.12",
        "203.0.113.13",
    },
}


def test_fake_inventory_loads(
    installer: ModuleType,
    inventory_path: Path,
) -> None:
    """The representative YAML must satisfy the installer schema."""

    configuration = installer.load_configuration(inventory_path)

    assert configuration.keepalived_ip.ip == "192.0.2.100"
    assert configuration.keepalived_ip.prefix_len == 24
    assert tuple(host.ip for host in configuration.vm_host_ip) == VM_HOST_IPS
    assert tuple(host.ha_prio for host in configuration.vm_host_ip) == (50, 45, 35)
    assert set(configuration.hypervisor_nodes) == {
        "cluster-alpha",
        "cluster-beta",
    }


def test_identify_current_host_discovers_matching_interface(
    installer: ModuleType,
    inventory_path: Path,
    monkeypatch,
    caplog,
) -> None:
    """The HA source address and interface come from vm_host_ip matching."""

    configuration = installer.load_configuration(inventory_path)
    monkeypatch.setattr(
        installer,
        "host_interface_ipv4_addresses",
        lambda: {"lo": ("127.0.0.1",), "ens192": ("192.0.2.12",)},
    )

    with caplog.at_level(logging.INFO, logger="install-victoriametrics"):
        host, interface_name = installer.identify_current_host(configuration)

    assert host.ip == "192.0.2.12"
    assert host.ha_prio == 45
    assert interface_name == "ens192"
    assert "Using Interface ens192 to proceed with the installation" in caplog.text


def test_identify_current_host_rejects_non_inventory_address(
    installer: ModuleType,
    inventory_path: Path,
    monkeypatch,
) -> None:
    """Host interfaces without a vm_host_ip match must fail clearly."""

    configuration = installer.load_configuration(inventory_path)
    monkeypatch.setattr(
        installer,
        "host_interface_ipv4_addresses",
        lambda: {"ens192": ("198.51.100.200",)},
    )

    with pytest.raises(
        installer.InstallerError,
        match="No interfaces matching the IPs provided in the vm_host_ip section",
    ):
        installer.identify_current_host(configuration)


def test_identify_current_host_rejects_multiple_matching_interfaces(
    installer: ModuleType,
    inventory_path: Path,
    monkeypatch,
) -> None:
    """More than one matching interface is an ambiguous host configuration."""

    configuration = installer.load_configuration(inventory_path)
    monkeypatch.setattr(
        installer,
        "host_interface_ipv4_addresses",
        lambda: {
            "ens192": ("192.0.2.11",),
            "ens224": ("192.0.2.11",),
        },
    )

    with pytest.raises(
        installer.InstallerError,
        match="Multiple interfaces found with duplicate matching IP",
    ):
        installer.identify_current_host(configuration)


def test_deploy_configuration_renders_every_template(
    installer: ModuleType,
    inventory_path: Path,
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Render all templates into an isolated tree and validate their content."""

    configuration = installer.load_configuration(inventory_path)
    rendered_root = tmp_path / "rendered"
    resource_outputs = {
        source: rendered_root / "resources" / destination.name
        for source, destination in installer.RESOURCE_FILES.items()
    }
    jinja_outputs = {
        source: rendered_root / "jinja" / destination.name.removesuffix(".j2")
        for source, destination in installer.JINJA_FILES.items()
    }
    commands: list[list[str]] = []

    monkeypatch.setattr(installer, "RESOURCE_FILES", resource_outputs)
    monkeypatch.setattr(installer, "JINJA_FILES", jinja_outputs)
    monkeypatch.setattr(installer.shutil, "chown", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        installer,
        "run_command",
        lambda arguments, **kwargs: commands.append(list(arguments)),
    )

    local_host = configuration.vm_host_ip[0]
    monkeypatch.setattr(installer.socket, "gethostname", lambda: "vm-monitor-01")
    installer.deploy_configuration(configuration, local_host, "ens192")

    assert commands == [["systemctl", "daemon-reload"]]
    assert all(path.is_file() for path in resource_outputs.values())
    assert all(path.is_file() for path in jinja_outputs.values())

    rendered_by_template = {
        source.name: destination.read_text(encoding="utf-8")
        for source, destination in jinja_outputs.items()
    }
    assert all("{{" not in content and "{%" not in content for content in rendered_by_template.values())

    for template_name in (
        "vmagent.service.j2",
        "vmalert.service.j2",
        "alertmanager.service.j2",
        "vmauth.yml.j2",
        "scrape.yml.j2",
    ):
        for host_ip in VM_HOST_IPS:
            assert host_ip in rendered_by_template[template_name]

    assert "--cluster.advertise-address=192.0.2.11:9094" in rendered_by_template[
        "alertmanager.service.j2"
    ]

    keepalived = rendered_by_template["keepalived.conf.j2"]
    assert "router_id vm-monitor-01" in keepalived
    assert "interface ens192" in keepalived
    assert "virtual_router_id 2" in keepalived
    assert "priority 50" in keepalived
    assert "unicast_src_ip 192.0.2.11" in keepalived
    assert "192.0.2.100/24 dev ens192" in keepalived
    peer_block = keepalived.split("unicast_peer {", 1)[1].split("}", 1)[0]
    assert "192.0.2.11" not in peer_block
    assert "192.0.2.12" in peer_block
    assert "192.0.2.13" in peer_block

    vmauth = yaml.safe_load(rendered_by_template["vmauth.yml.j2"])
    assert vmauth["unauthorized_user"]["url_prefix"] == [
        f"http://{host_ip}:8428" for host_ip in VM_HOST_IPS
    ]

    scrape = yaml.safe_load(rendered_by_template["scrape.yml.j2"])
    scrape_jobs = {job["job_name"]: job for job in scrape["scrape_configs"]}
    assert scrape_jobs["node-exporter"]["file_sd_configs"][0]["files"] == [
        "/etc/victoriametrics/targets/node-exporter.json"
    ]
    assert scrape_jobs["libvirt-exporter"]["file_sd_configs"][0]["files"] == [
        "/etc/victoriametrics/targets/libvirt-exporter.json"
    ]

    _assert_exporter_json(
        rendered_by_template["node-exporter.json.j2"], port=9388
    )
    _assert_exporter_json(
        rendered_by_template["libvirt-exporter.json.j2"], port=9177
    )


def _assert_exporter_json(rendered: str, port: int) -> None:
    """Check exporter targets and their cluster-name association."""

    targets = json.loads(rendered)
    assert len(targets) == 6
    actual: dict[str, set[str]] = {}
    for entry in targets:
        labels = entry["labels"]
        host_ip = labels["host_name"]
        assert entry["targets"] == [f"{host_ip}:{port}"]
        actual.setdefault(labels["cluster_name"], set()).add(host_ip)
    assert actual == EXPECTED_EXPORTER_TARGETS


def test_systemd_continuations_have_no_blank_lines(
    installer: ModuleType,
    inventory_path: Path,
    tmp_path: Path,
    monkeypatch,
) -> None:
    """A blank line after a trailing backslash would end ExecStart= early."""

    configuration = installer.load_configuration(inventory_path)
    outputs = {
        source: tmp_path / destination.name.removesuffix(".j2")
        for source, destination in installer.JINJA_FILES.items()
    }
    monkeypatch.setattr(installer, "RESOURCE_FILES", {})
    monkeypatch.setattr(installer, "JINJA_FILES", outputs)
    monkeypatch.setattr(installer.shutil, "chown", lambda *a, **k: None)
    monkeypatch.setattr(installer, "run_command", lambda *a, **k: None)
    installer.deploy_configuration(configuration, configuration.vm_host_ip[0], "ens192")

    for name in ("vmagent.service", "vmalert.service", "alertmanager.service"):
        lines = (tmp_path / name).read_text(encoding="utf-8").splitlines()
        for current, following in zip(lines, lines[1:]):
            if current.endswith("\\"):
                assert following.strip(), f"blank line after continuation in {name}"
