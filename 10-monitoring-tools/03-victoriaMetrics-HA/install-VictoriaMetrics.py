#!/usr/bin/env python3
"""Install and configure a VictoriaMetrics HA node from YAML inventory."""

from __future__ import annotations

import argparse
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
import subprocess
import sys
import tempfile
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
VM_VERSION_RE = re.compile(r"^v\d+\.\d+\.\d+[A-Za-z0-9._-]*$")
ALERTMANAGER_VERSION_RE = re.compile(r"^v?(\d+\.\d+\.\d+[A-Za-z0-9._-]*)$")
CLUSTER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
SUPPORTED_OS_IDS = {"ubuntu", "debian"}
CURL_OPTIONS = ("-fsSL", "--retry", "3", "--connect-timeout", "15")
RESERVED_FLAGS = (
    "start",
    "stop",
    "status",
    "check",
    "sync",
    "update",
    "info",
)

# Loaded by ensure_python_dependencies() after preflight validation.
yaml: Any = None
Environment: Any = None
StrictUndefined: Any = None
TemplateError: Any = None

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


def load_configuration(yaml_path: Path) -> Configuration:
    """Load and fully validate the YAML inventory before making host changes."""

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

    # Equal VRRP priorities make master election ambiguous and cause flapping.
    priorities = [host.ha_prio for host in hosts]
    if len(set(priorities)) != len(priorities):
        raise InstallerError("vm_host_ip ha_prio values must be unique")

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

    all_ips = [keepalived_ip.ip]
    all_ips.extend(host.ip for host in hosts)
    all_ips.extend(ip for cluster_ips in clusters.values() for ip in cluster_ips)
    duplicates = sorted(ip for ip, count in Counter(all_ips).items() if count > 1)
    if duplicates:
        raise InstallerError(f"duplicate IP address found: {', '.join(duplicates)}")

    return Configuration(keepalived_ip, tuple(hosts), clusters)


def validate_templates() -> None:
    """Fail before mutation if a required template or resource is absent."""

    if not TEMPLATES_DIR.is_dir():
        raise InstallerError(f"templates directory was not found: {TEMPLATES_DIR}")
    required_files = [*RESOURCE_FILES, *JINJA_FILES]
    missing = [str(path) for path in required_files if not path.is_file()]
    if missing:
        raise InstallerError(f"required template file(s) not found: {', '.join(missing)}")


def interface_ipv4_addresses(interface_name: str) -> tuple[str, ...]:
    """Validate an interface and return its configured IPv4 addresses."""

    try:
        result = run_command(["ip", "-j", "link", "show", "dev", interface_name])
    except InstallerError as error:
        raise InstallerError(
            f"HA interface '{interface_name}' does not exist; "
            "provide a valid interface with --ha-iface"
        ) from error
    try:
        links = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise InstallerError(
            f"could not parse link information for HA interface '{interface_name}'"
        ) from error
    if not links:
        raise InstallerError(
            f"HA interface '{interface_name}' does not exist; "
            "provide a valid interface with --ha-iface"
        )

    result = run_command(
        ["ip", "-j", "-4", "address", "show", "dev", interface_name]
    )
    try:
        links = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise InstallerError(
            f"could not parse IPv4 addresses for HA interface '{interface_name}'"
        ) from error
    addresses: list[str] = []
    for link in links:
        for address in link.get("addr_info", []):
            if address.get("family") == "inet" and address.get("local"):
                addresses.append(str(address["local"]))
    if not addresses:
        raise InstallerError(
            f"HA interface '{interface_name}' has no configured IPv4 address"
        )
    return tuple(addresses)


def identify_current_host(
    configuration: Configuration, interface_name: str
) -> HostEntry:
    """Find the single inventory host IP configured on the HA interface."""

    local_addresses = interface_ipv4_addresses(interface_name)
    matches = [host for host in configuration.vm_host_ip if host.ip in local_addresses]
    if not matches:
        raise InstallerError(
            f"none of the vm_host_ip addresses is configured on HA interface "
            f"'{interface_name}'; configured IPv4 address(es): "
            + ", ".join(local_addresses)
        )
    if len(matches) > 1:
        raise InstallerError(
            f"multiple vm_host_ip addresses are configured on HA interface "
            f"'{interface_name}': "
            + ", ".join(host.ip for host in matches)
        )
    return matches[0]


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


def ensure_python_dependencies() -> None:
    """Install and import the YAML and Jinja libraries required at runtime."""

    global Environment, StrictUndefined, TemplateError, yaml

    try:
        import yaml as yaml_module
        from jinja2 import Environment as jinja_environment
        from jinja2 import StrictUndefined as strict_undefined
        from jinja2 import TemplateError as template_error
    except ImportError:
        run_command(["apt-get", "update"])
        run_command(
            ["apt-get", "install", "-y", "python3-yaml", "python3-jinja2"]
        )
        try:
            import yaml as yaml_module
            from jinja2 import Environment as jinja_environment
            from jinja2 import StrictUndefined as strict_undefined
            from jinja2 import TemplateError as template_error
        except ImportError as error:
            raise InstallerError(
                "python3-yaml and python3-jinja2 were installed but cannot be "
                f"imported by {sys.executable}; run this script with /usr/bin/python3"
            ) from error

    yaml = yaml_module
    Environment = jinja_environment
    StrictUndefined = strict_undefined
    TemplateError = template_error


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
    run_command(["apt-get", "install", "-y", "grafana"])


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

    match = ALERTMANAGER_VERSION_RE.match(version)
    if match is None:
        raise InstallerError(f"invalid Alertmanager version: {version}")
    number = match.group(1)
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


