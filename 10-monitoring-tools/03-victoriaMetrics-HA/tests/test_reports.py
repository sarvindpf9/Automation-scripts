"""Tests for the --status / --check reports and the install summary."""

from __future__ import annotations

import argparse
import io
from pathlib import Path
from types import ModuleType

import pytest

HOST_IP = "192.0.2.11"


@pytest.fixture()
def deployed(installer: ModuleType, inventory_path: Path, tmp_path: Path, monkeypatch):
    """Deploy every managed file into tmp_path and return (config, host, root)."""

    configuration = installer.load_configuration(inventory_path)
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
    monkeypatch.setattr(installer.shutil, "chown", lambda *a, **k: None)
    monkeypatch.setattr(installer, "run_command", lambda *a, **k: None)
    monkeypatch.setattr(installer.socket, "gethostname", lambda: "vm-monitor-01")
    host = configuration.vm_host_ip[0]
    installer.deploy_configuration(configuration, host, "ens192")
    monkeypatch.setattr(installer, "KEEPALIVED_CONF", root / "keepalived.conf")
    return configuration, host, root


AM_STATUS = (
    '{"cluster": {"status": "ready", "peers": ['
    '{"address": "192.0.2.12:9094"}, {"address": "192.0.2.13:9094"}]}}'
)


def fake_http(am_status: str = AM_STATUS, down: bool = False):
    """Return an http_get stub answering like a healthy node."""

    def get(url: str, timeout: float = 5.0):
        if down:
            return None, "Connection refused"
        if url.endswith("/health") or url.endswith("/-/healthy"):
            return 200, "OK"
        if "/api/v1/query" in url:
            return 200, '{"status":"success","data":{"resultType":"vector","result":[]}}'
        if url.endswith("/api/v2/status"):
            return 200, am_status
        return 404, "not found"

    return get


def _fake_host(installer, monkeypatch, *, vip_held: bool, ports: set[int], active=True):
    """Stub systemd, ss and ip so the reports see a simulated host."""

    def state(unit: str) -> tuple[str, str]:
        if unit in ("vmagent.service", "vmalert.service"):
            return ("active" if vip_held else "inactive", "static")
        return ("active" if active else "inactive", "enabled")

    monkeypatch.setattr(installer, "service_state", state)
    monkeypatch.setattr(installer, "unit_installed", lambda unit: True)
    monkeypatch.setattr(installer, "http_get", fake_http())
    monkeypatch.setattr(installer, "run_status", lambda args: (0, ""))
    monkeypatch.setattr(installer, "listening_ports", lambda: ports)
    addresses = ("192.0.2.11", "192.0.2.100") if vip_held else ("192.0.2.11",)
    monkeypatch.setattr(installer, "interface_ipv4_addresses", lambda iface: addresses)


ALL_PORTS = {8428, 8427, 8429, 8880, 9093, 9094, 3000}
BACKUP_PORTS = {8428, 8427, 9093, 9094, 3000}


def test_parse_keepalived_conf(installer: ModuleType, deployed) -> None:
    _, _, root = deployed
    info = installer.parse_keepalived_conf(
        (root / "keepalived.conf").read_text(encoding="utf-8")
    )
    assert info.router_id == "vm-monitor-01"
    assert info.state == "BACKUP"
    assert info.interface == "ens192"
    assert info.priority == 50
    assert info.source_ip == HOST_IP
    assert info.peers == ("192.0.2.12", "192.0.2.13")
    assert (info.vip, info.vip_prefix_len, info.vip_interface) == (
        "192.0.2.100",
        24,
        "ens192",
    )


def test_listening_ports_parses_ss(installer: ModuleType, monkeypatch) -> None:
    output = (
        "LISTEN 0 4096 *:8428 *:*\n"
        "LISTEN 0 4096 [::]:3000 [::]:*\n"
        "LISTEN 0 128 127.0.0.1:8880 0.0.0.0:*\n"
    )
    monkeypatch.setattr(installer, "capture", lambda *a, **k: output)
    assert installer.listening_ports() == {8428, 3000, 8880}
    monkeypatch.setattr(installer, "capture", lambda *a, **k: None)
    assert installer.listening_ports() is None


def test_status_master_node(installer: ModuleType, deployed, monkeypatch) -> None:
    _fake_host(installer, monkeypatch, vip_held=True, ports=ALL_PORTS)
    node = installer.collect_node_state()
    assert node.role == "MASTER"
    sections = {t: rows for t, _, rows in installer.status_reports(node)}
    keepalived = {r.name: r for r in sections["KEEPALIVED HA"]}
    assert "MASTER" in keepalived["Current HA role"].output
    assert keepalived["Priority"].output == "50"
    assert keepalived["Peer hosts (unicast_peer)"].output == "192.0.2.12\n192.0.2.13"
    assert all(r.status == "OK" for r in sections["SERVICE PORTS"])
    portals = {r.name: r.output for r in sections["PORTALS"]}
    assert portals["VictoriaMetrics vmui"] == "http://192.0.2.100:8427/vmui"
    assert portals["Grafana"] == "http://192.0.2.100:3000/"


