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
    sources = tuple("CLI override" if v is not None else "requested host policy" for v in values)
    return Sizing(*resolved, sources)  # type: ignore[arg-type]


def detect_os_family(os_release: str) -> str:
    """Return 'debian', 'rhel', or 'unknown' from /etc/os-release content."""

    ids = " ".join(re.findall(r'^(?:ID|ID_LIKE)="?([^"\n]+)"?$', os_release, re.MULTILINE)).lower().split()
    if {"debian", "ubuntu"} & set(ids):
        return "debian"
    if {"rhel", "centos", "fedora", "rocky", "almalinux"} & set(ids):
        return "rhel"
    return "unknown"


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
            "Add the missing args (appends to GRUB_CMDLINE_LINUX; keeps existing ones):",
            f"sed -i 's|^\\(GRUB_CMDLINE_LINUX=\"[^\"]*\\)\"|\\1 {missing}\"|' /etc/default/grub",
            "grub2-mkconfig -o /boot/grub2/grub.cfg --update-bls-cmdline",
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
        addresses = run_command(["ip", family, "-o", "address", "show", "dev", interface])
        if addresses.returncode != 0:
            reasons.append(f"unable to inspect {label} addresses on {interface}")
        elif addresses.stdout:
            reasons.append(f"{interface} has {label} addresses")

        routes = run_command(["ip", family, "-o", "route", "show", "dev", interface])
        if routes.returncode != 0:
            reasons.append(f"unable to inspect {label} routes on {interface}")
        elif routes.stdout:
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


def collect_pci_devices(selected_bdfs: Sequence[str]) -> list[CheckResult]:
    """Report only NICs unused by the host and safe to consider for passthrough."""

    command = run_command(["lspci", "-Dnnk"])
    if command.returncode != 0:
        return [result("PCI inventory", "WARN", command.stderr or "lspci unavailable")]
    blocks = re.split(r"\n(?=[0-9a-fA-F]{4}:)", command.stdout)
    eligible_blocks: list[tuple[str, str]] = []
    for block in blocks:
        first_line = block.splitlines()[0] if block else ""
        if not re.search(r"Ethernet controller|Network controller", first_line, re.I):
            continue
        bdf = first_line.split()[0]
        safe, _reason = pci_binding_safety(bdf)
        if safe:
            eligible_blocks.append((bdf, block))

    eligible_bdfs = [bdf for bdf, _block in eligible_blocks]
    selected_nodes = {
        bdf: read_pci_numa_node(bdf)
        for bdf in selected_bdfs
        if bdf in eligible_bdfs
    }
    node_groups = group_by_numa(selected_nodes)
    rows: list[CheckResult] = []
    for bdf, block in eligible_blocks:
        device_path = Path(f"/sys/bus/pci/devices/{bdf}")
        node = (read_text(device_path / "numa_node") or "unknown").strip()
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
            "none passed the host-use and passthrough-safety checks",
        ))
    eligible_selected = [bdf for bdf in selected_bdfs if bdf in eligible_bdfs]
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
        result("Operating system", "INFO", os_release),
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
    )
    rows = [
        result(key, "INFO", ", ".join(parameters[key]))
        for key in wanted
        if key in parameters
    ]
    return rows or [result(
        "Recommended parameters",
        "WARN",
        "none of the prescribed IOMMU, hugepage, IRQ-affinity or THP parameters are active",
    )]


