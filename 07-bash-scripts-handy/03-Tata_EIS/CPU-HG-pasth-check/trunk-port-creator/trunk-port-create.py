#!/usr/bin/env python3
"""Create VLAN provider networks, sub-ports and Neutron trunks via the openstack CLI.

Flow (one pass, mutating steps only after all read-only checks pass):
  1. Look up existing VLAN networks for every requested VLAN ID (any name).
  2. Resolve --parent-network (name or UUID).
  3. Create the parent port (no IP, no security group, port security disabled).
  4. Per VLAN: create the provider network if absent, create one sub-port using the
     parent port's MAC, then create one trunk binding parent port + sub-port.
     Names: <parent-net>-parent-port-<ID>, vlan-subport-<ID>, trunk-port-<ID>,
     where <ID> is the parent port's 4-digit number.

--provider-physical <label> restricts the existing-VLAN lookup to that physical
network and is used for new VLAN networks (default: the parent network's label).
--trunk-port <name|UUID> is a separate read-only mode: it prints the VLAN IDs,
sub-port names and network names bound to an existing trunk.
--list-trunk is another read-only mode: it lists every trunk with its UUID and status.

--dry-run runs only the read-only lookups and prints the planned openstack commands.

Output style (rounded Rich tables, status colours) mirrors hostinfo_check.py.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Sequence

try:
    from rich import box
    from rich.console import Console
    from rich.table import Table
    from rich.text import Text
except ImportError:
    print(
        "ERROR: the 'rich' module is required; install it with "
        "'python3 -m pip install rich'.",
        file=sys.stderr,
    )
    raise SystemExit(2)


COMMAND_TIMEOUT = 120  # openstack CLI calls can be slow on loaded control planes
VLAN_MIN, VLAN_MAX = 1, 4094
# Dry-run state, (re)set by run_workflow(): mutating CLI calls are recorded in
# PLANNED instead of being executed, and return placeholder IDs.
DRY_RUN = False
PLANNED: list[str] = []
# Either a clouds.yaml entry (OS_CLOUD) or the classic RC-file trio is accepted.
REQUIRED_OPENSTACK_ENVIRONMENT = ("OS_USERNAME", "OS_PASSWORD", "OS_AUTH_URL")


@dataclass(frozen=True)
class CommandResult:
    """Captured result from an external command."""

    args: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False


@dataclass(frozen=True)
class CheckResult:
    """One row in a report table."""

    name: str
    status: str
    output: str = ""


@dataclass
class VlanPlan:
    """State carried for one unique VLAN ID through the workflow."""

    vlan_id: int
    net_name: str
    existing: list[tuple[str, str]] = field(default_factory=list)  # (uuid, name)
    network_id: str | None = None
    subport_id: str | None = None
    failed: bool = False


@dataclass(frozen=True)
class TrunkRow:
    """One trunk from ``network trunk list``."""

    name: str
    trunk_id: str
    status: str


@dataclass(frozen=True)
class SubportRow:
    """One sub-port of an existing trunk, resolved to names for display."""

    vlan: str
    status: str
    port_name: str
    port_uuid: str
    network_name: str
    network_uuid: str


# ---------------------------------------------------------------- helpers
def run_command(
    args: Sequence[str], *, timeout: int = COMMAND_TIMEOUT
) -> CommandResult:
    """Run an external command without invoking a shell."""

    command = tuple(str(arg) for arg in args)
    try:
        completed = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError:
        return CommandResult(command, 127, "", f"command not found: {command[0]}")
    except subprocess.TimeoutExpired as error:
        stdout = error.stdout or ""
        stderr = error.stderr or ""
        if isinstance(stdout, bytes):
            stdout = stdout.decode(errors="replace")
        if isinstance(stderr, bytes):
            stderr = stderr.decode(errors="replace")
        return CommandResult(command, 124, stdout, stderr, timed_out=True)
    return CommandResult(
        command,
        completed.returncode,
        completed.stdout.strip(),
        completed.stderr.strip(),
    )


def result(name: str, status: str, output: str = "") -> CheckResult:
    return CheckResult(name=name, status=status, output=output)


def command_error(res: CommandResult) -> str:
    """Compact failure text for a report row."""

    if res.timed_out:
        return f"timed out after {COMMAND_TIMEOUT}s: {' '.join(res.args)}"
    detail = res.stderr or res.stdout or "no output"
    return f"rc={res.returncode}: {detail}"


def openstack_json(
    args: Sequence[str],
    *,
    mutating: bool = False,
    placeholder: dict | None = None,
) -> tuple[object | None, str | None]:
    """Run ``openstack <args> -f json``; return (parsed JSON, error text).

    In dry-run mode a ``mutating`` call is only recorded in PLANNED and the
    ``placeholder`` payload is returned; read-only calls always execute.
    """

    if mutating and DRY_RUN:
        PLANNED.append(shlex.join(["openstack", *args, "-f", "json"]))
        return dict(placeholder or {}), None
    res = run_command(["openstack", *args, "-f", "json"])
    if res.returncode != 0:
        return None, command_error(res)
    try:
        return json.loads(res.stdout), None
    except json.JSONDecodeError as error:
        return None, f"invalid JSON from openstack CLI: {error}"


def field_value(record: object, key: str) -> str | None:
    """Case-insensitive field lookup (list output uses 'ID', show uses 'id')."""

    if not isinstance(record, dict):
        return None
    for name, value in record.items():
        if str(name).lower() == key.lower() and value not in (None, ""):
            return str(value)
    return None


def unique_suffix(used: set[str]) -> str:
    """Return a 4-digit suffix not yet used in this run."""

    while True:
        suffix = f"{secrets.randbelow(9000) + 1000}"
        if suffix not in used:
            used.add(suffix)
            return suffix


# --------------------------------------------------------- input parsing
def split_csv(value: str) -> list[str]:
    """Split a comma-separated value; a single value yields a one-item list."""

    return [item.strip() for item in value.split(",") if item.strip()]


def parse_vlan_ids(value: str) -> list[int]:
    """Parse and range-check comma-separated VLAN IDs."""

    items = split_csv(value)
    if not items:
        raise argparse.ArgumentTypeError("at least one VLAN ID is required")
    vlans: list[int] = []
    for item in items:
        if not item.isdigit():
            raise argparse.ArgumentTypeError(f"'{item}' is not a numeric VLAN ID")
        vlan = int(item)
        if not VLAN_MIN <= vlan <= VLAN_MAX:
            raise argparse.ArgumentTypeError(
                f"VLAN ID {vlan} is outside {VLAN_MIN}-{VLAN_MAX}"
            )
        vlans.append(vlan)
    duplicates = sorted({v for v in vlans if vlans.count(v) > 1})
    if duplicates:
        raise argparse.ArgumentTypeError(
            f"duplicate VLAN ID(s): {', '.join(map(str, duplicates))}"
        )
    return vlans


def parse_net_names(value: str) -> list[str]:
    names = split_csv(value)
    if not names:
        raise argparse.ArgumentTypeError("at least one network name is required")
    return names


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Create VLAN provider networks, sub-ports and trunks with the "
            "openstack CLI. Source your OpenStack RC file (or set OS_CLOUD) first."
        )
    )
    parser.add_argument(
        "--vlans",
        type=parse_vlan_ids,
        help="comma-separated VLAN IDs, e.g. 100,200 (a single value is fine)",
    )
    parser.add_argument(
        "--net-names",
        type=parse_net_names,
        help="comma-separated network names, positionally matched to --vlans",
    )
    parser.add_argument(
        "--parent-network",
        help=(
            "name or UUID of an existing provider network; holds the trunk parent "
            "port and supplies the physical network for new VLAN networks"
        ),
    )
    parser.add_argument(
        "--provider-physical",
        help=(
            "optional provider:physical_network label: restricts the existing "
            "VLAN lookup to it and is used when creating new VLAN networks "
            "(default: lookup on any physical network, create on the parent "
            "network's physical network)"
        ),
    )
    read_only = parser.add_mutually_exclusive_group()
    read_only.add_argument(
        "--trunk-port",
        help=(
            "name or UUID of an existing trunk; read-only: prints its VLAN IDs, "
            "sub-port names and network names (cannot be combined with the "
            "create options)"
        ),
    )
    read_only.add_argument(
        "--list-trunk",
        action="store_true",
        help=(
            "read-only: list every trunk with its UUID and status (cannot be "
            "combined with the create options)"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "run only the read-only lookups and show what would be created, "
            "including the exact openstack commands; nothing is changed"
        ),
    )
    return parser


def validate_arguments(
    parser: argparse.ArgumentParser, arguments: argparse.Namespace
) -> None:
    create_options = {
        "--vlans": arguments.vlans,
        "--net-names": arguments.net_names,
        "--parent-network": arguments.parent_network,
        "--provider-physical": arguments.provider_physical,
    }
    if arguments.trunk_port or arguments.list_trunk:
        mode_flag = "--trunk-port" if arguments.trunk_port else "--list-trunk"
        conflicts = [flag for flag, value in create_options.items() if value]
        if arguments.dry_run:
            conflicts.append("--dry-run")
        if conflicts:
            parser.error(
                f"{mode_flag} is a read-only lookup and cannot be combined "
                f"with {', '.join(conflicts)}"
            )
        return
    missing = [
        flag
        for flag in ("--vlans", "--net-names", "--parent-network")
        if not create_options[flag]
    ]
    if missing:
        parser.error(f"the following arguments are required: {', '.join(missing)}")
    if len(arguments.vlans) != len(arguments.net_names):
        parser.error(
            f"--vlans has {len(arguments.vlans)} value(s) but --net-names has "
            f"{len(arguments.net_names)}; they must match one-to-one"
        )


# ------------------------------------------------------------ preflight
def preflight() -> list[CheckResult]:
    """Check the openstack CLI exists and credentials are exported."""

    rows: list[CheckResult] = []
    path = shutil.which("openstack")
    if path is None:
        rows.append(result("openstack CLI", "FAIL", "'openstack' not found in PATH"))
    else:
        rows.append(result("openstack CLI", "OK", path))
    missing = [v for v in REQUIRED_OPENSTACK_ENVIRONMENT if not os.environ.get(v)]
    if os.environ.get("OS_CLOUD"):
        rows.append(result("Credentials", "OK", "OS_CLOUD is set"))
    elif missing:
        rows.append(
            result(
                "Credentials",
                "FAIL",
                f"{', '.join(missing)} not set; export the OpenStack RC file "
                "or set OS_CLOUD",
            )
        )
    else:
        rows.append(result("Credentials", "OK", "OpenStack RC variables are set"))
    return rows


# ---------------------------------------------------------- OpenStack ops
def find_vlan_networks(
    vlan_id: int, physical_network: str | None = None
) -> tuple[list[tuple[str, str]], str | None]:
    """Return (uuid, name) of every VLAN network using ``vlan_id``, any name.

    When ``physical_network`` is given only networks on that label match.
    """

    command = [
        "network", "list",
        "--provider-network-type", "vlan",
        "--provider-segment", str(vlan_id),
    ]
    if physical_network:
        command += ["--provider-physical-network", physical_network]
    payload, error = openstack_json(command + ["-c", "ID", "-c", "Name"])
    if error is not None:
        return [], error
    if not isinstance(payload, list):
        return [], "unexpected network list output (expected a JSON array)"
    matches = []
    for record in payload:
        uuid = field_value(record, "id")
        if uuid:
            matches.append((uuid, field_value(record, "name") or "<unnamed>"))
    return matches, None


def resolve_provider_network(
    name_or_uuid: str,
) -> tuple[tuple[str, str, str] | None, str | None]:
    """Resolve a provider network by name or UUID.

    Returns ((uuid, name, physical_network), error). A network without a
    provider:physical_network (e.g. a tenant VXLAN network) is not a provider
    network and is treated as not found.
    """

    payload, error = openstack_json(["network", "show", name_or_uuid])
    if error is not None:
        return None, error
    uuid = field_value(payload, "id")
    physnet = field_value(payload, "provider:physical_network")
    if not uuid or not physnet:
        return None, "network exists but is not a provider network"
    return (uuid, field_value(payload, "name") or name_or_uuid, physnet), None


def create_bare_port(
    network: str, name: str, mac_address: str | None = None
) -> tuple[dict | None, str | None]:
    """Create a port with no IP, no security group and port security disabled."""

    command = ["port", "create", "--network", network]
    if mac_address:
        command += ["--mac-address", mac_address]
    command += [
        "--no-fixed-ip",
        "--no-security-group",
        "--disable-port-security",
        name,
    ]
    payload, error = openstack_json(
        command,
        mutating=True,
        placeholder={
            "id": f"<uuid:{name}>",
            "mac_address": mac_address or "<PARENT_PORT_MAC>",
        },
    )
    if error is not None:
        return None, error
    if not isinstance(payload, dict) or not field_value(payload, "id"):
        return None, "port create returned no id"
    return payload, None


def create_vlan_network(
    name: str, vlan_id: int, physical_network: str
) -> tuple[str | None, str | None]:
    payload, error = openstack_json(
        [
            "network", "create",
            "--provider-network-type", "vlan",
            "--provider-physical-network", physical_network,
            "--provider-segment", str(vlan_id),
            name,
        ],
        mutating=True,
        placeholder={"id": f"<uuid:{name}>"},
    )
    if error is not None:
        return None, error
    uuid = field_value(payload, "id")
    return (uuid, None) if uuid else (None, "network create returned no id")


def create_trunk(
    name: str, parent_port: str, subport: str, vlan_id: int
) -> tuple[str | None, str | None]:
    payload, error = openstack_json(
        [
            "network", "trunk", "create",
            "--parent-port", parent_port,
            "--subport",
            f"port={subport},segmentation-type=vlan,segmentation-id={vlan_id}",
            name,
        ],
        mutating=True,
        placeholder={"id": f"<uuid:{name}>"},
    )
    if error is not None:
        return None, error
    uuid = field_value(payload, "id")
    return (uuid, None) if uuid else (None, "trunk create returned no id")


# --------------------------------------------------------------- workflow
def discover_vlans(
    plans: list[VlanPlan], physical_network: str | None = None
) -> list[CheckResult]:
    """Step 1: record existing networks per VLAN; one row per VLAN lookup error."""

    errors: list[CheckResult] = []
    for plan in plans:
        matches, error = find_vlan_networks(plan.vlan_id, physical_network)
        if error is not None:
            plan.failed = True
            errors.append(result(f"VLAN {plan.vlan_id}", "FAIL", f"lookup failed: {error}"))
            continue
        plan.existing = matches
    return errors


def run_workflow(
    arguments: argparse.Namespace,
) -> tuple[list[tuple[str, list[CheckResult]]], bool]:
    """Execute the full flow; return (report sections, fatal?)."""

    global DRY_RUN
    DRY_RUN = bool(getattr(arguments, "dry_run", False))
    PLANNED.clear()
    ok = "INFO" if DRY_RUN else "OK"  # dry-run rows are cyan, not green

    def planned(output: str) -> str:
        """Prefix a row with the command it would run (dry-run only)."""
        if not DRY_RUN:
            return output
        return f"DRY-RUN, would run:\n{PLANNED[-1]}\n\n{output}"

    reports: list[tuple[str, list[CheckResult]]] = []
    plans = [VlanPlan(v, n) for v, n in zip(arguments.vlans, arguments.net_names)]
    used_suffixes: set[str] = set()

    # 1. Read-only discovery of existing VLAN networks.
    lookup_errors = discover_vlans(plans, arguments.provider_physical)

    # 2. Resolve the parent provider network (read-only).
    parent, error = resolve_provider_network(arguments.parent_network)
    parent_rows: list[CheckResult] = []
    if parent is None:
        parent_rows.append(
            result(
                arguments.parent_network,
                "FAIL",
                f"no provider network found for the given name/UUID ({error})",
            )
        )
        reports.append(("PARENT NETWORK", parent_rows))
        if lookup_errors:
            reports.append(("VLAN PROVIDER NETWORKS", lookup_errors))
        return reports, True
    parent_uuid, parent_name, physical_network = parent
    # Label for VLAN networks: explicit flag wins, else the parent's label.
    vlan_physical = arguments.provider_physical or physical_network
    parent_rows.append(
        result(
            parent_name,
            "OK",  # read-only lookup, genuinely done even in dry-run
            f"Network: {parent_name}\nUUID: {parent_uuid}\n"
            f"Physical network: {physical_network}",
        )
    )
    reports.append(("PARENT NETWORK", parent_rows))

    # 3. Parent port: created once, always before any sub-port or trunk.
    # The parent port's 4-digit ID is reused in every sub-port and trunk name so
    # one run's resources can be tied together.
    run_id = unique_suffix(used_suffixes)
    parent_port_name = f"{parent_name}-parent-port-{run_id}"
    parent_port, error = create_bare_port(parent_uuid, parent_port_name)
    if parent_port is None:
        reports.append(
            ("PARENT PORT", [result(parent_port_name, "FAIL", f"{error}")])
        )
        return reports, True
    parent_port_id = field_value(parent_port, "id") or ""
    parent_mac = field_value(parent_port, "mac_address")
    if not parent_mac:
        reports.append(
            (
                "PARENT PORT",
                [
                    result(
                        parent_port_name,
                        "FAIL",
                        f"port {parent_port_id} created but no MAC address "
                        "reported; sub-ports not created",
                    )
                ],
            )
        )
        return reports, True
    reports.append(
        (
            "PARENT PORT",
            [
                result(
                    parent_port_name,
                    ok,
                    planned(
                        f"UUID: {parent_port_id}\nMAC: {parent_mac}\n"
                        f"Network: {parent_name}"
                    ),
                )
            ],
        )
    )

    network_rows: list[CheckResult] = list(lookup_errors)
    port_rows: list[CheckResult] = []
    trunk_rows: list[CheckResult] = []

    # 4. Per-VLAN: network -> sub-port -> trunk. A failure skips only that VLAN.
    for plan in plans:
        label = f"VLAN {plan.vlan_id}"
        if plan.failed:
            continue  # lookup error already reported
        if plan.existing:
            plan.network_id = plan.existing[0][0]
            blocks = "\n\n".join(
                f"Network: {name}\nUUID: {uuid}" for uuid, name in plan.existing
            )
            extra = (
                "\n\nMultiple matches; using the first for the sub-port."
                if len(plan.existing) > 1
                else ""
            )
            network_rows.append(
                result(
                    label,
                    "WARN",
                    f"network already present for VLAN ID {plan.vlan_id}; "
                    f"skipping creation\n\n{blocks}{extra}",
                )
            )
        else:
            uuid, error = create_vlan_network(
                plan.net_name, plan.vlan_id, vlan_physical
            )
            if uuid is None:
                plan.failed = True
                network_rows.append(
                    result(label, "FAIL", f"network create failed: {error}")
                )
                port_rows.append(result(label, "WARN", "skipped: no network"))
                trunk_rows.append(result(label, "WARN", "skipped: no network"))
                continue
            plan.network_id = uuid
            network_rows.append(
                result(
                    label,
                    ok,
                    planned(
                        f"Network: {plan.net_name}\nUUID: {uuid}\n"
                        f"Physical network: {vlan_physical}"
                    ),
                )
            )

        subport_name = f"vlan-subport-{run_id}"
        subport, error = create_bare_port(
            str(plan.network_id), subport_name, mac_address=parent_mac
        )
        if subport is None:
            plan.failed = True
            port_rows.append(result(subport_name, "FAIL", f"{error}"))
            trunk_rows.append(result(label, "WARN", "skipped: no sub-port"))
            continue
        plan.subport_id = field_value(subport, "id")
        port_rows.append(
            result(
                subport_name,
                ok,
                planned(
                    f"UUID: {plan.subport_id}\nMAC: {parent_mac}\n"
                    f"Network UUID: {plan.network_id}"
                ),
            )
        )

        trunk_name = f"trunk-port-{run_id}"
        trunk_id, error = create_trunk(
            trunk_name, parent_port_id, str(plan.subport_id), plan.vlan_id
        )
        if trunk_id is None:
            plan.failed = True
            trunk_rows.append(result(trunk_name, "FAIL", f"{error}"))
            continue
        trunk_rows.append(
            result(
                trunk_name,
                ok,
                planned(
                    f"UUID: {trunk_id}\nParent port: {parent_port_id}\n"
                    f"Sub-port: {plan.subport_id} (vlan {plan.vlan_id})"
                ),
            )
        )

    reports.append(("VLAN PROVIDER NETWORKS", network_rows))
    reports.append(("SUB-PORTS", port_rows))
    reports.append(("TRUNKS", trunk_rows))
    return reports, any(p.failed for p in plans)


# ------------------------------------------------------ trunk lookup mode
def parse_trunk_subports(raw: object) -> list[tuple[str, str]]:
    """Return (port_id, vlan_id) pairs from ``network trunk show`` sub_ports.

    JSON output normally gives a list of dicts; older clients may give a
    pre-formatted string, so both are handled.
    """

    pairs: list[tuple[str, str]] = []
    if isinstance(raw, list):
        for item in raw:
            port_id = field_value(item, "port_id")
            vlan = field_value(item, "segmentation_id")
            if port_id:
                pairs.append((port_id, vlan or "?"))
    elif isinstance(raw, str):
        pattern = re.compile(
            r"port_id\W+([0-9A-Za-z-]+).*?segmentation_id\W+(\d+)", re.DOTALL
        )
        pairs = [(m.group(1), m.group(2)) for m in pattern.finditer(raw)]
    return sorted(pairs, key=lambda pair: (not pair[1].isdigit(), int(pair[1]) if pair[1].isdigit() else 0))


def lookup_port(port_id: str) -> tuple[tuple[str, str] | None, str | None]:
    """Return ((port name, network UUID), error) for a port UUID."""

    payload, error = openstack_json(["port", "show", port_id])
    if error is not None:
        return None, error
    network_id = field_value(payload, "network_id")
    if not network_id:
        return None, "port show returned no network_id"
    return (field_value(payload, "name") or "<unnamed>", network_id), None


def lookup_network_name(network_id: str, cache: dict[str, str]) -> str:
    """Resolve a network UUID to its name (cached); '<lookup failed>' on error."""

    if network_id not in cache:
        payload, error = openstack_json(["network", "show", network_id])
        cache[network_id] = (
            field_value(payload, "name") or "<unnamed>"
            if error is None
            else "<lookup failed>"
        )
    return cache[network_id]


def query_trunk(
    name_or_uuid: str,
) -> tuple[list[CheckResult], list[SubportRow], bool]:
    """Read-only: describe an existing trunk and its VLAN sub-ports."""

    payload, error = openstack_json(["network", "trunk", "show", name_or_uuid])
    if error is not None or not isinstance(payload, dict):
        return (
            [result(name_or_uuid, "FAIL", f"trunk not found: {error or 'bad output'}")],
            [],
            True,
        )
    trunk_id = field_value(payload, "id") or "<unknown>"
    trunk_name = field_value(payload, "name") or name_or_uuid
    network_names: dict[str, str] = {}
    failed = False

    # Parent port and its network.
    parent_port_id = field_value(payload, "port_id") or "<unknown>"
    parent_info, parent_error = lookup_port(parent_port_id)
    if parent_info is None:
        parent_text = f"Parent port: {parent_port_id} (lookup failed: {parent_error})"
        trunk_status = "WARN"
    else:
        parent_name, parent_net_id = parent_info
        parent_text = (
            f"Parent port: {parent_name} ({parent_port_id})\n"
            f"Parent network: {lookup_network_name(parent_net_id, network_names)} "
            f"({parent_net_id})"
        )
        trunk_status = "OK"
    trunk_rows = [
        result(
            trunk_name,
            trunk_status,
            f"UUID: {trunk_id}\nTrunk status: "
            f"{field_value(payload, 'status') or 'unknown'}\n{parent_text}",
        )
    ]

    sub_ports = next(
        (v for k, v in payload.items() if str(k).lower() == "sub_ports"), None
    )
    subport_rows: list[SubportRow] = []
    for port_id, vlan in parse_trunk_subports(sub_ports):
        info, port_error = lookup_port(port_id)
        if info is None:
            failed = True
            subport_rows.append(
                SubportRow(vlan, "FAIL", f"<lookup failed: {port_error}>", port_id, "-", "-")
            )
            continue
        port_name, network_id = info
        subport_rows.append(
            SubportRow(
                vlan,
                "OK",
                port_name,
                port_id,
                lookup_network_name(network_id, network_names),
                network_id,
            )
        )
    if not subport_rows:
        trunk_rows.append(result("Sub-ports", "WARN", "trunk has no sub-ports"))
    return trunk_rows, subport_rows, failed


def list_trunks() -> tuple[list[TrunkRow], str | None]:
    """Read-only: every trunk as (name, UUID, status), sorted by name."""

    payload, error = openstack_json(["network", "trunk", "list", "--long"])
    if error is not None:
        return [], error
    if not isinstance(payload, list):
        return [], "unexpected trunk list output (expected a JSON array)"
    rows = [
        TrunkRow(
            field_value(record, "name") or "<unnamed>",
            field_value(record, "id") or "<unknown>",
            field_value(record, "status") or "unknown",
        )
        for record in payload
    ]
    return sorted(rows, key=lambda row: (row.name, row.trunk_id)), None


# -------------------------------------------------------------- rendering
def status_text(status: str) -> Text:
    """Return a color-coded Rich status label (same palette as hostinfo_check)."""

    styles = {
        "OK": "bold green",
        "FAIL": "bold red",
        "WARN": "bold yellow",
        "INFO": "cyan",
        "ERROR": "bold red",
    }
    return Text(status, style=styles.get(status, "white"))


def first_column_name(title: str) -> str:
    return {
        "TRUNK": "Trunk",
        "PARENT NETWORK": "Network",
        "PARENT PORT": "Port Name",
        "VLAN PROVIDER NETWORKS": "VLAN",
        "SUB-PORTS": "Port Name",
        "TRUNKS": "Trunk Name",
    }.get(title, "Check")


def render_section(console: Console, title: str, rows: list[CheckResult]) -> None:
    """Render one rounded Rich table."""

    table = Table(
        title=title,
        title_justify="left",
        box=box.ROUNDED,
        show_lines=True,
    )
    table.add_column(first_column_name(title), style="bold cyan", no_wrap=True, ratio=1)
    table.add_column("Status", justify="center", no_wrap=True, width=8)
    table.add_column("Output", overflow="fold", ratio=3)
    for row in rows:
        table.add_row(row.name, status_text(row.status), row.output or "-")
    console.print(table)
    console.print()


def render_trunk_list(console: Console, rows: list[TrunkRow]) -> None:
    """Render all trunks with their UUID and (colour-coded) status."""

    table = Table(
        title=f"TRUNK PORTS ({len(rows)})",
        title_justify="left",
        box=box.ROUNDED,
        show_lines=True,
    )
    table.add_column("Trunk Name", style="bold cyan", overflow="fold", ratio=1)
    table.add_column("Trunk ID", overflow="fold", ratio=1)
    table.add_column("Status", justify="center", no_wrap=True, width=10)
    # Neutron trunk states: ACTIVE ok, ERROR bad, DOWN/BUILD/DEGRADED need a look.
    styles = {"ACTIVE": "bold green", "ERROR": "bold red"}
    for row in rows:
        table.add_row(
            row.name,
            row.trunk_id,
            Text(row.status, style=styles.get(row.status.upper(), "bold yellow")),
        )
    console.print(table)
    console.print()


def render_trunk_subports(console: Console, rows: list[SubportRow]) -> None:
    """Render the VLAN / port / network view of a trunk's sub-ports."""

    table = Table(
        title="TRUNK SUB-PORTS",
        title_justify="left",
        box=box.ROUNDED,
        show_lines=True,
    )
    table.add_column("VLAN ID", style="bold cyan", no_wrap=True, ratio=1)
    table.add_column("Status", justify="center", no_wrap=True, width=8)
    table.add_column("Port Name", overflow="fold", ratio=2)
    table.add_column("Network Name", overflow="fold", ratio=2)
    for row in rows:
        table.add_row(
            row.vlan,
            status_text(row.status),
            f"{row.port_name}\n{row.port_uuid}",
            f"{row.network_name}\n{row.network_uuid}",
        )
    console.print(table)
    console.print()