def test_status_backup_node_tolerates_stopped_vmagent_vmalert(
    installer: ModuleType, deployed, monkeypatch
) -> None:
    _fake_host(installer, monkeypatch, vip_held=False, ports=BACKUP_PORTS)
    node = installer.collect_node_state()
    assert node.role == "BACKUP"
    rows = {r.name: r for r in dict((t, r) for t, _, r in installer.status_reports(node))["SERVICE PORTS"]}
    assert rows["vmagent :8429"].status == "OK"  # not listening is the expected state
    assert rows["vmalert :8880"].status == "OK"
    assert rows["victoria-metrics :8428"].status == "OK"


def test_status_flags_missing_ports_and_master_without_agent(
    installer: ModuleType, deployed, monkeypatch
) -> None:
    _fake_host(installer, monkeypatch, vip_held=True, ports={8428})
    node = installer.collect_node_state()
    rows = {r.name: r for r in installer.port_rows(node)}
    assert rows["vmagent :8429"].status == "FAIL"
    assert rows["grafana :3000"].status == "INFO"  # optional component
    assert rows["victoria-metrics :8428"].status == "OK"


def test_status_without_keepalived_conf(
    installer: ModuleType, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(installer, "KEEPALIVED_CONF", tmp_path / "missing.conf")
    _fake_host(installer, monkeypatch, vip_held=False, ports=set())
    node = installer.collect_node_state()
    assert node.role == "UNKNOWN"
    assert any(r.status == "FAIL" for r in installer.keepalived_rows(node))
    assert installer.portal_rows(node)[0].status == "WARN"


def test_check_services_inactive_is_fail(
    installer: ModuleType, deployed, monkeypatch
) -> None:
    _fake_host(installer, monkeypatch, vip_held=False, ports=set(), active=False)
    node = installer.collect_node_state()
    services = {r.name: r for r in installer.check_reports(node, None)[0][2]}
    assert services["victoria-metrics.service"].status == "FAIL"
    # keepalived is down, so the HA role is UNKNOWN and vmagent cannot be judged.
    assert services["vmagent.service"].status == "INFO"
    assert services["keepalived.service"].status == "FAIL"


def test_check_files_omit_large_content(
    installer: ModuleType, deployed, monkeypatch
) -> None:
    _fake_host(installer, monkeypatch, vip_held=True, ports=ALL_PORTS)
    node = installer.collect_node_state()
    reports = {t: rows for t, _, rows in installer.check_reports(node, None)}
    contents = {Path(r.name).name: r for r in reports["FILE CONTENTS"]}
    for name in (
        "libvirt-exporter.json",
        "node-exporter.json",
        "prometheus-alerts.yaml",
        "prometheus-rules.yaml",
    ):
        assert contents[name].status == "INFO"
        assert "intentionally not displayed" in contents[name].output
        assert "[" not in contents[name].output.split("cat")[0]
    assert "priority 50" in contents["keepalived.conf"].output
    assert "http://192.0.2.11:8428" in contents["vmauth.yml"].output
    assert len(contents) == len(installer.RESOURCE_FILES) + len(installer.JINJA_FILES)
    assert reports["INVENTORY RENDER COMPARISON"][0].status == "INFO"


def test_check_file_state_reports_mode_and_missing(
    installer: ModuleType, deployed
) -> None:
    _, _, root = deployed
    state = installer.file_state_result(root / "keepalived.conf")
    assert state.actual.startswith("0644 ")
    assert state.expected == "0644 root:root"
    assert installer.file_state_result(root / "nope").status == "FAIL"


def test_comparison_detects_drift(installer: ModuleType, deployed, monkeypatch) -> None:
    configuration, host, root = deployed
    _fake_host(installer, monkeypatch, vip_held=True, ports=ALL_PORTS)
    expected = installer.expected_contents(configuration, host, "ens192")
    node = installer.collect_node_state()

    clean = dict((t, r) for t, _, r in installer.check_reports(node, expected))
    assert all(r.status == "OK" for r in clean["INVENTORY RENDER COMPARISON"])

    (root / "keepalived.conf").write_text("priority 1\n", encoding="utf-8")
    (root / "node-exporter.json").write_text("[]\n", encoding="utf-8")
    drift = {
        Path(r.name).name: r
        for r in dict(
            (t, r) for t, _, r in installer.check_reports(node, expected)
        )["INVENTORY RENDER COMPARISON"]
    }
    assert drift["keepalived.conf"].status == "WARN"
    assert "-    priority 50" in drift["keepalived.conf"].output
    assert drift["node-exporter.json"].status == "WARN"
    assert "not displayed" in drift["node-exporter.json"].output
    assert drift["vmauth.yml"].status == "OK"


def test_render_section_style_and_markup_safety(installer: ModuleType) -> None:
    console = installer.Console(file=io.StringIO(), width=100, force_terminal=False)
    rows = [
        installer.CheckResult("a.yml", "OK", "group_by: ['alertname']"),
        installer.CheckResult("b", "WARN", actual="0600 root:root", expected="0640 root:root"),
    ]
    installer.render_section(console, "FILE CONTENTS", rows, "File")
    text = console.file.getvalue()
    assert "FILE CONTENTS" in text and "╭" in text  # ROUNDED box, like hostinfo_check
    assert "['alertname']" in text  # not swallowed as Rich markup
    assert "Actual" in text and "Expected" in text


def test_run_reports_end_to_end(
    installer: ModuleType, deployed, monkeypatch, capsys
) -> None:
    configuration, host, _ = deployed
    _fake_host(installer, monkeypatch, vip_held=True, ports=ALL_PORTS)
    arguments = argparse.Namespace(status=True, check=True, yaml=None)
    code = installer.run_reports(arguments)
    out = capsys.readouterr().out
    assert code == 0
    for title in ("KEEPALIVED HA", "SERVICE PORTS", "PORTALS", "SERVICES",
                  "FILE STATE", "FILE CONTENTS", "Host Name", "Report Time"):
        assert title in out
    assert "http://192.0.2.100:8427/vmui" in out

    _fake_host(installer, monkeypatch, vip_held=True, ports=set())
    assert installer.run_reports(arguments) == 1  # FAIL rows -> non-zero exit


def test_main_dispatches_reports_and_validates_flags(
    installer: ModuleType, monkeypatch
) -> None:
    monkeypatch.setattr(installer, "run_reports", lambda arguments: 0)
    monkeypatch.setattr(installer.sys, "argv", ["prog", "--status"])
    assert installer.main() == 0
    monkeypatch.setattr(installer.sys, "argv", ["prog", "--check", "--yaml", "x.yaml"])
    assert installer.main() == 0
    monkeypatch.setattr(installer.sys, "argv", ["prog", "--sync"])
    assert installer.main() == 2  # still reserved
    monkeypatch.setattr(installer.sys, "argv", ["prog", "--info"])
    assert installer.main() == 2  # still reserved
    monkeypatch.setattr(installer.sys, "argv", ["prog"])
    assert installer.main() == 2  # nothing to do


def test_main_dry_run_validation_and_dispatch(
    installer: ModuleType, monkeypatch
) -> None:
    seen: list[Path] = []
    monkeypatch.setattr(
        installer, "preview_install", lambda path: seen.append(path) or ([], [])
    )
    monkeypatch.setattr(installer, "render_install_preview", lambda *args: None)

    monkeypatch.setattr(installer.sys, "argv", ["prog", "--dry-run"])
    assert installer.main() == 2
    monkeypatch.setattr(
        installer.sys,
        "argv",
        ["prog", "--dry-run", "--yaml", "inventory.yaml", "--check"],
    )
    assert installer.main() == 2
    monkeypatch.setattr(
        installer.sys,
        "argv",
        ["prog", "--dry-run", "--yaml", "inventory.yaml"],
    )
    assert installer.main() == 0
    assert seen == [Path("inventory.yaml")]
    monkeypatch.setattr(
        installer.sys,
        "argv",
        ["prog", "--install", "--dry-run", "--yaml", "inventory.yaml"],
    )
    assert installer.main() == 0
    assert seen[-1] == Path("inventory.yaml")


def test_install_returns_steps_and_summary_renders(
    installer: ModuleType, inventory_path: Path, monkeypatch, capsys,
    isolated_state_dir: Path,
) -> None:
    for name in ("ensure_root", "ensure_supported_platform", "install_packages",
                 "create_directories", "validate_templates"):
        monkeypatch.setattr(installer, name, lambda *a, **k: None)
    versions: list[str] = []
    monkeypatch.setattr(
        installer, "install_victoriametrics_binaries", lambda v: versions.append(v)
    )
    monkeypatch.setattr(
        installer, "install_alertmanager_binary", lambda v: versions.append(v)
    )
    monkeypatch.setattr(installer, "deploy_configuration", lambda *a: (8, 6))
    monkeypatch.setattr(
        installer,
        "host_interface_ipv4_addresses",
        lambda: {"ens192": (HOST_IP,)},
    )

    steps = installer.install(inventory_path)
    assert versions == [
        installer.VICTORIAMETRICS_VERSION,
        installer.ALERTMANAGER_VERSION,
    ]
    assert [s.name for s in steps] == [
        "Pre-flight checks", "Packages", "Users and directories",
        "VictoriaMetrics binaries", "Alertmanager binary", "Configuration",
        "Local state",
    ]
    assert steps[-2].output.startswith("8 file(s) written, 6 already current")
    assert str(isolated_state_dir) in steps[-1].output
    assert (isolated_state_dir / "fake-inventory.yaml").is_file()
    assert (isolated_state_dir / "keepalived.conf").is_file()
    installer.render_install_summary(steps)
    assert "INSTALLATION" in capsys.readouterr().out


def test_preview_install_reports_changes_without_mutation(
    installer: ModuleType,
    inventory_path: Path,
    monkeypatch,
    capsys,
) -> None:
    monkeypatch.setattr(installer, "ensure_supported_platform", lambda: None)
    monkeypatch.setattr(
        installer,
        "host_interface_ipv4_addresses",
        lambda: {"ens192": (HOST_IP,)},
    )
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
            lambda *args, operation=name, **kwargs: pytest.fail(
                f"dry-run called mutating operation {operation}"
            ),
        )

    steps, files = installer.preview_install(inventory_path)

    assert any(row.status == "PLAN" for row in steps)
    assert files and all(row.status in {"PLAN", "INFO"} for row in files)
    installer.render_install_preview(steps, files)
    output = capsys.readouterr().out
    assert "INSTALLATION PREVIEW" in output
    assert "PLANNED FILE CHANGES" in output