def collect_host_settings() -> list[tuple[str, list[CheckResult]]]:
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

    return [
        ("KERNEL COMMAND LINE", kernel_rows),
        ("PERSISTENT GRUB SETTINGS", grub_rows),
        ("EFFECTIVE HOST SETTINGS", effective_rows),
        ("SERVICES AND CPU AFFINITY", service_rows),
    ]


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
) -> list[CheckResult]:
    """Build executable, persistent setup steps from the calculated values.

    ``gpu`` describes an earlier pf9-gpu-config.sh run; the steps then avoid
    duplicating or clobbering what that script already configured.
    ``pci_targets`` carries every --pci-bdf device; when omitted, the single-device
    arguments (pci_bdf, pci_ids, ...) are wrapped into one target.
    """

    gpu = gpu or GpuPrestate(False, (), False)
    if pci_targets is None:
        pci_targets = [PciTarget(pci_bdf, pci_ids, pci_device_type, pci_binding_safe, pci_binding_reason)]
    targets: list[PciTarget] = []
    for target in pci_targets:
        if target.safe and target.bdf and target.bdf.lower() in gpu.slots:
            target = replace(
                target,
                safe=False,
                reason=f"{target.bdf} is already bound to vfio-pci for GPU passthrough by pf9-gpu-config.sh",
            )
        targets.append(target)

    host_set = compress_cpu_list(cpu for plan in plans for cpu in plan.host_cpus)
    shared_set = compress_cpu_list(cpu for plan in plans for cpu in plan.shared_cpus)
    dedicated_set = compress_cpu_list(cpu for plan in plans for cpu in plan.dedicated_cpus)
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
        f"irqaffinity={host_set} transparent_hugepage=never"
    )
    if os_family == "debian":
        pkgs = "apt-get install -y tuned driverctl irqbalance"
        irq_file = "/etc/default/irqbalance"
    elif os_family == "rhel":
        pkgs = "dnf install -y tuned driverctl irqbalance"
        irq_file = "/etc/sysconfig/irqbalance"
    else:
        pkgs = "# install tuned, driverctl and irqbalance with the host package manager"
        irq_file = "/etc/default/irqbalance"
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
    usable = [t for t in targets if t.safe and t.device_type]
    nova_targets = usable or targets
    alias_groups: dict[tuple[str, str, str], list[PciTarget]] = {}
    for target in nova_targets:
        key = (*target.ids, target.device_type or "<type-PCI|type-PF|type-VF>")
        alias_groups.setdefault(key, []).append(target)
    alias_names: dict[tuple[str, str, str], str] = {}
    for index, key in enumerate(alias_groups, start=1):
        vendor, product, device_type = key
        if "<" in vendor + product + device_type:
            alias_names[key] = (
                "<ALIAS_NAME>" if len(alias_groups) == 1 else f"<ALIAS_NAME_{index}>"
            )
            continue
        type_suffix = {
            "type-PCI": "pci",
            "type-PF": "pf",
            "type-VF": "vf",
        }[device_type]
        alias_names[key] = f"pci_{vendor}_{product}_{type_suffix}"
    device_spec_lines = "\n".join(f'device_spec = {{"address": "{label(t)}"}}' for t in nova_targets)
    alias_lines = "\n".join(
        f'alias = {{"vendor_id": "{vendor}", "product_id": "{product}", '
        f'"device_type": "{device_type}", "numa_policy": "required", '
        f'"name": "{alias_names[(vendor, product, device_type)]}"}}'
        for vendor, product, device_type in alias_groups
    )
    alias_flavor_spec = ",".join(f"{alias_names[key]}:{len(group)}" for key, group in alias_groups.items())
    nova_ready = all(t.safe and t.device_type for t in targets)
    nova_status = "INFO" if nova_ready else "WARN"
    nova_prefix = "" if nova_ready else (
        "BLOCKED: resolve the PCI safety/type warning before applying this stanza "
        f"(left out of the stanza below: {', '.join(label(t) for t in targets if not (t.safe and t.device_type))}).\n"
    )

    known_nodes = sorted({t.numa_node for t in targets if t.bdf and t.numa_node.lstrip("-").isdigit() and int(t.numa_node) >= 0})
    if len(known_nodes) == 1 and all(t.numa_node == known_nodes[0] for t in targets if t.bdf):
        numa_note = (
            f"# Selected device(s) are local to host NUMA node {known_nodes[0]}.\n"
            "# hw:numa_nodes=1 requests one guest NUMA cell; it does not name a host node.\n"
            "# numa_policy=required in the alias makes Nova fit that cell to a host NUMA node "
            "containing the PCI device and sufficient PCPUs and hugepages.\n"
            "# Keep cpu_dedicated_set on every host NUMA node intended for pinned capacity.\n"
        )
    elif len(known_nodes) > 1:
        numa_note = (
            f"# Selected devices span host NUMA nodes {', '.join(known_nodes)}: one guest using all of them "
            "needs a guest topology spanning those nodes (hw:numa_nodes>=2), or split them across guests.\n"
        )
    else:
        numa_note = "# Host NUMA node of the selected device(s) is unknown/not reported: confirm it before choosing hw:numa_nodes.\n"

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
        guest_numa_nodes = "<GUEST_NUMA_NODES>"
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
        result("4a. Verify exact per-node hugepages after reboot",
               "INFO" if hugepages_configured else "WARN",
               page_targets + "\n"
               "# If any test fails, stop and do not restart or enable nova-compute; "
               "these shell tests do not independently block service startup.\n"
               "# Do not attempt late 1 GB page allocation on a busy host."),
        result("5. IRQ isolation (persistent)", "INFO",
               f"[ -f {irq_file} ] || touch {irq_file}\n"
               f"if grep -q '^IRQBALANCE_BANNED_CPULIST=' {irq_file}; then\n"
               f"  sed -i 's/^IRQBALANCE_BANNED_CPULIST=.*/IRQBALANCE_BANNED_CPULIST={dedicated_set}/' {irq_file}\n"
               f"else echo 'IRQBALANCE_BANNED_CPULIST={dedicated_set}' >> {irq_file}; fi\n"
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
        result("7. CPU governor / C-states", "INFO",
               "tuned-adm active\ntuned-adm list\n"
               "# Apply latency-performance only when the workload's measured latency policy requires it.\n"
               "# Do not combine tuned with a separate cpupower governor service."),
        result("8. Disable KSM and THP defrag noise", "INFO",
               "systemctl disable --now ksm ksmtuned 2>/dev/null || true\n"
               "echo 'w /sys/kernel/mm/ksm/run - - - - 0' > /etc/tmpfiles.d/ksm-off.conf\n"
               "systemd-tmpfiles --create /etc/tmpfiles.d/ksm-off.conf"),
        result("9. Persist vfio-pci binding", binding_status, binding_command),
        result("10. Nova via PCD host profile", nova_status,
               nova_prefix
               + "Apply through the PCD configuration-override mechanism (not by "
               "editing rendered nova.conf); merge with existing keys.\n"
               "device_spec and alias are repeatable keys: keep every existing GPU entry "
               "and add the NIC entries alongside; the NIC alias name(s) must differ from the GPU alias.\n"
               + (f"# GPU slots already configured: {gpu_slot_text}\n" if gpu.detected else "")
               + "\n".join(nova_lines)
               + f"\n[pci]\n{device_spec_lines}\n{alias_lines}"),
        result("11. Controller prerequisites and flavor", "INFO",
               "Controller nova.conf (apply through the supported override mechanism):\n"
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
        result("12. Reboot and verify", "INFO",
               "systemctl reboot   # in the approved window\n"
               "cat /proc/cmdline\n"
               "grep -H . /sys/devices/system/node/node*/hugepages/hugepages-1048576kB/nr_hugepages\n"
               "cat /sys/kernel/mm/transparent_hugepage/enabled /sys/kernel/mm/ksm/run\n"
               "systemctl show system.slice user.slice -p AllowedCPUs -p AllowedMemoryNodes\n"
               + "".join(f"lspci -ks {label(t)} | grep 'in use'\n" for t in targets)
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
    pci_bdfs = list(dict.fromkeys(arguments.pci_bdf or []))  # de-duplicate, keep order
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
            pci_nodes = {bdf: read_pci_numa_node(bdf) for bdf in pci_bdfs}
            mismatched = {
                bdf: node
                for bdf, node in pci_nodes.items()
                if node != str(arguments.single_vm_numa_node)
            }
            if mismatched:
                details = ", ".join(
                    f"{bdf}=node {node}" for bdf, node in mismatched.items()
                )
                raise ValueError(
                    "every selected PCI device must be local to "
                    f"NUMA node {arguments.single_vm_numa_node}: {details}"
                )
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
    for title, rows in collect_host_settings():
        render_section(console, title, rows)
    render_section(
        console,
        "NIC PASSTHROUGH OPTIONS",
        collect_pci_devices(pci_bdfs),
    )
    render_section(console, "NOVA CPU AND PASSTHROUGH CONFIGURATION", collect_nova_settings(arguments.nova_conf))
    # Safety, IDs and type are resolved per BDF; with no --pci-bdf the guide keeps its placeholders.
    pci_targets = []
    for bdf in pci_bdfs:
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
    guide = guide_rows(
        plans,
        None,
        detect_os_family(read_text(Path("/etc/os-release")) or ""),
        detect_iommu_arg(),
        ("<VENDOR_ID>", "<PRODUCT_ID>"),
        None,
        False,
        "no --pci-bdf supplied",
        collect_gpu_prestate(),
        read_text(Path("/proc/cmdline")) or "",
        collect_grub_cmdline_text(),
        smt,
        pci_targets,
        arguments.single_vm_numa_node,
        (
            resolved_vm_vcpus
            if arguments.single_vm_numa_node is not None
            else None
        ),
        (
            resolved_vm_memory_mib
            if arguments.single_vm_numa_node is not None
            else None
        ),
    )
    render_section(console, "PERSISTENT SETUP COMMANDS (run as root)", guide)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
