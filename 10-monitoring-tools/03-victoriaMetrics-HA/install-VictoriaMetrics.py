#!/usr/bin/env python3
"""Install and configure a VictoriaMetrics HA node from YAML inventory."""

from __future__ import annotations

import argparse
import datetime as dt
import difflib
import grp
import hashlib
import ipaddress
import json
import logging
import os
import platform
import pwd
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import urllib.error
import urllib.request
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence


LOGGER = logging.getLogger("install-victoriametrics")
SCRIPT_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = SCRIPT_DIR / "templates"
RESOURCE_DIR = TEMPLATES_DIR / "resources"
JINJA_DIR = TEMPLATES_DIR / "jinja"
COMMAND_TIMEOUT = 600
ALERTMANAGER_BINARY = Path("/usr/local/bin/alertmanager")
# Component versions are pinned here (latest releases when this was written);
# bump them in one place to move the whole fleet. Verified assets: the VictoriaMetrics
# and Alertmanager GitHub release archives and the apt.grafana.com package.
VICTORIAMETRICS_VERSION = "v1.158.0"
ALERTMANAGER_VERSION = "0.35.1"
GRAFANA_VERSION = "13.4.0"
CLUSTER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
SUPPORTED_OS_IDS = {"ubuntu", "debian"}
CURL_OPTIONS = ("-fsSL", "--retry", "3", "--connect-timeout", "15")
KEEPALIVED_CONF = Path("/etc/keepalived/keepalived.conf")
KEEPALIVED_UNIT_NAME = "keepalived.service"
# vmauth fronts the VIP (it is also the keepalived health check); vmui is served
# through it. Port 8428 serves the same UI directly on each node.
VMUI_PORT = 8427
GRAFANA_PORT = 3000
# Files whose content is never printed by --check because they can be very large.
OMITTED_CONTENT_FILES = frozenset(
    {
        "libvirt-exporter.json",
        "node-exporter.json",
        "prometheus-alerts.yaml",
        "prometheus-rules.yaml",
    }
)
FAILING_STATUSES = frozenset({"FAIL", "ERROR"})
LOOPBACK = "127.0.0.1"
HTTP_TIMEOUT = 5.0
# Alertmanager needs a moment to bind and join its gossip cluster before
# keepalived starts and the VIP can move to this node.
ALERTMANAGER_SETTLE_SECONDS = 5
RESERVED_FLAGS = (
    "sync",
    "info",
)
# Per-user copy of the inventory and rendered templates, relative to $HOME; --update
# compares the next inventory against it.
STATE_DIR_RELATIVE = Path(".config") / "vm-installer"
YAML_SUFFIXES = frozenset({".yaml", ".yml"})
INSTALL_ALREADY_APPLIED = "Installation is already applied and running. No changes done"
INSTALL_USE_UPDATE = (
    "to update the configuration, use --update --hosts flag "
    "(--update --targets for hypervisor_nodes changes)"
)

# Loaded by ensure_python_dependencies() after preflight validation.
yaml: Any = None
Environment: Any = None
StrictUndefined: Any = None
TemplateError: Any = None
rich_box: Any = None
Console: Any = None
Group: Any = None
Table: Any = None
Text: Any = None

RESOURCE_FILES = {
    RESOURCE_DIR / "victoria-metrics.service": Path(
        "/etc/systemd/system/victoria-metrics.service"
    ),
    RESOURCE_DIR / "vmauth.service": Path("/etc/systemd/system/vmauth.service"),
    RESOURCE_DIR / "prometheus-rules.yaml": Path(
        "/etc/victoriametrics/rules/prometheus-rules.yaml"
    ),
    RESOURCE_DIR / "prometheus-alerts.yaml": Path(
        "/etc/victoriametrics/rules/prometheus-alerts.yaml"
    ),
    RESOURCE_DIR / "alertmanager.yml": Path("/etc/alertmanager/alertmanager.yml"),
    RESOURCE_DIR / "vm-active-role.sh": Path("/usr/local/sbin/vm-active-role.sh"),
}

JINJA_FILES = {
    JINJA_DIR / "keepalived.conf.j2": Path("/etc/keepalived/keepalived.conf"),
    JINJA_DIR / "vmagent.service.j2": Path("/etc/systemd/system/vmagent.service"),
    JINJA_DIR / "vmalert.service.j2": Path("/etc/systemd/system/vmalert.service"),
    JINJA_DIR / "alertmanager.service.j2": Path(
        "/etc/systemd/system/alertmanager.service"
    ),
    JINJA_DIR / "vmauth.yml.j2": Path("/etc/victoriametrics/vmauth.yml"),
    JINJA_DIR / "scrape.yml.j2": Path("/etc/victoriametrics/scrape.yml"),
    JINJA_DIR / "node-exporter.json.j2": Path(
        "/etc/victoriametrics/targets/node-exporter.json"
    ),
    JINJA_DIR / "libvirt-exporter.json.j2": Path(
        "/etc/victoriametrics/targets/libvirt-exporter.json"
    ),
}


class InstallerError(RuntimeError):
    """Raised for an expected installation or validation failure."""


@dataclass(frozen=True)
class HostEntry:
    """One VictoriaMetrics host from the YAML inventory."""

    ip: str
    ha_prio: int


@dataclass(frozen=True)
class KeepalivedAddress:
    """Virtual IPv4 address and prefix length used by Keepalived."""

    ip: str
    prefix_len: int


@dataclass(frozen=True)
class Configuration:
    """Validated installer configuration."""

    keepalived_ip: KeepalivedAddress
    vm_host_ip: tuple[HostEntry, ...]
    hypervisor_nodes: dict[str, tuple[str, ...]]


@dataclass(frozen=True)
class CheckResult:
    """One row in a report table (same shape as the hostinfo_check reports)."""

    name: str
    status: str
    output: str = ""
    actual: str | None = None
    expected: str | None = None


@dataclass(frozen=True)
class Component:
    """A VictoriaMetrics HA service, its listening port, and its placement rule."""

    label: str
    unit: str
    port: int
    vip_holder_only: bool = False
    # Not part of the installed HA stack proper: reported as INFO, never FAIL,
    # when it is not installed or not running.
    optional: bool = False


@dataclass(frozen=True)
class KeepalivedInfo:
    """Values parsed from the deployed keepalived.conf."""

    router_id: str | None
    state: str | None
    interface: str | None
    priority: int | None
    source_ip: str | None
    peers: tuple[str, ...]
    vip: str | None
    vip_prefix_len: int | None
    vip_interface: str | None


COMPONENTS = (
    Component("victoria-metrics", "victoria-metrics.service", 8428),
    Component("vmauth", "vmauth.service", 8427),
    Component("vmagent", "vmagent.service", 8429, vip_holder_only=True),
    Component("vmalert", "vmalert.service", 8880, vip_holder_only=True),
    Component("alertmanager", "alertmanager.service", 9093),
    Component("grafana", "grafana-server.service", GRAFANA_PORT, optional=True),
)
ALERTMANAGER_CLUSTER_PORT = 9094


def run_command(arguments: Sequence[str]) -> subprocess.CompletedProcess[str]:
    """Run a command and raise a contextual error when it fails."""

    command = [str(argument) for argument in arguments]
    LOGGER.info("Running: %s", " ".join(command))
    try:
        return subprocess.run(
            command,
            check=True,
            capture_output=True,
            text=True,
            timeout=COMMAND_TIMEOUT,
        )
    except FileNotFoundError as error:
        raise InstallerError(f"required command was not found: {command[0]}") from error
    except subprocess.TimeoutExpired as error:
        raise InstallerError(f"command timed out: {' '.join(command)}") from error
    except subprocess.CalledProcessError as error:
        detail = (error.stderr or error.stdout or "no command output").strip()
        raise InstallerError(
            f"command failed ({error.returncode}): {' '.join(command)}: {detail}"
        ) from error


def validate_yaml_path(yaml_path: Path) -> None:
    """Validate that the supplied input exists and has a YAML suffix."""

    if yaml_path.suffix.lower() not in {".yaml", ".yml"}:
        raise InstallerError(
            f"input must be a YAML file ending in .yaml or .yml: {yaml_path}"
        )
    if not yaml_path.is_file():
        raise InstallerError(f"YAML file was not found: {yaml_path}")


def validated_ip(value: Any, field_name: str) -> str:
    """Return a normalized IPv4 address or raise a useful validation error."""

    try:
        address = ipaddress.ip_address(str(value))
    except ValueError as error:
        raise InstallerError(f"{field_name} is not a valid IP address: {value}") from error
    if address.version != 4:
        raise InstallerError(f"{field_name} must be an IPv4 address: {value}")
    return str(address)


def validated_int(value: Any, field_name: str, low: int, high: int) -> int:
    """Return an integer within [low, high]; reject booleans and non-numerics."""

    if isinstance(value, bool):
        raise InstallerError(f"{field_name} must be an integer")
    try:
        number = int(value)
    except (TypeError, ValueError) as error:
        raise InstallerError(f"{field_name} must be an integer") from error
    if not low <= number <= high:
        raise InstallerError(f"{field_name} must be between {low} and {high}")
    return number


def check_unique_priorities(hosts: Sequence[HostEntry]) -> None:
    """Equal VRRP priorities make master election ambiguous and cause flapping."""

    priorities = [host.ha_prio for host in hosts]
    if len(set(priorities)) != len(priorities):
        raise InstallerError("vm_host_ip ha_prio values must be unique")


def load_configuration(
    yaml_path: Path, *, unique_priorities: bool = True
) -> Configuration:
    """Load and fully validate the YAML inventory before making host changes.

    --update passes unique_priorities=False so it can report a clashing priority
    of a newly added host with its own message first, then enforce uniqueness.
    """

    try:
        raw = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as error:
        raise InstallerError(f"failed to read YAML file {yaml_path}: {error}") from error
    if not isinstance(raw, dict):
        raise InstallerError("YAML root must be a mapping")

    required_keys = {"keepalived_ip", "vm_host_ip", "hypervisor_nodes"}
    missing = sorted(required_keys - raw.keys())
    if missing:
        raise InstallerError(f"YAML is missing required key(s): {', '.join(missing)}")

    raw_keepalived_ip = raw["keepalived_ip"]
    if not isinstance(raw_keepalived_ip, dict):
        raise InstallerError(
            "keepalived_ip must be a mapping containing ip and prefix_len"
        )
    missing_keepalived_keys = {"ip", "prefix_len"} - raw_keepalived_ip.keys()
    if missing_keepalived_keys:
        raise InstallerError(
            "keepalived_ip is missing required key(s): "
            + ", ".join(sorted(missing_keepalived_keys))
        )
    keepalived_address = validated_ip(
        raw_keepalived_ip["ip"], "keepalived_ip.ip"
    )
    prefix_len = validated_int(
        raw_keepalived_ip["prefix_len"], "keepalived_ip.prefix_len", 1, 32
    )
    keepalived_ip = KeepalivedAddress(keepalived_address, prefix_len)
    raw_hosts = raw["vm_host_ip"]
    if not isinstance(raw_hosts, list) or not raw_hosts:
        raise InstallerError("vm_host_ip must be a non-empty list")

    hosts: list[HostEntry] = []
    for index, item in enumerate(raw_hosts):
        if not isinstance(item, dict) or "ip" not in item or "ha_prio" not in item:
            raise InstallerError(
                f"vm_host_ip[{index}] must contain ip and ha_prio keys"
            )
        host_ip = validated_ip(item["ip"], f"vm_host_ip[{index}].ip")
        priority = validated_int(
            item["ha_prio"], f"vm_host_ip[{index}].ha_prio", 1, 255
        )
        hosts.append(HostEntry(host_ip, priority))

    if unique_priorities:
        check_unique_priorities(hosts)

    raw_clusters = raw["hypervisor_nodes"]
    if not isinstance(raw_clusters, dict) or not raw_clusters:
        raise InstallerError("hypervisor_nodes must be a non-empty mapping")
    clusters: dict[str, tuple[str, ...]] = {}
    for raw_name, raw_ips in raw_clusters.items():
        cluster_name = str(raw_name).strip()
        if not cluster_name:
            raise InstallerError("hypervisor_nodes contains an empty cluster name")
        # Names are rendered into JSON/YAML templates; keep them syntax-safe.
        if not CLUSTER_NAME_RE.match(cluster_name):
            raise InstallerError(
                f"hypervisor_nodes cluster name '{cluster_name}' may only contain "
                "letters, digits, '.', '_' and '-'"
            )
        if not isinstance(raw_ips, list) or not raw_ips:
            raise InstallerError(
                f"hypervisor_nodes.{cluster_name} must be a non-empty list"
            )
        clusters[cluster_name] = tuple(
            validated_ip(value, f"hypervisor_nodes.{cluster_name}[{index}]")
            for index, value in enumerate(raw_ips)
        )

    # The VIP is configured on the HA interface, so it must share the hosts' L2 subnet.
    vip_network = ipaddress.ip_interface(
        f"{keepalived_ip.ip}/{keepalived_ip.prefix_len}"
    ).network
    outside = [
        host.ip for host in hosts if ipaddress.ip_address(host.ip) not in vip_network
    ]
    if outside:
        raise InstallerError(
            f"vm_host_ip address(es) outside keepalived_ip network {vip_network}: "
            + ", ".join(outside)
        )

    configuration = Configuration(keepalived_ip, tuple(hosts), clusters)
    check_duplicate_ips(configuration)
    return configuration