# ---------------------------------------------------------------- --start / --stop


@pytest.fixture()
def systemctl(installer: ModuleType, monkeypatch):
    """Record run_command calls; units report active after start, inactive after stop."""

    calls: list[list[str]] = []
    active: dict[str, str] = {}
    fail_on: set[tuple[str, ...]] = set()

    def run(arguments):
        command = [str(a) for a in arguments]
        calls.append(command)
        if tuple(command) in fail_on:
            raise installer.InstallerError(f"command failed (1): {' '.join(command)}")
        if command[:3] == ["systemctl", "enable", "--now"]:
            active[command[3]] = "active"
        if command[:2] == ["systemctl", "stop"]:
            active[command[2]] = "inactive"

    monkeypatch.setattr(installer, "run_command", run)
    monkeypatch.setattr(
        installer, "service_state", lambda unit: (active.get(unit, "inactive"), "enabled")
    )
    monkeypatch.setattr(installer, "run_status", lambda args: (0, ""))
    monkeypatch.setattr(installer, "unit_installed", lambda unit: True)
    monkeypatch.setattr(installer.time, "sleep", lambda seconds: calls.append(["sleep", str(seconds)]))
    return calls, active, fail_on


def test_start_runs_the_documented_sequence(installer: ModuleType, systemctl) -> None:
    calls, _, _ = systemctl
    rows = installer.start_services()

    assert calls == [
        ["systemctl", "daemon-reload"],
        ["systemctl", "enable", "--now", "victoria-metrics.service"],
        ["systemctl", "enable", "--now", "vmauth.service"],
        ["systemd-analyze", "verify", "/etc/systemd/system/vmagent.service"],
        ["systemctl", "daemon-reload"],
        ["systemd-analyze", "verify", "/etc/systemd/system/vmalert.service"],
        ["systemctl", "daemon-reload"],
        ["systemctl", "enable", "--now", "alertmanager.service"],
        ["sleep", "5"],
        ["systemctl", "enable", "--now", "grafana-server.service"],
        ["systemctl", "enable", "--now", "keepalived.service"],
    ]
    # vmagent/vmalert are verified but never enabled or started here.
    assert not any("vmagent" in c and "enable" in c for c in calls)
    by_name = {r.name: r for r in rows}
    assert all(r.status in ("OK", "INFO") for r in rows)
    assert by_name["keepalived -t"].status == "OK"
    assert "is-active: active" in by_name["vmauth.service"].output
    assert "keepalived starts it" in by_name["vmagent.service"].output


