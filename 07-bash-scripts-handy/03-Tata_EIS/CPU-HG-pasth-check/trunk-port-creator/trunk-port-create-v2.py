#!/usr/bin/env python3
"""Create VLAN provider networks, sub-ports and Neutron trunks via the openstack CLI.

Create flow (one pass, mutating steps only after all read-only checks pass):
  1. Look up existing VLAN networks for every requested VLAN ID (any name).
  2. Resolve --parent-network (name or UUID).
  3. Pick a 4-digit run ID whose names are unused in the cloud.
  4. Create the parent port (no IP, no security group, port security disabled)
     and ONE trunk on it (Neutron allows a single trunk per parent port).
  5. Per VLAN: create the provider network if absent, create a sub-port using the
     parent port's MAC, attach it with 'network trunk set --subport'.
     Names: <parent-net>-parent-port-<ID>, trunk-port-<ID>, vlan-subport-<VLAN>-<ID>.
  Everything created is tracked; a failed VLAN rolls back only what it created,
  and if no VLAN attaches the empty trunk and parent port are removed too
  (--no-rollback keeps everything for debugging).

--trunk-port <name|UUID> together with --vlans/--net-names adds VLANs to an
existing trunk (VLANs already on it are skipped; re-running is safe). The VLAN
network is looked up on the parent port's physical network (or --provider-physical);
a network on another physical network is not reused, a new one is created instead.

--subports <name|UUID,...> (add mode only) attaches ports YOU created instead of
creating new ones, positionally matched to --vlans. --net-names is not used: the
network of each VLAN is looked up from the VLAN ID and the port must belong to it.
Nothing is created and nothing is rolled back, the ports are only attached.

--provider-physical <label> restricts the existing-VLAN lookup to that physical
network and is used for new VLAN networks (default: the parent network's label).
--trunk-port <name|UUID> alone is a read-only mode: it prints the VLAN IDs,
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
from typing import Callable, Sequence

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
ROLLBACK_ENABLED = True  # --no-rollback sets this False for the run
MAX_ID_ATTEMPTS = 5  # tries to draw a run ID whose names are all unused
TIMEOUT_NOTE = "found after the CLI timed out; verify the resource"
# Resources created by the current run (real runs only); drives rollback and
# the CREATED RESOURCES report.
LEDGER: list["CreatedResource"] = []
DELETE_COMMANDS = {
    "port": ["port", "delete"],
    "network": ["network", "delete"],
    "trunk": ["network", "trunk", "delete"],
}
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
    attached: bool = False  # sub-port is on the trunk
    failed: bool = False


@dataclass
class CreatedResource:
    """A resource created by this run, kept for rollback and reporting."""

    kind: str  # port | network | trunk
    uuid: str
    name: str
    note: str = ""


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


def parse_port_refs(value: str) -> list[str]:
    """Parse comma-separated port names/UUIDs; the same port twice is rejected."""

    refs = split_csv(value)
    if not refs:
        raise argparse.ArgumentTypeError("at least one port name or UUID is required")
    duplicates = sorted({r for r in refs if refs.count(r) > 1})
    if duplicates:
        raise argparse.ArgumentTypeError(f"duplicate port(s): {', '.join(duplicates)}")
    return refs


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
        "--subports",
        type=parse_port_refs,
        help=(
            "add mode only (with --trunk-port and --vlans; --net-names is not allowed): "
            "comma-separated names or UUIDs of EXISTING ports to attach as VLAN "
            "sub-ports, positionally matched to --vlans. The network for each VLAN is "
            "found from the VLAN ID (narrow with --provider-physical) and the port must "
            "belong to it. No port or network is created"
        ),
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
            "name or UUID of an existing trunk. Alone: read-only, prints its VLAN "
            "IDs, sub-port names and network names. With --vlans and --net-names: "
            "adds those VLANs to the trunk (VLANs already on it are skipped); add "
            "--subports to attach existing ports instead of creating new ones"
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
    parser.add_argument(
        "--no-rollback",
        action="store_true",
        help=(
            "on failure keep the resources created in this run instead of "
            "deleting them (for debugging); they are listed under CREATED RESOURCES"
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
        "--subports": arguments.subports,
    }
    if arguments.list_trunk:
        conflicts = [flag for flag, value in create_options.items() if value]
        conflicts += [
            flag
            for flag, value in (
                ("--dry-run", arguments.dry_run),
                ("--no-rollback", arguments.no_rollback),
            )
            if value
        ]
        if conflicts:
            parser.error(
                "--list-trunk is a read-only lookup and cannot be combined "
                f"with {', '.join(conflicts)}"
            )
        return
    if arguments.trunk_port:
        if arguments.vlans or arguments.net_names or arguments.subports:
            # Add-VLANs mode: the parent network comes from the trunk itself.
            if arguments.parent_network:
                parser.error(
                    "--parent-network is not used with --trunk-port; it is read from the trunk"
                )
            if arguments.subports and arguments.net_names:
                parser.error(
                    "--net-names is not used with --subports; the network is "
                    "looked up from each VLAN ID"
                )
            missing = [
                flag
                for flag in ("--vlans",) + (() if arguments.subports else ("--net-names",))
                if not create_options[flag]
            ]
            if missing:
                parser.error(
                    f"adding VLANs to a trunk also requires: {', '.join(missing)}"
                )
            if not arguments.subports and len(arguments.vlans) != len(arguments.net_names):
                parser.error(
                    f"--vlans has {len(arguments.vlans)} value(s) but --net-names has "
                    f"{len(arguments.net_names)}; they must match one-to-one"
                )
            if arguments.subports and len(arguments.subports) != len(arguments.vlans):
                parser.error(
                    f"--vlans has {len(arguments.vlans)} value(s) but --subports has "
                    f"{len(arguments.subports)}; they must match one-to-one"
                )
            return
        conflicts = [
            flag
            for flag, value in (
                ("--parent-network", arguments.parent_network),
                ("--provider-physical", arguments.provider_physical),
                ("--dry-run", arguments.dry_run),
                ("--no-rollback", arguments.no_rollback),
            )
            if value
        ]
        if conflicts:
            parser.error(
                "--trunk-port alone is a read-only lookup and cannot be combined "
                f"with {', '.join(conflicts)}"
            )
        return
    if arguments.subports:
        parser.error("--subports is only valid with --trunk-port (add mode)")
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


# ----------------------------------------------------------- OpenStack ops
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

# ---------------------------------------------------- run ledger and rollback
def record_created(kind: str, uuid: str, name: str, note: str = "") -> None:
    """Remember a resource created in this run (real runs only)."""

    if not DRY_RUN:
        LEDGER.append(CreatedResource(kind, uuid, name, note))


def is_timeout(error: str | None) -> bool:
    """True when ``error`` came from a CLI call that hit COMMAND_TIMEOUT."""

    return error is not None and error.startswith("timed out after")


def run_mutating(args: Sequence[str]) -> str | None:
    """Run a mutating openstack call that prints nothing (no ``-f json``).

    ``network trunk set`` and the ``* delete`` commands accept no output
    formatter, so they cannot go through openstack_json(). Returns an error text,
    or None on success. In dry-run the command is only recorded in PLANNED.
    """

    if DRY_RUN:
        PLANNED.append(shlex.join(["openstack", *args]))
        return None
    res = run_command(["openstack", *args])
    return None if res.returncode == 0 else command_error(res)


def with_plan(output: str, count: int = 1) -> str:
    """Prefix a row with the last ``count`` planned commands (dry-run only)."""

    if not DRY_RUN:
        return output
    commands = "\n".join(PLANNED[-count:])
    return f"DRY-RUN, would run:\n{commands}\n\n{output}"


def undo(uuid: str) -> CheckResult | None:
    """Delete one resource created in this run; return a ROLLBACK row.

    Only UUIDs in the run ledger are ever deleted, so nothing that pre-dated
    the run can be removed. A failed delete stays in the ledger so it is still
    listed under CREATED RESOURCES for manual cleanup.
    """

    item = next((i for i in LEDGER if i.uuid == uuid), None)
    if item is None or DRY_RUN:
        return None
    label = f"{item.kind}: {item.name}"
    if not ROLLBACK_ENABLED:
        return result(label, "WARN", f"left in place (--no-rollback)\nUUID: {uuid}")
    error = run_mutating([*DELETE_COMMANDS[item.kind], uuid])
    if error is not None:
        return result(
            label, "FAIL", f"rollback failed, delete manually: {error}\nUUID: {uuid}"
        )
    LEDGER.remove(item)
    return result(label, "OK", f"rolled back (deleted)\nUUID: {uuid}")


def ledger_sections(
    rollback_rows: list[CheckResult],
) -> list[tuple[str, list[CheckResult]]]:
    """ROLLBACK and CREATED RESOURCES tables appended to a workflow report."""

    sections: list[tuple[str, list[CheckResult]]] = []
    if rollback_rows:
        sections.append(("ROLLBACK", rollback_rows))
    if LEDGER:
        sections.append(
            (
                "CREATED RESOURCES",
                [
                    result(
                        f"{item.kind}: {item.name}",
                        "OK",
                        f"UUID: {item.uuid}" + (f"\n{item.note}" if item.note else ""),
                    )
                    for item in LEDGER
                ],
            )
        )
    return sections


# ------------------------------------------------------------ name checks
def name_in_use(kind: str, name: str) -> tuple[bool, str | None]:
    """Read-only: is a port / network / trunk called ``name`` already present?"""

    if kind == "trunk":
        # 'network trunk list' has no name filter, so filter client-side.
        payload, error = openstack_json(["network", "trunk", "list", "-c", "ID", "-c", "Name"])
        if error is not None:
            return False, error
        if not isinstance(payload, list):
            return False, "unexpected trunk list output (expected a JSON array)"
        return any(field_value(row, "name") == name for row in payload), None
    payload, error = openstack_json([kind, "list", "--name", name, "-c", "ID"])
    if error is not None:
        return False, error
    if not isinstance(payload, list):
        return False, f"unexpected {kind} list output (expected a JSON array)"
    return bool(payload), None


def choose_run_id(
    checks: Sequence[tuple[str, Callable[[str], str]]],
) -> tuple[str | None, str | None]:
    """Draw a 4-digit run ID whose derived names are all unused in the cloud.

    ``checks`` is a list of (kind, name-builder) pairs; the ID is accepted only
    when no builder's name already exists. Returns (run_id, error).
    """

    used: set[str] = set()
    for _ in range(MAX_ID_ATTEMPTS):
        candidate = unique_suffix(used)
        collision = False
        for kind, build in checks:
            taken, error = name_in_use(kind, build(candidate))
            if error is not None:
                return None, error
            if taken:
                collision = True
                break
        if not collision:
            return candidate, None
    return None, f"no unused 4-digit run ID found after {MAX_ID_ATTEMPTS} attempts"


def adopt_by_name(prefix: list[str], name: str) -> dict | None:
    """After a CLI timeout, look a resource up by its (run-unique) name.

    Neutron may have completed the create even though the client gave up, so a
    plain FAIL would leave an unrecorded resource behind.
    """

    payload, error = openstack_json([*prefix, "show", name])
    if error is None and isinstance(payload, dict) and field_value(payload, "id"):
        return payload
    return None


# ----------------------------------------------------------- OpenStack ops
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
    note = ""
    if is_timeout(error):
        payload = adopt_by_name(["port"], name)
        if payload is None:
            return None, f"{error} (resource may still appear; check 'openstack port list --name {name}')"
        error, note = None, TIMEOUT_NOTE
    if error is not None:
        return None, error
    uuid = field_value(payload, "id")
    if not isinstance(payload, dict) or not uuid:
        return None, "port create returned no id"
    record_created("port", uuid, name, note)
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
    note = ""
    if is_timeout(error):
        matches, _ = find_vlan_networks(vlan_id, physical_network)
        found = [uuid for uuid, net_name in matches if net_name == name]
        if len(found) != 1:
            return None, f"{error} (resource may still appear; check VLAN {vlan_id})"
        payload, error, note = {"id": found[0]}, None, TIMEOUT_NOTE
    if error is not None:
        return None, error
    uuid = field_value(payload, "id")
    if not uuid:
        return None, "network create returned no id"
    record_created("network", uuid, name, note)
    return uuid, None


def create_trunk(name: str, parent_port: str) -> tuple[str | None, str | None]:
    """Create an empty trunk on ``parent_port``; VLANs are attached afterwards."""

    payload, error = openstack_json(
        ["network", "trunk", "create", "--parent-port", parent_port, name],
        mutating=True,
        placeholder={"id": f"<uuid:{name}>"},
    )
    note = ""
    if is_timeout(error):
        payload = adopt_by_name(["network", "trunk"], name)
        if payload is None:
            return None, f"{error} (resource may still appear; check 'openstack network trunk show {name}')"
        error, note = None, TIMEOUT_NOTE
    if error is not None:
        return None, error
    uuid = field_value(payload, "id")
    if not uuid:
        return None, "trunk create returned no id"
    record_created("trunk", uuid, name, note)
    return uuid, None


def list_trunk_vlans(trunk: str) -> tuple[dict[str, str], str | None]:
    """Return {VLAN ID: port UUID} bound to ``trunk`` (``network subport list --trunk``)."""

    payload, error = openstack_json(["network", "subport", "list", "--trunk", trunk])
    if error is not None:
        return {}, error
    if not isinstance(payload, list):
        return {}, "unexpected subport list output (expected a JSON array)"
    bound: dict[str, str] = {}
    for record in payload:
        seg_type = field_value(record, "segmentation type")
        seg_id, port = field_value(record, "segmentation id"), field_value(record, "port")
        if seg_type and seg_type.lower() != "vlan":
            continue  # only VLAN segmentation is managed by this script
        if seg_id and port:
            bound[seg_id] = port
    return bound, None


def subport_add(trunk: str, port: str, vlan_id: int) -> str | None:
    """Attach ``port`` to ``trunk`` as a VLAN sub-port; return an error or None."""

    error = run_mutating(
        [
            "network", "trunk", "set",
            "--subport",
            f"port={port},segmentation-type=vlan,segmentation-id={vlan_id}",
            trunk,
        ]
    )
    if is_timeout(error):
        bound, list_error = list_trunk_vlans(trunk)
        if list_error is None and bound.get(str(vlan_id)) == port:
            return None  # the attach completed although the CLI timed out
    return error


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


def attach_vlans(
    plans: list[VlanPlan],
    trunk_id: str,
    trunk_name: str,
    parent_mac: str,
    vlan_physical: str,
    run_id: str,
    bound: dict[str, str],
    ok: str,
) -> tuple[list[CheckResult], list[CheckResult], list[CheckResult]]:
    """Per VLAN: network -> sub-port -> ``trunk set --subport``.

    Shared by create mode (empty new trunk) and add mode (existing trunk).
    A failure skips only that VLAN and rolls back what this VLAN created.
    Returns (network rows, sub-port rows, rollback rows).
    """

    network_rows: list[CheckResult] = []
    port_rows: list[CheckResult] = []
    rollback_rows: list[CheckResult] = []

    def rollback(*uuids: str | None) -> None:
        for uuid in uuids:
            row = undo(uuid) if uuid else None
            if row is not None:
                rollback_rows.append(row)

    for plan in plans:
        label = f"VLAN {plan.vlan_id}"
        if plan.failed:
            continue  # lookup error already reported
        if str(plan.vlan_id) in bound:
            port_rows.append(
                result(
                    label,
                    "WARN",
                    f"VLAN already on trunk {trunk_name} (port "
                    f"{bound[str(plan.vlan_id)]}); skipped",
                )
            )
            continue

        created_network: str | None = None
        if len(plan.existing) > 1:
            plan.failed = True
            blocks = "\n\n".join(f"Network: {n}\nUUID: {u}" for u, n in plan.existing)
            network_rows.append(
                result(
                    label,
                    "FAIL",
                    f"{len(plan.existing)} networks match VLAN ID {plan.vlan_id}; "
                    f"narrow with --provider-physical or remove the duplicates\n\n{blocks}",
                )
            )
            port_rows.append(result(label, "WARN", "skipped: ambiguous network"))
            continue
        if plan.existing:
            plan.network_id, existing_name = plan.existing[0]
            network_rows.append(
                result(
                    label,
                    "WARN",
                    f"network already present for VLAN ID {plan.vlan_id}; "
                    f"skipping creation\n\nNetwork: {existing_name}\nUUID: {plan.network_id}",
                )
            )
        else:
            taken, error = name_in_use("network", plan.net_name)
            if error is not None or taken:
                plan.failed = True
                reason = (
                    f"name check failed: {error}"
                    if error is not None
                    else f"a network named '{plan.net_name}' already exists; choose another name"
                )
                network_rows.append(result(label, "FAIL", reason))
                port_rows.append(result(label, "WARN", "skipped: no network"))
                continue
            uuid, error = create_vlan_network(plan.net_name, plan.vlan_id, vlan_physical)
            if uuid is None:
                plan.failed = True
                network_rows.append(result(label, "FAIL", f"network create failed: {error}"))
                port_rows.append(result(label, "WARN", "skipped: no network"))
                continue
            plan.network_id = created_network = uuid
            network_rows.append(
                result(
                    label,
                    ok,
                    with_plan(
                        f"Network: {plan.net_name}\nUUID: {uuid}\n"
                        f"Physical network: {vlan_physical}"
                    ),
                )
            )

        # The VLAN ID is in the name so sub-port names are unique within a run.
        subport_name = f"vlan-subport-{plan.vlan_id}-{run_id}"
        subport, error = create_bare_port(
            str(plan.network_id), subport_name, mac_address=parent_mac
        )
        if subport is None:
            plan.failed = True
            port_rows.append(result(subport_name, "FAIL", f"{error}"))
            rollback(created_network)
            continue
        subport_id = field_value(subport, "id") or ""
        error = subport_add(trunk_id, subport_id, plan.vlan_id)
        if error is not None:
            plan.failed = True
            port_rows.append(
                result(subport_name, "FAIL", f"trunk set --subport failed: {error}")
            )
            rollback(subport_id, created_network)  # port first, then its network
            continue
        plan.attached = True
        port_rows.append(
            result(
                subport_name,
                ok,
                with_plan(
                    f"UUID: {subport_id}\nVLAN: {plan.vlan_id}\nMAC: {parent_mac}\n"
                    f"Network UUID: {plan.network_id}\nTrunk: {trunk_name}",
                    count=2,  # port create + trunk set --subport
                ),
            )
        )
    return network_rows, port_rows, rollback_rows


def run_workflow(
    arguments: argparse.Namespace,
) -> tuple[list[tuple[str, list[CheckResult]]], bool]:
    """Create mode: parent port + one trunk carrying every requested VLAN."""

    global DRY_RUN, ROLLBACK_ENABLED
    DRY_RUN = bool(getattr(arguments, "dry_run", False))
    ROLLBACK_ENABLED = not getattr(arguments, "no_rollback", False)
    PLANNED.clear()
    LEDGER.clear()
    ok = "INFO" if DRY_RUN else "OK"  # dry-run rows are cyan, not green

    reports: list[tuple[str, list[CheckResult]]] = []
    plans = [VlanPlan(v, n) for v, n in zip(arguments.vlans, arguments.net_names)]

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

    # 3. Pick a run ID whose parent-port, trunk and sub-port names are unused.
    checks: list[tuple[str, Callable[[str], str]]] = [
        ("port", lambda i: f"{parent_name}-parent-port-{i}"),
        ("trunk", lambda i: f"trunk-port-{i}"),
    ]
    checks += [
        ("port", lambda i, v=plan.vlan_id: f"vlan-subport-{v}-{i}") for plan in plans
    ]
    run_id, error = choose_run_id(checks)
    if run_id is None:
        reports.append(
            (
                "PARENT PORT",
                [result(f"{parent_name}-parent-port-<ID>", "FAIL", f"name check failed: {error}")],
            )
        )
        return reports, True
    parent_port_name = f"{parent_name}-parent-port-{run_id}"
    trunk_name = f"trunk-port-{run_id}"

    # 4. Parent port, then ONE trunk on it. Neutron allows a single trunk per
    # parent port, so every VLAN is attached to this trunk as a sub-port.
    parent_port, error = create_bare_port(parent_uuid, parent_port_name)
    if parent_port is None:
        reports.append(("PARENT PORT", [result(parent_port_name, "FAIL", f"{error}")]))
        return reports + ledger_sections([]), True
    parent_port_id = field_value(parent_port, "id") or ""
    parent_mac = field_value(parent_port, "mac_address")
    if not parent_mac:
        rollback_rows = [r for r in [undo(parent_port_id)] if r is not None]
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
        return reports + ledger_sections(rollback_rows), True
    reports.append(
        (
            "PARENT PORT",
            [
                result(
                    parent_port_name,
                    ok,
                    with_plan(
                        f"UUID: {parent_port_id}\nMAC: {parent_mac}\n"
                        f"Network: {parent_name}"
                    ),
                )
            ],
        )
    )
    trunk_id, error = create_trunk(trunk_name, parent_port_id)
    if trunk_id is None:
        rollback_rows = [r for r in [undo(parent_port_id)] if r is not None]
        reports.append(("TRUNKS", [result(trunk_name, "FAIL", f"{error}")]))
        return reports + ledger_sections(rollback_rows), True
    reports.append(
        (
            "TRUNKS",
            [
                result(
                    trunk_name,
                    ok,
                    with_plan(
                        f"UUID: {trunk_id}\nParent port: {parent_port_id}\n"
                        f"VLANs: {', '.join(str(p.vlan_id) for p in plans)}"
                    ),
                )
            ],
        )
    )

    # 5. Per-VLAN: network -> sub-port -> attach. A failure skips only that VLAN.
    network_rows, port_rows, rollback_rows = attach_vlans(
        plans, trunk_id, trunk_name, parent_mac, vlan_physical, run_id, {}, ok
    )
    reports.append(("VLAN PROVIDER NETWORKS", list(lookup_errors) + network_rows))
    reports.append(("SUB-PORTS", port_rows))

    # 6. If no VLAN made it onto the trunk, the empty trunk and parent port are
    # useless leftovers: remove them (children first).
    if not any(p.attached for p in plans):
        rollback_rows += [r for r in (undo(trunk_id), undo(parent_port_id)) if r is not None]
    return reports + ledger_sections(rollback_rows), any(p.failed for p in plans)


def attach_existing_subports(
    plans: list[VlanPlan],
    subport_refs: list[str],
    trunk_id: str,
    trunk_name: str,
    parent_port_id: str,
    bound: dict[str, str],
    ok: str,
    physical_network: str | None = None,
) -> tuple[list[CheckResult], list[CheckResult]]:
    """Attach user-supplied ports as VLAN sub-ports of an existing trunk.

    The network of each VLAN is looked up from the VLAN ID (optionally narrowed
    to ``physical_network``); the port must belong to one of the matches.

    Nothing is created, so nothing is rolled back: a port that cannot be
    attached is simply reported and left untouched. Returns (network rows,
    sub-port rows).
    """

    network_rows: list[CheckResult] = []
    port_rows: list[CheckResult] = []

    for plan, ref in zip(plans, subport_refs):
        label = f"VLAN {plan.vlan_id}"

        def reject(text: str, name: str = ref, rows: list[CheckResult] = port_rows) -> None:
            plan.failed = True
            rows.append(result(name, "FAIL", text))

        port, error = openstack_json(["port", "show", ref])
        if error is not None or not isinstance(port, dict):
            reject(f"{label}: port not found: {error or 'bad output'}")
            continue
        port_id = field_value(port, "id") or ref
        port_name = field_value(port, "name") or ref

        # The port must live in the network that carries this VLAN ID.
        matches, error = find_vlan_networks(plan.vlan_id, physical_network)
        if error is not None:
            reject(f"network lookup failed: {error}", label, network_rows)
            continue
        if not matches:
            reject(f"no VLAN network found for VLAN ID {plan.vlan_id}", label, network_rows)
            continue
        port_net = field_value(port, "network_id")
        match = next(((u, n) for u, n in matches if u == port_net), None)
        if match is None:
            found = ", ".join(f"{n} ({u})" for u, n in matches)
            reject(
                f"port {port_id} is in network {port_net}, not in a VLAN {plan.vlan_id} "
                f"network; found: {found}",
                label,
                network_rows,
            )
            continue
        net_id, net_name = match
        network_rows.append(
            result(label, "OK", f"port {port_name} is in network {net_name}\nUUID: {net_id}")
        )

        on_trunk = next((v for v, p in bound.items() if p == port_id), None)
        if port_id == parent_port_id:
            reject(f"{label}: port {port_id} is the parent port of trunk {trunk_name}", port_name)
        elif str(plan.vlan_id) in bound:
            if bound[str(plan.vlan_id)] == port_id:
                port_rows.append(
                    result(port_name, "WARN", f"{label}: already attached to {trunk_name}; skipped")
                )
            else:
                reject(
                    f"{label} is already on trunk {trunk_name} with port "
                    f"{bound[str(plan.vlan_id)]}; {port_id} not attached",
                    port_name,
                )
        elif on_trunk is not None:
            reject(f"port {port_id} is already on trunk {trunk_name} as VLAN {on_trunk}", port_name)
        elif field_value(port, "device_owner") == "trunk:subport":
            reject(f"port {port_id} is already a sub-port of another trunk", port_name)
        elif port.get("trunk_details"):
            reject(f"port {port_id} is the parent port of another trunk", port_name)
        else:
            error = subport_add(trunk_id, port_id, plan.vlan_id)
            if error is not None:
                reject(f"{label}: trunk set --subport failed: {error} (port left untouched)", port_name)
            else:
                plan.attached = True
                port_rows.append(
                    result(
                        port_name,
                        ok,
                        with_plan(
                            f"UUID: {port_id}\nVLAN: {plan.vlan_id}\n"
                            f"Network UUID: {net_id}\nTrunk: {trunk_name}"
                        ),
                    )
                )
    return network_rows, port_rows


def add_vlans_to_trunk(
    arguments: argparse.Namespace,
) -> tuple[list[tuple[str, list[CheckResult]]], bool]:
    """Add mode: attach more VLANs to an existing trunk; bound VLANs are skipped.

    Without --subports the script creates the network (if missing) and a sub-port
    per VLAN; with --subports it attaches the ports the user supplied.
    """

    global DRY_RUN, ROLLBACK_ENABLED
    DRY_RUN = bool(getattr(arguments, "dry_run", False))
    ROLLBACK_ENABLED = not getattr(arguments, "no_rollback", False)
    PLANNED.clear()
    LEDGER.clear()
    ok = "INFO" if DRY_RUN else "OK"
    subport_refs: list[str] = list(getattr(arguments, "subports", None) or [])

    def fail(title: str, name: str, text: str):
        return [(title, [result(name, "FAIL", text)])], True

    payload, error = openstack_json(["network", "trunk", "show", arguments.trunk_port])
    if error is not None or not isinstance(payload, dict):
        return fail("TRUNK", arguments.trunk_port, f"trunk not found: {error or 'bad output'}")
    trunk_id = field_value(payload, "id") or arguments.trunk_port
    trunk_name = field_value(payload, "name") or arguments.trunk_port
    parent_port_id = field_value(payload, "port_id") or ""
    trunk_status = field_value(payload, "status") or "UNKNOWN"

    parent_mac = "-"
    vlan_physical = ""
    if not subport_refs:
        # Created sub-ports must reuse the parent port's MAC; new VLAN networks
        # default to the parent network's physical network label.
        port, error = openstack_json(["port", "show", parent_port_id])
        parent_mac = field_value(port, "mac_address") or ""
        if error is not None or not parent_mac:
            return fail("TRUNK", trunk_name, f"cannot read parent port {parent_port_id}: {error or 'no MAC'}")
        parent, error = resolve_provider_network(field_value(port, "network_id") or "")
        if parent is None and not arguments.provider_physical:
            return fail("TRUNK", trunk_name, f"cannot resolve the parent port's network: {error}")
        vlan_physical = arguments.provider_physical or (parent[2] if parent else "")

    bound, error = list_trunk_vlans(trunk_id)
    if error is not None:
        return fail("TRUNK", trunk_name, f"subport list failed: {error}")
    # Neutron may refuse sub-port changes on a trunk that is not ACTIVE/DOWN; I am
    # not certain of every release's rule, so this warns instead of blocking.
    status_ok = trunk_status.upper() in ("ACTIVE", "DOWN")
    reports: list[tuple[str, list[CheckResult]]] = [
        (
            "TRUNK",
            [
                result(
                    trunk_name,
                    "OK" if status_ok else "WARN",
                    f"UUID: {trunk_id}\nStatus: {trunk_status}"
                    + ("" if status_ok else " (sub-port changes may be refused)")
                    + f"\nParent port: {parent_port_id}\n"
                    + ("" if subport_refs else f"MAC: {parent_mac}\n")
                    + f"VLANs already bound: {', '.join(sorted(bound, key=int)) or 'none'}",
                )
            ],
        )
    ]

    if subport_refs:
        plans = [VlanPlan(v, "") for v in arguments.vlans]  # no network is created
        network_rows, port_rows = attach_existing_subports(
            plans, subport_refs, trunk_id, trunk_name, parent_port_id, bound, ok,
            arguments.provider_physical,
        )
        if network_rows:
            reports.append(("VLAN PROVIDER NETWORKS", network_rows))
        if port_rows:  # empty when every VLAN failed its network check
            reports.append(("SUB-PORTS", port_rows))
        return reports, any(p.failed for p in plans)

    plans = [VlanPlan(v, n) for v, n in zip(arguments.vlans, arguments.net_names)]
    # Look up networks only for VLANs that will actually be attached, and only on
    # the parent's physical network: a same-VLAN network on another physnet would
    # give a sub-port that cannot carry the traffic.
    lookup_errors = discover_vlans(
        [p for p in plans if str(p.vlan_id) not in bound], vlan_physical
    )
    run_id, error = choose_run_id(
        [("port", lambda i, v=plan.vlan_id: f"vlan-subport-{v}-{i}") for plan in plans]
    )
    if run_id is None:
        reports.append(("SUB-PORTS", [result("vlan-subport-<VLAN>-<ID>", "FAIL", f"name check failed: {error}")]))
        return reports, True

    network_rows, port_rows, rollback_rows = attach_vlans(
        plans, trunk_id, trunk_name, parent_mac, vlan_physical, run_id, bound, ok
    )
    reports.append(("VLAN PROVIDER NETWORKS", list(lookup_errors) + network_rows))
    reports.append(("SUB-PORTS", port_rows))
    return reports + ledger_sections(rollback_rows), any(p.failed for p in plans)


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
        "ROLLBACK": "Resource",
        "CREATED RESOURCES": "Resource",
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
    if arguments.trunk_port and arguments.vlans:
        render_report_metadata(
            console,
            arguments.trunk_port,
            now,
            subject_label="Trunk",
            mode_label=(
                "ADD VLANS (DRY-RUN, no changes made)"
                if arguments.dry_run
                else "ADD VLANS (EXECUTE)"
            ),
        )
    elif arguments.trunk_port:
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

    if arguments.trunk_port and arguments.vlans:
        reports, failed = add_vlans_to_trunk(arguments)
        for title, rows in reports:
            render_section(console, title, rows)
        return 1 if failed else 0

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