def check_duplicate_ips(configuration: Configuration) -> None:
    """Reject an address that is used twice anywhere in the inventory."""

    all_ips = [configuration.keepalived_ip.ip]
    all_ips.extend(host.ip for host in configuration.vm_host_ip)
    all_ips.extend(
        ip for cluster_ips in configuration.hypervisor_nodes.values() for ip in cluster_ips
    )
    duplicates = sorted(ip for ip, count in Counter(all_ips).items() if count > 1)
    if duplicates:
        raise InstallerError(f"duplicate IP address found: {', '.join(duplicates)}")


def validate_templates() -> None:
    """Fail before mutation if a required template or resource is absent."""

    if not TEMPLATES_DIR.is_dir():
        raise InstallerError(f"templates directory was not found: {TEMPLATES_DIR}")
    required_files = [*RESOURCE_FILES, *JINJA_FILES]
    missing = [str(path) for path in required_files if not path.is_file()]
    if missing:
        raise InstallerError(f"required template file(s) not found: {', '.join(missing)}")


def host_interface_ipv4_addresses() -> dict[str, tuple[str, ...]]:
    """Return configured IPv4 addresses keyed by host interface name."""

    result = run_command(["ip", "-j", "-4", "address", "show"])
    try:
        links = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise InstallerError("could not parse host IPv4 interface information") from error
    interfaces: dict[str, tuple[str, ...]] = {}
    for link in links:
        interface_name = link.get("ifname")
        if not interface_name:
            continue
        addresses: list[str] = []
        for address in link.get("addr_info", []):
            if address.get("family") == "inet" and address.get("local"):
                addresses.append(str(address["local"]))
        interfaces[str(interface_name)] = tuple(addresses)
    return interfaces


def interface_ipv4_addresses(interface_name: str) -> tuple[str, ...]:
    """Return IPv4 addresses for one interface during status collection."""

    return host_interface_ipv4_addresses().get(interface_name, ())


def identify_current_host(configuration: Configuration) -> tuple[HostEntry, str]:
    """Find the single host interface matching an IP from vm_host_ip."""

    inventory_hosts = {host.ip: host for host in configuration.vm_host_ip}
    interface_matches: dict[str, list[HostEntry]] = {}
    for interface_name, addresses in host_interface_ipv4_addresses().items():
        matches = [inventory_hosts[ip] for ip in addresses if ip in inventory_hosts]
        if matches:
            interface_matches[interface_name] = matches

    if not interface_matches:
        raise InstallerError(
            "No interfaces matching the IPs provided in the vm_host_ip section "
            "found. Verify the IP and try again"
        )
    if len(interface_matches) > 1:
        raise InstallerError(
            "Multiple interfaces found with duplicate matching IP. Correct the "
            "host configuration and try again"
        )
    interface_name, matches = next(iter(interface_matches.items()))
    if len(matches) > 1:
        raise InstallerError(
            f"multiple vm_host_ip addresses are configured on interface "
            f"'{interface_name}': " + ", ".join(host.ip for host in matches)
        )
    LOGGER.info(
        "Using Interface %s to proceed with the installation", interface_name
    )
    return matches[0], interface_name


def ensure_root() -> None:
    """Require root because installation writes system paths and packages."""

    if os.geteuid() != 0:
        raise InstallerError("this installer must be run as root")


def ensure_supported_platform() -> None:
    """Fail early on an OS or CPU architecture the installer does not support."""

    if platform.machine() != "x86_64":
        raise InstallerError(
            f"unsupported CPU architecture '{platform.machine()}'; "
            "only x86_64 (linux-amd64 release archives) is supported"
        )
    try:
        os_release = Path("/etc/os-release").read_text(encoding="utf-8")
    except OSError as error:
        raise InstallerError("cannot read /etc/os-release to detect the OS") from error
    fields = dict(
        line.split("=", 1) for line in os_release.splitlines() if "=" in line
    )
    os_ids = {fields.get("ID", "").strip('"')} | set(
        fields.get("ID_LIKE", "").strip('"').split()
    )
    if not os_ids & SUPPORTED_OS_IDS:
        raise InstallerError(
            "unsupported OS; a Debian or Ubuntu host (apt-get) is required"
        )


def ensure_python_dependencies(*, install_missing: bool = True) -> None:
    """Install and import the YAML and Jinja libraries required at runtime."""

    global Environment, StrictUndefined, TemplateError, yaml
    global rich_box, Console, Group, Table, Text

    def import_all() -> tuple[Any, ...]:
        import yaml as yaml_module
        from jinja2 import Environment as jinja_environment
        from jinja2 import StrictUndefined as strict_undefined
        from jinja2 import TemplateError as template_error
        from rich import box as box_module
        from rich.console import Console as console_class
        from rich.console import Group as group_class
        from rich.table import Table as table_class
        from rich.text import Text as text_class

        return (
            yaml_module,
            jinja_environment,
            strict_undefined,
            template_error,
            box_module,
            console_class,
            group_class,
            table_class,
            text_class,
        )

    try:
        modules = import_all()
    except ImportError as first_error:
        if not install_missing:
            raise InstallerError(
                f"missing Python module ({first_error}); install python3-yaml, "
                "python3-jinja2 and python3-rich before using --dry-run"
            ) from first_error
        if os.geteuid() != 0:
            raise InstallerError(
                f"missing Python module ({first_error}); run as root to install "
                "python3-yaml, python3-jinja2 and python3-rich, or install them "
                "yourself (for 'rich' without apt: python3 -m pip install rich)"
            ) from first_error
        run_command(["apt-get", "update"])
        run_command(
            [
                "apt-get",
                "install",
                "-y",
                "python3-yaml",
                "python3-jinja2",
                "python3-rich",
            ]
        )
        try:
            modules = import_all()
        except ImportError as error:
            raise InstallerError(
                "python3-yaml, python3-jinja2 and python3-rich were installed but "
                f"cannot all be imported by {sys.executable} ({error}); run this "
                "script with /usr/bin/python3, or install 'rich' with pip if the "
                "distribution does not package python3-rich"
            ) from error

    (
        yaml,
        Environment,
        StrictUndefined,
        TemplateError,
        rich_box,
        Console,
        Group,
        Table,
        Text,
    ) = modules


def ensure_system_user(user_name: str) -> None:
    """Create a system user when it does not already exist."""

    try:
        pwd.getpwnam(user_name)
    except KeyError:
        run_command(
            [
                "useradd",
                "--system",
                "--no-create-home",
                "--shell",
                "/usr/sbin/nologin",
                user_name,
            ]
        )


def install_packages() -> None:
    """Install OS dependencies, the Grafana repository, and Grafana."""

    run_command(["apt-get", "update"])
    run_command(
        ["apt-get", "install", "-y", "curl", "tar", "rsync", "jq", "keepalived"]
    )
    ensure_system_user("keepalived_script")
    run_command(
        [
            "apt-get",
            "install",
            "-y",
            "apt-transport-https",
            "software-properties-common",
            "gnupg",
        ]
    )
    Path("/etc/apt/keyrings").mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="grafana-key-") as workdir:
        key_path = Path(workdir) / "grafana.gpg"
        downloaded_key = Path(workdir) / "grafana.key"
        # NOTE: the key is fetched over TLS but its fingerprint is not pinned.
        run_command(
            [
                "curl",
                *CURL_OPTIONS,
                "https://apt.grafana.com/gpg.key",
                "-o",
                downloaded_key,
            ]
        )
        run_command(
            ["gpg", "--batch", "--yes", "--dearmor", "-o", key_path, downloaded_key]
        )
        shutil.copy2(key_path, "/etc/apt/keyrings/grafana.gpg")
    Path("/etc/apt/sources.list.d/grafana.list").write_text(
        "deb [signed-by=/etc/apt/keyrings/grafana.gpg] "
        "https://apt.grafana.com stable main\n",
        encoding="utf-8",
    )
    run_command(["apt-get", "update"])
    run_command(["apt-get", "install", "-y", f"grafana={GRAFANA_VERSION}"])


def create_directories() -> None:
    """Create service accounts and state/configuration directories."""

    ensure_system_user("victoriametrics")
    ensure_system_user("alertmanager")
    for path in (
        Path("/var/lib/victoriametrics"),
        Path("/var/lib/victoriametrics/storage"),
        Path("/var/lib/victoriametrics/vmagent"),
    ):
        path.mkdir(parents=True, exist_ok=True, mode=0o750)
        shutil.chown(path, user="victoriametrics", group="victoriametrics")
        path.chmod(0o750)
    alertmanager_state = Path("/var/lib/alertmanager")
    alertmanager_state.mkdir(parents=True, exist_ok=True, mode=0o750)
    shutil.chown(alertmanager_state, user="alertmanager", group="alertmanager")
    alertmanager_state.chmod(0o750)
    for path in (
        Path("/etc/victoriametrics"),
        Path("/etc/victoriametrics/rules"),
        Path("/etc/victoriametrics/targets"),
        Path("/etc/alertmanager"),
    ):
        path.mkdir(parents=True, exist_ok=True, mode=0o755)
        path.chmod(0o755)


def download(url: str, destination: Path) -> None:
    """Download a URL with retries and a connection timeout."""

    run_command(["curl", *CURL_OPTIONS, url, "-o", destination])


def verify_sha256(archive: Path, checksum_file: Path) -> None:
    """Verify an archive against a '<sha256>  <filename>' style checksum file."""

    expected = None
    for line in checksum_file.read_text(encoding="utf-8").splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[1].lstrip("*") == archive.name:
            expected = fields[0].lower()
            break
    if expected is None:
        raise InstallerError(
            f"no checksum entry for {archive.name} in {checksum_file.name}"
        )
    digest = hashlib.sha256()
    with archive.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != expected:
        raise InstallerError(f"sha256 mismatch for {archive.name}")
    LOGGER.info("sha256 verified: %s", archive.name)


def install_binary(source: Path, destination: Path) -> None:
    """Install an executable via rename so a running binary is never overwritten."""

    if not source.is_file():
        raise InstallerError(f"expected binary was not found in archive: {source.name}")
    staged = destination.with_name(f".{destination.name}.new")
    shutil.copy2(source, staged)
    staged.chmod(0o755)
    # os.replace avoids ETXTBSY ("Text file busy") when the service is running.
    os.replace(staged, destination)


def install_victoriametrics_binaries(version: str) -> None:
    """Download, checksum-verify, install, and smoke-test VictoriaMetrics binaries."""

    base_url = (
        "https://github.com/VictoriaMetrics/VictoriaMetrics/releases/download/"
        f"{version}"
    )
    with tempfile.TemporaryDirectory(prefix="victoriametrics-") as workdir_text:
        workdir = Path(workdir_text)
        single_archive = workdir / f"victoria-metrics-linux-amd64-{version}.tar.gz"
        utils_archive = workdir / f"vmutils-linux-amd64-{version}.tar.gz"
        for archive in (single_archive, utils_archive):
            checksum_name = f"{archive.name.removesuffix('.tar.gz')}_checksums.txt"
            checksum_file = workdir / checksum_name
            download(f"{base_url}/{archive.name}", archive)
            download(f"{base_url}/{checksum_name}", checksum_file)
            verify_sha256(archive, checksum_file)
        single_dir = workdir / "single"
        utils_dir = workdir / "vmutils"
        single_dir.mkdir()
        utils_dir.mkdir()
        run_command(["tar", "-xzf", single_archive, "-C", single_dir])
        run_command(["tar", "-xzf", utils_archive, "-C", utils_dir])
        binaries = [
            single_dir / "victoria-metrics-prod",
            utils_dir / "vmagent-prod",
            utils_dir / "vmalert-prod",
            utils_dir / "vmauth-prod",
            utils_dir / "vmbackup-prod",
        ]
        for binary in binaries:
            install_binary(binary, Path("/usr/local/bin") / binary.name)
    for binary in (
        "victoria-metrics-prod",
        "vmagent-prod",
        "vmalert-prod",
        "vmauth-prod",
        "vmbackup-prod",
    ):
        run_command([f"/usr/local/bin/{binary}", "-version"])