def test_start_aborts_before_keepalived_on_failure(
    installer: ModuleType, systemctl
) -> None:
    calls, _, fail_on = systemctl
    fail_on.add(("systemctl", "enable", "--now", "vmauth.service"))
    rows = installer.start_services()

    assert rows[-2].status == "FAIL" and rows[-2].name == "vmauth.service"
    assert rows[-1].name == "Remaining steps"
    assert ["systemctl", "enable", "--now", "keepalived.service"] not in calls
    assert ["systemctl", "enable", "--now", "alertmanager.service"] not in calls


def test_start_fails_when_unit_does_not_become_active(
    installer: ModuleType, systemctl, monkeypatch
) -> None:
    monkeypatch.setattr(installer, "service_state", lambda unit: ("failed", "enabled"))
    rows = installer.start_services()
    assert rows[1].name == "victoria-metrics.service" and rows[1].status == "FAIL"


def test_start_aborts_when_keepalived_config_test_fails(
    installer: ModuleType, systemctl, monkeypatch
) -> None:
    calls, _, _ = systemctl
    monkeypatch.setattr(installer, "run_status", lambda args: (1, "bad config"))
    rows = installer.start_services()
    failed = [r for r in rows if r.status == "FAIL"]
    assert failed[0].name == "keepalived -t" and "bad config" in failed[0].output
    assert ["systemctl", "enable", "--now", "keepalived.service"] not in calls


def test_start_reports_systemd_analyze_failure(
    installer: ModuleType, systemctl
) -> None:
    _, _, fail_on = systemctl
    fail_on.add(("systemd-analyze", "verify", "/etc/systemd/system/vmalert.service"))
    rows = installer.start_services()
    assert any(r.name == "vmalert.service" and r.status == "FAIL" for r in rows)


def test_stop_stops_in_reverse_order_and_reports(
    installer: ModuleType, systemctl
) -> None:
    calls, active, _ = systemctl
    active.update({unit: "active" for unit in installer.STOP_ORDER})
    rows = installer.stop_services()

    assert [c[2] for c in calls if c[:2] == ["systemctl", "stop"]] == [
        "keepalived.service",
        "alertmanager.service",
        "grafana-server.service",
        "vmalert.service",
        "vmagent.service",
        "vmauth.service",
        "victoria-metrics.service",
    ]
    assert all(r.status == "OK" for r in rows)
    assert not any(c[:2] == ["systemctl", "disable"] for c in calls)


