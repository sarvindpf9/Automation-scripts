#!/usr/bin/env python3
"""Assess and size CPU/memory isolation and PCI passthrough on a Linux host."""

from __future__ import annotations

import argparse
import os
import re
import shlex
import socket
import subprocess
import sys
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Iterable, Sequence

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


COMMAND_TIMEOUT = 15
HUGEPAGE_SIZE_MIB = 1024
DEFAULT_HOST_CORES = 8
DEFAULT_HOST_MEMORY_MIB = 16 * 1024
DEFAULT_NOVA_CONF = Path("/opt/pf9/etc/nova/conf.d/nova_override.conf")

# Artifacts written by pf9-gpu-config.sh (option 1, PCI passthrough). The guide reads
# them so its NIC steps stay consistent when GPU passthrough was configured first.
GRUB_DEFAULT_FILE = Path("/etc/default/grub")
GPU_BIND_SCRIPT = Path("/opt/pf9/bin/pf9-vfio-bind.sh")
GPU_BIND_UNIT = Path("/etc/systemd/system/pf9-vfio-bind.service")
GPU_UDEV_RULE = Path("/etc/udev/rules.d/99-pf9-vfio-passthrough.rules")
GRUB_DROPIN_DIR = Path("/etc/default/grub.d")
SMT_ACTIVE_FILE = Path("/sys/devices/system/cpu/smt/active")
SMT_CONTROL_FILE = Path("/sys/devices/system/cpu/smt/control")

NVIDIA_VENDOR_ID = "10de"
NVIDIA_ONLY_MESSAGE = "Only NVIDIA GPUs are supported with PCD in this release."
GPU_CLASS_PATTERN = r"\[(?:0300|0302|0380)\]"  # VGA, 3D and display controllers in lspci -nn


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
    """One row in a Rich report table."""

    name: str
    status: str
    output: str = ""


@dataclass(frozen=True)
class GpuPrestate:
    """State left on the host by an earlier pf9-gpu-config.sh passthrough run."""

    detected: bool
    slots: tuple[str, ...]
    iommu_in_grub: bool


@dataclass(frozen=True)
class PciTarget:
    """One passthrough device with its resolved IDs, type, safety verdict and NUMA node."""

    bdf: str | None
    ids: tuple[str, str]
    device_type: str | None
    safe: bool
    reason: str
    numa_node: str = "unknown"
    kind: str = "nic"
    description: str = ""
    driver: str = ""
    iommu_group: str = ""
    sriov: str = ""  # "enabled/total" VFs; empty for devices without SR-IOV data
    # True when the host does not use the device, even if it is not passthrough-ready yet
    # (for example no IOMMU group on a fresh system). None means "same as safe".
    host_unused: bool | None = None

    @property
    def unused(self) -> bool:
        return self.safe if self.host_unused is None else self.host_unused


@dataclass(frozen=True)
class CpuRecord:
    """One online logical CPU and its topology identifiers."""

    cpu: int
    node: int
    socket: int
    core: int


@dataclass(frozen=True)
class NodePlan:
    """Calculated CPU and hugepage allocation for one NUMA node."""

    node: int
    total_physical_cores: int
    host_physical_cores: int
    shared_physical_cores: int
    dedicated_physical_cores: int
    total_memory_mib: int
    host_memory_mib: int
    host_cpus: tuple[int, ...]
    shared_cpus: tuple[int, ...]
    dedicated_cpus: tuple[int, ...]
    hugepages_1g: int
    reserved_hugepages_1g: int


def result(name: str, status: str, output: str) -> CheckResult:
    """Create a report row while normalizing empty output."""

    return CheckResult(name, status, output.strip() or "-")


def run_command(args: Sequence[str], timeout: int = COMMAND_TIMEOUT) -> CommandResult:
    """Run a command without a shell and return a non-raising result."""

    command = tuple(str(item) for item in args)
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
        stdout = error.stdout.decode(errors="replace") if isinstance(error.stdout, bytes) else error.stdout or ""
        stderr = error.stderr.decode(errors="replace") if isinstance(error.stderr, bytes) else error.stderr or ""
        return CommandResult(command, 124, stdout.strip(), stderr.strip(), True)
    return CommandResult(
        command,
        completed.returncode,
        completed.stdout.strip(),
        completed.stderr.strip(),
    )


def read_text(path: Path) -> str | None:
    """Return readable text or None without aborting the assessment."""

    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def parse_cpu_list(value: str) -> set[int]:
    """Expand Linux CPU-list syntax such as 0-3,8."""

    cpus: set[int] = set()
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            start_text, end_text = part.split("-", 1)
            start, end = int(start_text), int(end_text)
            if start > end:
                raise ValueError(f"invalid CPU range: {part}")
            cpus.update(range(start, end + 1))
        else:
            cpus.add(int(part))
    return cpus


def parse_pci_bdf(value: str) -> str:
    """Validate and normalize a domain-qualified PCI address."""

    if not re.fullmatch(r"[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]", value):
        raise argparse.ArgumentTypeError(
            "PCI BDF must use domain:bus:slot.function, for example 0000:17:00.0"
        )
    return value.lower()


def parse_pci_bdf_list(value: str) -> list[str]:
    """Parse comma- or space-separated PCI BDFs (--pci-nic / --pci-gpu) into a normalized list."""

    items = [item for item in re.split(r"[,\s]+", value) if item]
    if not items:
        raise argparse.ArgumentTypeError("expected at least one PCI BDF, e.g. 0000:af:00.0,0000:af:00.1")
    return [parse_pci_bdf(item) for item in items]


def iommu_only_block(reason: str) -> bool:
    """True when a pci_binding_safety() refusal concerns only the IOMMU group.

    pci_binding_safety checks host use (addresses, routes, bonds, OVS, VFs) before the
    IOMMU group, so an IOMMU-only refusal means the NIC itself is unused by the host.
    """

    return "has no readable IOMMU group" in reason or reason.startswith("IOMMU group also contains")


def parse_node_page_count(value: str) -> tuple[int, int]:
    """Parse an explicit NUMA-node hugepage allocation in NODE:COUNT form."""

    match = re.fullmatch(r"(\d+):(\d+)", value)
    if match is None:
        raise argparse.ArgumentTypeError(
            "1 GB hugepages must use NODE:COUNT, for example 0:32"
        )
    return int(match.group(1)), int(match.group(2))


def compress_cpu_list(cpus: Iterable[int]) -> str:
    """Compress CPU numbers into Linux CPU-list syntax."""

    ordered = sorted(set(cpus))
    if not ordered:
        return ""
    ranges: list[str] = []
    start = previous = ordered[0]
    for cpu in ordered[1:]:
        if cpu == previous + 1:
            previous = cpu
            continue
        ranges.append(str(start) if start == previous else f"{start}-{previous}")
        start = previous = cpu
    ranges.append(str(start) if start == previous else f"{start}-{previous}")
    return ",".join(ranges)


def cpu_hex_mask(cpus: Iterable[int]) -> str:
    """Render CPUs as the bare hex bitmask older irqbalance expects (CPU 0 = lowest bit)."""

    return format(sum(1 << cpu for cpu in set(cpus)), "x")


def parse_lscpu(output: str) -> list[CpuRecord]:
    """Parse `lscpu -p=CPU,NODE,SOCKET,CORE` output."""

    records: list[CpuRecord] = []
    for line in output.splitlines():
        if not line or line.startswith("#"):
            continue
        fields = line.split(",")
        if len(fields) != 4:
            raise ValueError(f"unexpected lscpu row: {line}")
        cpu, node, socket, core = (int(field) for field in fields)
        if node < 0:
            raise ValueError(f"CPU {cpu} has no NUMA node")
        records.append(CpuRecord(cpu, node, socket, core))
    if not records:
        raise ValueError("lscpu returned no online CPU topology rows")
    return records


def collect_cpu_topology() -> list[CpuRecord]:
    """Collect online CPU topology from util-linux lscpu."""

    command = run_command(["lscpu", "-p=CPU,NODE,SOCKET,CORE"])
    if command.returncode != 0:
        raise RuntimeError(command.stderr or "unable to collect CPU topology")
    return parse_lscpu(command.stdout)


def collect_node_memory_mib(nodes: Iterable[int]) -> dict[int, int]:
    """Read per-node MemTotal from sysfs."""

    memory: dict[int, int] = {}
    for node in sorted(set(nodes)):
        text = read_text(Path(f"/sys/devices/system/node/node{node}/meminfo"))
        if text is None:
            raise RuntimeError(f"NUMA node {node} memory information is unreadable")
        match = re.search(r"MemTotal:\s+(\d+)\s+kB", text)
        if match is None:
            raise RuntimeError(f"NUMA node {node} MemTotal was not found")
        memory[node] = int(match.group(1)) // 1024
    return memory


def collect_node_hugepages_1g(nodes: Iterable[int]) -> dict[int, int]:
    """Read the configured 1 GiB hugepage count for each NUMA node."""

    hugepages: dict[int, int] = {}
    for node in sorted(set(nodes)):
        path = Path(
            f"/sys/devices/system/node/node{node}/hugepages/"
            "hugepages-1048576kB/nr_hugepages"
        )
        text = read_text(path)
        if text is None:
            raise RuntimeError(
                f"NUMA node {node} 1 GiB hugepage count is unreadable: {path}"
            )
        try:
            hugepages[node] = int(text.strip())
        except ValueError as error:
            raise RuntimeError(
                f"NUMA node {node} has an invalid 1 GiB hugepage count: "
                f"{text.strip()!r}"
            ) from error
    return hugepages


def group_node_cores(records: Sequence[CpuRecord]) -> dict[int, list[tuple[int, ...]]]:
    """Return complete SMT sibling groups ordered by lowest CPU per node."""

    grouped: dict[tuple[int, int, int], list[int]] = {}
    for record in records:
        grouped.setdefault((record.node, record.socket, record.core), []).append(record.cpu)
    nodes: dict[int, list[tuple[int, ...]]] = {}
    for (node, _socket, _core), cpus in grouped.items():
        nodes.setdefault(node, []).append(tuple(sorted(cpus)))
    for groups in nodes.values():
        groups.sort(key=lambda sibling_group: sibling_group[0])
    return nodes