def install_alertmanager_binary(version: str) -> None:
    """Download, checksum-verify, and install Alertmanager from Prometheus releases."""

    number = version.removeprefix("v")
    base_url = (
        f"https://github.com/prometheus/alertmanager/releases/download/v{number}"
    )
    archive_name = f"alertmanager-{number}.linux-amd64.tar.gz"
    with tempfile.TemporaryDirectory(prefix="alertmanager-") as workdir_text:
        workdir = Path(workdir_text)
        archive = workdir / archive_name
        checksum_file = workdir / "sha256sums.txt"
        download(f"{base_url}/{archive_name}", archive)
        download(f"{base_url}/sha256sums.txt", checksum_file)
        verify_sha256(archive, checksum_file)
        run_command(["tar", "-xzf", archive, "-C", workdir])
        install_binary(
            workdir / archive_name.removesuffix(".tar.gz") / "alertmanager",
            ALERTMANAGER_BINARY,
        )
    run_command([str(ALERTMANAGER_BINARY), "--version"])


def atomic_write(
    destination: Path,
    content: str,
    mode: int = 0o644,
    group: str | None = None,
) -> bool:
    """Atomically write a file; keep a .bak of changed content and skip no-ops.

    Returns True when the file was written. A secret-bearing file passes a
    restrictive mode and a group so it is never briefly world-readable.
    """

    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.is_file():
        if destination.read_text(encoding="utf-8") == content:
            # Content is current; still correct any permission/ownership drift.
            if group is not None:
                shutil.chown(destination, user="root", group=group)
            destination.chmod(mode)
            return False
        shutil.copy2(destination, destination.with_name(f"{destination.name}.bak"))
    temporary = destination.with_name(f".{destination.name}.tmp")
    # O_EXCL/0o600 first: content is never exposed before ownership/mode are set.
    temporary.unlink(missing_ok=True)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
    if group is not None:
        shutil.chown(temporary, user="root", group=group)
    temporary.chmod(mode)
    temporary.replace(destination)
    return True


def file_spec(destination: Path) -> tuple[int, str]:
    """Return the (mode, group) every managed file must have; owner is root."""

    if destination.name == "alertmanager.yml":
        return 0o640, "alertmanager"  # receiver URLs: readable by its service only
    if destination.name == "vmauth.yml":
        return 0o640, "victoriametrics"  # may hold credentials
    if destination.name == "vm-active-role.sh":
        return 0o755, "root"
    return 0o644, "root"


def render_jinja_templates(
    configuration: Configuration, local_host: HostEntry, ha_interface: str
) -> dict[Path, str]:
    """Render every Jinja template to its on-host destination path."""

    environment = Environment(
        loader=None,
        undefined=StrictUndefined,
        autoescape=False,
        keep_trailing_newline=True,
        # Drop the newline after block tags: a blank line inside a systemd
        # ExecStart= backslash continuation terminates the command.
        trim_blocks=True,
        lstrip_blocks=True,
    )
    context = {
        "vm_host_ip": [
            {"ip": host.ip, "ha_prio": host.ha_prio}
            for host in configuration.vm_host_ip
        ],
        "hypervisor_nodes": configuration.hypervisor_nodes,
        "exporter_targets": [
            {"cluster_name": cluster_name, "ip": hypervisor_ip}
            for cluster_name, hypervisor_ips in configuration.hypervisor_nodes.items()
            for hypervisor_ip in hypervisor_ips
        ],
        "this_node_ip": local_host.ip,
        "node": {"ip": local_host.ip, "ha_prio": local_host.ha_prio},
        "router_id": socket.gethostname(),
        "vrrp_interface": ha_interface,
        "keepalived_ip": {
            "ip": configuration.keepalived_ip.ip,
            "prefix_len": configuration.keepalived_ip.prefix_len,
        },
    }
    rendered: dict[Path, str] = {}
    for source, destination in JINJA_FILES.items():
        try:
            template = environment.from_string(source.read_text(encoding="utf-8"))
            rendered[destination] = template.render(**context)
        except (OSError, UnicodeError, TemplateError) as error:
            raise InstallerError(f"failed to render {source}: {error}") from error
    return rendered


def deploy_configuration_detailed(
    configuration: Configuration, local_host: HostEntry, ha_interface: str
) -> tuple[list[Path], list[Path]]:
    """Copy static resources and render Jinja files; return (written, unchanged) paths."""

    contents: dict[Path, str] = {}
    for source, destination in RESOURCE_FILES.items():
        contents[destination] = source.read_text(encoding="utf-8")
    contents.update(render_jinja_templates(configuration, local_host, ha_interface))

    written: list[Path] = []
    unchanged: list[Path] = []
    for destination, content in contents.items():
        mode, group = file_spec(destination)
        if atomic_write(destination, content, mode, group):
            written.append(destination)
        else:
            unchanged.append(destination)
    run_command(["systemctl", "daemon-reload"])
    return written, unchanged


def deploy_configuration(
    configuration: Configuration, local_host: HostEntry, ha_interface: str
) -> tuple[int, int]:
    """Copy static resources and render Jinja files; return (written, unchanged)."""

    written, unchanged = deploy_configuration_detailed(
        configuration, local_host, ha_interface
    )
    return len(written), len(unchanged)


# --------------------------------------------------------------------------
# Per-user state: ~/.config/vm-installer holds the inventory YAML and a copy of
# every rendered Jinja template, so --update can detect what changed.
# --------------------------------------------------------------------------


def state_dir() -> Path:
    """Return the current user's installer state directory."""

    return Path.home() / STATE_DIR_RELATIVE


def save_state(
    yaml_path: Path, rendered: dict[Path, str], yaml_text: str | None = None
) -> Path:
    """Copy the rendered templates and the inventory YAML into the state directory.

    An existing directory is reused. Files are 0600 and a new directory is 0700
    because vmauth.yml may hold credentials. yaml_text replaces the content of the
    stored inventory: a scoped --update stores only the section it applied.
    """

    directory = state_dir()
    try:
        created = not directory.exists()
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if created:
            directory.chmod(0o700)
        for destination, content in rendered.items():
            # Destination basenames (keepalived.conf, vmauth.yml, ...) are unique.
            atomic_write(directory / destination.name, content, 0o600)
        if yaml_text is None:
            yaml_text = yaml_path.read_text(encoding="utf-8")
        atomic_write(directory / yaml_path.name, yaml_text, 0o600)
        # Keep a single inventory copy: drop one saved under a different name.
        for other in stored_yaml_files(directory):
            if other.name != yaml_path.name:
                other.unlink()
    except (OSError, UnicodeError) as error:
        raise InstallerError(f"failed to save state in {directory}: {error}") from error
    return directory


def stored_yaml_files(directory: Path) -> list[Path]:
    """Return the inventory copies stored in the state directory.

    Rendered templates such as scrape.yml and vmauth.yml share the YAML suffix
    and live in the same directory, so they are excluded by name.
    """

    if not directory.is_dir():
        return []
    rendered_names = {destination.name for destination in JINJA_FILES.values()}
    return sorted(
        path
        for path in directory.iterdir()
        if path.is_file()
        and path.suffix.lower() in YAML_SUFFIXES
        and path.name not in rendered_names
    )


def find_stored_yaml(yaml_path: Path) -> Path:
    """Locate the stored inventory copy: same file name first, else the only one."""

    directory = state_dir()
    same_name = directory / yaml_path.name
    if same_name.is_file():
        return same_name
    candidates = stored_yaml_files(directory)
    if not candidates:
        raise InstallerError(
            f"no stored inventory found in {directory}; run the installation first"
        )
    if len(candidates) > 1:
        raise InstallerError(
            f"multiple inventory copies in {directory}: "
            + ", ".join(path.name for path in candidates)
        )
    return candidates[0]


def inventories_match(first: Configuration, second: Configuration) -> bool:
    """True when two inventories describe the same deployment.

    Compares parsed content, so comments, key order and quoting are ignored.
    """

    return (
        first.keepalived_ip == second.keepalived_ip
        and set(first.vm_host_ip) == set(second.vm_host_ip)
        and {name: sorted(ips) for name, ips in first.hypervisor_nodes.items()}
        == {name: sorted(ips) for name, ips in second.hypervisor_nodes.items()}
    )


def previous_installation(yaml_path: Path) -> Path | None:
    """Return the stored inventory when this node was already installed, else None.

    Installed means the inventory copy saved by --install exists and every file
    the installer deploys is still on the host. A partial install (a deployed file
    is missing) is not "installed", so a repeat --install can repair it.
    """

    if not stored_yaml_files(state_dir()):
        return None
    stored = find_stored_yaml(yaml_path)
    managed = [*RESOURCE_FILES.values(), *JINJA_FILES.values()]
    if all(path.is_file() for path in managed):
        return stored
    return None


def existing_installation_outcome(
    yaml_path: Path, configuration: Configuration
) -> CheckResult | None:
    """Refuse a repeat --install: report "no changes" or direct to --update.

    Returns None when the node is not installed yet. Raises InstallerError when an
    installation exists and the supplied inventory differs from the stored one.
    """

    stored_yaml = previous_installation(yaml_path)
    if stored_yaml is None:
        return None
    try:
        identical = inventories_match(load_configuration(stored_yaml), configuration)
    except InstallerError:
        identical = False  # an unreadable stored copy cannot match
    if identical:
        return CheckResult("Installation", "INFO", INSTALL_ALREADY_APPLIED)
    raise InstallerError(
        f"an installation of this node already exists ({stored_yaml}) and the supplied "
        f"YAML differs from it: {INSTALL_USE_UPDATE}"
    )


def expected_contents(
    configuration: Configuration, local_host: HostEntry, ha_interface: str
) -> dict[Path, str]:
    """Return what every managed file should contain on this host."""

    expected: dict[Path, str] = {}
    for source, destination in RESOURCE_FILES.items():
        try:
            expected[destination] = source.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as error:
            raise InstallerError(f"failed to read {source}: {error}") from error
    expected.update(render_jinja_templates(configuration, local_host, ha_interface))
    return expected


def configuration_change_plan(
    expected: dict[Path, str],
) -> tuple[list[Path], list[Path]]:
    """Return files that would change and files already matching expected content."""

    changed: list[Path] = []
    unchanged: list[Path] = []
    for destination, content in expected.items():
        try:
            current = destination.read_text(encoding="utf-8")
        except FileNotFoundError:
            changed.append(destination)
            continue
        except (OSError, UnicodeError) as error:
            raise InstallerError(f"cannot read {destination}: {error}") from error
        (unchanged if current == content else changed).append(destination)
    return changed, unchanged


def planned_service_rows(changed: Sequence[Path]) -> list[CheckResult]:
    """Describe service actions implied by changed files without executing them."""

    actions: dict[str, str] = {}
    for path in changed:
        if path.name in RELOAD_ON_CHANGE:
            actions.setdefault(RELOAD_ON_CHANGE[path.name], "reload-or-restart")
        if path.name in RESTART_ON_CHANGE:
            actions[RESTART_ON_CHANGE[path.name]] = "restart"
    return [
        CheckResult(unit, "PLAN", f"would run: systemctl {actions[unit]} {unit}")
        for unit in UPDATE_UNIT_ORDER
        if unit in actions
    ]