def test_stop_flags_unit_that_stays_active(
    installer: ModuleType, systemctl, monkeypatch
) -> None:
    monkeypatch.setattr(
        installer,
        "service_state",
        lambda unit: ("active" if unit == "vmauth.service" else "inactive", "enabled"),
    )
    rows = {r.name: r for r in installer.stop_services()}
    assert rows["vmauth.service"].status == "FAIL"
    assert rows["keepalived.service"].status == "OK"


# ------------------------------------------------------------- --check verification


def test_check_verification_sections_healthy_master(
    installer: ModuleType, deployed, monkeypatch
) -> None:
    _fake_host(installer, monkeypatch, vip_held=True, ports=ALL_PORTS)
    node = installer.collect_node_state()
    reports = {t: rows for t, _, rows in installer.check_reports(node, None)}

    vm = {r.name: r for r in reports["VICTORIA-METRICS / VMAUTH VERIFICATION"]}
    assert vm["victoria-metrics :8428 listening"].status == "OK"
    assert vm["vmauth :8427 listening"].status == "OK"
    assert vm["victoria-metrics /health"].status == "OK"
    assert vm["vmauth /health"].status == "OK"
    assert vm["vmauth query(1)"].status == "OK"
    assert "status=success" in vm["vmauth query(1)"].output

    am = {r.name: r for r in reports["ALERTMANAGER VERIFICATION"]}
    assert am["alertmanager :9093 listening"].status == "OK"
    assert am["alertmanager cluster :9094 listening"].status == "OK"
    assert am["alertmanager /-/healthy"].status == "OK"
    assert am["alertmanager cluster status"].output == "ready"
    assert am["alertmanager cluster peers"].status == "OK"
    assert "192.0.2.12:9094" in am["alertmanager cluster peers"].output

    ka = {r.name: r for r in reports["KEEPALIVED VERIFICATION"]}
    assert ka["keepalived -t -f"].status == "OK"
    assert "MASTER" in ka["VIP 192.0.2.100 on ens192"].output
    assert ka["vmagent.service"].actual == "active"
    assert ka["vmagent.service"].expected == "active (VIP holder)"
    assert ka["vmagent.service"].status == ka["vmalert.service"].status == "OK"


def test_check_verification_backup_expects_inactive_agents(
    installer: ModuleType, deployed, monkeypatch
) -> None:
    _fake_host(installer, monkeypatch, vip_held=False, ports=BACKUP_PORTS)
    node = installer.collect_node_state()
    ka = {r.name: r for r in installer.keepalived_verification_rows(node)}
    assert "BACKUP" in ka["VIP 192.0.2.100 on ens192"].output
    for unit in ("vmagent.service", "vmalert.service"):
        assert ka[unit].actual == "inactive"
        assert ka[unit].expected == "inactive (BACKUP node)"
        assert ka[unit].status == "OK"

    # A running vmagent on a BACKUP node is a failure.
    monkeypatch.setattr(installer, "service_state", lambda unit: ("active", "static"))
    ka = {r.name: r for r in installer.keepalived_verification_rows(node)}
    assert ka["vmagent.service"].status == "FAIL"
    services = installer.component_service_result(
        next(c for c in installer.COMPONENTS if c.label == "vmalert"), "BACKUP"
    )
    assert services.status == "FAIL"


def test_check_verification_failures(
    installer: ModuleType, deployed, monkeypatch
) -> None:
    _fake_host(installer, monkeypatch, vip_held=True, ports={8428})
    monkeypatch.setattr(installer, "http_get", fake_http(down=True))
    monkeypatch.setattr(installer, "run_status", lambda args: (1, "syntax error line 3"))
    node = installer.collect_node_state()
    reports = {t: rows for t, _, rows in installer.check_reports(node, None)}

    vm = {r.name: r for r in reports["VICTORIA-METRICS / VMAUTH VERIFICATION"]}
    assert vm["vmauth :8427 listening"].status == "FAIL"
    assert vm["vmauth /health"].status == "FAIL"
    assert "Connection refused" in vm["vmauth /health"].output
    assert vm["vmauth query(1)"].status == "FAIL"
    am = {r.name: r for r in reports["ALERTMANAGER VERIFICATION"]}
    assert am["alertmanager cluster"].status == "FAIL"
    ka = {r.name: r for r in reports["KEEPALIVED VERIFICATION"]}
    assert ka["keepalived -t -f"].status == "FAIL"
    assert "syntax error line 3" in ka["keepalived -t -f"].output


def test_alertmanager_missing_peer_and_unready_cluster(
    installer: ModuleType, deployed, monkeypatch
) -> None:
    _fake_host(installer, monkeypatch, vip_held=True, ports=ALL_PORTS)
    monkeypatch.setattr(
        installer,
        "http_get",
        fake_http('{"cluster": {"status": "settling", "peers": [{"address": "192.0.2.12:9094"}]}}'),
    )
    node = installer.collect_node_state()
    am = {r.name: r for r in installer.alertmanager_verification_rows(node, ALL_PORTS)}
    assert am["alertmanager cluster status"].status == "WARN"
    assert am["alertmanager cluster peers"].status == "WARN"
    assert "missing peers: 192.0.2.13:9094" in am["alertmanager cluster peers"].output