def deploy_configuration(
    configuration: Configuration, local_host: HostEntry, ha_interface: str
) -> None:
    """Copy static resources and render all Jinja configuration files."""

    for source, destination in RESOURCE_FILES.items():
        mode = 0o755 if destination.name == "vm-active-role.sh" else 0o644
        # Alertmanager config carries receiver URLs: readable by its service only.
        if destination.name == "alertmanager.yml":
            mode, group = 0o640, "alertmanager"
        else:
            group = "root" if destination.name == "vm-active-role.sh" else None
        atomic_write(destination, source.read_text(encoding="utf-8"), mode, group)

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
    for source, destination in JINJA_FILES.items():
        try:
            template = environment.from_string(source.read_text(encoding="utf-8"))
            rendered = template.render(**context)
        except (OSError, UnicodeError, TemplateError) as error:
            raise InstallerError(f"failed to render {source}: {error}") from error
        # vmauth.yml may hold credentials: readable by its service only.
        if destination.name == "vmauth.yml":
            atomic_write(destination, rendered, 0o640, "victoriametrics")
        else:
            atomic_write(destination, rendered)

    run_command(["systemctl", "daemon-reload"])


def resolve_vm_version(cli_value: str | None) -> str:
    """Return the VictoriaMetrics release tag from --vm-version or VM_VERSION."""

    version = (cli_value or os.environ.get("VM_VERSION", "")).strip()
    if not version:
        raise InstallerError(
            "VictoriaMetrics version is not set; pass --vm-version or export "
            "VM_VERSION with the release tag"
        )
    if not VM_VERSION_RE.match(version):
        raise InstallerError(
            f"invalid VictoriaMetrics version '{version}'; expected a release tag "
            "such as vX.Y.Z"
        )
    return version


def resolve_alertmanager_version(cli_value: str | None) -> str | None:
    """Return the Alertmanager version to install, or None if a binary exists."""

    version = (cli_value or os.environ.get("ALERTMANAGER_VERSION", "")).strip()
    if version:
        if not ALERTMANAGER_VERSION_RE.match(version):
            raise InstallerError(f"invalid Alertmanager version '{version}'")
        return version
    if ALERTMANAGER_BINARY.is_file():
        LOGGER.info("Using existing %s", ALERTMANAGER_BINARY)
        return None
    raise InstallerError(
        f"{ALERTMANAGER_BINARY} is not installed; pass --alertmanager-version or "
        "export ALERTMANAGER_VERSION so it can be installed"
    )


def install(
    yaml_path: Path,
    ha_interface: str,
    vm_version: str | None = None,
    alertmanager_version: str | None = None,
) -> None:
    """Perform the validated installation workflow."""

    validate_yaml_path(yaml_path)
    validate_templates()
    ensure_root()
    ensure_supported_platform()
    ensure_python_dependencies()
    configuration = load_configuration(yaml_path)
    host = identify_current_host(configuration, ha_interface)
    version = resolve_vm_version(vm_version)
    alertmanager = resolve_alertmanager_version(alertmanager_version)
    LOGGER.info("Current VM host IP %s is on HA interface %s", host.ip, ha_interface)
    install_packages()
    create_directories()
    install_victoriametrics_binaries(version)
    if alertmanager is not None:
        install_alertmanager_binary(alertmanager)
    deploy_configuration(configuration, host, ha_interface)
    LOGGER.info("VictoriaMetrics configuration installed successfully")


def build_parser() -> argparse.ArgumentParser:
    """Build the command-line parser."""

    parser = argparse.ArgumentParser(
        description="Install and configure a VictoriaMetrics HA node"
    )
    parser.add_argument("--yaml", type=Path, help="VictoriaMetrics inventory YAML file")
    parser.add_argument(
        "--ha-iface",
        help="Interface that carries the VictoriaMetrics HA unicast address",
    )
    parser.add_argument(
        "--vm-version",
        help="VictoriaMetrics release tag (default: $VM_VERSION)",
    )
    parser.add_argument(
        "--alertmanager-version",
        help="Alertmanager version to install (default: $ALERTMANAGER_VERSION; "
        "optional when /usr/local/bin/alertmanager already exists)",
    )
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
    if arguments.yaml is None:
        LOGGER.error("--yaml is required for installation")
        return 2
    if not arguments.ha_iface:
        LOGGER.error("--ha-iface is required for installation")
        return 2
    try:
        install(
            arguments.yaml,
            arguments.ha_iface,
            arguments.vm_version,
            arguments.alertmanager_version,
        )
    except InstallerError as error:
        LOGGER.error("%s", error)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