def preview_install(yaml_path: Path) -> tuple[list[CheckResult], list[CheckResult]]:
    """Validate an installation and report its planned changes without mutation."""

    validate_yaml_path(yaml_path)
    validate_templates()
    ensure_supported_platform()
    ensure_python_dependencies(install_missing=False)
    configuration = load_configuration(yaml_path)
    existing = existing_installation_outcome(yaml_path, configuration)
    if existing is not None:
        return [existing], []
    host, ha_interface = identify_current_host(configuration)
    expected = expected_contents(configuration, host, ha_interface)
    changed, unchanged = configuration_change_plan(expected)
    steps = [
        CheckResult(
            "Validation",
            "OK",
            f"inventory, templates and platform valid; node {host.ip} on {ha_interface}",
        ),
        CheckResult(
            "Packages",
            "PLAN",
            "would install required OS packages, Keepalived and "
            f"Grafana {GRAFANA_VERSION}",
        ),
        CheckResult(
            "Users and directories",
            "PLAN",
            "would create service users and managed directories as needed",
        ),
        CheckResult(
            "VictoriaMetrics binaries",
            "PLAN",
            f"would install {VICTORIAMETRICS_VERSION} with checksum verification",
        ),
        CheckResult(
            "Alertmanager binary",
            "PLAN",
            f"would install {ALERTMANAGER_VERSION} with checksum verification",
        ),
        CheckResult(
            "Configuration",
            "PLAN",
            f"would change {len(changed)} file(s); {len(unchanged)} already current",
        ),
        CheckResult(
            "Local state",
            "PLAN",
            f"would save inventory and rendered templates in {state_dir()}",
        ),
    ]
    files = [CheckResult(str(path), "PLAN", "would create or update") for path in changed]
    files.extend(CheckResult(str(path), "INFO", "already current") for path in unchanged)
    return steps, files


def install(yaml_path: Path) -> list[CheckResult]:
    """Perform the validated installation workflow and return per-step results."""

    validate_yaml_path(yaml_path)
    validate_templates()
    ensure_root()
    ensure_supported_platform()
    ensure_python_dependencies()
    configuration = load_configuration(yaml_path)
    existing = existing_installation_outcome(yaml_path, configuration)
    if existing is not None:
        LOGGER.info("%s", existing.output)
        return [existing]
    host, ha_interface = identify_current_host(configuration)
    LOGGER.info("Current VM host IP %s is on HA interface %s", host.ip, ha_interface)
    steps = [
        CheckResult(
            "Pre-flight checks",
            "OK",
            f"inventory, templates and platform validated; node {host.ip} "
            f"(priority {host.ha_prio}) is on {ha_interface}",
        )
    ]
    install_packages()
    steps.append(
        CheckResult(
            "Packages",
            "OK",
            f"curl, tar, rsync, jq, keepalived and grafana {GRAFANA_VERSION} installed",
        )
    )
    create_directories()
    steps.append(
        CheckResult(
            "Users and directories",
            "OK",
            "victoriametrics, alertmanager and keepalived_script users; state and "
            "config directories",
        )
    )
    install_victoriametrics_binaries(VICTORIAMETRICS_VERSION)
    steps.append(
        CheckResult(
            "VictoriaMetrics binaries",
            "OK",
            f"{VICTORIAMETRICS_VERSION} installed to /usr/local/bin (sha256 verified)",
        )
    )
    install_alertmanager_binary(ALERTMANAGER_VERSION)
    steps.append(
        CheckResult(
            "Alertmanager binary",
            "OK",
            f"{ALERTMANAGER_VERSION} installed to {ALERTMANAGER_BINARY} (sha256 verified)",
        )
    )
    written, unchanged = deploy_configuration(configuration, host, ha_interface)
    steps.append(
        CheckResult(
            "Configuration",
            "OK",
            f"{written} file(s) written, {unchanged} already current; replaced files "
            "keep a <name>.bak copy",
        )
    )
    directory = save_state(
        yaml_path, render_jinja_templates(configuration, host, ha_interface)
    )
    steps.append(
        CheckResult(
            "Local state",
            "OK",
            f"inventory and rendered templates copied to {directory}",
        )
    )
    LOGGER.info("VictoriaMetrics configuration installed successfully")
    return steps


# --------------------------------------------------------------------------
# --update: add new vm_host_ip entries to a node that is already installed
# --------------------------------------------------------------------------

# Unit files carry the peer list in ExecStart, so a changed one needs a restart.
RESTART_ON_CHANGE = {
    "alertmanager.service": "alertmanager.service",
    "vmagent.service": "vmagent.service",
    "vmalert.service": "vmalert.service",
}
# Config files these services re-read on reload (SIGHUP / ExecReload).
RELOAD_ON_CHANGE = {
    "vmauth.yml": "vmauth.service",
    "scrape.yml": "vmagent.service",
    "node-exporter.json": "vmagent.service",
    "libvirt-exporter.json": "vmagent.service",
    "keepalived.conf": KEEPALIVED_UNIT_NAME,
    "alertmanager.yml": "alertmanager.service",
}
# Backends first, keepalived last (same rule as --start).
UPDATE_UNIT_ORDER = (
    "alertmanager.service",
    "vmauth.service",
    "vmagent.service",
    "vmalert.service",
    KEEPALIVED_UNIT_NAME,
)


@dataclass(frozen=True)
class UpdateOutcome:
    """Everything --update reports once it has finished."""

    steps: list[CheckResult]
    file_rows: list[CheckResult]
    service_rows: list[CheckResult]
    expected: dict[Path, str] | None


def new_host_entries(
    stored: Configuration, supplied: Configuration
) -> list[HostEntry]:
    """Return the supplied vm_host_ip entries whose IP is not in the stored inventory."""

    known = {host.ip for host in stored.vm_host_ip}
    return [host for host in supplied.vm_host_ip if host.ip not in known]


def check_new_host_priorities(
    new_hosts: Sequence[HostEntry], stored: Configuration
) -> None:
    """A new node must rank below every existing one so it cannot preempt the master."""

    existing = {host.ha_prio for host in stored.vm_host_ip}
    highest = max(existing)
    for host in new_hosts:
        if host.ha_prio in existing or host.ha_prio > highest:
            raise InstallerError(
                f"keepalived prio for the new host IP {host.ip} cannot be same, "
                "it should be less than the existing highest prio value set"
            )


def contains_ip(text: str, ip: str) -> bool:
    """True when ip appears as a whole address (10.0.0.1 must not match 10.0.0.11)."""

    return re.search(rf"(?<![\d.]){re.escape(ip)}(?![\d.])", text) is not None


def check_ip_drift(new_ips: Sequence[str]) -> None:
    """Fail if a new IP is already in a stored template copy or its live file."""

    directory = state_dir()
    for destination in JINJA_FILES.values():
        # The live file is named first: it is the one an operator can inspect.
        for path in (destination, directory / destination.name):
            try:
                text = path.read_text(encoding="utf-8")
            except FileNotFoundError:
                continue
            except (OSError, UnicodeError) as error:
                raise InstallerError(f"cannot read {path}: {error}") from error
            for ip in new_ips:
                if contains_ip(text, ip):
                    raise InstallerError(
                        "configuration drift detected: the new IP is already found "
                        f"in the current {path}"
                    )


def update_service_rows(changed: Sequence[Path]) -> list[CheckResult]:
    """Reload or restart only the services whose configuration file changed."""

    actions: dict[str, str] = {}
    for path in changed:
        if path.name in RELOAD_ON_CHANGE:
            actions.setdefault(RELOAD_ON_CHANGE[path.name], "reload-or-restart")
        if path.name in RESTART_ON_CHANGE:
            actions[RESTART_ON_CHANGE[path.name]] = "restart"
    rows: list[CheckResult] = []
    for unit in UPDATE_UNIT_ORDER:
        action = actions.get(unit)
        if action is None:
            continue
        if service_state(unit)[0] != "active":
            # e.g. vmagent/vmalert on a BACKUP node: daemon-reload already ran.
            rows.append(
                CheckResult(unit, "INFO", "not running; new configuration is used on its next start")
            )
            continue
        if unit == KEEPALIVED_UNIT_NAME:
            code, output = run_status(["keepalived", "-t", "-f", str(KEEPALIVED_CONF)])
            if code != 0:
                rows.append(
                    CheckResult(
                        unit,
                        "FAIL",
                        "keepalived -t failed, not reloaded; the previous file is "
                        f"{KEEPALIVED_CONF}.bak: {output}",
                    )
                )
                continue
        try:
            run_command(["systemctl", action, unit])
        except InstallerError as error:
            rows.append(CheckResult(unit, "FAIL", str(error)))
            continue
        if unit == "alertmanager.service":
            time.sleep(ALERTMANAGER_SETTLE_SECONDS)
        active, enabled = service_state(unit)
        rows.append(
            CheckResult(
                unit,
                "OK" if active == "active" else "FAIL",
                f"systemctl {action}; is-active: {active}; is-enabled: {enabled}",
            )
        )
    return rows


UPDATE_SCOPE_HOSTS = "hosts"
UPDATE_SCOPE_TARGETS = "targets"
# Rendered from hypervisor_nodes only; every other Jinja file depends on vm_host_ip.
TARGET_FILE_NAMES = frozenset({"node-exporter.json", "libvirt-exporter.json"})


def scope_destinations(scope: str) -> list[Path]:
    """Return the live files a scoped --update may rewrite (never anything else)."""

    destinations = list(JINJA_FILES.values())
    if scope == UPDATE_SCOPE_TARGETS:
        return [path for path in destinations if path.name in TARGET_FILE_NAMES]
    return [path for path in destinations if path.name not in TARGET_FILE_NAMES]


def host_scope_steps(stored: Configuration, supplied: Configuration) -> list[CheckResult] | None:
    """Validate vm_host_ip changes (ip and ha_prio only); None when nothing changed."""

    added = new_host_entries(stored, supplied)
    stored_by_ip = {host.ip: host for host in stored.vm_host_ip}
    supplied_ips = {host.ip for host in supplied.vm_host_ip}
    removed = [host for host in stored.vm_host_ip if host.ip not in supplied_ips]
    reprioritised = [
        (stored_by_ip[host.ip], host)
        for host in supplied.vm_host_ip
        if host.ip in stored_by_ip and stored_by_ip[host.ip].ha_prio != host.ha_prio
    ]
    if not (added or removed or reprioritised):
        return None
    # Order matters: the priority message must win over the generic uniqueness one.
    check_new_host_priorities(added, stored)
    check_unique_priorities(supplied.vm_host_ip)
    check_ip_drift([host.ip for host in added])

    changes: list[str] = []
    if added:
        changes.append(
            "added: " + ", ".join(f"{h.ip} (priority {h.ha_prio})" for h in added)
        )
    if removed:
        changes.append("removed: " + ", ".join(h.ip for h in removed))
    if reprioritised:
        changes.append(
            "ha_prio changed: "
            + ", ".join(f"{o.ip} {o.ha_prio} -> {n.ha_prio}" for o, n in reprioritised)
        )
    steps = [CheckResult("vm_host_ip changes", "OK", "; ".join(changes))]
    if added:
        steps.append(
            CheckResult(
                "Priority check",
                "OK",
                "new priority is unique and below the existing highest "
                f"({max(h.ha_prio for h in stored.vm_host_ip)})",
            )
        )
        steps.append(
            CheckResult(
                "Drift check",
                "OK",
                f"{', '.join(h.ip for h in added)} not present in the stored copies "
                "or the live files",
            )
        )
    else:
        steps.append(CheckResult("Priority check", "OK", "ha_prio values are unique"))
    return steps


def target_scope_steps(stored: Configuration, supplied: Configuration) -> list[CheckResult] | None:
    """Describe hypervisor_nodes changes; None when the section is unchanged."""

    old = {name: set(ips) for name, ips in stored.hypervisor_nodes.items()}
    new = {name: set(ips) for name, ips in supplied.hypervisor_nodes.items()}
    if old == new:
        return None
    changes: list[str] = []
    for name in sorted(new.keys() - old.keys()):
        changes.append(f"cluster {name} added: {', '.join(sorted(new[name]))}")
    for name in sorted(old.keys() - new.keys()):
        changes.append(f"cluster {name} removed: {', '.join(sorted(old[name]))}")
    for name in sorted(old.keys() & new.keys()):
        if new[name] - old[name]:
            changes.append(f"{name} added: {', '.join(sorted(new[name] - old[name]))}")
        if old[name] - new[name]:
            changes.append(f"{name} removed: {', '.join(sorted(old[name] - new[name]))}")
    return [CheckResult("hypervisor_nodes changes", "OK", "; ".join(changes))]


def effective_configuration(
    stored: Configuration, supplied: Configuration, scope: str
) -> Configuration:
    """The stored inventory with only the section of this scope taken from supplied."""

    if scope == UPDATE_SCOPE_TARGETS:
        effective = Configuration(
            stored.keepalived_ip, stored.vm_host_ip, supplied.hypervisor_nodes
        )
    else:
        effective = Configuration(
            stored.keepalived_ip, supplied.vm_host_ip, stored.hypervisor_nodes
        )
    check_duplicate_ips(effective)
    return effective