def test_http_get_against_real_loopback_server(installer: ModuleType) -> None:
    import http.server
    import threading

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            code = 200 if self.path == "/health" else 404
            self.send_response(code)
            self.end_headers()
            self.wfile.write(b"OK" if code == 200 else b"nope")

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    try:
        assert installer.http_get(f"http://127.0.0.1:{port}/health") == (200, "OK")
        assert installer.http_get(f"http://127.0.0.1:{port}/x") == (404, "nope")
    finally:
        server.shutdown()
    code, detail = installer.http_get(f"http://127.0.0.1:{port}/health", timeout=1)
    assert code is None and detail


# ------------------------------------------------------------------ flag dispatch


def test_main_start_stop_flags(installer: ModuleType, monkeypatch) -> None:
    seen: list[argparse.Namespace] = []
    monkeypatch.setattr(installer, "run_reports", lambda a: seen.append(a) or 0)
    monkeypatch.setattr(installer.sys, "argv", ["prog", "--start"])
    assert installer.main() == 0 and seen[-1].start and not seen[-1].stop
    monkeypatch.setattr(installer.sys, "argv", ["prog", "--stop", "--status"])
    assert installer.main() == 0 and seen[-1].stop and seen[-1].status
    monkeypatch.setattr(installer.sys, "argv", ["prog", "--start", "--stop"])
    assert installer.main() == 2


def test_run_reports_start_then_check(
    installer: ModuleType, deployed, systemctl, monkeypatch, capsys
) -> None:
    monkeypatch.setattr(installer, "ensure_root", lambda: None)
    monkeypatch.setattr(installer, "validate_templates_deployed", lambda: None)
    _fake_host(installer, monkeypatch, vip_held=True, ports=ALL_PORTS)
    arguments = argparse.Namespace(
        start=True, stop=False, status=False, check=True, yaml=None
    )
    assert installer.run_reports(arguments) == 0
    out = capsys.readouterr().out
    # The start report comes first; the verification runs against the started stack.
    assert out.index("START SERVICES") < out.index("VICTORIA-METRICS / VMAUTH VERIFICATION")
    for title in ("ALERTMANAGER VERIFICATION", "KEEPALIVED VERIFICATION"):
        assert title in out


def test_run_reports_stop_reports_and_returns_failure(
    installer: ModuleType, deployed, systemctl, monkeypatch, capsys
) -> None:
    monkeypatch.setattr(installer, "ensure_root", lambda: None)
    arguments = argparse.Namespace(
        start=False, stop=True, status=False, check=False, yaml=None
    )
    assert installer.run_reports(arguments) == 0
    assert "STOP SERVICES" in capsys.readouterr().out
    monkeypatch.setattr(installer, "service_state", lambda unit: ("active", "enabled"))
    assert installer.run_reports(arguments) == 1


def test_start_requires_root_and_deployed_units(
    installer: ModuleType, monkeypatch
) -> None:
    arguments = argparse.Namespace(
        start=True, stop=False, status=False, check=False, yaml=None
    )
    monkeypatch.setattr(installer.os, "geteuid", lambda: 1000)
    with pytest.raises(installer.InstallerError, match="must be run as root"):
        installer.run_reports(arguments)
    monkeypatch.setattr(installer.os, "geteuid", lambda: 0)
    monkeypatch.setattr(installer.Path, "is_file", lambda self: False)
    with pytest.raises(installer.InstallerError, match="run the installer first"):
        installer.run_reports(arguments)


# ------------------------------------------------------------------ grafana (optional)


def test_start_grafana_not_installed_is_info_and_does_not_block(
    installer: ModuleType, systemctl, monkeypatch
) -> None:
    calls, _, _ = systemctl
    monkeypatch.setattr(installer, "unit_installed", lambda unit: unit != "grafana-server.service")
    rows = {r.name: r for r in installer.start_services()}
    assert rows["grafana-server.service"].status == "INFO"
    assert "not installed" in rows["grafana-server.service"].output
    assert ["systemctl", "enable", "--now", "grafana-server.service"] not in calls
    assert rows["keepalived.service"].status == "OK"  # keepalived still started


def test_start_grafana_failure_is_info_and_does_not_abort(
    installer: ModuleType, systemctl
) -> None:
    calls, _, fail_on = systemctl
    fail_on.add(("systemctl", "enable", "--now", "grafana-server.service"))
    rows = {r.name: r for r in installer.start_services()}
    assert rows["grafana-server.service"].status == "INFO"
    assert "not running" in rows["grafana-server.service"].output
    assert ["systemctl", "enable", "--now", "keepalived.service"] in calls


def test_stop_grafana_info_when_absent_or_not_running(
    installer: ModuleType, systemctl, monkeypatch
) -> None:
    calls, active, _ = systemctl
    monkeypatch.setattr(installer, "unit_installed", lambda unit: unit != "grafana-server.service")
    rows = {r.name: r for r in installer.stop_services()}
    assert rows["grafana-server.service"].status == "INFO"
    assert "not installed" in rows["grafana-server.service"].output
    assert ["systemctl", "stop", "grafana-server.service"] not in calls

    calls.clear()
    monkeypatch.setattr(installer, "unit_installed", lambda unit: True)
    rows = {r.name: r for r in installer.stop_services()}  # installed but inactive
    assert rows["grafana-server.service"].status == "INFO"
    assert "not running" in rows["grafana-server.service"].output
    assert ["systemctl", "stop", "grafana-server.service"] not in calls