def calculate_plan(
    records: Sequence[CpuRecord],
    memory_mib: dict[int, int],
    host_cores: int,
    shared_cores: int,
    host_memory_mib: int,
    reserved_hugepages_per_node: int,
    hugepages_1g_by_node: dict[int, int] | None = None,
) -> list[NodePlan]:
    """Distribute host-wide reservations and calculate per-node resources."""

    if min(
        host_cores,
        shared_cores,
        host_memory_mib,
        reserved_hugepages_per_node,
    ) < 0:
        raise ValueError("sizing inputs cannot be negative")
    node_cores = group_node_cores(records)
    nodes = sorted(node_cores)
    hugepages_1g_by_node = hugepages_1g_by_node or {node: 0 for node in nodes}
    if set(hugepages_1g_by_node) != set(nodes):
        raise ValueError(
            "--hugepages-1g must specify each detected NUMA node exactly once"
        )
    if host_memory_mib % HUGEPAGE_SIZE_MIB:
        raise ValueError("host memory must be a whole number of GiB")

    # Leave at least one complete core and 1 GiB page per node for guests.
    core_capacities = {node: len(groups) - 1 for node, groups in node_cores.items()}
    if min(core_capacities.values()) < 1:
        raise ValueError("each NUMA node must have at least two physical cores")
    host_core_allocation = distribute_total(host_cores, core_capacities, 1)
    remaining_core_capacity = {
        node: len(node_cores[node]) - host_core_allocation[node] - 1
        for node in nodes
    }
    shared_core_allocation = distribute_total(shared_cores, remaining_core_capacity, 0)

    memory_gib = {node: memory_mib[node] // HUGEPAGE_SIZE_MIB for node in nodes}
    memory_capacities = {node: gib - 1 for node, gib in memory_gib.items()}
    if min(memory_capacities.values()) < 1:
        raise ValueError("each NUMA node must have at least 2 GiB of memory")
    host_memory_allocation_gib = distribute_total(
        host_memory_mib // HUGEPAGE_SIZE_MIB,
        memory_capacities,
        1,
    )

    plans: list[NodePlan] = []
    for node, core_groups in sorted(node_cores.items()):
        node_host_cores = host_core_allocation[node]
        node_shared_cores = shared_core_allocation[node]
        node_host_memory = host_memory_allocation_gib[node] * HUGEPAGE_SIZE_MIB
        consumed = node_host_cores + node_shared_cores
        if consumed >= len(core_groups):
            raise ValueError(
                f"NUMA node {node} has {len(core_groups)} cores; host plus shared "
                f"reservation consumes {consumed}"
            )
        node_memory = memory_mib[node]
        if node_host_memory >= node_memory:
            raise ValueError(
                f"NUMA node {node} has {node_memory} MiB; host reservation is "
                f"{node_host_memory} MiB"
            )
        hugepages = hugepages_1g_by_node[node]
        if hugepages < 0:
            raise ValueError("1 GB hugepage counts cannot be negative")
        available_hugepages = (node_memory - node_host_memory) // HUGEPAGE_SIZE_MIB
        if hugepages > available_hugepages:
            raise ValueError(
                f"NUMA node {node} requests {hugepages} 1 GB hugepages but only "
                f"{available_hugepages} fit after its host-memory reservation"
            )
        if reserved_hugepages_per_node > hugepages:
            raise ValueError(
                f"NUMA node {node} has only {hugepages} configured 1 GB hugepages"
            )
        plans.append(
            NodePlan(
                node=node,
                total_physical_cores=len(core_groups),
                host_physical_cores=node_host_cores,
                shared_physical_cores=node_shared_cores,
                dedicated_physical_cores=len(core_groups) - consumed,
                total_memory_mib=node_memory,
                host_memory_mib=node_host_memory,
                host_cpus=tuple(
                    cpu for group in core_groups[:node_host_cores] for cpu in group
                ),
                shared_cpus=tuple(
                    cpu
                    for group in core_groups[node_host_cores:consumed]
                    for cpu in group
                ),
                dedicated_cpus=tuple(
                    cpu for group in core_groups[consumed:] for cpu in group
                ),
                hugepages_1g=hugepages,
                reserved_hugepages_1g=reserved_hugepages_per_node,
            )
        )
    # Keep the calculation function pure; CLI orchestration supplies detected sysfs values.
    return plans


def calculate_single_vm_numa_plan(
    records: Sequence[CpuRecord],
    memory_mib: dict[int, int],
    target_node: int,
    shared_cores: int,
    host_memory_mib: int,
    reserved_hugepages: int,
    hugepages_1g_by_node: dict[int, int],
) -> list[NodePlan]:
    """Reserve one NUMA node for a single pinned VM and keep other nodes for the host."""

    if min(target_node, shared_cores, host_memory_mib, reserved_hugepages) < 0:
        raise ValueError("single-VM NUMA sizing inputs cannot be negative")
    if host_memory_mib % HUGEPAGE_SIZE_MIB:
        raise ValueError("host memory must be a whole number of GiB")

    node_cores = group_node_cores(records)
    nodes = sorted(node_cores)
    if target_node not in node_cores:
        raise ValueError(
            f"--single-vm-numa-node {target_node} is not a detected NUMA node"
        )
    if len(nodes) < 2:
        raise ValueError("--single-vm-numa-node requires at least two NUMA nodes")
    if set(hugepages_1g_by_node) != set(nodes):
        raise ValueError(
            "--hugepages-1g must specify each detected NUMA node exactly once"
        )
    if shared_cores < 1:
        raise ValueError(
            "--single-vm-numa-node requires at least one shared core for emulator work"
        )
    target_groups = node_cores[target_node]
    if shared_cores >= len(target_groups):
        raise ValueError(
            f"NUMA node {target_node} has {len(target_groups)} physical cores; "
            "shared cores must leave at least one core for the VM"
        )

    non_target_nodes = [node for node in nodes if node != target_node]
    non_target_pages = {
        node: hugepages_1g_by_node[node]
        for node in non_target_nodes
        if hugepages_1g_by_node[node]
    }
    if non_target_pages:
        values = ", ".join(
            f"node {node}={count}" for node, count in sorted(non_target_pages.items())
        )
        raise ValueError(
            "single-VM NUMA mode requires zero 1 GB hugepages on non-target "
            f"nodes ({values})"
        )
    target_pages = hugepages_1g_by_node[target_node]
    if target_pages < 1:
        raise ValueError(
            f"NUMA node {target_node} requires at least one 1 GB hugepage"
        )
    if reserved_hugepages > target_pages:
        raise ValueError(
            f"NUMA node {target_node} has only {target_pages} configured 1 GB hugepages"
        )
    if target_pages > memory_mib[target_node] // HUGEPAGE_SIZE_MIB:
        raise ValueError(
            f"NUMA node {target_node} requests {target_pages} 1 GB hugepages but only "
            f"{memory_mib[target_node] // HUGEPAGE_SIZE_MIB} fit"
        )

    host_memory_gib = host_memory_mib // HUGEPAGE_SIZE_MIB
    memory_capacities = {
        node: memory_mib[node] // HUGEPAGE_SIZE_MIB
        for node in non_target_nodes
    }
    host_memory_allocation = distribute_total(
        host_memory_gib, memory_capacities, 0
    )

    plans: list[NodePlan] = []
    for node in nodes:
        groups = node_cores[node]
        if node == target_node:
            host_groups: list[tuple[int, ...]] = []
            shared_groups = groups[:shared_cores]
            dedicated_groups = groups[shared_cores:]
            node_host_memory = 0
            node_reserved_pages = reserved_hugepages
        else:
            host_groups = groups
            shared_groups = []
            dedicated_groups = []
            node_host_memory = host_memory_allocation[node] * HUGEPAGE_SIZE_MIB
            node_reserved_pages = 0
        plans.append(
            NodePlan(
                node=node,
                total_physical_cores=len(groups),
                host_physical_cores=len(host_groups),
                shared_physical_cores=len(shared_groups),
                dedicated_physical_cores=len(dedicated_groups),
                total_memory_mib=memory_mib[node],
                host_memory_mib=node_host_memory,
                host_cpus=tuple(cpu for group in host_groups for cpu in group),
                shared_cpus=tuple(cpu for group in shared_groups for cpu in group),
                dedicated_cpus=tuple(cpu for group in dedicated_groups for cpu in group),
                hugepages_1g=hugepages_1g_by_node[node],
                reserved_hugepages_1g=node_reserved_pages,
            )
        )
    return plans


def validate_single_vm_request(
    plans: Sequence[NodePlan],
    target_node: int,
    vm_vcpus: int | None,
    vm_memory_mib: int | None,
    require_smt_siblings: bool,
) -> tuple[int, int]:
    """Validate requested VM capacity and return resolved flavor vCPUs and RAM."""

    target_plan = next(
        (plan for plan in plans if plan.node == target_node), None
    )
    if target_plan is None:
        raise ValueError(f"NUMA node {target_node} is absent from the resource plan")
    maximum_vcpus = len(target_plan.dedicated_cpus)
    maximum_memory_mib = (
        target_plan.hugepages_1g - target_plan.reserved_hugepages_1g
    ) * HUGEPAGE_SIZE_MIB
    resolved_vcpus = maximum_vcpus if vm_vcpus is None else vm_vcpus
    resolved_memory_mib = (
        maximum_memory_mib if vm_memory_mib is None else vm_memory_mib
    )
    if resolved_vcpus < 1 or resolved_vcpus > maximum_vcpus:
        raise ValueError(
            f"--vm-vcpus must be between 1 and {maximum_vcpus} for NUMA node "
            f"{target_node}"
        )
    threads_per_core = (
        maximum_vcpus // target_plan.dedicated_physical_cores
        if target_plan.dedicated_physical_cores
        else 1
    )
    if require_smt_siblings and resolved_vcpus % threads_per_core:
        raise ValueError(
            f"--vm-vcpus must be a multiple of {threads_per_core} when "
            "--with-smt requires complete sibling groups"
        )
    if resolved_memory_mib < HUGEPAGE_SIZE_MIB:
        raise ValueError("--vm-memory-mib must be at least 1024 for 1 GB hugepages")
    if resolved_memory_mib % HUGEPAGE_SIZE_MIB:
        raise ValueError("--vm-memory-mib must be a whole number of GiB")
    if resolved_memory_mib > maximum_memory_mib:
        raise ValueError(
            f"--vm-memory-mib cannot exceed {maximum_memory_mib} MiB on NUMA "
            f"node {target_node}"
        )
    return resolved_vcpus, resolved_memory_mib


@dataclass(frozen=True)
class Sizing:
    """Resolved sizing inputs and where each value came from."""

    host_cores: int
    shared_cores: int
    host_memory_mib: int
    reserved_hugepages: int
    sources: tuple[str, str, str, str]


def distribute_total(
    total: int,
    capacities: dict[int, int],
    minimum_per_node: int,
) -> dict[int, int]:
    """Distribute a host-wide total proportionally within per-node capacities."""

    if total < minimum_per_node * len(capacities):
        raise ValueError(
            f"total {total} cannot provide the required minimum of "
            f"{minimum_per_node} on each of {len(capacities)} NUMA nodes"
        )
    if total > sum(capacities.values()):
        raise ValueError(
            f"total {total} exceeds NUMA capacity {sum(capacities.values())}"
        )

    allocation = {node: minimum_per_node for node in capacities}
    remaining = total - sum(allocation.values())
    while remaining:
        eligible = [
            node for node, capacity in capacities.items()
            if allocation[node] < capacity
        ]
        if not eligible:
            raise ValueError(f"unable to distribute total {total} across NUMA nodes")
        node = max(
            eligible,
            key=lambda item: (
                capacities[item] / max(allocation[item], 1),
                capacities[item],
                -item,
            ),
        )
        allocation[node] += 1
        remaining -= 1
    return allocation


def derive_sizing(
    records: Sequence[CpuRecord],
    memory_mib: dict[int, int],
    host_cores: int | None,
    shared_cores: int | None,
    host_memory_mib: int | None,
    reserved_hugepages: int | None,
) -> Sizing:
    """Resolve host-wide policy totals without inventing topology percentages."""

    del records, memory_mib
    values = (host_cores, shared_cores, host_memory_mib, reserved_hugepages)
    defaults = (DEFAULT_HOST_CORES, 0, DEFAULT_HOST_MEMORY_MIB, 0)
    resolved = tuple(d if v is None else v for v, d in zip(values, defaults))
    # Defaults are this script's own constants, not values anyone requested for this host.
    sources = tuple("CLI override" if v is not None else "script default" for v in values)
    return Sizing(*resolved, sources)  # type: ignore[arg-type]


def detect_os_family(os_release: str) -> str:
    """Return 'debian', 'rhel', or 'unknown' from /etc/os-release content."""

    ids = " ".join(re.findall(r'^(?:ID|ID_LIKE)="?([^"\n]+)"?$', os_release, re.MULTILINE)).lower().split()
    if {"debian", "ubuntu"} & set(ids):
        return "debian"
    if {"rhel", "centos", "fedora", "rocky", "almalinux"} & set(ids):
        return "rhel"
    return "unknown"


def detected_os_name(os_release: str) -> str:
    """Return one human-readable OS name without printing all of os-release."""

    values: dict[str, str] = {}
    for raw_line in os_release.splitlines():
        key, separator, value = raw_line.partition("=")
        if separator and re.fullmatch(r"[A-Z][A-Z0-9_]*", key):
            try:
                parsed = shlex.split(value, posix=True)
            except ValueError:
                parsed = []
            values[key] = parsed[0] if len(parsed) == 1 else value.strip("\"'")
    if values.get("PRETTY_NAME"):
        return values["PRETTY_NAME"]
    if values.get("NAME"):
        version = values.get("VERSION_ID", "")
        return f"{values['NAME']} {version}".strip()
    return values.get("ID", "unknown")


def detect_iommu_arg() -> str:
    """Pick the IOMMU kernel argument from the live CPU vendor."""

    cpu_info = read_text(Path("/proc/cpuinfo")) or ""
    if "GenuineIntel" in cpu_info:
        return "intel_iommu=on"
    if "AuthenticAMD" in cpu_info:
        return "amd_iommu=on"
    return "<intel_iommu=on|amd_iommu=on>"


def parse_gpu_prestate(
    bind_script_text: str | None,
    udev_rule_present: bool,
    unit_present: bool,
    grub_text: str | None,
) -> GpuPrestate:
    """Derive prior GPU-passthrough state from the files pf9-gpu-config.sh writes."""

    slots: tuple[str, ...] = ()
    if bind_script_text:
        match = re.search(r'^SLOTS="([^"]*)"', bind_script_text, re.MULTILINE)
        if match:
            slots = tuple(slot.lower() for slot in match.group(1).split())
    iommu_in_grub = bool(
        grub_text and re.search(r"\b(intel|amd)_iommu=on\b", grub_text)
    )
    detected = bool(bind_script_text) or udev_rule_present or unit_present
    return GpuPrestate(detected, slots, iommu_in_grub)


def collect_gpu_prestate() -> GpuPrestate:
    """Read the live host for artifacts of a previous GPU passthrough run."""

    return parse_gpu_prestate(
        read_text(GPU_BIND_SCRIPT),
        GPU_UDEV_RULE.exists(),
        GPU_BIND_UNIT.exists(),
        read_text(GRUB_DEFAULT_FILE),
    )


@dataclass(frozen=True)
class SmtState:
    """SMT state read from the host at execution time (--with-smt)."""

    active: bool | None  # None when /sys/.../smt/active is unreadable
    control: str
    threads_per_core: int  # widest sibling group lscpu reports
    consistent: bool  # kernel flag agrees with the topology lscpu returned


def detect_smt_state(
    active_text: str | None, control_text: str | None, records: Sequence[CpuRecord]
) -> SmtState:
    """Combine the kernel SMT flags with the sibling widths lscpu reported."""

    widths = [len(group) for groups in group_node_cores(records).values() for group in groups]
    threads = max(widths) if widths else 1
    active = None if active_text is None else active_text.strip() == "1"
    return SmtState(
        active,
        (control_text or "unavailable").strip(),
        threads,
        active is None or active == (threads > 1),
    )


def smt_rows(smt: SmtState, plans: Sequence[NodePlan]) -> list[CheckResult]:
    """Report SMT state and what it means for the calculated CPU sets."""

    state = {True: "on", False: "off", None: "unknown (smt/active unreadable)"}[smt.active]
    host = sum(len(plan.host_cpus) for plan in plans)
    shared = sum(len(plan.shared_cpus) for plan in plans)
    dedicated = sum(len(plan.dedicated_cpus) for plan in plans)
    rows = [
        result("SMT active", "INFO", state),
        result("SMT control", "INFO", smt.control),
        result("Threads per core (lscpu)", "INFO", str(smt.threads_per_core)),
        result(
            "Sizing effect",
            "INFO",
            f"1 physical core = {smt.threads_per_core} logical CPU(s). Logical CPUs "
            f"host/shared/dedicated: {host}/{shared}/{dedicated}.\n"
            + (
                "SMT is on: reservations keep sibling pairs together; guest vCPU counts "
                "should be even with hw:cpu_thread_policy=require."
                if smt.threads_per_core > 1
                else "SMT is off or absent: every core is one CPU, sibling-pair rules do not apply."
            ),
        ),
    ]
    if not smt.consistent:
        rows.append(result(
            "SMT consistency",
            "WARN",
            f"kernel reports SMT {state} but lscpu shows {smt.threads_per_core} thread(s) per core; "
            "sizing follows lscpu (online CPUs). Re-run after the SMT change is fully applied.",
        ))
    return rows


@dataclass(frozen=True)
class ArgStatus:
    """Where one wanted kernel argument stands on this host."""

    token: str
    state: str  # found | pending | conflict | missing
    detail: str = ""


def grub_cmdline_tokens(grub_text: str) -> list[str]:
    """Tokens set by GRUB_CMDLINE_LINUX[_DEFAULT] lines, ignoring $variable references."""

    tokens: list[str] = []
    for match in re.finditer(
        r"""^\s*GRUB_CMDLINE_LINUX(?:_DEFAULT)?=(["'])(.*?)\1""", grub_text, re.MULTILINE
    ):
        tokens += [tok for tok in match.group(2).split() if not tok.startswith("$")]
    return tokens


def assess_kernel_args(wanted: Sequence[str], live_cmdline: str, grub_text: str) -> list[ArgStatus]:
    """Compare wanted args with the running cmdline and the persistent GRUB files."""

    live = live_cmdline.split()
    persistent = grub_cmdline_tokens(grub_text)
    statuses: list[ArgStatus] = []
    for token in wanted:
        key = token.partition("=")[0]
        if token in live:
            statuses.append(ArgStatus(token, "found", "running"))
        elif token in persistent:
            statuses.append(ArgStatus(token, "pending", "in GRUB files, not booted yet; reboot applies it"))
        else:
            other = [t for t in live + persistent if t.partition("=")[0] == key]
            if other:
                statuses.append(ArgStatus(token, "conflict", f"host has {', '.join(dict.fromkeys(other))}; edit manually"))
            else:
                statuses.append(ArgStatus(token, "missing"))
    return statuses


def collect_grub_cmdline_text() -> str:
    """Concatenate /etc/default/grub and its drop-ins for token parsing."""

    paths = [GRUB_DEFAULT_FILE, *sorted(GRUB_DROPIN_DIR.glob("*.cfg"))]
    return "\n".join(read_text(path) or "" for path in paths)


def kernel_args_rows_text(statuses: Sequence[ArgStatus], os_family: str) -> tuple[str, str]:
    """Return (report text, overall status) for step 4, with a plain command for the missing args."""

    labels = {"found": "FOUND   ", "pending": "PENDING ", "conflict": "CONFLICT", "missing": "MISSING "}
    lines = ["Wanted args vs host (running = /proc/cmdline, persistent = /etc/default/grub*):"]
    for item in statuses:
        lines.append(f"  {labels[item.state]} {item.token}" + (f"   ({item.detail})" if item.detail else ""))
    missing = " ".join(item.token for item in statuses if item.state == "missing")
    if any(item.state == "conflict" for item in statuses):
        overall = "WARN"
    elif missing or any(item.state == "pending" for item in statuses):
        overall = "INFO"
    else:
        overall = "OK"
    # GRUB_CMDLINE_LINUX (not _DEFAULT): pf9-gpu-config.sh rewrites _DEFAULT wholesale,
    # so args placed here survive a re-run of it.
    if not missing:
        lines.append("Nothing to add.")
    elif os_family == "debian":
        lines += [
            "Add the missing args (appends; keeps existing ones):",
            f"echo 'GRUB_CMDLINE_LINUX=\"$GRUB_CMDLINE_LINUX {missing}\"' >> /etc/default/grub.d/99-isolation.cfg",
            "update-grub",
        ]
    elif os_family == "rhel":
        lines += [
            "Add the missing args to every installed BLS kernel entry:",
            f'grubby --update-kernel=ALL --args="{missing}"',
            "grubby --info=DEFAULT | grep '^args'   # review the resulting args line",
        ]
    else:
        lines.append(f"# OS family not recognised: append to GRUB_CMDLINE_LINUX and regenerate GRUB:\n# {missing}")
    return "\n".join(lines), overall


def lookup_pci_ids(bdf: str | None) -> tuple[str, str]:
    """Read vendor:product IDs for a BDF from lspci, or return placeholders."""

    if bdf:
        out = run_command(["lspci", "-Dn", "-s", bdf])
        match = re.search(r"\b([0-9a-f]{4}):([0-9a-f]{4})\b", out.stdout)
        if out.returncode == 0 and match:
            return match.group(1), match.group(2)
    return "<VENDOR_ID>", "<PRODUCT_ID>"


def detect_pci_device_type(bdf: str | None) -> str | None:
    """Return Nova's PCI device type from sysfs, or None when unknown."""

    if not bdf:
        return None
    device_path = Path(f"/sys/bus/pci/devices/{bdf}")
    if not device_path.exists():
        return None
    if (device_path / "physfn").exists():
        return "type-VF"
    total_vfs = (read_text(device_path / "sriov_totalvfs") or "0").strip()
    try:
        return "type-PF" if int(total_vfs) > 0 else "type-PCI"
    except ValueError:
        return None


def interface_host_use_reasons(interface: str) -> list[str]:
    """Return live evidence that a network interface is still used by the host."""

    reasons: list[str] = []
    for family, label in (("-4", "IPv4"), ("-6", "IPv6")):
        # Any IPv6-enabled link carries an fe80::/64 address and route automatically; that
        # is not host use, so IPv6 is judged on global addresses and non-link-local routes.
        scope_filter = ["scope", "global"] if family == "-6" else []
        addresses = run_command(
            ["ip", family, "-o", "address", "show", "dev", interface, *scope_filter]
        )
        if addresses.returncode != 0:
            reasons.append(f"unable to inspect {label} addresses on {interface}")
        elif addresses.stdout:
            reasons.append(f"{interface} has {label} addresses")

        routes = run_command(["ip", family, "-o", "route", "show", "dev", interface])
        route_lines = [
            line for line in routes.stdout.splitlines()
            if not (family == "-6" and line.startswith("fe80:"))
        ]
        if routes.returncode != 0:
            reasons.append(f"unable to inspect {label} routes on {interface}")
        elif route_lines:
            reasons.append(f"{interface} has {label} routes")

    master = Path(f"/sys/class/net/{interface}/master")
    if master.exists():
        try:
            reasons.append(f"{interface} is enslaved to {master.resolve(strict=True).name}")
        except OSError:
            reasons.append(f"unable to resolve the master of {interface}")

    net_root = Path("/sys/class/net")
    try:
        children = sorted(
            path.name
            for path in net_root.iterdir()
            if (path / f"lower_{interface}").exists()
        )
    except OSError:
        reasons.append("unable to inspect child network interfaces")
    else:
        if children:
            reasons.append(f"{interface} has child interfaces: {', '.join(children)}")

    ovs_database = Path("/etc/openvswitch/conf.db")
    if ovs_database.exists():
        ovs = run_command(["ovs-vsctl", "port-to-br", interface])
        if ovs.returncode == 0 and ovs.stdout:
            reasons.append(f"{interface} is attached to OVS bridge {ovs.stdout}")
        elif ovs.returncode == 127:
            reasons.append("OVS configuration exists but ovs-vsctl is unavailable")

    return reasons


def pci_binding_safety(bdf: str | None) -> tuple[bool, str]:
    """Conservatively block vfio binding when live host use cannot be excluded."""

    if not bdf:
        return False, "no --pci-bdf supplied"
    device_path = Path(f"/sys/bus/pci/devices/{bdf}")
    if not device_path.exists():
        return False, f"{bdf} is not present in sysfs"
    interfaces = sorted(path.name for path in (device_path / "net").glob("*"))
    for interface in interfaces:
        reasons = interface_host_use_reasons(interface)
        if reasons:
            return False, "; ".join(reasons)
    enabled_vfs_text = (read_text(device_path / "sriov_numvfs") or "0").strip()
    try:
        enabled_vfs = int(enabled_vfs_text)
    except ValueError:
        return False, f"invalid sriov_numvfs value: {enabled_vfs_text}"
    if enabled_vfs:
        return False, f"{bdf} currently has {enabled_vfs} enabled VFs"
    group_link = device_path / "iommu_group"
    try:
        members = sorted(path.name for path in (group_link / "devices").iterdir())
    except OSError:
        return False, f"{bdf} has no readable IOMMU group"
    if members != [bdf]:
        return False, f"IOMMU group also contains: {', '.join(members)}"
    return True, "no live IP/route/master/child/OVS/VF use found; IOMMU group is isolated"


def extract_cmdline_parameters(cmdline: str) -> dict[str, list[str]]:
    """Parse kernel command-line tokens without discarding duplicate keys."""

    parameters: dict[str, list[str]] = {}
    for token in shlex.split(cmdline):
        key, separator, value = token.partition("=")
        parameters.setdefault(key, []).append(value if separator else "")
    return parameters


def read_pci_numa_node(bdf: str) -> str:
    """Return the sysfs NUMA node of a PCI device ('-1' or 'unknown' when not bound to one)."""

    return (read_text(Path(f"/sys/bus/pci/devices/{bdf}/numa_node")) or "unknown").strip()


def _pci_driver(bdf: str) -> str:
    """Return the bound driver name for a PCI function."""

    try:
        return Path(f"/sys/bus/pci/devices/{bdf}/driver").resolve(strict=True).name
    except OSError:
        return "unbound"


def _iommu_group_details(bdf: str) -> tuple[str, tuple[str, ...]]:
    """Return the IOMMU group number and its member BDFs."""

    link = Path(f"/sys/bus/pci/devices/{bdf}/iommu_group")
    try:
        group = link.resolve(strict=True).name
        members = tuple(sorted(path.name for path in (link / "devices").iterdir()))
    except OSError:
        return "unavailable", ()
    return group, members


def collect_nvidia_gpu_targets(
    gpu_prestate: GpuPrestate | None = None, bdfs: Sequence[str] | None = None
) -> list[PciTarget]:
    """Discover NVIDIA display/3D controllers and resolve their PCI NUMA locality.

    Only NVIDIA GPUs are supported with PCD in this release, so every other device is
    skipped. ``bdfs`` (--pci-gpu) narrows the result to the listed NVIDIA GPUs.
    """

    inventory = run_command(["lspci", "-Dnnk"])
    if inventory.returncode != 0:
        return []
    gpu_prestate = gpu_prestate or GpuPrestate(False, (), False)
    targets: list[PciTarget] = []
    for block in re.split(r"\n(?=[0-9a-fA-F]{4}:)", inventory.stdout):
        first_line = block.splitlines()[0] if block else ""
        id_matches = re.findall(r"\[([0-9a-fA-F]{4}):([0-9a-fA-F]{4})\]", first_line)
        bdf = first_line.split()[0].lower() if first_line else ""
        if not re.search(GPU_CLASS_PATTERN, first_line, re.I):
            continue
        if not id_matches or id_matches[-1][0].lower() != NVIDIA_VENDOR_ID:
            continue
        if bdfs is not None and bdf not in {item.lower() for item in bdfs}:
            continue
        vendor, product = (value.lower() for value in id_matches[-1])
        verbose = run_command(["lspci", "-Dvv", "-s", bdf])
        numa_match = re.search(r"^\s*NUMA node:\s*(-?\d+)\s*$", verbose.stdout, re.MULTILINE)
        lspci_node = numa_match.group(1) if numa_match else "unknown"
        sysfs_node = read_pci_numa_node(bdf)
        conflict = (
            lspci_node != "unknown"
            and sysfs_node != "unknown"
            and lspci_node != sysfs_node
        )
        numa_node = "unknown" if conflict else (
            lspci_node if lspci_node != "unknown" else sysfs_node
        )
        driver_match = re.search(r"^\s*Kernel driver in use:\s*(.+)$", block, re.MULTILINE)
        driver = driver_match.group(1).strip() if driver_match else _pci_driver(bdf)
        group, members = _iommu_group_details(bdf)
        non_vfio_members = [member for member in members if _pci_driver(member) != "vfio-pci"]
        owned = bdf in gpu_prestate.slots
        safe = (driver == "vfio-pci" or owned) and group != "unavailable" and not conflict
        reasons: list[str] = []
        if conflict:
            reasons.append(f"NUMA conflict: lspci={lspci_node}, sysfs={sysfs_node}")
        if driver != "vfio-pci" and not owned:
            reasons.append(f"driver is {driver}, not vfio-pci")
        if group == "unavailable":
            reasons.append("IOMMU group unavailable")
        elif non_vfio_members:
            # A group is viable only when every member is detached from host drivers.
            safe = False
            reasons.append("IOMMU group members not using vfio-pci: " + ", ".join(non_vfio_members))
        if not reasons:
            reasons.append("GPU and all IOMMU-group members are bound to vfio-pci")
        # Drop only the leading BDF token; a domain-qualified BDF itself contains colons.
        description = first_line.split(None, 1)[1] if " " in first_line else first_line
        targets.append(
            PciTarget(
                bdf, (vendor, product), "type-PCI", safe, "; ".join(reasons),
                numa_node, "gpu", description, driver,
                f"group {group}: {', '.join(members)}" if members else "unavailable",
            )
        )
    return targets


def collect_nic_targets(bdfs: Sequence[str] | None = None) -> list[PciTarget]:
    """Discover every Ethernet/Network controller from lspci with its readiness and NUMA node.

    With ``bdfs`` (--pci-nic) the listed devices are returned whatever their class.
    """

    inventory = run_command(["lspci", "-Dnnk"])
    if inventory.returncode != 0:
        return []
    targets: list[PciTarget] = []
    for block in re.split(r"\n(?=[0-9a-fA-F]{4}:)", inventory.stdout):
        first_line = block.splitlines()[0] if block else ""
        if bdfs is not None:
            if not first_line or first_line.split()[0].lower() not in {item.lower() for item in bdfs}:
                continue
        elif not re.search(r"Ethernet controller|Network controller", first_line, re.I):
            continue
        id_matches = re.findall(r"\[([0-9a-fA-F]{4}):([0-9a-fA-F]{4})\]", first_line)
        if not id_matches:
            continue
        bdf = first_line.split()[0].lower()
        vendor, product = (value.lower() for value in id_matches[-1])
        safe, reason = pci_binding_safety(bdf)
        driver_match = re.search(r"^\s*Kernel driver in use:\s*(.+)$", block, re.MULTILINE)
        driver = driver_match.group(1).strip() if driver_match else _pci_driver(bdf)
        group, members = _iommu_group_details(bdf)
        device_path = Path(f"/sys/bus/pci/devices/{bdf}")
        total_vfs = (read_text(device_path / "sriov_totalvfs") or "0").strip()
        enabled_vfs = (read_text(device_path / "sriov_numvfs") or "0").strip()
        unused = safe or iommu_only_block(reason)
        if unused and not safe and "has no readable IOMMU group" in reason:
            reason += " (IOMMU not enabled yet? step 4 adds the kernel args and needs a reboot)"
        targets.append(
            PciTarget(
                bdf, (vendor, product), detect_pci_device_type(bdf), safe, reason,
                read_pci_numa_node(bdf), "nic", first_line.split(None, 1)[1] if " " in first_line else first_line,
                driver,
                f"group {group}: {', '.join(members)}" if members else "unavailable",
                f"{enabled_vfs}/{total_vfs}",
                unused,
            )
        )
    return targets


def collect_all_gpus() -> list[PciTarget]:
    """List every GPU/display controller in lspci, any vendor (used by --list-pci and to
    report unsupported non-NVIDIA GPUs). NVIDIA entries are the supported ones."""

    inventory = run_command(["lspci", "-Dnnk"])
    if inventory.returncode != 0:
        return []
    gpus: list[PciTarget] = []
    for block in re.split(r"\n(?=[0-9a-fA-F]{4}:)", inventory.stdout):
        first_line = block.splitlines()[0] if block else ""
        if not re.search(GPU_CLASS_PATTERN, first_line, re.I):
            continue
        id_matches = re.findall(r"\[([0-9a-fA-F]{4}):([0-9a-fA-F]{4})\]", first_line)
        if not id_matches:
            continue
        bdf = first_line.split()[0].lower()
        vendor, product = (value.lower() for value in id_matches[-1])
        driver_match = re.search(r"^\s*Kernel driver in use:\s*(.+)$", block, re.MULTILINE)
        supported = vendor == NVIDIA_VENDOR_ID
        gpus.append(PciTarget(
            bdf, (vendor, product), "type-PCI", supported,
            "NVIDIA GPU" if supported else NVIDIA_ONLY_MESSAGE,
            read_pci_numa_node(bdf), "gpu",
            first_line.split(None, 1)[1] if " " in first_line else first_line,
            driver_match.group(1).strip() if driver_match else _pci_driver(bdf),
        ))
    return gpus


def drop_unsupported_gpu_bdfs(
    bdfs: Sequence[str], unsupported_gpus: Sequence[PciTarget]
) -> tuple[list[str], list[str]]:
    """Split BDFs into (kept, ignored) where ignored are discovered non-NVIDIA GPUs."""

    unsupported = {gpu.bdf for gpu in unsupported_gpus if gpu.bdf}
    return (
        [bdf for bdf in bdfs if bdf not in unsupported],
        [bdf for bdf in bdfs if bdf in unsupported],
    )


def unsupported_gpu_row(
    other_gpus: Sequence[PciTarget], passed_bdfs: Sequence[str]
) -> CheckResult:
    """Message row for non-NVIDIA GPUs: discovered ones and any passed on the command line."""

    lines = [NVIDIA_ONLY_MESSAGE]
    lines += [f"  {gpu.bdf} {gpu.description}" for gpu in other_gpus]
    if passed_bdfs:
        lines.append(f"Passed on the command line and ignored: {', '.join(passed_bdfs)}")
    return result("Non-NVIDIA GPU ignored", "WARN", "\n".join(lines))


def nic_listing_rows(nics: Sequence[PciTarget]) -> list[CheckResult]:
    """--list-pci: every NIC with whether the host uses it."""

    if not nics:
        return [result("NICs", "WARN", "no Ethernet/Network controller found in lspci -Dnnk output")]
    rows: list[CheckResult] = []
    for nic in nics:
        if nic.safe:
            usage, status = "unused by the host and passthrough-ready", "OK"
        elif nic.unused:
            usage, status = f"unused by the host, not passthrough-ready yet: {nic.reason}", "WARN"
        else:
            usage, status = f"in use by the host: {nic.reason}", "INFO"
        rows.append(result(
            nic.bdf or "NIC", status,
            f"NIC: {nic.description}\n"
            f"PCI IDs: {nic.ids[0]}:{nic.ids[1]}    Nova device type: {nic.device_type or 'unknown'}\n"
            f"Driver in use: {nic.driver or 'unknown'}\n"
            f"NUMA node: {nic.numa_node}\n"
            f"SR-IOV VFs (enabled/total): {nic.sriov or '-'}\n"
            f"Host use: {usage}",
        ))
    return rows


def gpu_listing_rows(gpus: Sequence[PciTarget]) -> list[CheckResult]:
    """--list-pci: every GPU of any vendor; non-NVIDIA ones carry the support comment."""

    if not gpus:
        return [result("GPUs", "WARN", "no GPU/display controller found in lspci -Dnnk output")]
    rows: list[CheckResult] = []
    for gpu in gpus:
        supported = gpu.ids[0] == NVIDIA_VENDOR_ID
        rows.append(result(
            gpu.bdf or "GPU", "OK" if supported else "WARN",
            f"GPU: {gpu.description}\n"
            f"PCI IDs: {gpu.ids[0]}:{gpu.ids[1]}\n"
            f"Driver in use: {gpu.driver or 'unknown'}\n"
            f"NUMA node: {gpu.numa_node}\n"
            + (
                "Comment: NVIDIA GPU, supported with PCD in this release."
                if supported else
                "Comment: Nvidia GPUs are supported with PCD in this release; this GPU is not, "
                "so it is ignored by this tool."
            ),
        ))
    return rows


def auto_select_nic_bdfs(
    nics: Sequence[PciTarget], single_vm_numa_node: int | None = None
) -> list[str]:
    """Pick NICs unused by the host; with a single-VM node, only those local to it.

    Unused NICs that are not passthrough-ready yet (for example IOMMU still off) are
    included: the setup commands then show what blocks them.
    """

    return [
        nic.bdf for nic in nics
        if nic.unused and nic.bdf
        and (single_vm_numa_node is None or nic.numa_node == str(single_vm_numa_node))
    ]


def pci_device_rows(devices: Sequence[PciTarget], plans: Sequence[NodePlan]) -> list[CheckResult]:
    """Render one detail row per discovered GPU/NIC: IDs, driver, NUMA, IOMMU, readiness, capacity."""

    if not devices:
        return [result(
            "PCI devices", "WARN",
            "no NIC unused by the host and no NVIDIA GPU found in lspci -Dnnk output",
        )]
    plan_by_node = {str(plan.node): plan for plan in plans}
    rows: list[CheckResult] = []
    for device in devices:
        plan = plan_by_node.get(device.numa_node)
        if plan is None:
            locality = f"No calculated resource plan exists for NUMA node {device.numa_node}."
        elif not plan.dedicated_cpus:
            locality = f"NUMA node {plan.node} has no dedicated CPUs in the current plan."
        else:
            locality = (
                f"Dedicated CPUs on node {plan.node}: {compress_cpu_list(plan.dedicated_cpus)}\n"
                f"Guest-available 1 GB pages: {plan.hugepages_1g - plan.reserved_hugepages_1g}"
            )
        lines = [
            f"{'NVIDIA GPU' if device.kind == 'gpu' else 'NIC'}: {device.description}",
            f"PCI IDs: {device.ids[0]}:{device.ids[1]}    Nova device type: {device.device_type or 'unknown'}",
            f"Driver in use: {device.driver or 'unknown'}",
            f"NUMA node: {device.numa_node}",
            f"IOMMU: {device.iommu_group or 'unavailable'}",
        ]
        if device.sriov:
            lines.append(f"SR-IOV VFs (enabled/total): {device.sriov}")
        lines += [f"Passthrough readiness: {device.reason}", locality]
        rows.append(result(
            device.bdf or "PCI device",
            "OK" if device.safe and plan is not None and plan.dedicated_cpus else "WARN",
            "\n".join(lines),
        ))
    return rows


def _node_is_known(node: str) -> bool:
    return node.lstrip("-").isdigit() and int(node) >= 0


def build_alias_names(
    alias_groups: dict[tuple[str, str, str], list[PciTarget]],
) -> dict[tuple[str, str, str], str]:
    """Name one Nova PCI alias per (vendor, product, type); placeholders when IDs/type are unknown."""

    names: dict[tuple[str, str, str], str] = {}
    for index, key in enumerate(alias_groups, start=1):
        vendor, product, device_type = key
        if "<" in vendor + product + device_type:
            names[key] = "<ALIAS_NAME>" if len(alias_groups) == 1 else f"<ALIAS_NAME_{index}>"
            continue
        suffix = {"type-PCI": "pci", "type-PF": "pf", "type-VF": "vf"}[device_type]
        prefix = "gpu" if all(target.kind == "gpu" for target in alias_groups[key]) else "pci"
        names[key] = f"{prefix}_{vendor}_{product}_{suffix}"
    return names


@dataclass(frozen=True)
class PlacementOption:
    """One way to boot the VM with the chosen GPU/NIC combination."""

    title: str
    why: str
    tradeoff: str
    hosts: tuple[str, ...]  # host NUMA nodes the guest spans
    policy: tuple[tuple[str, str], ...]  # (bdf, numa_policy) per device
    single_node: str | None  # value for --single-vm-numa-node; None for multi-domain
    recommended: bool = False


@dataclass(frozen=True)
class PlacementContext:
    """Sizing facts the placement options need to render a flavor."""

    vcpus: str = "<VCPUS>"
    memory_mib: str = "<RAM_MIB>"
    sized_for_node: int | None = None  # node the vcpus/memory were validated against
    hugepages_configured: bool = True
    thread_property: str = ""  # e.g. " --property hw:cpu_thread_policy=require"
    shared_cpus: bool = False  # cpu_shared_set exists, so emulator threads can share it


def placement_options(devices: Sequence[PciTarget]) -> list[PlacementOption]:
    """Derive the placement options for a device combination from where each device sits.

    All devices on one host node -> one single-domain option. Devices spanning nodes ->
    a multi-domain option (every device local) plus one single-domain alternative per
    node, where devices on other nodes fall back to numa_policy=preferred. A device
    whose NUMA node is unknown can never be guaranteed local, so it is always preferred.
    """

    placed = [device for device in devices if device.bdf]
    nodes = sorted(
        {d.numa_node for d in placed if _node_is_known(d.numa_node)}, key=int
    )
    if not nodes:
        return []

    def policies(local: str | None) -> tuple[tuple[str, str], ...]:
        return tuple(
            (
                d.bdf or "",
                "required"
                if _node_is_known(d.numa_node) and (local is None or d.numa_node == local)
                else "preferred",
            )
            for d in placed
        )

    if len(nodes) == 1:
        return [PlacementOption(
            f"Single NUMA domain on node {nodes[0]}",
            f"every selected device is local to node {nodes[0]}, so GPU and NIC DMA stay NUMA-local",
            f"all pinned CPUs and 1 GB pages come from node {nodes[0]} alone",
            (nodes[0],), policies(nodes[0]), nodes[0], True,
        )]
    options = [PlacementOption(
        f"Multi NUMA domain across nodes {', '.join(nodes)}",
        "every device stays local to its own node (numa_policy=required on every alias)",
        f"dedicated CPUs and 1 GB pages are consumed on every one of nodes {', '.join(nodes)}",
        tuple(nodes), policies(None), None, True,
    )]
    for node in nodes:
        remote = [d for d in placed if d.numa_node != node]
        options.append(PlacementOption(
            f"Single NUMA domain on node {node}",
            f"keeps all pinned CPUs and memory on node {node}; devices there stay local",
            "remote device(s) "
            + ", ".join(f"{d.bdf} (node {d.numa_node})" for d in remote)
            + " use numa_policy=preferred, so their DMA crosses the inter-socket link",
            (node,), policies(node), node, False,
        ))
    return options


def render_placement_option(
    index: int,
    option: PlacementOption,
    devices: Sequence[PciTarget],
    plans: Sequence[NodePlan],
    context: PlacementContext,
    single_vm_numa_node: int | None,
    left_out: Sequence[PciTarget] = (),
) -> CheckResult:
    """Render one option as labelled facts plus copy-pasteable config and flavor commands."""

    placed = [device for device in devices if device.bdf]
    policy = dict(option.policy)
    groups: dict[tuple[str, str, str], list[PciTarget]] = {}
    for device in placed:
        key = (*device.ids, device.device_type or "<type-PCI|type-PF|type-VF>")
        groups.setdefault(key, []).append(device)
    names = build_alias_names(groups)

    def group_policy(group: Sequence[PciTarget]) -> str:
        # An alias is shared by every device with the same IDs/type, so one remote
        # member relaxes the whole alias.
        return "preferred" if any(policy.get(d.bdf or "") == "preferred" for d in group) else "required"

    def key_of(device: PciTarget) -> tuple[str, str, str]:
        return (*device.ids, device.device_type or "<type-PCI|type-PF|type-VF>")

    plan_by_node = {str(plan.node): plan for plan in plans}
    no_capacity = [
        node for node in option.hosts
        if not (plan_by_node.get(node) and plan_by_node[node].dedicated_cpus)
    ]
    if option.single_node is not None:
        run_with = f"--single-vm-numa-node {option.single_node}"
        fits = single_vm_numa_node is not None and str(single_vm_numa_node) == option.single_node
        if not fits:
            run_with += (
                f"   <- this run is sized for node {single_vm_numa_node}; re-run with this flag"
                if single_vm_numa_node is not None
                else "   <- re-run with this flag to size this node"
            )
        run_with += (
            f"\n              (also give 1 GB pages only to node {option.single_node}: "
            f"--hugepages-1g {option.single_node}:<COUNT> and 0 on every other node)"
        )
    else:
        run_with = "omit --single-vm-numa-node (multi-domain sizing)"
        fits = single_vm_numa_node is None and not no_capacity
        if single_vm_numa_node is not None:
            run_with += f"   <- this run used --single-vm-numa-node {single_vm_numa_node}; re-run without it"
        elif no_capacity:
            run_with += f"   <- current plan has no dedicated CPUs on node(s) {', '.join(no_capacity)}"

    blockers = [d for d in placed if not d.safe]
    mixed = [
        f"{names[key]} spans nodes {', '.join(sorted({d.numa_node for d in group}))}"
        for key, group in groups.items()
        if len({d.numa_node for d in group}) > 1
    ]
    unknown = [d.bdf for d in placed if not _node_is_known(d.numa_node)]

    sized_here = (
        option.single_node is not None
        and context.sized_for_node is not None
        and str(context.sized_for_node) == option.single_node
    )
    vcpus = context.vcpus if sized_here else "<VCPUS>"
    memory = context.memory_mib if sized_here else "<RAM_MIB>"
    emulator = " \\\n        --property hw:emulator_threads_policy=share" if context.shared_cpus else ""

    lines = [
        f"Placement : {option.title}",
        f"Run with  : {run_with}",
        f"Why       : {option.why}",
        f"Trade-off : {option.tradeoff}",
        "Devices   :",
    ]
    for device in placed:
        key = key_of(device)
        lines.append(
            f"    {'GPU' if device.kind == 'gpu' else 'NIC'} {device.bdf}  node {device.numa_node:<7}"
            f" numa_policy={group_policy(groups[key]):<10} alias={names[key]}"
        )
    for device in left_out:
        lines.append(f"    left out ({'GPU' if device.kind == 'gpu' else 'NIC'} {device.bdf}, node {device.numa_node}): not on this node")
    if blockers:
        lines.append("Readiness : BLOCKED until resolved, do not apply yet:")
        lines += [f"    - {d.bdf}: {d.reason}" for d in blockers]
    else:
        lines.append("Readiness : OK, every selected device passed the passthrough checks")
    for note in mixed:
        lines.append(
            f"Note      : alias {note}; Nova takes the requested count from the node the guest runs on."
        )
    if unknown:
        lines.append(
            f"Note      : NUMA node unknown for {', '.join(unknown)}; they are set to preferred "
            "because locality cannot be guaranteed. Confirm in BIOS."
        )

    lines += ["", "Compute node - add under [pci] in the PCD nova override (device_spec limits the pool to exactly these devices):"]
    for device in placed:
        if not device.safe:
            lines.append(f"    # NOT READY ({device.reason})")
        lines.append(f'    device_spec = {{"address": "{device.bdf}"}}')
    for (vendor, product, device_type), group in groups.items():
        lines.append(
            f'    alias = {{"vendor_id": "{vendor}", "product_id": "{product}", "device_type": "{device_type}", '
            f'"numa_policy": "{group_policy(group)}", "name": "{names[(vendor, product, device_type)]}"}}'
        )
    lines += [
        "",
        "Controller nova.conf - same alias lines under [pci]; add PciPassthroughFilter to [filter_scheduler] enabled_filters.",
        "",
        "Flavor (boots the VM with exactly this combination):",
        f"    openstack flavor create <FLAVOR_NAME> --vcpus {vcpus} --ram {memory} --disk <DISK_GIB>",
    ]
    properties = [
        "--property hw:cpu_policy=dedicated",
        "--property hw:mem_page_size=1GB",
        f"--property hw:numa_nodes={len(option.hosts)}",
        "--property pci_passthrough:alias="
        + ",".join(f"{names[key]}:{len(group)}" for key, group in groups.items()),
    ]
    if not context.hugepages_configured:
        lines.append("    # BLOCKED: configure per-node 1 GiB hugepages before creating this flavor.")
    lines.append(
        "    openstack flavor set <FLAVOR_NAME> \\\n        "
        + " \\\n        ".join(properties)
        + (context.thread_property.replace(" --property", " \\\n        --property", 1) if context.thread_property else "")
        + emulator
    )
    if len(option.hosts) > 1:
        lines.append(
            "    # Guest vCPUs and RAM are split evenly across the guest NUMA cells; use hw:numa_cpus.N / "
            "hw:numa_mem.N for an uneven split."
        )
    if vcpus.startswith("<") or memory.startswith("<"):
        lines.append("    # Set <VCPUS>/<RAM_MIB> after sizing this layout (see the sizing flags).")

    # OK = nothing stops applying it: no blockers, and either this run was sized for it or it
    # is the single-domain recommendation (whose "Run with" line already says to re-run).
    ok = not blockers and (fits or (option.recommended and option.single_node is not None))
    return result(
        f"Option {index}"
        f"{' (recommended)' if option.recommended else ''}"
        f"{' (matches this run)' if fits else ''}",
        "OK" if ok else "WARN",
        "\n".join(lines),
    )


def numa_placement_recommendation(
    gpus: Sequence[PciTarget],
    nics: Sequence[PciTarget],
    plans: Sequence[NodePlan],
    single_vm_numa_node: int | None = None,
    *,
    selected_gpus: Sequence[PciTarget] | None = None,
    selected_nics: Sequence[PciTarget] | None = None,
    context: PlacementContext | None = None,
) -> list[CheckResult]:
    """Recommend how to boot the VM from where lspci/sysfs placed each device.

    ``gpus``/``nics`` are everything discovered (used for the per-node picture).
    ``selected_*`` (from --pci-gpu/--pci-nic) pin the exact combination to plan for; a
    kind left as None falls back to every discovered GPU / every passthrough-ready NIC.
    Without any selection each node holding both a GPU and a ready NIC gets its own
    single-domain recommendation.
    """

    context = context or PlacementContext()
    plan_by_node = {str(plan.node): plan for plan in plans}
    unused_nics = [nic for nic in nics if nic.unused]
    ready_nics = [nic for nic in unused_nics if nic.safe]
    pending_nics = [nic for nic in unused_nics if not nic.safe]
    busy_nics = [nic for nic in nics if not nic.unused]
    explicit = selected_gpus is not None or selected_nics is not None
    chosen_gpus = list(selected_gpus) if selected_gpus is not None else list(gpus)
    chosen_nics = list(selected_nics) if selected_nics is not None else unused_nics
    candidates = [*chosen_gpus, *chosen_nics]

    def names(devices: Iterable[PciTarget]) -> str:
        return ", ".join(device.bdf or "<unknown>" for device in devices) or "-"

    def at(devices: Iterable[PciTarget], node: str) -> list[PciTarget]:
        return [d for d in devices if d.numa_node == node]

    def capacity(node: str) -> str:
        plan = plan_by_node.get(node)
        if plan is None:
            return "no calculated plan for this node"
        if not plan.dedicated_cpus:
            return "no dedicated CPUs in the current plan"
        return (
            f"{len(plan.dedicated_cpus)} dedicated logical CPUs ({compress_cpu_list(plan.dedicated_cpus)}), "
            f"{plan.hugepages_1g - plan.reserved_hugepages_1g} guest 1 GB pages"
        )

    rows = [result(
        "Per-node placement", "INFO",
        "\n".join(
            f"NUMA node {node}:\n"
            f"      GPU:         {names(at(gpus, node))}\n"
            f"      NIC ready:   {names(at(ready_nics, node))}\n"
            + (
                f"      NIC pending: {names(at(pending_nics, node))}   (unused, IOMMU not ready)\n"
                if at(pending_nics, node) else ""
            )
            + f"      NIC in use:  {names(at(busy_nics, node))}\n"
            f"      Pinned CPUs: {capacity(node)}"
            for node in sorted(plan_by_node, key=int)
        ) or "no NUMA nodes in the calculated plan",
    )]
    unknown = [d for d in candidates if not _node_is_known(d.numa_node)]
    if unknown:
        rows.append(result(
            "NUMA node unknown", "WARN",
            f"{names(unknown)}: sysfs/lspci report no NUMA node (-1 or missing), so locality cannot be "
            "judged. Check BIOS NUMA/SNC settings before choosing hw:numa_nodes.",
        ))
    if explicit:
        def listing(chosen: Sequence[PciTarget], given: bool, fallback: str) -> str:
            if not given:
                return f"<{fallback}>"
            return ", ".join(f"{d.bdf} (node {d.numa_node})" for d in chosen) or "-"
        rows.append(result(
            "Selected devices", "INFO",
            "Exact combination requested with --pci-gpu / --pci-nic:\n"
            f"      GPU: {listing(chosen_gpus, selected_gpus is not None, 'not given: using every discovered GPU')}\n"
            f"      NIC: {listing(chosen_nics, selected_nics is not None, 'not given: using every passthrough-ready NIC')}",
        ))

    gpu_nodes = {d.numa_node for d in chosen_gpus if _node_is_known(d.numa_node)}
    nic_nodes = {d.numa_node for d in chosen_nics if _node_is_known(d.numa_node)}
    colocated = sorted(gpu_nodes & nic_nodes, key=int)
    option_sets: list[tuple[list[PciTarget], list[PciTarget], list[PlacementOption]]] = []
    if explicit:
        option_sets.append((candidates, [], placement_options(candidates)))
    elif colocated:
        for node in colocated:
            here = at(candidates, node)
            option_sets.append((here, [d for d in candidates if d not in here], placement_options(here)))
    elif candidates:
        option_sets.append((candidates, [], placement_options(candidates)))

    if not candidates:
        rows.append(result(
            "Recommendation", "WARN",
            "No GPU or NIC to place: nothing was selected and no NVIDIA GPU or NIC unused by the host was found."
            + (f" NICs in use by the host: {names(busy_nics)}." if busy_nics else ""),
        ))
    index = 0
    for devices, left_out, options in option_sets:
        for option in options:
            index += 1
            rows.append(render_placement_option(
                index, option, devices, plans, context, single_vm_numa_node, left_out
            ))
    if not explicit and candidates and not colocated and gpu_nodes and nic_nodes:
        freeable = [n for n in busy_nics if n.numa_node in gpu_nodes]
        if freeable:
            rows.append(result(
                "Best locality", "INFO",
                f"NIC(s) {names(freeable)} sit on the GPU's node but are in use by the host; freeing one "
                "gives a single-domain VM with every device local.",
            ))
    if single_vm_numa_node is not None and candidates:
        node = str(single_vm_numa_node)
        outside = [d for d in candidates if d.numa_node != node]
        if not outside:
            rows.append(result(
                "--single-vm-numa-node check", "OK", f"Node {node} holds every candidate device."
            ))
        else:
            rows.append(result(
                "--single-vm-numa-node check", "WARN",
                f"Node {node} does not hold: {', '.join(f'{d.bdf} (node {d.numa_node})' for d in outside)}. "
                "Those need numa_policy=preferred (see the single-domain option for this node)."
                + (f" Node(s) {', '.join(colocated)} hold both a GPU and a NIC; consider --single-vm-numa-node {colocated[0]}."
                   if colocated else ""),
            ))
    return rows


def merge_targets(*groups: Sequence[PciTarget]) -> list[PciTarget]:
    """Concatenate target lists, keeping the first entry for each BDF."""

    merged: dict[str, PciTarget] = {}
    for group in groups:
        for target in group:
            merged.setdefault(target.bdf or f"<unknown-{len(merged)}>", target)
    return list(merged.values())


def split_pci_selection(
    selected_bdfs: Sequence[str], gpus: Sequence[PciTarget]
) -> tuple[list[str], list[str]]:
    """Split --pci-bdf values into (NIC/generic devices, discovered NVIDIA GPUs).

    GPUs are handled by GPU discovery; treating them as NICs would duplicate their
    device_spec and give them a NIC-style alias and safety verdict.
    """

    gpu_bdfs = {gpu.bdf for gpu in gpus if gpu.bdf}
    return (
        [bdf for bdf in selected_bdfs if bdf not in gpu_bdfs],
        [bdf for bdf in selected_bdfs if bdf in gpu_bdfs],
    )


def group_by_numa(bdf_nodes: dict[str, str]) -> dict[str, list[str]]:
    """Group BDFs by NUMA node, skipping devices with no usable node (-1/unknown)."""

    groups: dict[str, list[str]] = {}
    for bdf, node in bdf_nodes.items():
        if node.lstrip("-").isdigit() and int(node) >= 0:
            groups.setdefault(node, []).append(bdf)
    return groups


def numa_colocation_rows(selected_bdfs: Sequence[str]) -> list[CheckResult]:
    """Highlight selected passthrough devices that share a NUMA node."""

    if len(selected_bdfs) < 2:
        return []
    nodes = {bdf: read_pci_numa_node(bdf) for bdf in selected_bdfs}
    groups = group_by_numa(nodes)
    rows = [
        result(
            f"*** SAME NUMA NODE {node} ***",
            "WARN",
            f"{', '.join(bdfs)} are all local to NUMA node {node}.\n"
            "A guest using them together can sit on one guest NUMA node (hw:numa_nodes=1); "
            "they also draw on the same node's dedicated cores and 1 GB pages, so size that node for all of them.",
        )
        for node, bdfs in groups.items()
        if len(bdfs) > 1
    ]
    unknown = [bdf for bdf, node in nodes.items() if bdf not in sum(groups.values(), [])]
    if unknown:
        rows.append(result("NUMA node unknown", "WARN", f"{', '.join(unknown)}: sysfs reports no NUMA node; co-location cannot be judged."))
    if not rows:
        rows.append(result(
            "NUMA co-location", "INFO",
            "no selected devices share a NUMA node: " + "; ".join(f"{b}=node {n}" for b, n in nodes.items()),
        ))
    return rows


def collect_pci_devices(
    selected_bdfs: Sequence[str], *, include_blocked: bool = False,
) -> list[CheckResult]:
    """Report the NICs unused by the host (the passthrough candidates).

    NICs the host uses are left out unless ``include_blocked``. A NIC that is unused but
    not passthrough-ready yet (no IOMMU group on a fresh system) is listed as WARN with
    the reason.
    """

    command = run_command(["lspci", "-Dnnk"])
    if command.returncode != 0:
        return [result("PCI inventory", "WARN", command.stderr or "lspci unavailable")]
    blocks = re.split(r"\n(?=[0-9a-fA-F]{4}:)", command.stdout)
    eligible_blocks: list[tuple[str, str, str]] = []
    rows_blocked: list[CheckResult] = []
    for block in blocks:
        first_line = block.splitlines()[0] if block else ""
        if not re.search(r"Ethernet controller|Network controller", first_line, re.I):
            continue
        bdf = first_line.split()[0]
        safe, reason = pci_binding_safety(bdf)
        if safe or iommu_only_block(reason):
            eligible_blocks.append((bdf, block, "" if safe else reason))
        elif include_blocked:
            rows_blocked.append(result(
                bdf, "WARN",
                f"NUMA node: {read_pci_numa_node(bdf)}\nBlocked: {reason}\n{block}",
            ))

    eligible_bdfs = [bdf for bdf, _block, _pending in eligible_blocks]
    selected_nodes = {
        bdf: read_pci_numa_node(bdf)
        for bdf in selected_bdfs
        if bdf in eligible_bdfs
    }
    node_groups = group_by_numa(selected_nodes)
    rows: list[CheckResult] = []
    for bdf, block, pending in eligible_blocks:
        device_path = Path(f"/sys/bus/pci/devices/{bdf}")
        node = read_pci_numa_node(bdf)
        total_vfs = (read_text(device_path / "sriov_totalvfs") or "0").strip()
        enabled_vfs = (read_text(device_path / "sriov_numvfs") or "0").strip()
        group_link = device_path / "iommu_group"
        try:
            group = group_link.resolve(strict=True).name
            members = sorted(path.name for path in (group_link / "devices").iterdir())
            group_text = f"group {group}: {', '.join(members)}"
            status = "OK"
        except OSError:
            group_text = "IOMMU group unavailable"
            status = "FAIL"
        if pending:
            status = "WARN"  # unused by the host, but not passthrough-ready yet
            group_text += f"\nReadiness: {pending}"
        selected = "yes" if bdf in selected_bdfs else "no"
        peers = [b for b in node_groups.get(node, []) if b != bdf] if bdf in selected_bdfs else []
        shared = f"\n*** SAME NUMA NODE as selected: {', '.join(peers)} ***" if peers else ""
        rows.append(
            result(
                bdf,
                status,
                f"Selected for passthrough: {selected}\nNUMA node: {node}{shared}\n"
                f"SR-IOV VFs: {enabled_vfs}/{total_vfs}\n{group_text}\n{block}",
            )
        )
    if not rows:
        rows.append(result(
            "Unused Ethernet PCI devices",
            "WARN",
            "no NIC unused by the host was found (every NIC has addresses, routes, a bond/bridge/OVS "
            "attachment or VFs in use)",
        ))
    eligible_selected = [bdf for bdf in selected_bdfs if bdf in eligible_bdfs]
    rows.extend(rows_blocked)
    rows.extend(numa_colocation_rows(eligible_selected))
    overrides = run_command(["driverctl", "list-overrides"])
    rows.append(
        result(
            "driverctl overrides",
            "INFO" if overrides.returncode == 0 else "WARN",
            overrides.stdout or overrides.stderr or "none",
        )
    )
    vfio_loaded = Path("/sys/module/vfio_pci").is_dir()
    rows.append(
        result(
            "vfio_pci module",
            "OK" if vfio_loaded else "WARN",
            "loaded" if vfio_loaded else "not loaded",
        )
    )
    return rows


def collect_host_facts() -> list[CheckResult]:
    """Report the base OS, kernel, CPU vendor, and virtualization capability."""

    os_release = read_text(Path("/etc/os-release")) or "unavailable"
    cpu_info = read_text(Path("/proc/cpuinfo")) or ""
    vendor_match = re.search(r"^vendor_id\s*:\s*(.+)$", cpu_info, re.MULTILINE)
    flags = "present" if re.search(r"\b(?:vmx|svm)\b", cpu_info) else "absent"
    return [
        result("Operating system", "INFO", detected_os_name(os_release)),
        result("Kernel", "INFO", run_command(["uname", "-r"]).stdout or "unavailable"),
        result("CPU vendor", "INFO", vendor_match.group(1) if vendor_match else "unknown"),
        result("Virtualization flags", "OK" if flags == "present" else "FAIL", flags),
        result(
            "/dev/kvm",
            "OK" if Path("/dev/kvm").exists() else "FAIL",
            "present" if Path("/dev/kvm").exists() else "missing",
        ),
    ]


def recommended_kernel_rows(cmdline: str, iommu_arg: str) -> list[CheckResult]:
    """Show only active kernel parameters prescribed by this script."""

    parameters = extract_cmdline_parameters(cmdline)
    iommu_key = iommu_arg.partition("=")[0]
    wanted = (
        iommu_key,
        "iommu",
        "default_hugepagesz",
        "hugepagesz",
        "hugepages",
        "irqaffinity",
        "transparent_hugepage",
        "isolcpus",
        "nohz_full",
        "rcu_nocbs",
    )
    rows = [
        result(key, "INFO", ", ".join(parameters[key]))
        for key in wanted
        if key in parameters
    ]
    return rows or [result(
        "Recommended parameters",
        "WARN",
        "none of the prescribed IOMMU, hugepage, IRQ-affinity, CPU-isolation or THP parameters are active",
    )]


def cpu_isolation_rows(cmdline: str, plans: Sequence[NodePlan]) -> list[CheckResult]:
    """Compare active isolation arguments with the calculated dedicated CPU set."""

    expected = {cpu for plan in plans for cpu in plan.dedicated_cpus}
    parameters = extract_cmdline_parameters(cmdline)
    rows: list[CheckResult] = []
    for key in ("isolcpus", "nohz_full", "rcu_nocbs"):
        values = parameters.get(key, [])
        if not values:
            rows.append(result(key, "WARN", f"missing; expected {compress_cpu_list(expected)}"))
            continue
        raw_value = values[-1]
        cpu_value = raw_value
        flags: list[str] = []
        if key == "isolcpus":
            parts = raw_value.split(",")
            while parts and parts[0] in {"domain", "nohz", "managed_irq"}:
                flags.append(parts.pop(0))
            cpu_value = ",".join(parts)
        try:
            actual = parse_cpu_list(cpu_value)
        except ValueError as error:
            rows.append(result(key, "FAIL", f"invalid CPU list {raw_value!r}: {error}"))
            continue
        extra = actual - expected
        missing = expected - actual
        if extra:
            rows.append(result(
                key, "FAIL",
                f"includes host/shared CPUs {compress_cpu_list(extra)}; expected {compress_cpu_list(expected)}",
            ))
        elif missing:
            rows.append(result(
                key, "WARN",
                f"missing dedicated CPUs {compress_cpu_list(missing)}; active {compress_cpu_list(actual)}",
            ))
        else:
            detail = f"matches dedicated CPUs {compress_cpu_list(expected)}"
            # With no flag list at all the kernel defaults to domain isolation; once any
            # flag is given, domain must be listed explicitly or the CPUs stay in the
            # scheduler's load-balancing domains.
            absent = []
            if key == "isolcpus":
                if flags and "domain" not in flags:
                    absent.append("domain")
                if "managed_irq" not in flags:
                    absent.append("managed_irq")
            if absent:
                rows.append(result(
                    key, "WARN",
                    detail + "; " + ", ".join(f"{flag} flag is absent" for flag in absent),
                ))
            else:
                rows.append(result(key, "OK", detail))
    return rows


def collect_host_settings(
    plans: Sequence[NodePlan] | None = None,
) -> list[tuple[str, list[CheckResult]]]:
    """Inspect current persistent and effective isolation settings."""

    cmdline = (read_text(Path("/proc/cmdline")) or "").strip()
    kernel_rows = recommended_kernel_rows(cmdline, detect_iommu_arg())

    grub_files = sorted(Path("/etc/default/grub.d").glob("*.cfg"))
    grub_rows = []
    for path in [Path("/etc/default/grub"), *grub_files]:
        text = read_text(path)
        if text and "GRUB_CMDLINE" in text:
            lines = [line for line in text.splitlines() if "GRUB_CMDLINE" in line]
            grub_rows.append(result(str(path), "INFO", "\n".join(lines)))
    if not grub_rows:
        grub_rows.append(result("GRUB configuration", "WARN", "no readable GRUB_CMDLINE entries"))

    effective_rows = []
    paths = {
        "isolated CPUs": "/sys/devices/system/cpu/isolated",
        "nohz_full CPUs": "/sys/devices/system/cpu/nohz_full",
        "SMT active": "/sys/devices/system/cpu/smt/active",
        "THP enabled": "/sys/kernel/mm/transparent_hugepage/enabled",
        "KSM run": "/sys/kernel/mm/ksm/run",
        "cpuidle driver": "/sys/devices/system/cpu/cpuidle/current_driver",
        "processor max_cstate": "/sys/module/processor/parameters/max_cstate",
        "intel_idle max_cstate": "/sys/module/intel_idle/parameters/max_cstate",
    }
    for name, path_text in paths.items():
        value = (read_text(Path(path_text)) or "unavailable").strip()
        effective_rows.append(result(name, "INFO", value))
    for node_path in sorted(Path("/sys/devices/system/node").glob("node[0-9]*")):
        value = read_text(node_path / "hugepages/hugepages-1048576kB/nr_hugepages")
        effective_rows.append(
            result(f"{node_path.name} 1 GB hugepages", "INFO", (value or "unavailable").strip())
        )

    service_rows = []
    for unit in ("irqbalance", "tuned", "ksm", "ksmtuned", "nova-compute"):
        state = run_command(["systemctl", "is-active", unit])
        service_rows.append(result(unit, "INFO", state.stdout or state.stderr or "unknown"))
    irq_config = read_text(Path("/etc/default/irqbalance")) or ""
    irq_lines = [line for line in irq_config.splitlines() if line.strip().startswith("IRQBALANCE_BANNED_CPU")]
    service_rows.append(result("irqbalance banned CPUs", "INFO", "\n".join(irq_lines) or "not set"))
    for slice_name in ("system.slice", "user.slice", "machine.slice"):
        value = run_command(["systemctl", "show", slice_name, "-p", "AllowedCPUs"])
        service_rows.append(result(slice_name, "INFO", value.stdout or value.stderr or "unavailable"))

    sections = [
        ("KERNEL COMMAND LINE", kernel_rows),
        ("PERSISTENT GRUB SETTINGS", grub_rows),
        ("EFFECTIVE HOST SETTINGS", effective_rows),
        ("SERVICES AND CPU AFFINITY", service_rows),
    ]
    if plans is not None:
        sections.insert(1, ("CPU ISOLATION CONSISTENCY", cpu_isolation_rows(cmdline, plans)))
    return sections


def collect_nova_settings(path: Path) -> list[CheckResult]:
    """Report relevant Nova settings without modifying the managed file."""

    text = read_text(path)
    if text is None:
        return [result("Nova override", "WARN", f"{path} is not readable")]
    wanted = (
        ("compute", "cpu_dedicated_set"),
        ("compute", "cpu_shared_set"),
        ("DEFAULT", "reserved_host_memory_mb"),
        ("DEFAULT", "reserved_huge_pages"),
        ("DEFAULT", "cpu_allocation_ratio"),
        ("DEFAULT", "ram_allocation_ratio"),
        ("pci", "device_spec"),
        ("pci", "alias"),
        ("pci", "report_in_placement"),
    )
    options = parse_nova_options(text)
    rows = []
    for section, key in wanted:
        values = [
            option.value
            for option in options
            if option.section.lower() == section.lower() and option.key == key
        ]
        rendered = "\n".join(f"{key} = {value}" for value in values) or "not set"
        rows.append(result(f"[{section}] {key}", "INFO", rendered))
    report_values = [
        option.value.lower()
        for option in options
        if option.section.lower() == "pci" and option.key == "report_in_placement"
    ]
    rows.append(result(
        "PCI Placement scope",
        "INFO",
        "Compute-only assessment. [pci] report_in_placement is a staged fleet decision; "
        "controller-side [filter_scheduler] pci_in_placement and fleet readiness must be "
        "verified externally before enabling PCI scheduling in Placement."
        + (f"\nLocal report_in_placement: {report_values[-1]}" if report_values else ""),
    ))
    rows.append(result("Source", "INFO", str(path)))
    return rows


@dataclass(frozen=True)
class NovaOption:
    """One section-qualified nova.conf option, preserving repeatable keys."""

    section: str
    key: str
    value: str


def parse_nova_options(text: str) -> list[NovaOption]:
    """Parse nova.conf without losing repeated device_spec and alias entries."""

    options: list[NovaOption] = []
    section = "DEFAULT"
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        section_match = re.fullmatch(r"\[([^]]+)]", line)
        if section_match:
            section = section_match.group(1).strip()
            continue
        key, separator, value = line.partition("=")
        if separator:
            options.append(NovaOption(section, key.strip(), value.strip()))
    return options


def plan_rows(plans: Sequence[NodePlan]) -> list[CheckResult]:
    """Convert calculated plans into report rows."""

    rows = []
    hugepages_configured = sum(plan.hugepages_1g for plan in plans) > 0
    for plan in plans:
        guest_pages = plan.hugepages_1g - plan.reserved_hugepages_1g
        rows.append(
            result(
                f"NUMA node {plan.node}",
                "OK" if hugepages_configured else "WARN",
                f"Memory: {plan.total_memory_mib} MiB\n"
                f"Physical cores (total/host/shared/dedicated): "
                f"{plan.total_physical_cores}/{plan.host_physical_cores}/"
                f"{plan.shared_physical_cores}/{plan.dedicated_physical_cores}\n"
                f"Host CPU siblings: {compress_cpu_list(plan.host_cpus)}\n"
                f"Shared CPU siblings: {compress_cpu_list(plan.shared_cpus)}\n"
                f"Dedicated CPU siblings: {compress_cpu_list(plan.dedicated_cpus)}\n"
                f"1 GB pages: {plan.hugepages_1g}\n"
                f"Reserved 1 GB pages: {plan.reserved_hugepages_1g}\n"
                f"Guest-available 1 GB pages: {guest_pages}"
                + (
                    ""
                    if hugepages_configured
                    else "\nNo configured 1 GiB hugepages detected; setup remains blocked."
                ),
            )
        )
    all_host = [cpu for plan in plans for cpu in plan.host_cpus]
    all_shared = [cpu for plan in plans for cpu in plan.shared_cpus]
    all_dedicated = [cpu for plan in plans for cpu in plan.dedicated_cpus]
    rows.append(result("Host CPU set", "OK", compress_cpu_list(all_host)))
    rows.append(result("cpu_shared_set", "OK", compress_cpu_list(all_shared)))
    rows.append(result("cpu_dedicated_set", "OK", compress_cpu_list(all_dedicated)))
    rows.append(
        result(
            "reserved_host_memory_mb",
            "OK",
            str(sum(plan.host_memory_mib for plan in plans)),
        )
    )
    rows.append(result(
        "Total 1 GB hugepages",
        "OK" if hugepages_configured else "WARN",
        str(sum(plan.hugepages_1g for plan in plans))
        if hugepages_configured
        else "0 (no configured 1 GiB hugepages detected)",
    ))
    return rows


def guide_rows(
    plans: Sequence[NodePlan],
    pci_bdf: str | None,
    os_family: str,
    iommu_arg: str,
    pci_ids: tuple[str, str],
    pci_device_type: str | None,
    pci_binding_safe: bool,
    pci_binding_reason: str,
    gpu: GpuPrestate | None = None,
    live_cmdline: str = "",
    grub_text: str = "",
    smt: SmtState | None = None,
    pci_targets: Sequence[PciTarget] | None = None,
    single_vm_numa_node: int | None = None,
    vm_vcpus: int | None = None,
    vm_memory_mib: int | None = None,
    nvidia_gpus: Sequence[PciTarget] | None = None,
) -> list[CheckResult]:
    """Build executable, persistent setup steps from the calculated values.

    ``gpu`` describes an earlier pf9-gpu-config.sh run; the steps then avoid
    duplicating or clobbering what that script already configured.
    ``pci_targets`` carries every --pci-bdf device; when omitted, the single-device
    arguments (pci_bdf, pci_ids, ...) are wrapped into one target.
    """

    gpu = gpu or GpuPrestate(False, (), False)
    nvidia_gpus = list(nvidia_gpus or [])
    if pci_targets is None:
        pci_targets = [PciTarget(pci_bdf, pci_ids, pci_device_type, pci_binding_safe, pci_binding_reason)]
    targets: list[PciTarget] = []
    for target in pci_targets:
        if target.kind == "nic" and target.safe and target.bdf and target.bdf.lower() in gpu.slots:
            target = replace(
                target,
                safe=False,
                reason=f"{target.bdf} is already bound to vfio-pci for GPU passthrough by pf9-gpu-config.sh",
            )
        targets.append(target)

    host_set = compress_cpu_list(cpu for plan in plans for cpu in plan.host_cpus)
    shared_set = compress_cpu_list(cpu for plan in plans for cpu in plan.shared_cpus)
    dedicated_set = compress_cpu_list(cpu for plan in plans for cpu in plan.dedicated_cpus)
    dedicated_mask = cpu_hex_mask(cpu for plan in plans for cpu in plan.dedicated_cpus)
    total_pages = sum(plan.hugepages_1g for plan in plans)
    hugepages_configured = total_pages > 0
    reserved_memory = sum(plan.host_memory_mib for plan in plans)
    target_plan = next(
        (plan for plan in plans if plan.node == single_vm_numa_node), None
    )
    host_memory_nodes = compress_cpu_list(
        plan.node for plan in plans if plan.node != single_vm_numa_node
    )

    hugepage_argument = ",".join(
        f"{plan.node}:{plan.hugepages_1g}" for plan in plans
    )
    hugepage_args = (
        f"default_hugepagesz=1G hugepagesz=1G hugepages={hugepage_argument} "
        if hugepages_configured
        else ""
    )
    kernel_args = (
        f"{iommu_arg} iommu=pt {hugepage_args}"
        f"irqaffinity={host_set} transparent_hugepage=never "
        # domain must be listed explicitly: a flag list without it leaves the CPUs in the
        # scheduler's load-balancing domains.
        f"isolcpus=domain,managed_irq,{dedicated_set} nohz_full={dedicated_set} "
        f"rcu_nocbs={dedicated_set}"
    )
    if os_family == "debian":
        pkgs = "apt-get install -y driverctl irqbalance"
        irq_file = "/etc/default/irqbalance"
        performance_guidance = (
            "Ubuntu 24.04: no tuned profile is prescribed. Step 4 owns the kernel "
            "isolation arguments; validate governor/C-state changes against the workload."
        )
    elif os_family == "rhel":
        pkgs = "dnf install -y tuned driverctl irqbalance"
        irq_file = "/etc/sysconfig/irqbalance"
        performance_guidance = (
            "tuned-adm active\ntuned-adm list\n"
            "# Rocky Linux 10: use an approved tuned profile only after checking that it "
            "does not replace Step 4 isolation arguments or enable THP.\n"
            "# Do not make tuned and Step 4 competing owners of isolcpus/nohz_full/rcu_nocbs."
        )
    else:
        pkgs = "# install driverctl and irqbalance with the host package manager"
        irq_file = "/etc/default/irqbalance"
        performance_guidance = "# OS family unknown: no tuned profile recommendation generated."
    grub, grub_status = kernel_args_rows_text(
        assess_kernel_args(kernel_args.split(), live_cmdline, grub_text), os_family
    )

    page_targets = (
        "\n".join(
            f'test "$(cat /sys/devices/system/node/node{plan.node}/hugepages/'
            f'hugepages-1048576kB/nr_hugepages)" -eq {plan.hugepages_1g}'
            for plan in plans
        )
        if hugepages_configured
        else "BLOCKED: no configured 1 GiB hugepages were detected."
    )
    nova_lines = [f"[compute]\ncpu_dedicated_set = {dedicated_set}"]
    if shared_set:
        nova_lines.append(f"cpu_shared_set = {shared_set}")
    nova_lines.append(f"[DEFAULT]\nreserved_host_memory_mb = {reserved_memory}")
    nova_lines += [
        f"reserved_huge_pages = node:{plan.node},size:1GB,count:{plan.reserved_hugepages_1g}"
        for plan in plans
        if plan.reserved_hugepages_1g
    ]
    def label(target: PciTarget) -> str:
        return target.bdf or "<PCI_BDF>"

    binding_lines: list[str] = []
    if any(t.safe for t in targets):
        binding_lines.append(
            "grep -rqsE '^vfio[-_]pci' /etc/modules-load.d/ "
            "|| echo vfio-pci > /etc/modules-load.d/vfio-pci.conf"
        )
    for target in targets:
        if target.safe:
            binding_lines.append(f"# {label(target)}: safety checks passed: {target.reason}")
            binding_lines.append(f"driverctl set-override {label(target)} vfio-pci")
        else:
            binding_lines.append(f"BLOCKED: {target.reason}" + (f" [{target.bdf}]" if target.bdf else ""))
    if any(t.safe for t in targets):
        binding_lines.append("driverctl list-overrides")
    blocked = [t for t in targets if not t.safe]
    if blocked:
        binding_lines.append("Do not bind blocked devices to vfio-pci until each condition is resolved.")
    binding_command = "\n".join(binding_lines)
    binding_status = "WARN" if blocked else "INFO"

    # One alias per distinct (vendor, product, type); devices of the same kind share it with a count.
    # Blocked or untyped devices stay out of the stanza and flavor when at least one device is
    # usable; when none is, all are shown (with placeholders) under the BLOCKED banner.
    usable = [t for t in targets if t.safe and t.device_type and t.bdf]
    usable_gpus = [t for t in nvidia_gpus if t.safe and t.device_type and t.bdf]
    nova_targets = usable + usable_gpus
    if not nova_targets:
        # Keep detected-but-not-ready GPUs visible as an inventory-only proposal.
        nova_targets = nvidia_gpus or targets
    alias_groups: dict[tuple[str, str, str], list[PciTarget]] = {}
    for target in nova_targets:
        key = (*target.ids, target.device_type or "<type-PCI|type-PF|type-VF>")
        alias_groups.setdefault(key, []).append(target)
    alias_names = build_alias_names(alias_groups)
    device_spec_lines = "\n".join(f'device_spec = {{"address": "{label(t)}"}}' for t in nova_targets)
    alias_lines = "\n".join(
        f'alias = {{"vendor_id": "{vendor}", "product_id": "{product}", '
        f'"device_type": "{device_type}", "numa_policy": "required", '
        f'"name": "{alias_names[(vendor, product, device_type)]}"}}'
        for vendor, product, device_type in alias_groups
    )
    alias_flavor_spec = ",".join(f"{alias_names[key]}:{len(group)}" for key, group in alias_groups.items())

    def policy_alias_lines(gpu_policy: str, nic_policy: str) -> str:
        """Render the same aliases with policies appropriate to one placement option."""

        rendered: list[str] = []
        for vendor, product, device_type in alias_groups:
            group = alias_groups[(vendor, product, device_type)]
            is_gpu = all(target.kind == "gpu" for target in group)
            policy = gpu_policy if is_gpu else nic_policy
            rendered.append(
                f'alias = {{"vendor_id": "{vendor}", "product_id": "{product}", '
                f'"device_type": "{device_type}", "numa_policy": "{policy}", '
                f'"name": "{alias_names[(vendor, product, device_type)]}"}}'
            )
        return "\n".join(rendered)

    requested_nics = [target for target in targets if target.bdf]
    nova_ready = bool(nova_targets) and all(
        target.safe and target.device_type for target in requested_nics + nvidia_gpus
    )
    single_vm_remote = [
        target for target in nova_targets
        if single_vm_numa_node is not None
        and target.numa_node != str(single_vm_numa_node)
    ]
    if single_vm_remote:
        nova_ready = False
    nova_status = "INFO" if nova_ready else "WARN"
    nova_prefix = "" if nova_ready else (
        "BLOCKED: do not apply the stanza until every requested device is passthrough-ready. "
        "Unsafe devices are inventory-only when no safe device of that class exists: "
        f"{', '.join(label(t) for t in requested_nics + nvidia_gpus if not (t.safe and t.device_type)) or '<none>'}.\n"
    )
    if single_vm_remote:
        nova_prefix += (
            "BLOCKED: --single-vm-numa-node cannot satisfy numa_policy=required for "
            + ", ".join(
                f"{label(target)} on node {target.numa_node}"
                for target in single_vm_remote
            )
            + ". See OPTION A/B at the end of step 11; they fit this CPU plan.\n"
        )

    known_nodes = sorted({t.numa_node for t in nova_targets if t.bdf and t.numa_node.lstrip("-").isdigit() and int(t.numa_node) >= 0})
    gpu_nodes = sorted({
        target.numa_node for target in nova_targets
        if target.kind == "gpu" and target.numa_node in known_nodes
    })
    nic_nodes = sorted({
        target.numa_node for target in nova_targets
        if target.kind != "gpu" and target.numa_node in known_nodes
    })
    if len(known_nodes) == 1 and all(t.numa_node == known_nodes[0] for t in nova_targets if t.bdf):
        numa_note = (
            f"# Selected device(s) are local to host NUMA node {known_nodes[0]}.\n"
            "# hw:numa_nodes=1 requests one guest NUMA cell; it does not name a host node.\n"
            "# numa_policy=required in the alias makes Nova fit that cell to a host NUMA node "
            "containing the PCI device and sufficient PCPUs and hugepages.\n"
            "# Keep cpu_dedicated_set on every host NUMA node intended for pinned capacity.\n"
        )
    elif len(known_nodes) > 1:
        multi_aliases = policy_alias_lines("required", "required")
        gpu_local_aliases = policy_alias_lines("required", "preferred")
        nic_local_aliases = policy_alias_lines("preferred", "required")
        if len(gpu_nodes) == 1 and len(nic_nodes) == 1:
            gpu_node = gpu_nodes[0]
            nic_node = nic_nodes[0]
            numa_note = (
                "ALTERNATIVE:\n"
                f"  Two-node VM using dedicated CPUs and hugepages from NUMA {gpu_node} and NUMA {nic_node}.\n"
                "  Both GPU and NIC aliases use numa_policy=required.\n"
                "  PCI aliases:\n"
                + "\n".join(f"    {line}" for line in multi_aliases.splitlines())
                + f"\n  Flavor properties: hw:numa_nodes=2; pci_passthrough:alias={alias_flavor_spec}\n"
                + "\n  Implication 1: GPU and NIC DMA remain local to their respective NUMA domains.\n"
                "  Implication 2: dedicated CPUs and hugepages are consumed on both NUMA nodes.\n\n"
                "ALTERNATIVE — GPU locality:\n"
                f"  Single-node VM on NUMA {gpu_node}.\n"
                "  GPU policy=required; NIC policy=preferred.\n"
                "  PCI aliases:\n"
                + "\n".join(f"    {line}" for line in gpu_local_aliases.splitlines())
                + f"\n  Flavor properties: hw:numa_nodes=1; pci_passthrough:alias={alias_flavor_spec}\n"
                + "\n  Implication 1: GPU and guest memory access remain NUMA-local.\n"
                "  Implication 2: Expected tradeoff: remote NIC DMA and potentially reduced network/RDMA performance.\n\n"
                "ALTERNATIVE — NIC locality:\n"
                f"  Single-node VM on NUMA {nic_node}.\n"
                "  NIC policy=required; GPU policy=preferred.\n"
                "  PCI aliases:\n"
                + "\n".join(f"    {line}" for line in nic_local_aliases.splitlines())
                + f"\n  Flavor properties: hw:numa_nodes=1; pci_passthrough:alias={alias_flavor_spec}\n"
                + "\n  Implication 1: NIC DMA and interrupt processing remain NUMA-local.\n"
                "  Implication 2: Expected tradeoff: remote GPU access and potentially reduced GPU transfer performance.\n"
                "  Performance differences are workload and platform dependent; benchmark before selecting an alternative.\n"
            )
        else:
            numa_note = (
                f"Selected devices span NUMA nodes {', '.join(known_nodes)}, but GPUs are on "
                f"{', '.join(gpu_nodes) or 'unknown'} and NICs are on {', '.join(nic_nodes) or 'unknown'}.\n"
                "A single-node alternative is not valid unless all GPUs or all NICs selected for that VM share one NUMA node.\n"
                "Multi-NUMA PCI aliases (numa_policy=required):\n"
                + multi_aliases + "\n"
            )
    else:
        numa_note = "# Host NUMA node of the selected device(s) is unknown/not reported: confirm it before choosing hw:numa_nodes.\n"

    if single_vm_remote:
        # Only the single-VM node has dedicated CPUs/1 GB pages in this plan, so the
        # multi-node and remote-node alternatives built above cannot be scheduled.
        target_node = str(single_vm_numa_node)
        remote_nodes = sorted({t.numa_node for t in single_vm_remote})
        relaxed_aliases = "\n".join(
            f'    alias = {{"vendor_id": "{v}", "product_id": "{p}", "device_type": "{d}", '
            f'"numa_policy": "{"preferred" if any(t in single_vm_remote for t in grp) else "required"}", '
            f'"name": "{alias_names[(v, p, d)]}"}}'
            for (v, p, d), grp in alias_groups.items()
        )
        all_on_one_remote_node = len(remote_nodes) == 1 and all(
            t.numa_node == remote_nodes[0] for t in nova_targets
        )
        numa_note = (
            "# Outside single-VM node " + target_node + ": "
            + ", ".join(f"{label(t)}=node {t.numa_node}" for t in single_vm_remote) + ".\n"
            f"# Only node {target_node} has dedicated CPUs and 1 GB pages in this plan, "
            "so only the options below can be scheduled.\n"
            f"OPTION A - keep node {target_node}; remote devices use numa_policy=preferred "
            "(hw:numa_nodes=1):\n" + relaxed_aliases + "\n"
            "  Trade-off: DMA from the remote device(s) crosses the inter-socket link; benchmark first.\n"
            "OPTION B - move the pinned node to the device's node:\n"
            + (
                f"  Re-run with --single-vm-numa-node {remote_nodes[0]}.\n"
                if all_on_one_remote_node
                else "  Not available: the selected devices sit on different NUMA nodes.\n"
            )
        )

    if target_plan is not None:
        maximum_vcpus = len(target_plan.dedicated_cpus)
        maximum_memory_mib = (
            target_plan.hugepages_1g - target_plan.reserved_hugepages_1g
        ) * HUGEPAGE_SIZE_MIB
        guest_vcpus = maximum_vcpus if vm_vcpus is None else vm_vcpus
        guest_memory_mib = (
            maximum_memory_mib if vm_memory_mib is None else vm_memory_mib
        )
        flavor_vcpus = str(guest_vcpus)
        flavor_memory = str(guest_memory_mib)
        guest_numa_nodes = "1"
        emulator_property = " --property hw:emulator_threads_policy=share"
        single_vm_note = (
            f"# Single-VM mode: host NUMA node {target_plan.node}, "
            f"requested flavor {guest_vcpus} vCPUs/{guest_memory_mib} MiB; maximum "
            f"capacity {maximum_vcpus} vCPUs/{maximum_memory_mib} MiB.\n"
        )
    else:
        flavor_vcpus = "<VCPUS>"
        flavor_memory = "<RAM_MIB>"
        guest_numa_nodes = str(len(known_nodes)) if known_nodes else "<GUEST_NUMA_NODES>"
        emulator_property = ""
        single_vm_note = ""

    gpu_slot_text = " ".join(gpu.slots) if gpu.slots else "<none parsed>"
    if smt is None:
        thread_property = ""
        thread_note = (
            "# add hw:cpu_thread_policy=require only when SMT is enabled and required by workload policy\n"
        )
    elif smt.active:
        thread_property = " --property hw:cpu_thread_policy=require"
        thread_note = (
            f"# SMT is on ({smt.threads_per_core} threads/core): hw:cpu_thread_policy=require keeps guests on whole "
            "cores (sibling pairs), so flavor vCPUs must be even.\n"
            "# Use hw:cpu_thread_policy=isolate instead to give each vCPU its own core (halves density).\n"
        )
    elif smt.active is False:
        thread_property = ""
        thread_note = (
            "# SMT is off: hw:cpu_thread_policy is omitted; =require cannot be satisfied on a host "
            "without siblings.\n"
        )
    else:
        thread_property = ""
        thread_note = (
            "# SMT state could not be read (smt/active): thread policy omitted; set it only after "
            "confirming SMT state.\n"
        )
    if gpu.detected:
        gpu_state = (
            "Detected output of pf9-gpu-config.sh (option 1). Order: GPU first, NIC second.\n"
            f"GPU slots owned by pf9-vfio-bind.service: {gpu_slot_text}\n"
            f"IOMMU argument already in /etc/default/grub: {'yes' if gpu.iommu_in_grub else 'no'}\n"
            "Step 4 lists what is found/missing and appends only the missing args to GRUB_CMDLINE_LINUX "
            "(pf9-gpu-config.sh rewrites only GRUB_CMDLINE_LINUX_DEFAULT, so a re-run keeps them), "
            "and never touches the GPU slots.\n"
            "If the GPU reboot is still pending, the single reboot in step 12 applies both."
        )
    else:
        gpu_state = (
            "No pf9-gpu-config.sh artifacts found; steps 4 and 9 are self-contained.\n"
            "If GPU passthrough is also planned, run pf9-gpu-config.sh option 1 first, then this guide."
        )
    gpu_verify = (
        "systemctl is-active pf9-vfio-bind.service\n"
        + "\n".join(f"lspci -ks {slot} | grep 'in use'" for slot in gpu.slots)
        + "\n"
        if gpu.detected
        else ""
    )

    return [
        result("0. Prior GPU passthrough state", "INFO", gpu_state),
        result("1. Back up current state", "INFO",
               "mkdir -p /root/isolation-backup && cd /root/isolation-backup\n"
               "cat /proc/cmdline > cmdline.before\n"
               f"cp -a /etc/default/grub /etc/default/grub.d {irq_file} . 2>/dev/null || true\n"
               "cp -a /etc/udev/rules.d/99-pf9-vfio-passthrough.rules "
               "/opt/pf9/bin/pf9-vfio-bind.sh /etc/modprobe.d /etc/modules-load.d . 2>/dev/null || true\n"
               "cp -a /etc/systemd/system.control . 2>/dev/null || true"),
        result("2. Firmware (manual, BIOS/UEFI)", "INFO",
               "Enable VT-x/AMD-V and VT-d/AMD-Vi, disable node interleaving, decide SMT/SNC deliberately, "
               "enable SR-IOV only if VFs are needed. Cannot be scripted from the OS."
               + (
                   f"\nSMT now: {'on' if smt.active else 'off' if smt.active is False else 'unknown'} "
                   f"(control: {smt.control}); sizing in this report follows it."
                   if smt is not None
                   else ""
               )),
        result("3. Install packages", "INFO", pkgs),
        result("4. Kernel args: IOMMU, hugepages, IRQ affinity", grub_status, grub),
        result("5. IRQ isolation (persistent)", "INFO",
               # IRQBALANCE_BANNED_CPULIST exists only in newer irqbalance; older builds
               # read the hex mask in IRQBALANCE_BANNED_CPUS and ignore the list form.
               # 1.7 is a conservative cut-over (exact release not verified); unknown
               # version falls back to the mask, which newer builds still accept.
               "IRQB_VER=$(irqbalance --version 2>&1 | grep -oE '[0-9]+\\.[0-9]+' | head -1)\n"
               "if [ -n \"$IRQB_VER\" ] && [ \"$(printf '%s\\n' 1.7 \"$IRQB_VER\" | sort -V | head -1)\" = 1.7 ]; then\n"
               f"  IRQ_KEY=IRQBALANCE_BANNED_CPULIST; IRQ_VAL={dedicated_set}\n"
               "else\n"
               f"  IRQ_KEY=IRQBALANCE_BANNED_CPUS; IRQ_VAL={dedicated_mask}\n"
               "fi\n"
               f"[ -f {irq_file} ] || touch {irq_file}\n"
               f"if grep -q \"^${{IRQ_KEY}}=\" {irq_file}; then\n"
               f"  sed -i \"s/^${{IRQ_KEY}}=.*/${{IRQ_KEY}}=${{IRQ_VAL}}/\" {irq_file}\n"
               f"else echo \"${{IRQ_KEY}}=${{IRQ_VAL}}\" >> {irq_file}; fi\n"
               "systemctl enable --now irqbalance && systemctl restart irqbalance"),
        result("6. Pin host processes to host CPUs", "INFO",
               "systemctl --version   # AllowedCPUs requires systemd 244 or newer\n"
               f"systemctl set-property system.slice AllowedCPUs={host_set}"
               + (
                   f" AllowedMemoryNodes={host_memory_nodes}"
                   if single_vm_numa_node is not None
                   else ""
               )
               + "\n"
               f"systemctl set-property user.slice AllowedCPUs={host_set}"
               + (
                   f" AllowedMemoryNodes={host_memory_nodes}"
                   if single_vm_numa_node is not None
                   else ""
               )
               + "\n"
               "# set-property writes persistent drop-ins (needs systemd >= 244); machine.slice stays unrestricted"),
        result("7. CPU governor / C-states", "INFO", performance_guidance),
        result("8. Disable KSM and THP defrag noise", "INFO",
               "systemctl disable --now ksm ksmtuned 2>/dev/null || true\n"
               "echo 'w /sys/kernel/mm/ksm/run - - - - 0' > /etc/tmpfiles.d/ksm-off.conf\n"
               "systemd-tmpfiles --create /etc/tmpfiles.d/ksm-off.conf"),
        result("9. Persist vfio-pci binding", binding_status, binding_command),
        result("10. Nova via PCD host profile", nova_status,
               nova_prefix
               + "Apply through the PCD configuration-override mechanism (not by "
               "editing rendered nova.conf); merge with existing keys.\n"
               "device_spec and alias are repeatable keys: preserve existing entries and "
               "add each recommended PCI entry alongside them.\n"
               + (f"# GPU slots already configured: {gpu_slot_text}\n" if gpu.detected else "")
               + "\n".join(nova_lines)
               + f"\n[pci]\n{device_spec_lines}\n{alias_lines}"),
        result("11. Controller prerequisites and flavor", "WARN" if single_vm_remote else "INFO",
               ("BLOCKED: the base flavor below uses strict affinity and cannot launch "
                "with this single-node CPU plan. See OPTION A/B in the NUMA note below.\n"
                if single_vm_remote else "")
               + "Controller nova.conf (apply through the supported override mechanism):\n"
               f"[pci]\n{alias_lines}\n\n"
               "[filter_scheduler]\n"
               "# Preserve the existing list and add this filter only if absent.\n"
               "enabled_filters = <EXISTING_FILTERS>,PciPassthroughFilter\n\n"
               "Optional Placement rollout (do not apply from this host report):\n"
               "1. Set [pci] report_in_placement = true on every compute.\n"
               "2. Verify PCI inventories from every compute in Placement.\n"
               "3. Then set [filter_scheduler] pci_in_placement = true on nova-api, "
               "nova-scheduler and nova-conductor.\n\n"
               "Flavor example:\n"
               f"openstack flavor create <FLAVOR_NAME> --vcpus {flavor_vcpus} "
               f"--ram {flavor_memory} --disk <DISK_GIB>\n"
               + ("openstack flavor set <FLAVOR_NAME> "
                  "--property hw:cpu_policy=dedicated "
                  "--property hw:mem_page_size=1GB "
                  if hugepages_configured else
                  "BLOCKED: configure per-node 1 GiB hugepages before creating the flavor.\n# ")
               + f"--property hw:numa_nodes={guest_numa_nodes} "
               "--property pci_passthrough:alias=" + alias_flavor_spec
               + thread_property + emulator_property + "\n"
               + "# Select GUEST_NUMA_NODES only after confirming the flavor fits the host NUMA capacity.\n"
               + single_vm_note + numa_note + thread_note),
        result("11a. CPU isolation rollback", "INFO",
               "# Kernel isolation parameters cannot be rolled back live. Restore the Step 1 backup, regenerate boot configuration, and reboot.\n"
               + (
                   "cp -a /root/isolation-backup/grub /etc/default/grub\n"
                   "rm -f /etc/default/grub.d/99-isolation.cfg\nupdate-grub\n"
                   if os_family == "debian" else
                   "cp -a /root/isolation-backup/grub /etc/default/grub\n"
                   f"grubby --update-kernel=ALL --remove-args=\"isolcpus=domain,managed_irq,{dedicated_set} nohz_full={dedicated_set} rcu_nocbs={dedicated_set}\"\n"
                   if os_family == "rhel" else
                   "# Restore the backed-up bootloader configuration with the OS-supported tool.\n"
               )
               + "# Also restore systemd AllowedCPUs and Nova CPU-set overrides if those changes are being rolled back.\n"
               "systemctl reboot"),
        result("12. Reboot and verify", "INFO",
               "systemctl reboot   # in the approved window\n"
               "cat /proc/cmdline\n"
               "grep -H . /sys/devices/system/node/node*/hugepages/hugepages-1048576kB/nr_hugepages\n"
               "cat /sys/kernel/mm/transparent_hugepage/enabled /sys/kernel/mm/ksm/run\n"
               "systemctl show system.slice user.slice -p AllowedCPUs -p AllowedMemoryNodes\n"
               + "".join(f"lspci -ks {label(t)} | grep 'in use'\n" for t in targets)
               + "".join(
                   f"lspci -Dvvk -s {label(t)} | grep -E 'NUMA node|Kernel driver in use'\n"
                   for t in nvidia_gpus
               )
               + gpu_verify +
               "systemctl status nova-compute\n"
               "# after an instance boots: virsh vcpupin <DOMAIN>; "
               "virsh emulatorpin <DOMAIN>; virsh numatune <DOMAIN>\n"
               + (
                   f"# Single-VM acceptance: every vCPU and emulator pin must remain in "
                   f"NUMA node {single_vm_numa_node} CPU sets above; numatune must show "
                   f"nodeset={single_vm_numa_node}."
                   if single_vm_numa_node is not None
                   else ""
               )),
        # Needs the step 12 reboot: the kernel only allocates 1 GB pages at boot.
        result("12a. Verify exact per-node hugepages (after the step 12 reboot)",
               "INFO" if hugepages_configured else "WARN",
               page_targets + "\n"
               "# If any test fails, stop and do not restart or enable nova-compute; "
               "these shell tests do not independently block service startup.\n"
               "# Do not attempt late 1 GB page allocation on a busy host."),
    ]


def status_text(status: str) -> Text:
    """Return the same color mapping as the reference host-check script."""

    styles = {"OK": "bold green", "FAIL": "bold red", "WARN": "bold yellow", "INFO": "cyan", "ERROR": "bold red"}
    return Text(status, style=styles.get(status, "white"))


def render_section(console: Console, title: str, rows: Iterable[CheckResult]) -> None:
    """Render the same rounded, line-separated Rich table as the reference."""

    table = Table(title=title, title_justify="left", box=box.ROUNDED, show_lines=True)
    table.add_column("Check", style="bold cyan", no_wrap=True, ratio=1)
    table.add_column("Status", justify="center", no_wrap=True, width=8)
    table.add_column("Output", overflow="fold", ratio=3)
    for row in rows:
        # Text() disables markup: Rich would otherwise swallow lowercase INI headers
        # such as [pci] and [compute] as style tags.
        table.add_row(row.name, status_text(row.status), Text(row.output))
    console.print(table)
    console.print()


def render_metadata(console: Console) -> None:
    """Render host metadata in the reference script's layout."""

    table = Table(title="hostInfo-check", title_justify="left", box=box.ROUNDED, show_header=True)
    table.add_column("Host Name", style="bold cyan", ratio=1)
    table.add_column("Report Time", style="bold", ratio=1)
    table.add_row(socket.gethostname().split(".")[0], datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z"))
    console.print(table)
    console.print()


def nic_gpu_preview_rows(
    nic_inventory: Sequence[CheckResult],
    selected_bdfs: Sequence[str],
    pci_targets: Sequence[PciTarget] | None,
    nvidia_gpus: Sequence[PciTarget],
    guide_kwargs: dict,
) -> list[CheckResult]:
    """Render one step-11 preview per passthrough-safe NIC when GPUs are present."""

    bdf_pattern = re.compile(r"[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]")
    selected_safe = {t.bdf for t in pci_targets or () if t.safe}
    unready_gpus = [gpu.bdf for gpu in nvidia_gpus if not gpu.safe]
    previews: list[CheckResult] = []
    for row in nic_inventory:
        bdf = row.name
        if not bdf_pattern.fullmatch(bdf):
            continue
        if selected_bdfs and bdf not in selected_bdfs:
            continue
        # The inventory also lists blocked NICs for visibility; never preview those.
        if not pci_binding_safety(bdf)[0]:
            continue
        if not unready_gpus and bdf in selected_safe:
            continue  # the main guide already renders exactly this layout
        ids = lookup_pci_ids(bdf)
        device_type = detect_pci_device_type(bdf)
        if not device_type or any(value.startswith("<") for value in ids):
            continue
        candidate = PciTarget(bdf, ids, device_type, True, "", read_pci_numa_node(bdf))
        preview_guide = guide_rows(**{
            **guide_kwargs,  # keeps --vm-vcpus/--vm-memory-mib and every other input
            "pci_targets": [candidate],
            "nvidia_gpus": [replace(gpu, safe=True) for gpu in nvidia_gpus],
        })
        flavor = next(r for r in preview_guide if r.name.startswith("11."))
        gpu_note = (
            f"GPU(s) not vfio-bound yet, shown as if ready: {', '.join(unready_gpus)}\n"
            if unready_gpus
            else ""
        )
        previews.append(result(
            bdf, "WARN",
            "Planning only. Select the intended NIC with --pci-bdf and resolve any "
            "NIC/GPU readiness warnings before applying. Recalculate CPU and hugepage "
            "capacity for the chosen layout.\n" + gpu_note + flavor.output,
        ))
    return previews


def build_parser() -> argparse.ArgumentParser:
    """Build CLI arguments for host-wide reservation policy."""

    parser = argparse.ArgumentParser(
        description="Assess and size CPU/memory isolation and NIC passthrough."
    )
    parser.add_argument(
        "--host-cores",
        type=int,
        default=None,
        help=(
            "host-wide physical cores reserved for the OS and IRQs "
            f"(default policy: {DEFAULT_HOST_CORES})"
        ),
    )
    parser.add_argument(
        "--shared-cores",
        type=int,
        default=None,
        help=(
            "host-wide physical cores for Nova shared/emulator work (default: 0); "
            "with --single-vm-numa-node, applies only to that node (default: 2)"
        ),
    )
    parser.add_argument(
        "--single-vm-numa-node",
        type=int,
        default=None,
        metavar="NODE",
        help=(
            "reserve NODE as the only pinned-capacity NUMA node for one passthrough "
            "VM; all other NUMA-node CPUs remain host CPUs"
        ),
    )
    parser.add_argument(
        "--vm-vcpus",
        type=int,
        default=None,
        metavar="COUNT",
        help=(
            "vCPU count for the single-VM flavor; requires --single-vm-numa-node "
            "and defaults to that node's dedicated logical-CPU capacity"
        ),
    )
    parser.add_argument(
        "--vm-memory-mib",
        type=int,
        default=None,
        metavar="MIB",
        help=(
            "1 GB hugepage-backed RAM for the single-VM flavor in MiB; requires "
            "--single-vm-numa-node and defaults to target-node guest hugepages"
        ),
    )
    parser.add_argument(
        "--shared-cores-on-vm-node",
        type=int,
        default=None,
        metavar="COUNT",
        help=(
            "physical cores reserved for shared/emulator work on the selected "
            "single-VM NUMA node (default: 2)"
        ),
    )
    parser.add_argument(
        "--host-memory-mib",
        type=int,
        default=None,
        help=(
            "host-wide normal non-hugepage memory in MiB "
            f"(default policy: {DEFAULT_HOST_MEMORY_MIB})"
        ),
    )
    parser.add_argument(
        "--reserved-hugepages-per-node",
        type=int,
        default=None,
        help=(
            "1 GB hugepages per NUMA node unavailable to guests (default: 0); "
            "with --single-vm-numa-node, applies only to the target node"
        ),
    )
    parser.add_argument(
        "--hugepages-1g",
        type=parse_node_page_count,
        action="append",
        default=None,
        metavar="NODE:COUNT",
        help=(
            "explicit 1 GB hugepage pool for one NUMA node; repeat exactly once for "
            "every detected node, for example --hugepages-1g 0:32 --hugepages-1g 1:32; "
            "when omitted, read each node's currently configured pool from sysfs"
        ),
    )
    parser.add_argument(
        "--pci-bdf",
        type=parse_pci_bdf,
        action="append",
        default=None,
        help=(
            "intended passthrough PCI BDF, for example 0000:17:00.0; repeat to assess several "
            "devices (devices sharing a NUMA node are highlighted); "
            "binding safety is checked and setup steps are generated for every BDF"
        ),
    )
    parser.add_argument(
        "--pci-nic",
        type=parse_pci_bdf_list,
        action="append",
        default=None,
        metavar="BDF[,BDF...]",
        help=(
            "comma-separated NIC BDFs for the VM, e.g. 0000:af:00.0,0000:af:00.1 (repeatable); "
            "same as --pci-bdf for NICs. With --pci-gpu this pins the exact combination the "
            "placement options, pci aliases, numa_policy and flavor are built for"
        ),
    )
    parser.add_argument(
        "--pci-gpu",
        type=parse_pci_bdf_list,
        action="append",
        default=None,
        metavar="BDF[,BDF...]",
        help=(
            "comma-separated NVIDIA GPU BDFs for the VM, e.g. 0000:5e:00.0 (repeatable); "
            "non-NVIDIA GPUs are ignored with a message (only NVIDIA GPUs are supported with "
            "PCD in this release). When omitted, every discovered NVIDIA GPU is used"
        ),
    )
    parser.add_argument(
        "--auto-pci",
        action="store_true",
        help=(
            "use the passthrough-safe NICs found in lspci as the NIC selection "
            "(with --single-vm-numa-node, only NICs local to that node); mutually exclusive "
            "with --pci-bdf and --pci-nic. NVIDIA GPUs are always discovered; discovery and "
            "the NUMA placement recommendation are shown with or without this flag"
        ),
    )
    parser.add_argument(
        "--list-pci",
        action="store_true",
        help=(
            "list every NIC and every GPU found in lspci, then exit (all other flags are "
            "ignored); non-NVIDIA GPUs are marked as not supported with PCD in this release"
        ),
    )
    parser.add_argument(
        "--with-smt",
        action="store_true",
        help=(
            "read the host's current SMT state (/sys/devices/system/cpu/smt) and make the "
            "report and flavor guidance follow it: thread policy when on, omitted when off"
        ),
    )
    parser.add_argument(
        "--nova-conf",
        type=Path,
        default=Path(os.environ.get("NOVA_CONF", DEFAULT_NOVA_CONF)),
        help="read-only PCD Nova override path",
    )
    return parser


def main() -> int:
    """Collect, calculate, and render a read-only host assessment."""

    parser = build_parser()
    arguments = parser.parse_args()
    if arguments.list_pci:
        console = Console(record=True)
        render_metadata(console)
        render_section(console, "ALL NICs (lspci)", nic_listing_rows(collect_nic_targets()))
        render_section(console, "ALL GPUs (lspci)", gpu_listing_rows(collect_all_gpus()))
        render_section(console, "GPU SUPPORT", [result(
            "Supported GPUs", "INFO", "Nvidia GPUs are supported with PCD in this release.")])
        return 0
    if arguments.single_vm_numa_node is not None and arguments.host_cores is not None:
        parser.error(
            "--host-cores cannot be combined with --single-vm-numa-node; "
            "all non-target-node cores are reserved for the host"
        )
    single_vm_only_options = {
        "--vm-vcpus": arguments.vm_vcpus,
        "--vm-memory-mib": arguments.vm_memory_mib,
        "--shared-cores-on-vm-node": arguments.shared_cores_on_vm_node,
    }
    if arguments.single_vm_numa_node is None:
        supplied = [name for name, value in single_vm_only_options.items() if value is not None]
        if supplied:
            parser.error(
                f"{', '.join(supplied)} requires --single-vm-numa-node"
            )
    if (
        arguments.shared_cores is not None
        and arguments.shared_cores_on_vm_node is not None
    ):
        parser.error(
            "--shared-cores and --shared-cores-on-vm-node are mutually exclusive"
        )
    nic_flag_bdfs = [bdf for group in (arguments.pci_nic or []) for bdf in group]
    gpu_flag_bdfs = list(dict.fromkeys(bdf for group in (arguments.pci_gpu or []) for bdf in group))
    pci_bdfs = list(dict.fromkeys([*(arguments.pci_bdf or []), *nic_flag_bdfs]))  # de-duplicate, keep order
    if arguments.auto_pci and pci_bdfs:
        parser.error("--auto-pci is mutually exclusive with --pci-bdf and --pci-nic")
    hugepage_pairs = arguments.hugepages_1g or []
    if len({node for node, _count in hugepage_pairs}) != len(hugepage_pairs):
        parser.error("each --hugepages-1g NUMA node may be specified only once")
    hugepages_by_node = dict(hugepage_pairs) if hugepage_pairs else None
    if hugepages_by_node is not None and not any(hugepages_by_node.values()):
        parser.error("the explicit 1 GB hugepage pool must contain at least one page")
    console = Console(record=True)
    try:
        records = collect_cpu_topology()
        nodes = sorted({record.node for record in records})
        memory = collect_node_memory_mib(nodes)
        if hugepages_by_node is None:
            hugepages_by_node = collect_node_hugepages_1g(nodes)
        sizing = derive_sizing(
            records,
            memory,
            arguments.host_cores,
            (
                arguments.shared_cores_on_vm_node
                if arguments.shared_cores_on_vm_node is not None
                else 2
                if arguments.single_vm_numa_node is not None
                and arguments.shared_cores is None
                else arguments.shared_cores
            ),
            arguments.host_memory_mib,
            arguments.reserved_hugepages_per_node,
        )
        if arguments.single_vm_numa_node is None:
            plans = calculate_plan(
                records,
                memory,
                sizing.host_cores,
                sizing.shared_cores,
                sizing.host_memory_mib,
                sizing.reserved_hugepages,
                hugepages_by_node,
            )
        else:
            plans = calculate_single_vm_numa_plan(
                records,
                memory,
                arguments.single_vm_numa_node,
                sizing.shared_cores,
                sizing.host_memory_mib,
                sizing.reserved_hugepages,
                hugepages_by_node,
            )
            resolved_vm_vcpus, resolved_vm_memory_mib = validate_single_vm_request(
                plans,
                arguments.single_vm_numa_node,
                arguments.vm_vcpus,
                arguments.vm_memory_mib,
                arguments.with_smt,
            )
    except (RuntimeError, ValueError) as error:
        render_section(console, "HOST CHECK ERROR", [result("Initialization", "ERROR", str(error))])
        return 2

    render_metadata(console)
    topology_rows = []
    for node, groups in sorted(group_node_cores(records).items()):
        sibling_widths = sorted({len(group) for group in groups})
        sibling_map = " | ".join(",".join(str(cpu) for cpu in group) for group in groups)
        topology_rows.append(result(
            f"NUMA node {node}",
            "INFO" if len(sibling_widths) == 1 else "WARN",
            f"Physical cores: {len(groups)}\n"
            f"Logical CPUs / siblings: {sum(len(group) for group in groups)}\n"
            f"Threads per core: {','.join(str(width) for width in sibling_widths)}\n"
            f"Logical CPU list: {compress_cpu_list(cpu for group in groups for cpu in group)}\n"
            f"Sibling groups: {sibling_map}\n"
            f"MemTotal: {memory[node]} MiB",
        ))
    smt = (
        detect_smt_state(read_text(SMT_ACTIVE_FILE), read_text(SMT_CONTROL_FILE), records)
        if arguments.with_smt
        else None
    )
    gpu_prestate = collect_gpu_prestate()
    nvidia_gpus = collect_nvidia_gpu_targets(gpu_prestate)
    nic_targets = collect_nic_targets()
    if arguments.auto_pci:
        pci_bdfs = auto_select_nic_bdfs(nic_targets, arguments.single_vm_numa_node)
    # Only NVIDIA GPUs are supported with PCD in this release: drop any other GPU BDF the
    # operator passed, and report discovered ones, instead of treating them as devices.
    other_gpus = [gpu for gpu in collect_all_gpus() if gpu.ids[0] != NVIDIA_VENDOR_ID]
    gpu_flag_given = bool(gpu_flag_bdfs)
    pci_bdfs, ignored_nic_side = drop_unsupported_gpu_bdfs(pci_bdfs, other_gpus)
    gpu_flag_bdfs, ignored_gpu_flag = drop_unsupported_gpu_bdfs(gpu_flag_bdfs, other_gpus)
    # A --pci-bdf that is a discovered NVIDIA GPU belongs to the GPU path, not the NIC path.
    nic_bdfs, gpu_bdfs = split_pci_selection(pci_bdfs, nvidia_gpus)
    # --pci-gpu / --pci-nic pin the exact combination to plan for; otherwise discovery decides.
    selected_gpus = (
        collect_nvidia_gpu_targets(gpu_prestate, bdfs=gpu_flag_bdfs) if gpu_flag_given else None
    )
    selected_nics = (
        collect_nic_targets(bdfs=nic_bdfs)
        if nic_bdfs and (arguments.pci_bdf or nic_flag_bdfs)
        else None
    )
    guide_gpus = selected_gpus if selected_gpus is not None else nvidia_gpus
    all_gpus = merge_targets(nvidia_gpus, selected_gpus or [])
    all_nics = merge_targets(nic_targets, selected_nics or [])

    render_section(console, "HOST FACTS", collect_host_facts())
    render_section(console, "CPU AND NUMA TOPOLOGY", topology_rows)
    if smt is not None:
        render_section(console, "SMT STATE (--with-smt)", smt_rows(smt, plans))
    if arguments.single_vm_numa_node is not None:
        sizing_rows = [
            result(
                "Host physical cores",
                "INFO",
                "all physical cores on non-target NUMA nodes (single-VM policy)",
            ),
            result(
                "Target-node shared physical cores",
                "INFO",
                f"{sizing.shared_cores} "
                + (
                    "(CLI override)"
                    if arguments.shared_cores is not None
                    or arguments.shared_cores_on_vm_node is not None
                    else "(single-VM default)"
                ),
            ),
            result(
                "Host memory MiB",
                "INFO",
                f"{sizing.host_memory_mib} ({sizing.sources[2]})",
            ),
            result(
                "Reserved 1 GB pages on target node",
                "INFO",
                f"{sizing.reserved_hugepages} ({sizing.sources[3]})",
            ),
            result(
                "Requested VM",
                "INFO",
                f"{resolved_vm_vcpus} vCPUs, {resolved_vm_memory_mib} MiB RAM",
            ),
        ]
        sizing_title = "SIZING INPUTS (single-VM NUMA policy)"
    else:
        sizing_rows = [
            result(name, "INFO", f"{value} ({source})")
            for name, value, source in zip(
                (
                    "Host physical cores",
                    "Shared physical cores",
                    "Host memory MiB",
                    "Reserved 1 GB pages per node",
                ),
                (
                    sizing.host_cores,
                    sizing.shared_cores,
                    sizing.host_memory_mib,
                    sizing.reserved_hugepages,
                ),
                sizing.sources,
            )
        ]
        sizing_title = "SIZING INPUTS (host-wide totals)"
    render_section(
        console,
        sizing_title,
        sizing_rows
        + [result(
            "Policy",
            "INFO",
            (
                f"Single-VM policy reserves NUMA node {arguments.single_vm_numa_node} "
                f"for pinned capacity with {sizing.shared_cores} shared physical cores; "
                "all other node CPUs remain host CPUs."
                if arguments.single_vm_numa_node is not None
                else f"Requested policy reserves {sizing.host_cores} physical cores and "
                f"{sizing.host_memory_mib} MiB across the host. The script distributes "
                "totals across NUMA nodes, preserves SMT sibling groups, and rejects "
                "infeasible hosts."
            ),
        )],
    )
    render_section(console, "CALCULATED RESOURCE PLAN", plan_rows(plans))
    for title, rows in collect_host_settings(plans):
        render_section(console, title, rows)
    # Only NICs unused by the host are listed; in-use NICs (management, bonds, OVS) stay out.
    nic_inventory = collect_pci_devices(nic_bdfs)
    render_section(
        console,
        "NIC PASSTHROUGH OPTIONS",
        nic_inventory,
    )
    chosen_nic_bdfs = {nic.bdf for nic in selected_nics or []}
    shown_nics = [nic for nic in all_nics if nic.unused or nic.bdf in chosen_nic_bdfs]
    device_rows = pci_device_rows([*all_gpus, *shown_nics], plans)
    if other_gpus or ignored_nic_side or ignored_gpu_flag:
        device_rows.append(unsupported_gpu_row(other_gpus, [*ignored_gpu_flag, *ignored_nic_side]))
    for kind, wanted, found in (
        ("--pci-gpu", gpu_flag_bdfs, selected_gpus),
        ("--pci-nic/--pci-bdf", nic_bdfs if selected_nics is not None or not nic_bdfs else [], selected_nics),
    ):
        absent = [bdf for bdf in wanted if bdf not in {t.bdf for t in found or []}]
        if absent and (found is not None or kind == "--pci-gpu"):
            device_rows.append(result(
                f"{kind} not found", "WARN",
                f"{', '.join(absent)} not present in lspci -Dnnk output; check the BDF.",
            ))
    if gpu_bdfs:
        device_rows.append(result(
            "--pci-bdf GPU",
            "INFO",
            f"{', '.join(gpu_bdfs)} matched NVIDIA GPU discovery and is handled as a "
            "GPU passthrough target, not as a NIC.",
        ))
    if arguments.auto_pci:
        device_rows.append(result(
            "--auto-pci",
            "INFO" if pci_bdfs else "WARN",
            f"Selected NIC(s) for the setup commands: {', '.join(pci_bdfs)}"
            if pci_bdfs else
            "No passthrough-safe NIC"
            + (f" local to NUMA node {arguments.single_vm_numa_node}" if arguments.single_vm_numa_node is not None else "")
            + " was found; the setup commands keep their placeholders.",
        ))
    render_section(console, "PCI DEVICES DISCOVERED (lspci: GPU + NIC)", device_rows)
    render_section(
        console,
        "NUMA PLACEMENT RECOMMENDATION",
        numa_placement_recommendation(
            all_gpus, all_nics, plans, arguments.single_vm_numa_node,
            selected_gpus=selected_gpus,
            selected_nics=selected_nics,
            context=PlacementContext(
                vcpus=str(resolved_vm_vcpus) if arguments.single_vm_numa_node is not None else "<VCPUS>",
                memory_mib=(
                    str(resolved_vm_memory_mib) if arguments.single_vm_numa_node is not None else "<RAM_MIB>"
                ),
                sized_for_node=arguments.single_vm_numa_node,
                hugepages_configured=any(plan.hugepages_1g for plan in plans),
                thread_property=(
                    " --property hw:cpu_thread_policy=require" if smt is not None and smt.active else ""
                ),
                shared_cpus=any(plan.shared_cpus for plan in plans),
            ),
        ),
    )
    render_section(console, "NOVA CPU AND PASSTHROUGH CONFIGURATION", collect_nova_settings(arguments.nova_conf))
    # Safety, IDs and type are resolved per BDF; with no --pci-bdf the guide keeps its placeholders.
    pci_targets = []
    for bdf in nic_bdfs:
        safe, reason = pci_binding_safety(bdf)
        pci_targets.append(PciTarget(
            bdf,
            lookup_pci_ids(bdf),
            detect_pci_device_type(bdf),
            safe,
            reason,
            read_pci_numa_node(bdf),
        ))
    pci_targets = pci_targets or None
    guide_kwargs = dict(
        plans=plans,
        pci_bdf=None,
        os_family=detect_os_family(read_text(Path("/etc/os-release")) or ""),
        iommu_arg=detect_iommu_arg(),
        pci_ids=("<VENDOR_ID>", "<PRODUCT_ID>"),
        pci_device_type=None,
        pci_binding_safe=False,
        pci_binding_reason="no --pci-bdf supplied",
        gpu=gpu_prestate,
        live_cmdline=read_text(Path("/proc/cmdline")) or "",
        grub_text=collect_grub_cmdline_text(),
        smt=smt,
        pci_targets=pci_targets,
        single_vm_numa_node=arguments.single_vm_numa_node,
        vm_vcpus=resolved_vm_vcpus if arguments.single_vm_numa_node is not None else None,
        vm_memory_mib=resolved_vm_memory_mib if arguments.single_vm_numa_node is not None else None,
        nvidia_gpus=guide_gpus,
    )
    render_section(console, "PERSISTENT SETUP COMMANDS (run as root)", guide_rows(**guide_kwargs))
    if guide_gpus:
        previews = nic_gpu_preview_rows(nic_inventory, nic_bdfs, pci_targets, guide_gpus, guide_kwargs)
        if previews:
            render_section(console, "NIC + GPU PCI PLANNING PREVIEWS", previews)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