def scoped_inventory_text(
    stored_yaml: Path,
    yaml_path: Path,
    supplied: Configuration,
    effective: Configuration,
    scope: str,
) -> str | None:
    """Inventory text to store after a scoped update; None to copy the supplied file.

    The stored copy must only contain what was applied: a later --update for the
    other section still has to see its changes as pending.
    """

    if inventories_match(effective, supplied):
        return None
    section = "hypervisor_nodes" if scope == UPDATE_SCOPE_TARGETS else "vm_host_ip"
    try:
        stored_raw = yaml.safe_load(stored_yaml.read_text(encoding="utf-8"))
        supplied_raw = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as error:
        raise InstallerError(f"failed to read inventory for state copy: {error}") from error
    stored_raw[section] = supplied_raw[section]
    return yaml.safe_dump(stored_raw, sort_keys=False)


def line_delta(path: Path, content: str) -> str:
    """Return '+added/-removed lines' between the live file and the new content."""

    try:
        current = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        current = []
    except (OSError, UnicodeError):
        return ""
    delta = list(difflib.unified_diff(current, content.splitlines(), lineterm="", n=0))
    plus = sum(1 for line in delta if line.startswith("+") and not line.startswith("+++"))
    minus = sum(1 for line in delta if line.startswith("-") and not line.startswith("---"))
    return f" (+{plus}/-{minus} lines)"


def deploy_scoped_files(contents: dict[Path, str]) -> tuple[list[Path], list[Path]]:
    """Write only the given files; daemon-reload only when a unit file changed."""

    written: list[Path] = []
    unchanged: list[Path] = []
    for destination, content in contents.items():
        mode, group = file_spec(destination)
        (written if atomic_write(destination, content, mode, group) else unchanged).append(
            destination
        )
    if any(path.suffix == ".service" for path in written):
        run_command(["systemctl", "daemon-reload"])
    return written, unchanged


def update(
    yaml_path: Path, *, dry_run: bool = False, scope: str = UPDATE_SCOPE_HOSTS
) -> UpdateOutcome:
    """Apply the changes of one yaml section to this installed node.

    scope "hosts" looks only at vm_host_ip (ip, ha_prio); scope "targets" looks
    only at hypervisor_nodes. Anything outside the scope is neither compared nor
    written, and the stored inventory keeps its previous value for it.
    """

    if scope not in (UPDATE_SCOPE_HOSTS, UPDATE_SCOPE_TARGETS):
        raise InstallerError(f"unknown update scope: {scope}")
    section = "hypervisor_nodes" if scope == UPDATE_SCOPE_TARGETS else "vm_host_ip"
    validate_yaml_path(yaml_path)
    validate_templates()
    if not dry_run:
        ensure_root()
    ensure_supported_platform()
    ensure_python_dependencies(install_missing=not dry_run)
    stored_yaml = find_stored_yaml(yaml_path)
    stored = load_configuration(stored_yaml)
    supplied = load_configuration(yaml_path, unique_priorities=False)
    if scope == UPDATE_SCOPE_TARGETS:
        steps = target_scope_steps(stored, supplied)
    else:
        steps = host_scope_steps(stored, supplied)
    if steps is None:
        return UpdateOutcome(
            [
                CheckResult(
                    f"{section} changes",
                    "INFO",
                    f"no {section} change between {yaml_path} and {stored_yaml}; "
                    "nothing changed",
                )
            ],
            [],
            [],
            None,
        )
    check_unique_priorities(supplied.vm_host_ip)
    effective = effective_configuration(stored, supplied, scope)
    host, ha_interface = identify_current_host(effective)

    rendered = render_jinja_templates(effective, host, ha_interface)
    in_scope = set(scope_destinations(scope))
    expected = {path: text for path, text in rendered.items() if path in in_scope}
    if dry_run:
        changed, unchanged = configuration_change_plan(expected)
        steps.append(
            CheckResult(
                "Configuration",
                "PLAN",
                f"would change {len(changed)} file(s); {len(unchanged)} already current; "
                f"would refresh inventory and rendered templates in {state_dir()}",
            )
        )
        file_rows = [
            CheckResult(str(path), "PLAN", "would update" + line_delta(path, expected[path]))
            for path in changed
        ]
        file_rows.extend(
            CheckResult(str(path), "INFO", "already current") for path in unchanged
        )
        return UpdateOutcome(steps, file_rows, planned_service_rows(changed), expected)
    written, unchanged = deploy_scoped_files(expected)
    directory = save_state(
        yaml_path,
        rendered,
        scoped_inventory_text(stored_yaml, yaml_path, supplied, effective, scope),
    )
    steps.append(
        CheckResult(
            "Configuration",
            "OK",
            f"{len(written)} file(s) written, {len(unchanged)} already current; "
            f"inventory and rendered templates refreshed in {directory}",
        )
    )
    file_rows = [CheckResult(str(path), "OK", "updated") for path in written]
    file_rows.extend(CheckResult(str(path), "INFO", "unchanged") for path in unchanged)
    service_rows = update_service_rows(written)
    return UpdateOutcome(steps, file_rows, service_rows, expected)


# --------------------------------------------------------------------------
# Reporting (--status / --check); Rich table style mirrors hostinfo_check.py
# --------------------------------------------------------------------------