def test_stop_grafana_running_is_stopped_and_ok(
    installer: ModuleType, systemctl
) -> None:
    calls, active, _ = systemctl
    active["grafana-server.service"] = "active"
    rows = {r.name: r for r in installer.stop_services()}
    assert ["systemctl", "stop", "grafana-server.service"] in calls
    assert rows["grafana-server.service"].status == "OK"


def test_grafana_reported_as_info_in_check_and_status(
    installer: ModuleType, deployed, monkeypatch
) -> None:
    _fake_host(installer, monkeypatch, vip_held=True, ports=ALL_PORTS - {3000}, active=True)
    base_state = installer.service_state
    monkeypatch.setattr(
        installer,
        "service_state",
        lambda unit: ("inactive", "enabled") if unit == "grafana-server.service" else base_state(unit),
    )
    node = installer.collect_node_state()
    services = {r.name: r for r in installer.check_reports(node, None)[0][2]}
    assert services["grafana-server.service"].status == "INFO"
    assert "not running" in services["grafana-server.service"].output
    ports = {r.name: r for r in installer.port_rows(node)}
    assert ports["grafana :3000"].status == "INFO"

    monkeypatch.setattr(installer, "unit_installed", lambda unit: unit != "grafana-server.service")
    assert "not installed" in {r.name: r for r in installer.port_rows(node)}["grafana :3000"].output
    assert "not installed" in installer.component_service_result(
        next(c for c in installer.COMPONENTS if c.label == "grafana"), "MASTER"
    ).output


# ------------------------------------------------- BACKUP node: message + stop command


def test_backup_node_with_running_agents_fails_with_stop_command(
    installer: ModuleType, deployed, monkeypatch
) -> None:
    _fake_host(installer, monkeypatch, vip_held=False, ports=BACKUP_PORTS | {8429, 8880})
    monkeypatch.setattr(
        installer,
        "service_state",
        lambda unit: ("active", "static" if unit.startswith(("vmagent", "vmalert")) else "enabled"),
    )
    node = installer.collect_node_state()
    assert node.role == "BACKUP"

    for unit in ("vmagent.service", "vmalert.service"):
        row = next(r for r in installer.check_reports(node, None)[0][2] if r.name == unit)
        assert row.status == "FAIL"
        assert f"systemctl stop {unit}" in row.output
        assert "BACKUP node" in row.output and "never run it on the MASTER" in row.output

    verification = {r.name: r for r in installer.keepalived_verification_rows(node)}
    assert verification["vmagent.service"].status == "FAIL"
    assert "systemctl stop vmagent.service" in verification["vmagent.service"].output

    ports = {r.name: r for r in installer.port_rows(node)}
    assert ports["vmagent :8429"].status == "FAIL"
    assert "systemctl stop vmagent.service" in ports["vmagent :8429"].output


def test_stop_command_hint_only_on_backup_node(
    installer: ModuleType, deployed, monkeypatch
) -> None:
    # MASTER with running agents: healthy, and no stop command is ever suggested.
    _fake_host(installer, monkeypatch, vip_held=True, ports=ALL_PORTS)
    node = installer.collect_node_state()
    rows = (
        installer.check_reports(node, None)[0][2]
        + installer.keepalived_verification_rows(node)
        + installer.port_rows(node)
    )
    assert node.role == "MASTER"
    assert not any("systemctl stop" in r.output for r in rows)

    # BACKUP with stopped agents: healthy, no hint either.
    _fake_host(installer, monkeypatch, vip_held=False, ports=BACKUP_PORTS)
    node = installer.collect_node_state()
    rows = (
        installer.check_reports(node, None)[0][2]
        + installer.keepalived_verification_rows(node)
        + installer.port_rows(node)
    )
    assert not any("systemctl stop" in r.output for r in rows)

    # Role UNKNOWN: never advise stopping anything.
    monkeypatch.setattr(installer, "service_state", lambda unit: ("inactive", "static"))
    unknown = installer.collect_node_state()
    assert unknown.role == "UNKNOWN"
    assert not any("systemctl stop" in r.output for r in installer.check_reports(unknown, None)[0][2])


def test_backup_hint_is_rendered_under_comparison_table(installer: ModuleType) -> None:
    console = installer.Console(file=io.StringIO(), width=120, force_terminal=False)
    row = installer.CheckResult(
        "vmagent.service",
        "FAIL",
        installer.backup_stop_hint(["vmagent.service"]),
        actual="active",
        expected="inactive (BACKUP node)",
    )
    installer.render_section(console, "KEEPALIVED VERIFICATION", [row])
    text = console.file.getvalue()
    assert "inactive (BACKUP node)" in text and "Actual" in text
    assert "systemctl stop vmagent.service" in " ".join(text.split())


# ------------------------------------------------------------------ --install flag


def test_main_install_flag_triggers_install(
    installer: ModuleType, monkeypatch, capsys
) -> None:
    ran: list[Path] = []
    monkeypatch.setattr(installer, "install", lambda path: ran.append(path) or [])
    monkeypatch.setattr(installer, "render_install_summary", lambda steps: None)
    argv = installer.sys
    monkeypatch.setattr(argv, "argv", ["prog", "--install", "--yaml", "inv.yaml"])
    assert installer.main() == 0
    assert ran == [Path("inv.yaml")]
    out = capsys.readouterr().out
    assert "Additional flags available with --yaml" in out
    for flag in ("--start", "--status", "--check", "--update", "--dry-run"):
        assert flag in out