def render_report_metadata(
    console: Console,
    parent_network: str,
    generated_at: dt.datetime,
    dry_run: bool = False,
    subject_label: str = "Parent Network",
    mode_label: str | None = None,
) -> None:
    table = Table(
        title="trunk-port-create",
        title_justify="left",
        box=box.ROUNDED,
        show_header=True,
    )
    table.add_column(subject_label, style="bold cyan", ratio=1)
    table.add_column("Report Time", style="bold", ratio=1)
    table.add_column("Mode", style="bold", ratio=1)
    mode = Text(
        mode_label or ("DRY-RUN (no changes made)" if dry_run else "EXECUTE"),
        style="cyan" if dry_run or mode_label else "bold",
    )
    table.add_row(
        parent_network, generated_at.strftime("%Y-%m-%d %H:%M:%S %Z"), mode
    )
    console.print(table)
    console.print()


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    arguments = parser.parse_args(argv)
    validate_arguments(parser, arguments)

    console = Console(record=True)
    now = dt.datetime.now().astimezone()
    if arguments.trunk_port:
        render_report_metadata(
            console,
            arguments.trunk_port,
            now,
            subject_label="Trunk",
            mode_label="QUERY (read-only)",
        )
    elif arguments.list_trunk:
        render_report_metadata(
            console,
            "list all trunks",
            now,
            subject_label="Action",
            mode_label="QUERY (read-only)",
        )
    else:
        render_report_metadata(
            console, arguments.parent_network, now, arguments.dry_run
        )

    checks = preflight()
    if any(row.status == "FAIL" for row in checks):
        render_section(console, "PRECHECKS", checks)
        return 2

    if arguments.list_trunk:
        trunks, error = list_trunks()
        if error is not None:
            render_section(console, "TRUNK PORTS", [result("trunk list", "FAIL", error)])
            return 1
        if trunks:
            render_trunk_list(console, trunks)
        else:
            render_section(
                console, "TRUNK PORTS", [result("trunk list", "WARN", "no trunks found")]
            )
        return 0

    if arguments.trunk_port:
        trunk_rows, subport_rows, failed = query_trunk(arguments.trunk_port)
        render_section(console, "TRUNK", trunk_rows)
        if subport_rows:
            render_trunk_subports(console, subport_rows)
        return 1 if failed or any(r.status == "FAIL" for r in trunk_rows) else 0

    reports, failed = run_workflow(arguments)
    for title, rows in reports:
        render_section(console, title, rows)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