def capture(arguments: Sequence[str], *, require_success: bool = False) -> str | None:
    """Run a read-only command; return stripped stdout, or None if unusable."""

    try:
        completed = subprocess.run(
            [str(argument) for argument in arguments],
            capture_output=True,
            text=True,
            timeout=COMMAND_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if require_success and completed.returncode != 0:
        return None
    return completed.stdout.strip()


def service_state(unit: str) -> tuple[str, str]:
    """Return systemd (active-state, enablement) for a unit."""

    active = capture(["systemctl", "is-active", unit])
    enabled = capture(["systemctl", "is-enabled", unit])
    return (active or "unknown", enabled or "not-found")


def listening_ports() -> set[int] | None:
    """Return the set of TCP ports in LISTEN state, or None if ss is unusable."""

    output = capture(["ss", "-H", "-ltn"], require_success=True)
    if output is None:
        return None
    ports: set[int] = set()
    for line in output.splitlines():
        fields = line.split()
        if len(fields) >= 4:
            port = fields[3].rpartition(":")[2]
            if port.isdigit():
                ports.add(int(port))
    return ports


def parse_keepalived_conf(content: str) -> KeepalivedInfo:
    """Extract the node-specific values from a rendered keepalived.conf."""

    def first(pattern: str) -> str | None:
        match = re.search(pattern, content, re.MULTILINE)
        return match.group(1) if match else None

    peer_block = re.search(r"unicast_peer\s*\{([^}]*)\}", content)
    peers = tuple(re.findall(r"\d{1,3}(?:\.\d{1,3}){3}", peer_block.group(1))) if peer_block else ()
    vip = re.search(
        r"virtual_ipaddress\s*\{\s*(\d{1,3}(?:\.\d{1,3}){3})/(\d+)\s+dev\s+(\S+)",
        content,
    )
    priority = first(r"^\s*priority\s+(\d+)")
    return KeepalivedInfo(
        router_id=first(r"^\s*router_id\s+(\S+)"),
        state=first(r"^\s*state\s+(\S+)"),
        interface=first(r"^\s*interface\s+(\S+)"),
        priority=int(priority) if priority else None,
        source_ip=first(r"^\s*unicast_src_ip\s+(\S+)"),
        peers=peers,
        vip=vip.group(1) if vip else None,
        vip_prefix_len=int(vip.group(2)) if vip else None,
        vip_interface=vip.group(3) if vip else None,
    )


def load_keepalived_info() -> tuple[KeepalivedInfo | None, str]:
    """Read the deployed keepalived.conf; return (info, problem-description)."""

    try:
        return parse_keepalived_conf(KEEPALIVED_CONF.read_text(encoding="utf-8")), ""
    except FileNotFoundError:
        return None, f"{KEEPALIVED_CONF} not found; run the installer first"
    except OSError as error:
        return None, f"cannot read {KEEPALIVED_CONF}: {error}"


def current_role(info: KeepalivedInfo | None, keepalived_active: bool) -> str:
    """Return MASTER when this host holds the VIP, BACKUP when it does not."""

    if (
        info is None
        or info.vip is None
        or info.vip_interface is None
        or not keepalived_active
    ):
        return "UNKNOWN"
    try:
        addresses = interface_ipv4_addresses(info.vip_interface)
    except InstallerError:
        return "UNKNOWN"
    return "MASTER" if info.vip in addresses else "BACKUP"


@dataclass(frozen=True)
class NodeState:
    """Keepalived facts shared by the status and check reports."""

    info: KeepalivedInfo | None
    problem: str
    keepalived_active: str
    role: str


def collect_node_state() -> NodeState:
    """Gather keepalived configuration, service state and current HA role."""

    info, problem = load_keepalived_info()
    active, _ = service_state("keepalived.service")
    return NodeState(info, problem, active, current_role(info, active == "active"))


def unit_installed(unit: str) -> bool:
    """Return False only when systemd reports the unit file does not exist."""

    load_state = capture(["systemctl", "show", "--property=LoadState", "--value", unit])
    return load_state != "not-found"


def backup_stop_hint(units: Sequence[str]) -> str:
    """Message and command for a vmagent/vmalert unit running on a BACKUP node."""

    names = " ".join(units)
    runs = "it runs" if len(units) == 1 else "they run"
    return (
        f"This host is a BACKUP node, so {names} must not run here ({runs} on the "
        f"VIP holder only). Stop on THIS node only with: systemctl stop {names} "
        "- never run it on the MASTER."
    )


def component_service_result(component: Component, role: str) -> CheckResult:
    """Classify one service; vmagent/vmalert only belong on the VIP holder."""

    active, enabled = service_state(component.unit)
    detail = f"{active} / {enabled}"
    if component.vip_holder_only:
        if role == "MASTER":
            status = "OK" if active == "active" else "FAIL"
            note = "runs on the VIP holder (this node)"
        elif role == "BACKUP":
            status = "FAIL" if active == "active" else "OK"
            note = (
                backup_stop_hint([component.unit])
                if active == "active"
                else "inactive as expected on a BACKUP node (runs on the VIP holder only)"
            )
        else:
            status, note = "INFO", "HA role unknown; cannot tell whether it should run"
        return CheckResult(component.unit, status, f"{detail}; {note}")
    if active == "active":
        status = "OK" if enabled == "enabled" else "WARN"
        note = "" if enabled == "enabled" else "; not enabled at boot"
    elif component.optional:
        status = "INFO"
        note = (
            "; not running"
            if unit_installed(component.unit)
            else "; not installed"
        )
    else:
        status, note = "FAIL", ""
    return CheckResult(component.unit, status, detail + note)


def keepalived_service_result(node: NodeState) -> CheckResult:
    """Classify the keepalived unit."""

    _, enabled = service_state("keepalived.service")
    detail = f"{node.keepalived_active} / {enabled}"
    if node.keepalived_active != "active":
        return CheckResult("keepalived.service", "FAIL", detail)
    status = "OK" if enabled == "enabled" else "WARN"
    return CheckResult(
        "keepalived.service",
        status,
        detail + ("" if status == "OK" else "; not enabled at boot"),
    )


def keepalived_rows(node: NodeState) -> list[CheckResult]:
    """Rows describing VIP, role, priority and peers."""

    rows = [keepalived_service_result(node)]
    info = node.info
    if info is None:
        rows.append(CheckResult("keepalived.conf", "FAIL", node.problem))
        return rows
    vip_text = (
        f"{info.vip}/{info.vip_prefix_len} dev {info.vip_interface}"
        if info.vip
        else "not found in keepalived.conf"
    )
    rows.append(CheckResult("Virtual IP (VIP)", "OK" if info.vip else "FAIL", vip_text))
    role_status = {"MASTER": "OK", "BACKUP": "OK"}.get(node.role, "WARN")
    role_text = {
        "MASTER": f"MASTER - this host currently holds {info.vip}",
        "BACKUP": f"BACKUP - {info.vip} is held by a peer",
        "UNKNOWN": "UNKNOWN - keepalived is not running or the VIP interface "
        "could not be read",
    }[node.role]
    rows.append(CheckResult("Current HA role", role_status, role_text))
    rows.append(
        CheckResult(
            "Configured initial state",
            "INFO",
            f"{info.state or '-'} (nopreempt: the VIP does not move back to a "
            "higher priority node)",
        )
    )
    rows.append(
        CheckResult(
            "Priority", "OK" if info.priority else "WARN", str(info.priority or "-")
        )
    )
    rows.append(CheckResult("This node (unicast_src_ip)", "INFO", info.source_ip or "-"))
    rows.append(
        CheckResult(
            "Peer hosts (unicast_peer)",
            "OK" if info.peers else "WARN",
            "\n".join(info.peers) or "none configured",
        )
    )
    return rows


def port_rows(node: NodeState) -> list[CheckResult]:
    """Rows showing whether each component's TCP port is listening."""

    ports = listening_ports()
    rows: list[CheckResult] = []
    targets = [(component.label, component.port, component) for component in COMPONENTS]
    targets.append(("alertmanager cluster", ALERTMANAGER_CLUSTER_PORT, None))
    for label, port, component in targets:
        name = f"{label} :{port}"
        if ports is None:
            rows.append(
                CheckResult(name, "WARN", "cannot determine listening ports (ss failed)")
            )
        elif port in ports:
            if (
                component is not None
                and component.vip_holder_only
                and node.role == "BACKUP"
            ):
                rows.append(
                    CheckResult(
                        name, "FAIL", "listening; " + backup_stop_hint([component.unit])
                    )
                )
            else:
                rows.append(CheckResult(name, "OK", "listening"))
        elif component is not None and component.optional:
            note = "not running" if unit_installed(component.unit) else "not installed"
            rows.append(CheckResult(name, "INFO", f"not listening; {note}"))
        elif component is not None and component.vip_holder_only:
            if node.role == "BACKUP":
                rows.append(
                    CheckResult(
                        name,
                        "OK",
                        "not listening; expected on a BACKUP node (runs on the VIP "
                        "holder only)",
                    )
                )
            elif node.role == "MASTER":
                rows.append(CheckResult(name, "FAIL", "not listening on the VIP holder"))
            else:
                rows.append(CheckResult(name, "WARN", "not listening; HA role unknown"))
        else:
            rows.append(CheckResult(name, "FAIL", "not listening"))
    return rows


def portal_rows(node: NodeState) -> list[CheckResult]:
    """Rows with the VIP-based portal links."""

    if node.info is None or node.info.vip is None:
        return [
            CheckResult(
                "Portals", "WARN", "VIP unknown; keepalived.conf is missing or incomplete"
            )
        ]
    vip = node.info.vip
    return [
        CheckResult("VictoriaMetrics vmui", "INFO", f"http://{vip}:{VMUI_PORT}/vmui"),
        CheckResult("Grafana", "INFO", f"http://{vip}:{GRAFANA_PORT}/"),
    ]


def status_reports(node: NodeState) -> list[tuple[str, str, list[CheckResult]]]:
    """Build the --status report sections as (title, name-column, rows)."""

    return [
        ("KEEPALIVED HA", "Check", keepalived_rows(node)),
        ("SERVICE PORTS", "Component", port_rows(node)),
        ("PORTALS", "Portal", portal_rows(node)),
    ]


def file_state_result(path: Path) -> CheckResult:
    """Compare a managed file's mode and ownership with what the installer sets."""

    try:
        details = path.stat()
    except FileNotFoundError:
        return CheckResult(str(path), "FAIL", "file not found")
    except OSError as error:
        return CheckResult(str(path), "ERROR", f"cannot stat file: {error}")
    try:
        owner = pwd.getpwuid(details.st_uid).pw_name
    except KeyError:
        owner = str(details.st_uid)
    try:
        group = grp.getgrgid(details.st_gid).gr_name
    except KeyError:
        group = str(details.st_gid)
    expected_mode, expected_group = file_spec(path)
    actual = f"{stat.S_IMODE(details.st_mode):04o} {owner}:{group}"
    expected = f"{expected_mode:04o} root:{expected_group}"
    return CheckResult(
        str(path), "OK" if actual == expected else "WARN", actual=actual, expected=expected
    )


def file_content_result(path: Path) -> CheckResult:
    """Show a file's actual content, except for files that can be very large."""

    if path.name in OMITTED_CONTENT_FILES:
        return CheckResult(
            str(path),
            "INFO",
            "Content intentionally not displayed: this file can be very large. "
            f"Inspect it with: cat {path}",
        )
    try:
        content = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return CheckResult(str(path), "FAIL", "file not found")
    except (OSError, UnicodeError) as error:
        return CheckResult(str(path), "ERROR", f"cannot read file: {error}")
    return CheckResult(str(path), "OK", content.rstrip("\n") or "(empty file)")


def render_comparison_result(path: Path, expected_text: str) -> CheckResult:
    """Compare the on-host file with the inventory render."""

    try:
        actual_text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return CheckResult(str(path), "FAIL", "file not found")
    except (OSError, UnicodeError) as error:
        return CheckResult(str(path), "ERROR", f"cannot read file: {error}")
    if actual_text == expected_text:
        return CheckResult(str(path), "OK", "matches the render of the supplied inventory")
    diff = list(
        difflib.unified_diff(
            expected_text.splitlines(),
            actual_text.splitlines(),
            "expected",
            "actual",
            lineterm="",
        )
    )
    if path.name in OMITTED_CONTENT_FILES:
        return CheckResult(
            str(path),
            "WARN",
            f"differs from the inventory render ({len(diff)} diff lines; not "
            f"displayed, the file can be very large). Compare manually.",
        )
    shown = "\n".join(diff[:40])
    more = f"\n... {len(diff) - 40} more diff line(s)" if len(diff) > 40 else ""
    return CheckResult(
        str(path), "WARN", f"differs from the inventory render:\n{shown}{more}"
    )


# --------------------------------------------------------------------------
# Service control (--start / --stop)
# --------------------------------------------------------------------------

# Start order: backends first, keepalived last so the VIP only moves to a node
# whose vmauth and Alertmanager are already up. Stop uses the reverse order.
ENABLE_NOW_UNITS = ("victoria-metrics.service", "vmauth.service")
VIP_HOLDER_UNITS = ("vmagent.service", "vmalert.service")
ALERTMANAGER_UNIT = "alertmanager.service"
KEEPALIVED_UNIT = KEEPALIVED_UNIT_NAME
GRAFANA_UNIT = "grafana-server.service"
STOP_ORDER = (
    KEEPALIVED_UNIT,
    ALERTMANAGER_UNIT,
    GRAFANA_UNIT,
    "vmalert.service",
    "vmagent.service",
    "vmauth.service",
    "victoria-metrics.service",
)


def enable_now_result(unit: str) -> CheckResult:
    """`systemctl enable --now <unit>`, then confirm it is active."""

    try:
        run_command(["systemctl", "enable", "--now", unit])
    except InstallerError as error:
        return CheckResult(unit, "FAIL", str(error))
    active, enabled = service_state(unit)
    return CheckResult(
        unit,
        "OK" if active == "active" else "FAIL",
        f"enable --now; is-active: {active}; is-enabled: {enabled}",
    )


def verify_vip_holder_unit(unit: str) -> CheckResult:
    """Verify a vmagent/vmalert unit file; it is started by keepalived, not enabled."""

    try:
        run_command(["systemd-analyze", "verify", f"/etc/systemd/system/{unit}"])
        run_command(["systemctl", "daemon-reload"])
    except InstallerError as error:
        return CheckResult(unit, "FAIL", str(error))
    _, enabled = service_state(unit)  # `|| true`: not being enabled is expected
    return CheckResult(
        unit,
        "OK",
        f"systemd-analyze verify passed; is-enabled: {enabled}; not started here - "
        "keepalived starts it on the VIP holder",
    )


def start_services() -> list[CheckResult]:
    """Start the HA stack in dependency order; stop at the first failed step."""

    rows: list[CheckResult] = []

    def step(row: CheckResult) -> bool:
        rows.append(row)
        return row.status not in FAILING_STATUSES

    def reload_row() -> CheckResult:
        try:
            run_command(["systemctl", "daemon-reload"])
        except InstallerError as error:
            return CheckResult("systemctl daemon-reload", "FAIL", str(error))
        return CheckResult("systemctl daemon-reload", "OK", "unit files reloaded")

    ordered = [reload_row]
    ordered.extend(lambda unit=unit: enable_now_result(unit) for unit in ENABLE_NOW_UNITS)
    ordered.extend(lambda unit=unit: verify_vip_holder_unit(unit) for unit in VIP_HOLDER_UNITS)

    def alertmanager_row() -> CheckResult:
        row = enable_now_result(ALERTMANAGER_UNIT)
        if row.status == "OK":
            time.sleep(ALERTMANAGER_SETTLE_SECONDS)
            active, _ = service_state(ALERTMANAGER_UNIT)  # still up after settling?
            if active != "active":
                return CheckResult(ALERTMANAGER_UNIT, "FAIL", f"became {active}")
        return row

    def keepalived_config_row() -> CheckResult:
        code, output = run_status(["keepalived", "-t", "-f", str(KEEPALIVED_CONF)])
        if code == 0:
            return CheckResult("keepalived -t", "OK", "configuration test passed")
        return CheckResult(
            "keepalived -t", "FAIL", output or "keepalived configuration test failed"
        )

    def grafana_row() -> CheckResult:
        # Optional component: never fails the run or blocks keepalived.
        if not unit_installed(GRAFANA_UNIT):
            return CheckResult(GRAFANA_UNIT, "INFO", "not installed; skipped")
        row = enable_now_result(GRAFANA_UNIT)
        if row.status in FAILING_STATUSES:
            return CheckResult(GRAFANA_UNIT, "INFO", f"not running: {row.output}")
        return row

    ordered.append(alertmanager_row)
    ordered.append(grafana_row)
    ordered.append(keepalived_config_row)
    ordered.append(lambda: enable_now_result(KEEPALIVED_UNIT))
    for build in ordered:
        if not step(build()):
            rows.append(
                CheckResult(
                    "Remaining steps",
                    "INFO",
                    "skipped after the failure above; keepalived is started last so "
                    "the VIP does not move to a node that is not ready",
                )
            )
            break
    else:
        rows.append(
            CheckResult(
                "Next",
                "INFO",
                "vmagent and vmalert start automatically on the node that takes the "
                "VIP (vm-active-role.sh); run --status or --check to confirm",
            )
        )
    return rows


def stop_services() -> list[CheckResult]:
    """Stop every HA service (keepalived first, so the VIP is released) and report."""

    rows: list[CheckResult] = []
    for unit in STOP_ORDER:
        if unit == GRAFANA_UNIT:
            # Optional component: INFO when it is absent or already stopped.
            if not unit_installed(unit):
                rows.append(CheckResult(unit, "INFO", "not installed; nothing to stop"))
                continue
            if service_state(unit)[0] != "active":
                rows.append(CheckResult(unit, "INFO", "not running; nothing to stop"))
                continue
        try:
            run_command(["systemctl", "stop", unit])
        except InstallerError as error:
            rows.append(CheckResult(unit, "FAIL", str(error)))
            continue
        active, enabled = service_state(unit)
        rows.append(
            CheckResult(
                unit,
                "OK" if active == "inactive" else "FAIL",
                f"stopped; is-active: {active}; is-enabled: {enabled} (units are "
                "stopped, not disabled)",
            )
        )
    return rows


# --------------------------------------------------------------------------
# Functional verification used by --check
# --------------------------------------------------------------------------


def run_status(arguments: Sequence[str]) -> tuple[int | None, str]:
    """Run a read-only command; return (exit code, stdout+stderr) or (None, reason)."""

    try:
        completed = subprocess.run(
            [str(argument) for argument in arguments],
            capture_output=True,
            text=True,
            timeout=COMMAND_TIMEOUT,
            check=False,
        )
    except FileNotFoundError:
        return None, f"command not found: {arguments[0]}"
    except (OSError, subprocess.TimeoutExpired) as error:
        return None, str(error)
    return completed.returncode, (completed.stdout + completed.stderr).strip()


def http_get(url: str, timeout: float = HTTP_TIMEOUT) -> tuple[int | None, str]:
    """GET a loopback URL, ignoring proxy settings; return (status, body)."""

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode("utf-8", "replace")
    except (OSError, ValueError) as error:
        return None, str(error)


def port_state_row(label: str, port: int, ports: set[int] | None) -> CheckResult:
    """One row: is the TCP port in LISTEN state (`ss -ltn`)?"""

    name = f"{label} :{port} listening"
    if ports is None:
        return CheckResult(name, "WARN", "cannot determine listening ports (ss failed)")
    if port in ports:
        return CheckResult(name, "OK", "listening")
    return CheckResult(name, "FAIL", "not listening")


def health_row(label: str, url: str) -> CheckResult:
    """One row: does the health endpoint answer HTTP 200?"""

    code, body = http_get(url)
    if code == 200:
        return CheckResult(label, "OK", f"HTTP 200 {body.strip()[:60]} ({url})".strip())
    detail = f"HTTP {code}" if code is not None else f"request failed: {body}"
    return CheckResult(label, "FAIL", f"{detail} ({url})")


def query_row() -> CheckResult:
    """One row: does `query=1` through vmauth return status=success?"""

    url = f"http://{LOOPBACK}:8427/api/v1/query?query=1"
    code, body = http_get(url)
    if code != 200:
        detail = f"HTTP {code}" if code is not None else f"request failed: {body}"
        return CheckResult("vmauth query(1)", "FAIL", f"{detail} ({url})")
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return CheckResult("vmauth query(1)", "FAIL", f"response is not JSON: {body[:80]}")
    if payload.get("status") != "success":
        return CheckResult("vmauth query(1)", "FAIL", f"status={payload.get('status')}")
    return CheckResult("vmauth query(1)", "OK", f"status=success data={json.dumps(payload.get('data'))[:100]}")


def victoriametrics_verification_rows(ports: set[int] | None) -> list[CheckResult]:
    """victoria-metrics and vmauth: service, ports, /health and a real query."""

    rows = [
        component_service_result(component, "UNKNOWN")
        for component in COMPONENTS
        if component.label in ("victoria-metrics", "vmauth")
    ]
    rows.append(port_state_row("victoria-metrics", 8428, ports))
    rows.append(port_state_row("vmauth", 8427, ports))
    rows.append(health_row("victoria-metrics /health", f"http://{LOOPBACK}:8428/health"))
    rows.append(health_row("vmauth /health", f"http://{LOOPBACK}:8427/health"))
    rows.append(query_row())
    return rows


def alertmanager_verification_rows(
    node: NodeState, ports: set[int] | None
) -> list[CheckResult]:
    """Alertmanager: service, ports, /-/healthy and the gossip cluster state."""

    component = next(c for c in COMPONENTS if c.label == "alertmanager")
    rows = [component_service_result(component, "UNKNOWN")]
    rows.append(port_state_row("alertmanager", 9093, ports))
    rows.append(port_state_row("alertmanager cluster", ALERTMANAGER_CLUSTER_PORT, ports))
    rows.append(health_row("alertmanager /-/healthy", f"http://{LOOPBACK}:9093/-/healthy"))
    url = f"http://{LOOPBACK}:9093/api/v2/status"
    code, body = http_get(url)
    if code != 200:
        detail = f"HTTP {code}" if code is not None else f"request failed: {body}"
        rows.append(CheckResult("alertmanager cluster", "FAIL", f"{detail} ({url})"))
        return rows
    try:
        cluster = json.loads(body).get("cluster") or {}
    except json.JSONDecodeError:
        rows.append(CheckResult("alertmanager cluster", "FAIL", "status is not JSON"))
        return rows
    cluster_status = str(cluster.get("status", "unknown"))
    addresses = sorted(
        str(peer.get("address")) for peer in cluster.get("peers") or [] if peer.get("address")
    )
    rows.append(
        CheckResult(
            "alertmanager cluster status",
            "OK" if cluster_status == "ready" else "WARN",
            cluster_status,
        )
    )
    # Every other node must have joined the gossip cluster.
    expected = (
        {f"{peer}:{ALERTMANAGER_CLUSTER_PORT}" for peer in node.info.peers}
        if node.info is not None
        else set()
    )
    missing = sorted(expected - set(addresses))
    rows.append(
        CheckResult(
            "alertmanager cluster peers",
            "WARN" if missing else "OK",
            ("\n".join(addresses) or "none")
            + (f"\nmissing peers: {', '.join(missing)}" if missing else ""),
        )
    )
    return rows


def keepalived_verification_rows(node: NodeState) -> list[CheckResult]:
    """keepalived config test, VIP ownership and the matching vmagent/vmalert state."""

    code, output = run_status(["keepalived", "-t", "-f", str(KEEPALIVED_CONF)])
    if code == 0:
        rows = [CheckResult("keepalived -t -f", "OK", f"{KEEPALIVED_CONF}: configuration is valid")]
    elif code is None:
        rows = [CheckResult("keepalived -t -f", "FAIL", output)]
    else:
        rows = [CheckResult("keepalived -t -f", "FAIL", output or f"exit code {code}")]
    info = node.info
    if info is None or info.vip is None:
        rows.append(CheckResult("VIP ownership", "WARN", node.problem or "VIP unknown"))
    else:
        holds = {
            "MASTER": ("OK", f"{info.vip} is present on {info.vip_interface}: this host is MASTER"),
            "BACKUP": ("OK", f"{info.vip} is not on {info.vip_interface}: this host is BACKUP"),
        }.get(node.role, ("WARN", "role unknown (keepalived not running?)"))
        rows.append(CheckResult(f"VIP {info.vip} on {info.vip_interface}", *holds))
    for unit in VIP_HOLDER_UNITS:
        active, _ = service_state(unit)
        if node.role == "MASTER":
            expected, status = "active (VIP holder)", "OK" if active == "active" else "FAIL"
        elif node.role == "BACKUP":
            expected, status = "inactive (BACKUP node)", "OK" if active != "active" else "FAIL"
        else:
            rows.append(CheckResult(unit, "INFO", f"{active}; HA role unknown"))
            continue
        hint = (
            backup_stop_hint([unit])
            if node.role == "BACKUP" and status == "FAIL"
            else ""
        )
        rows.append(
            CheckResult(unit, status, hint, actual=active, expected=expected)
        )
    return rows


def display_path(path: Path) -> str:
    """Show a path relative to the installer directory when it is inside it."""

    try:
        return str(path.relative_to(SCRIPT_DIR))
    except ValueError:
        return str(path)


def template_file_rows() -> list[CheckResult]:
    """Report the templates directory and every template the installer needs."""

    rows: list[CheckResult] = []
    for directory in (TEMPLATES_DIR, RESOURCE_DIR, JINJA_DIR):
        present = directory.is_dir()
        rows.append(
            CheckResult(
                f"{display_path(directory)}/",
                "OK" if present else "FAIL",
                "directory present" if present else "directory not found",
            )
        )
    for source in (*RESOURCE_FILES, *JINJA_FILES):
        name = display_path(source)
        try:
            size = source.stat().st_size if source.is_file() else None
        except OSError as error:
            rows.append(CheckResult(name, "ERROR", f"cannot stat file: {error}"))
            continue
        if size is None:
            rows.append(CheckResult(name, "FAIL", "required file not found"))
        elif size == 0:
            rows.append(CheckResult(name, "FAIL", "file is empty"))
        else:
            rows.append(CheckResult(name, "OK", f"present ({size} bytes)"))
    return rows


def inventory_rows(
    yaml_path: Path | None,
) -> tuple[list[CheckResult], Configuration | None]:
    """Validate the --yaml inventory, or report the stored copy when none is given."""

    if yaml_path is None:
        stored = stored_yaml_files(state_dir())
        if len(stored) == 1:
            detail = f"{stored[0]} (stored by the installer); pass --yaml to validate a file"
        elif stored:
            detail = f"{len(stored)} stored copies in {state_dir()}; pass --yaml to pick one"
        else:
            detail = f"not supplied and no stored copy in {state_dir()}; pass --yaml"
        return [CheckResult("Inventory YAML", "INFO", detail)], None
    try:
        validate_yaml_path(yaml_path)
    except InstallerError as error:
        return [CheckResult("Inventory YAML", "FAIL", str(error))], None
    try:
        configuration = load_configuration(yaml_path)
    except InstallerError as error:
        return [CheckResult(str(yaml_path), "FAIL", str(error))], None
    return (
        [
            CheckResult(
                str(yaml_path),
                "OK",
                f"valid: {len(configuration.vm_host_ip)} vm_host_ip entries, "
                f"{len(configuration.hypervisor_nodes)} hypervisor cluster(s), "
                f"VIP {configuration.keepalived_ip.ip}/{configuration.keepalived_ip.prefix_len}",
            )
        ],
        configuration,
    )


def local_input_report(
    yaml_path: Path | None,
) -> tuple[list[CheckResult], dict[Path, str] | None]:
    """Check the local YAML and templates; return the rows and the inventory render.

    The render (what every managed file should contain on this host) is None when
    no usable inventory or template set is available, so --check still reports
    everything else instead of aborting.
    """

    rows = template_file_rows()
    inventory, configuration = inventory_rows(yaml_path)
    rows.extend(inventory)
    if configuration is None or any(row.status in FAILING_STATUSES for row in rows):
        return rows, None
    try:
        host, ha_interface = identify_current_host(configuration)
        expected = expected_contents(configuration, host, ha_interface)
    except InstallerError as error:
        rows.append(CheckResult("Inventory render", "FAIL", str(error)))
        return rows, None
    rows.append(
        CheckResult(
            "Inventory render",
            "OK",
            f"node {host.ip} on {ha_interface}; {len(expected)} managed file(s) rendered",
        )
    )
    return rows, expected


def check_reports(
    node: NodeState,
    expected: dict[Path, str] | None,
    input_rows: Sequence[CheckResult] | None = None,
) -> list[tuple[str, str, list[CheckResult]]]:
    """Build the --check report sections; input_rows adds the LOCAL INPUT FILES one."""

    services = [keepalived_service_result(node)]
    services.extend(
        component_service_result(component, node.role) for component in COMPONENTS
    )
    managed = [*RESOURCE_FILES.values(), *JINJA_FILES.values()]
    ports = listening_ports()
    reports = []
    if input_rows is not None:
        reports.append(("LOCAL INPUT FILES", "File", list(input_rows)))
    reports += [
        ("SERVICES", "Unit", services),
        (
            "VICTORIA-METRICS / VMAUTH VERIFICATION",
            "Check",
            victoriametrics_verification_rows(ports),
        ),
        (
            "ALERTMANAGER VERIFICATION",
            "Check",
            alertmanager_verification_rows(node, ports),
        ),
        ("KEEPALIVED VERIFICATION", "Check", keepalived_verification_rows(node)),
        ("FILE STATE", "File", [file_state_result(path) for path in managed]),
        ("FILE CONTENTS", "File", [file_content_result(path) for path in managed]),
    ]
    if expected is None:
        comparison = [
            CheckResult(
                "Inventory comparison",
                "INFO",
                "skipped; pass a valid --yaml (see LOCAL INPUT FILES) to compare "
                "every file with the render of the inventory",
            )
        ]
    else:
        comparison = [
            render_comparison_result(path, expected[path])
            for path in managed
            if path in expected
        ]
    reports.append(("INVENTORY RENDER COMPARISON", "File", comparison))
    return reports


def status_text(status: str) -> Any:
    """Return a color-coded Rich status label."""

    styles = {
        "OK": "bold green",
        "FAIL": "bold red",
        "WARN": "bold yellow",
        "INFO": "cyan",
        "PLAN": "bold magenta",
        "ERROR": "bold red",
    }
    return Text(status, style=styles.get(status, "white"))


def comparison_table(row: CheckResult) -> Any:
    """Render actual and expected values as a color-coded nested table."""

    table = Table(box=rich_box.ROUNDED, show_header=True, padding=(0, 1))
    table.add_column("Actual", overflow="fold")
    table.add_column("Expected", overflow="fold")
    actual_styles = {"OK": "bold green", "WARN": "bold yellow", "FAIL": "bold red"}
    table.add_row(
        Text(row.actual or "unset", style=actual_styles.get(row.status, "white")),
        Text(row.expected or "-", style="bold cyan"),
    )
    return table


def render_section(
    console: Any, title: str, rows: Sequence[CheckResult], name_column: str = "Check"
) -> None:
    """Render one rounded Rich table."""

    table = Table(
        title=title,
        title_justify="left",
        box=rich_box.ROUNDED,
        show_lines=True,
    )
    table.add_column(name_column, style="bold cyan", overflow="fold", ratio=1)
    table.add_column("Status", justify="center", no_wrap=True, width=8)
    table.add_column("Output", overflow="fold", ratio=3)
    for row in rows:
        # Text() (not str) so file content such as ['alertname'] is never read
        # as Rich markup.
        if row.expected is not None:
            output = comparison_table(row)
            if row.output:  # e.g. the BACKUP-node stop command under the table
                output = Group(output, Text(row.output))
        else:
            output = Text(row.output or "-")
        table.add_row(row.name, status_text(row.status), output)
    console.print(table)
    console.print()


def render_report_metadata(
    console: Any, title: str, host_name: str, generated_at: dt.datetime
) -> None:
    """Render host and generation time in a consistent top-level table."""

    table = Table(
        title=title,
        title_justify="left",
        box=rich_box.ROUNDED,
        show_header=True,
    )
    table.add_column("Host Name", style="bold cyan", ratio=1)
    table.add_column("Report Time", style="bold", ratio=1)
    table.add_row(host_name, generated_at.strftime("%Y-%m-%d %H:%M:%S %Z"))
    console.print(table)
    console.print()


def run_reports(arguments: argparse.Namespace) -> int:
    """Run --start/--stop, then --status and/or --check.

    Returns 1 when any row is FAIL or ERROR.
    """

    start = getattr(arguments, "start", False)
    stop = getattr(arguments, "stop", False)
    ensure_python_dependencies()
    if start or stop:
        ensure_root()
        if start:
            validate_templates_deployed()
    expected: dict[Path, str] | None = None
    input_rows: list[CheckResult] | None = None
    if arguments.check:
        input_rows, expected = local_input_report(arguments.yaml)

    console = Console()
    render_report_metadata(
        console,
        "victoriametrics-ha",
        socket.gethostname(),
        dt.datetime.now().astimezone(),
    )
    failed = False
    if start or stop:
        title = "START SERVICES" if start else "STOP SERVICES"
        rows = start_services() if start else stop_services()
        render_section(console, title, rows, "Step" if start else "Unit")
        failed = any(row.status in FAILING_STATUSES for row in rows)

    sections: list[tuple[str, str, list[CheckResult]]] = []
    if arguments.status or arguments.check:
        node = collect_node_state()  # collected after start/stop so it is current
        if arguments.status:
            sections.extend(status_reports(node))
        if arguments.check:
            sections.extend(check_reports(node, expected, input_rows))
    for title, name_column, rows in sections:
        render_section(console, title, rows, name_column)
        failed = failed or any(row.status in FAILING_STATUSES for row in rows)
    return 1 if failed else 0


def run_update(arguments: argparse.Namespace) -> int:
    """Run --update and print the change and the resulting file/service/port state.

    Returns 1 when any row is FAIL or ERROR.
    """

    dry_run = getattr(arguments, "dry_run", False)
    scope = (
        UPDATE_SCOPE_TARGETS
        if getattr(arguments, "targets", False)
        else UPDATE_SCOPE_HOSTS
    )
    ensure_python_dependencies(install_missing=not dry_run)
    outcome = update(arguments.yaml, dry_run=dry_run, scope=scope)
    console = Console()
    render_report_metadata(
        console,
        f"victoriametrics-ha update --{scope} preview"
        if dry_run
        else f"victoriametrics-ha update --{scope}",
        socket.gethostname(),
        dt.datetime.now().astimezone(),
    )
    sections: list[tuple[str, str, list[CheckResult]]] = [
        ("UPDATE PREVIEW" if dry_run else "UPDATE", "Step", outcome.steps)
    ]
    if outcome.file_rows:
        sections.append(("PLANNED FILE CHANGES" if dry_run else "UPDATED FILES", "File", outcome.file_rows))
    if outcome.service_rows:
        sections.append(("PLANNED SERVICE ACTIONS" if dry_run else "SERVICE RELOAD / RESTART", "Unit", outcome.service_rows))
    if outcome.expected is not None and not dry_run:
        # Collected after the reloads so the reports show the post-change state.
        node = collect_node_state()
        managed = [*RESOURCE_FILES.values(), *JINJA_FILES.values()]
        sections.extend(status_reports(node))
        sections.append(
            ("SERVICES", "Unit", [
                keepalived_service_result(node),
                *(component_service_result(c, node.role) for c in COMPONENTS),
            ])
        )
        sections.append(("FILE STATE", "File", [file_state_result(p) for p in managed]))
        sections.append(
            (
                "INVENTORY RENDER COMPARISON",
                "File",
                [
                    render_comparison_result(path, outcome.expected[path])
                    for path in managed
                    if path in outcome.expected
                ],
            )
        )
    failed = False
    for title, name_column, rows in sections:
        render_section(console, title, rows, name_column)
        failed = failed or any(row.status in FAILING_STATUSES for row in rows)
    return 1 if failed else 0


def validate_templates_deployed() -> None:
    """Fail before --start if the installer has not deployed the unit files."""

    missing = [
        str(path)
        for path in (
            Path("/etc/systemd/system/victoria-metrics.service"),
            Path("/etc/systemd/system/vmauth.service"),
            Path("/etc/systemd/system/vmagent.service"),
            Path("/etc/systemd/system/vmalert.service"),
            Path("/etc/systemd/system/alertmanager.service"),
            KEEPALIVED_CONF,
        )
        if not path.is_file()
    ]
    if missing:
        raise InstallerError(
            "cannot start: run the installer first; missing " + ", ".join(missing)
        )


def render_install_summary(steps: Sequence[CheckResult]) -> None:
    """Print the installation steps in the shared report style."""

    console = Console()
    render_report_metadata(
        console,
        "victoriametrics-ha install",
        socket.gethostname(),
        dt.datetime.now().astimezone(),
    )
    render_section(console, "INSTALLATION", steps, "Step")


def render_install_preview(
    steps: Sequence[CheckResult], files: Sequence[CheckResult]
) -> None:
    """Print a non-mutating installation plan."""

    console = Console()
    render_report_metadata(
        console,
        "victoriametrics-ha installation preview",
        socket.gethostname(),
        dt.datetime.now().astimezone(),
    )
    render_section(console, "INSTALLATION PREVIEW", steps, "Step")
    render_section(console, "PLANNED FILE CHANGES", files, "File")


# One description per flag, shared by --help and the post-install flag summary.
FLAG_HELP = {
    "--install": "Install and configure this node from --yaml (the only input needed; "
    "component versions are pinned in the script).",
    "--dry-run": "With --yaml: validate and report the planned installation (or "
    "--update) changes without modifying the host.",
    "--start": "Enable and start victoria-metrics, vmauth, alertmanager and "
    "keepalived (vmagent/vmalert are verified; keepalived starts them on the VIP "
    "holder), then report.",
    "--stop": "Stop keepalived, alertmanager, vmalert, vmagent, vmauth and "
    "victoria-metrics (units are not disabled), then report.",
    "--status": "Report keepalived role/VIP/priority/peers, listening ports of "
    "victoria-metrics, vmauth, vmagent, vmalert, alertmanager and grafana, and the "
    "vmui/Grafana portal links.",
    "--check": "Report the local YAML and templates, service state, functional "
    "verification, file mode/ownership and file contents; with --yaml also compare "
    "every file with the inventory render.",
    "--update": "With --yaml and --hosts or --targets: apply the changes of that yaml "
    "section compared with the inventory stored in ~/.config/vm-installer, re-render "
    "the affected files, reload/restart the affected services and report. Without "
    "either flag it behaves as --hosts. Add --dry-run to preview.",
    "--hosts": "With --update: look only at vm_host_ip (ip and ha_prio), update the "
    "keepalived, vmauth, vmagent, vmalert, alertmanager and scrape files and "
    "reload/restart the services that use them.",
    "--targets": "With --update: look only at hypervisor_nodes, update "
    "node-exporter.json and libvirt-exporter.json and reload vmagent so new "
    "hypervisors are scraped.",
}
FOLLOW_UP_FLAGS = (
    "--dry-run",
    "--start",
    "--status",
    "--check",
    "--stop",
    "--update",
    "--hosts",
    "--targets",
)


def format_examples(yaml_path: Path | None) -> str:
    """Return ready-to-run example commands."""

    yaml_text = str(yaml_path) if yaml_path is not None else "<INVENTORY_YAML>"
    return "\n".join(
        [
            "Examples (run as root on each node):",
            f"  ./install-VictoriaMetrics.py --install --yaml {yaml_text}",
            f"  ./install-VictoriaMetrics.py --install --dry-run --yaml {yaml_text}",
            "  ./install-VictoriaMetrics.py --start --status",
            f"  ./install-VictoriaMetrics.py --check --yaml {yaml_text}",
            f"  ./install-VictoriaMetrics.py --update --hosts --dry-run --yaml {yaml_text}",
            f"  ./install-VictoriaMetrics.py --update --targets --yaml {yaml_text}",
        ]
    )


def format_flag_help(yaml_path: Path | None) -> str:
    """Return the flags that work with --yaml, then example commands."""

    lines = ["Additional flags available with --yaml:"]
    for flag in FOLLOW_UP_FLAGS:
        lines.append(
            textwrap.fill(
                FLAG_HELP[flag],
                width=88,
                initial_indent=f"  {flag:<10} ",
                subsequent_indent=" " * 13,
            )
        )
    lines.extend(["", format_examples(yaml_path)])
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    """Build the command-line parser."""

    parser = argparse.ArgumentParser(
        description="Install and configure a VictoriaMetrics HA node",
        epilog=format_examples(None),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--yaml", type=Path, help="VictoriaMetrics inventory YAML file")
    parser.add_argument("--install", action="store_true", help=FLAG_HELP["--install"])
    for flag in (
        "--status",
        "--check",
        "--start",
        "--stop",
        "--update",
        "--dry-run",
        "--hosts",
        "--targets",
    ):
        parser.add_argument(flag, action="store_true", help=FLAG_HELP[flag])
    for flag_name in RESERVED_FLAGS:
        parser.add_argument(
            f"--{flag_name}",
            action="store_true",
            help="Reserved for a later iteration",
        )
    return parser


def main() -> int:
    """CLI entry point."""

    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")
    arguments = build_parser().parse_args()
    reserved = [name for name in RESERVED_FLAGS if getattr(arguments, name)]
    if reserved:
        LOGGER.error(
            "flag(s) not implemented in this iteration: %s",
            ", ".join(f"--{name}" for name in reserved),
        )
        return 2
    if arguments.start and arguments.stop:
        LOGGER.error("--start and --stop cannot be used together")
        return 2
    if arguments.dry_run and arguments.yaml is None:
        LOGGER.error("--dry-run requires --yaml")
        return 2
    if arguments.dry_run and (
        arguments.status or arguments.check or arguments.start or arguments.stop
    ):
        LOGGER.error(
            "--dry-run cannot be combined with --status, --check, --start or --stop"
        )
        return 2
    if (arguments.hosts or arguments.targets) and not arguments.update:
        LOGGER.error("--hosts and --targets can only be used with --update")
        return 2
    if arguments.hosts and arguments.targets:
        LOGGER.error("--hosts and --targets cannot be used together; run them one at a time")
        return 2
    if arguments.install:
        if (
            arguments.update
            or arguments.status
            or arguments.check
            or arguments.start
            or arguments.stop
        ):
            LOGGER.error(
                "--install cannot be combined with --update, --status, --check, "
                "--start or --stop"
            )
            return 2
        if arguments.yaml is None:
            LOGGER.error("--yaml is required with --install")
            return 2
    if arguments.update:
        if arguments.status or arguments.check or arguments.start or arguments.stop:
            LOGGER.error(
                "--update cannot be combined with --status, --check, --start or --stop"
            )
            return 2
        if arguments.yaml is None:
            LOGGER.error("--yaml is required with --update")
            return 2
        try:
            return run_update(arguments)
        except InstallerError as error:
            LOGGER.error("%s", error)
            return 1
    if arguments.status or arguments.check or arguments.start or arguments.stop:
        try:
            return run_reports(arguments)
        except InstallerError as error:
            LOGGER.error("%s", error)
            return 1
    if not (arguments.install or arguments.dry_run):
        # --yaml alone no longer installs: the action must be explicit.
        if arguments.yaml is None:
            LOGGER.error("nothing to do; use --install --yaml <file>")
        else:
            LOGGER.error("--yaml alone does not install; add --install to proceed")
        print(format_flag_help(arguments.yaml), file=sys.stderr)
        return 2
    if arguments.dry_run:
        try:
            steps, files = preview_install(arguments.yaml)
        except InstallerError as error:
            LOGGER.error("%s", error)
            return 1
        render_install_preview(steps, files)
        print(format_flag_help(arguments.yaml))
        return 0
    try:
        steps = install(arguments.yaml)
    except InstallerError as error:
        LOGGER.error("%s", error)
        return 1
    render_install_summary(steps)
    print(format_flag_help(arguments.yaml))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