def test_main_yaml_alone_does_not_install_and_prints_flag_help(
    installer: ModuleType, monkeypatch, capsys, caplog
) -> None:
    monkeypatch.setattr(
        installer, "install", lambda path: pytest.fail("installed without --install")
    )
    monkeypatch.setattr(installer.sys, "argv", ["prog", "--yaml", "inv.yaml"])
    assert installer.main() == 2
    assert "add --install" in caplog.text
    assert "Additional flags available" in capsys.readouterr().err


@pytest.mark.parametrize(
    "extra", [["--check"], ["--status"], ["--start"], ["--stop"], ["--update"]]
)
def test_main_install_rejects_other_modes(
    installer: ModuleType, monkeypatch, extra: list[str]
) -> None:
    monkeypatch.setattr(
        installer.sys, "argv", ["prog", "--install", "--yaml", "inv.yaml", *extra]
    )
    assert installer.main() == 2
    monkeypatch.setattr(installer.sys, "argv", ["prog", "--install"])
    assert installer.main() == 2  # --yaml is required


# ----------------------------------------------- --check: local YAML and templates


def _stub_node_reports(installer: ModuleType, monkeypatch) -> None:
    _fake_host(installer, monkeypatch, vip_held=True, ports=ALL_PORTS)


def test_check_reports_local_inputs_ok(
    installer: ModuleType, deployed, inventory_path: Path, monkeypatch, capsys
) -> None:
    _stub_node_reports(installer, monkeypatch)
    monkeypatch.setattr(
        installer, "host_interface_ipv4_addresses", lambda: {"ens192": (HOST_IP,)}
    )
    arguments = argparse.Namespace(status=False, check=True, yaml=inventory_path)
    installer.run_reports(arguments)
    out = capsys.readouterr().out
    assert "LOCAL INPUT FILES" in out
    assert out.index("LOCAL INPUT FILES") < out.index("SERVICES")
    assert "alertmanager.yml" in out and "present" in out
    assert "INVENTORY RENDER COMPARISON" in out


def test_local_input_report_flags_missing_template(
    installer: ModuleType, inventory_path: Path, monkeypatch, tmp_path: Path
) -> None:
    sources = {
        tmp_path / "a.service": Path("/etc/systemd/system/a.service"),
        tmp_path / "missing.yaml": Path("/etc/x/missing.yaml"),
        tmp_path / "empty.yml": Path("/etc/x/empty.yml"),
    }
    (tmp_path / "a.service").write_text("x", encoding="utf-8")
    (tmp_path / "empty.yml").write_text("", encoding="utf-8")
    monkeypatch.setattr(installer, "RESOURCE_FILES", sources)
    monkeypatch.setattr(installer, "JINJA_FILES", {})
    rows, expected = installer.local_input_report(inventory_path)
    status = {r.name: r.status for r in rows}
    assert status[str(tmp_path / "a.service")] == "OK"
    assert status[str(tmp_path / "missing.yaml")] == "FAIL"
    assert status[str(tmp_path / "empty.yml")] == "FAIL"
    assert expected is None  # no render when inputs are incomplete


def test_local_input_report_flags_bad_yaml(
    installer: ModuleType, tmp_path: Path
) -> None:
    missing_rows, _ = installer.local_input_report(tmp_path / "nope.yaml")
    assert any(r.status == "FAIL" and "not found" in r.output for r in missing_rows)
    wrong_suffix = tmp_path / "inv.txt"
    wrong_suffix.write_text("x", encoding="utf-8")
    rows, expected = installer.local_input_report(wrong_suffix)
    assert any(r.status == "FAIL" and ".yaml" in r.output for r in rows) and expected is None
    broken = tmp_path / "broken.yaml"
    broken.write_text("keepalived_ip: 1\n", encoding="utf-8")
    rows, expected = installer.local_input_report(broken)
    assert any(r.status == "FAIL" and "missing required" in r.output for r in rows)
    assert expected is None


def test_check_without_yaml_reports_stored_copy_and_still_runs(
    installer: ModuleType, deployed, monkeypatch, capsys
) -> None:
    _stub_node_reports(installer, monkeypatch)
    arguments = argparse.Namespace(status=False, check=True, yaml=None)
    code = installer.run_reports(arguments)
    out = capsys.readouterr().out
    assert code == 0
    assert "Inventory YAML" in out and "pass --yaml" in out


def test_check_with_broken_yaml_reports_failure_not_exception(
    installer: ModuleType, deployed, monkeypatch, tmp_path: Path, capsys
) -> None:
    _stub_node_reports(installer, monkeypatch)
    broken = tmp_path / "broken.yaml"
    broken.write_text("keepalived_ip: 1\n", encoding="utf-8")
    arguments = argparse.Namespace(status=False, check=True, yaml=broken)
    assert installer.run_reports(arguments) == 1
    out = capsys.readouterr().out
    assert "LOCAL INPUT FILES" in out and "SERVICES" in out
