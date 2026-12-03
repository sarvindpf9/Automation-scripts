# CPU-HG-pasth-check

Assesses CPU and memory isolation, NUMA-aware 1 GiB hugepage sizing, and PCI passthrough readiness on a Linux compute host.

---

## `cpu_memory_nic_passthrough_check.py`

This read-only assessment script collects live host topology and configuration, calculates CPU and memory reservations, checks PCI devices for passthrough safety, and prints proposed persistent setup commands. It does not apply the generated commands or modify Nova, GRUB, PCI bindings, or host services.

**Dependencies (local):**

- Python 3.9 or newer.
- Python packages from `requirements.txt`; `rich` is required to render the report.
- `lscpu` from util-linux for CPU, socket, core, and NUMA topology.
- `lspci` from pciutils for PCI inventory and device identifiers.
- `ip` from iproute2 for interface address and route safety checks.
- `systemctl` for service and CPU-affinity inspection.
- `driverctl` for existing override inspection and the generated persistent binding procedure.
- `ovs-vsctl` is used when an Open vSwitch database exists.
- Read access to `/proc`, `/sys`, `/etc/default/grub*`, and the selected Nova override file.

**Dependencies (compute host):**

- A NUMA-capable Linux host with sysfs mounted.
- IOMMU support and VT-d or AMD-Vi enabled in firmware for PCI passthrough.
- A readable IOMMU group for every PCI device evaluated for passthrough.
- Root access is recommended for complete inspection; the script only prints commands that require root.

**What it does:**

1. Reads online CPU topology, physical-core sibling groups, NUMA-node memory, and configured 1 GiB hugepages.
2. Distributes host-wide CPU and normal-memory reservations across NUMA nodes, or reserves one selected NUMA node as the only pinned capacity for a single passthrough VM.
3. Calculates host, shared, and dedicated CPU sets and validates that requested hugepages fit after the host-memory reservation.
4. Inspects kernel arguments, GRUB configuration, isolation settings, services, CPU affinity, and relevant Nova options.
5. Checks selected PCI devices for host networking use, enabled VFs, IOMMU isolation, device type, and NUMA locality.
6. Produces proposed GRUB, IRQ, systemd, vfio-pci, Nova, and flavor configuration steps for operator review.

### Usage

```bash
# Assess the host using default policy and currently configured per-node hugepages
./cpu_memory_nic_passthrough_check.py

# Assess explicit hugepage targets and one PCI device with SMT-aware guidance
./cpu_memory_nic_passthrough_check.py \
  --host-memory-mib 16384 \
  --hugepages-1g 0:30 \
  --hugepages-1g 1:30 \
  --pci-bdf 0000:17:00.0 \
  --with-smt

# Reserve NUMA node 1 for one passthrough VM and keep other node CPUs for the host
./cpu_memory_nic_passthrough_check.py \
  --single-vm-numa-node 1 \
  --vm-vcpus 32 \
  --vm-memory-mib 32768 \
  --shared-cores-on-vm-node 2 \
  --host-memory-mib 12288 \
  --hugepages-1g 0:0 \
  --hugepages-1g 1:32 \
  --pci-bdf 0000:af:00.0 \
  --pci-bdf 0000:af:00.1 \
  --with-smt
```

### Options

| Flag | Required | Description |
| ---- | -------- | ----------- |
| `--host-cores COUNT` | No | Host-wide physical cores reserved for the OS and IRQs. Default policy: `8`. The total is distributed across NUMA nodes. |
| `--shared-cores COUNT` | No | Host-wide physical cores reserved for Nova shared or emulator work. Default: `0`. With `--single-vm-numa-node`, the value applies only to the selected node and defaults to `2`. |
| `--single-vm-numa-node NODE` | No | Makes `NODE` the only NUMA node advertised as Nova pinned capacity for one passthrough VM. All CPUs on other nodes remain host CPUs. Cannot be combined with `--host-cores`. |
| `--vm-vcpus COUNT` | No | vCPU count for the single-VM flavor. Requires `--single-vm-numa-node`; defaults to the target node's dedicated logical-CPU capacity. |
| `--vm-memory-mib MIB` | No | 1 GiB hugepage-backed RAM for the single-VM flavor. Requires `--single-vm-numa-node`, must be a whole number of GiB, and defaults to the target node's guest-available hugepage capacity. |
| `--shared-cores-on-vm-node COUNT` | No | Physical cores reserved on the target node for Nova shared/emulator work. Requires `--single-vm-numa-node`; defaults to `2`. Mutually exclusive with `--shared-cores`. |
| `--host-memory-mib MIB` | No | Host-wide normal, non-hugepage memory reservation in MiB. Default policy: `16384`. The value must be a whole number of GiB. |
| `--reserved-hugepages-per-node COUNT` | No | Configured 1 GiB hugepages on each NUMA node that Nova must keep unavailable to guests. Default: `0`. In single-VM mode it applies only to the target node. This does not create hugepages. |
| `--hugepages-1g NODE:COUNT` | No | Explicit 1 GiB hugepage pool for one NUMA node. Repeat exactly once for every detected node. When omitted, the script reads each node's current `nr_hugepages` value from sysfs. |
| `--pci-bdf PCI_BDF` | No | PCI device intended for passthrough, in domain-qualified BDF format. Repeat to assess multiple devices. When automated checks find no live host use and the IOMMU group is isolated, this value is used to generate binding guidance. |
| `--with-smt` | No | Reads the current SMT state and includes corresponding CPU-thread policy and flavor guidance. |
| `--nova-conf PATH` | No | Read-only Nova override path. Defaults to `NOVA_CONF` when set, otherwise `/opt/pf9/etc/nova/conf.d/nova_override.conf`. |
| `-h`, `--help` | No | Displays command-line help. |

### Examples

```bash
# Use detected hugepages and inspect one PCI device
./cpu_memory_nic_passthrough_check.py \
  --pci-bdf 0000:17:00.0 \
  --with-smt
```

### Hugepage detection and validation

When `--hugepages-1g` is omitted, the script reads the configured count for every detected NUMA node from:

```text
/sys/devices/system/node/node<N>/hugepages/hugepages-1048576kB/nr_hugepages
```

Explicit `NODE:COUNT` arguments override detected values. Every detected NUMA node must be specified exactly once when explicit values are used.

For each node, the script validates the requested pool with:

```text
maximum 1 GiB pages = floor((node MemTotal MiB - node host-memory MiB) / 1024)
guest-available pages = configured pages - reserved pages per node
```

The host-memory reservation is normal memory kept outside the hugepage pool. `--reserved-hugepages-per-node` is different: it withholds part of the configured hugepage pool from guests.

### Single-VM NUMA-node mode

`--single-vm-numa-node NODE` is intended for a host running one pinned passthrough VM whose selected PCI devices, vCPUs, emulator threads, and hugepage memory must remain local to one host NUMA node.

In this mode the script:

1. Requires every selected `--pci-bdf` to report the requested NUMA node through sysfs; PCI arguments are optional when only CPU and memory sizing is required.
2. Requires zero 1 GiB hugepages on every non-target node.
3. Places all non-target-node CPUs in the host CPU set.
4. Reserves two physical cores on the target node for `cpu_shared_set` unless `--shared-cores` overrides the count.
5. Places the remaining target-node cores in `cpu_dedicated_set`, preserving complete SMT sibling groups.
6. Places the normal host-memory reservation on non-target nodes and adds `AllowedMemoryNodes` to the generated systemd commands.
7. Generates a maximum-capacity flavor with `hw:numa_nodes=1` and `hw:emulator_threads_policy=share`.

The flag does not make `hw:numa_nodes=1` name a host node. The generated PCI alias uses `numa_policy=required`; Nova therefore fits the single guest NUMA cell to the node containing the requested PCI devices, dedicated CPUs, and hugepages.

```bash
# Model one VM on NUMA node 1 with two local passthrough ports
./cpu_memory_nic_passthrough_check.py \
  --single-vm-numa-node 1 \
  --vm-vcpus 32 \
  --vm-memory-mib 32768 \
  --shared-cores-on-vm-node 2 \
  --host-memory-mib 12288 \
  --hugepages-1g 0:0 \
  --hugepages-1g 1:32 \
  --pci-bdf 0000:af:00.0 \
  --pci-bdf 0000:af:00.1 \
  --with-smt
```

For a two-node host with 18 physical cores and two SMT threads per core on each node, the relevant output is:

```text
CALCULATED RESOURCE PLAN
NUMA node 0
  Physical cores (total/host/shared/dedicated): 18/18/0/0
  Host CPU siblings: 0-17,36-53
  1 GB pages: 0

NUMA node 1
  Physical cores (total/host/shared/dedicated): 18/0/2/16
  Shared CPU siblings: 18-19,54-55
  Dedicated CPU siblings: 20-35,56-71
  1 GB pages: 32

[compute]
cpu_dedicated_set = 20-35,56-71
cpu_shared_set = 18-19,54-55

[DEFAULT]
reserved_host_memory_mb = 12288

openstack flavor create <FLAVOR_NAME> --vcpus 32 --ram 32768 --disk <DISK_GIB>
openstack flavor set <FLAVOR_NAME> --property hw:cpu_policy=dedicated --property hw:mem_page_size=1GB --property hw:numa_nodes=1 --property pci_passthrough:alias=pci_8086_158a_pf:2 --property hw:cpu_thread_policy=require --property hw:emulator_threads_policy=share
```

The flavor values are maximum available capacity, not a requirement to consume the entire node. Reduce vCPUs or RAM when the workload needs less, while retaining an even vCPU count when `hw:cpu_thread_policy=require` is used.

### Hugepage calculation example

The reference host reports two NUMA nodes and uses a host-wide 16 GiB normal-memory policy:

```text
NUMA node 0 MemTotal: 47922 MiB
NUMA node 1 MemTotal: 48365 MiB
Host memory policy:   16384 MiB
Hugepage targets:     node 0 = 30 pages, node 1 = 30 pages
```

The host reservation is distributed as 8192 MiB per node:

```text
16384 MiB / 2 NUMA nodes = 8192 MiB per node
30 pages * 1024 MiB      = 30720 MiB per node
```

NUMA node 0:

```text
47922 MiB total
-8192 MiB host reservation
-30720 MiB hugepage pool
---------
 9010 MiB remaining normal memory

Maximum pool: (47922 - 8192) // 1024 = 38 pages
Requested pool: 30 pages
Capacity below the maximum: 8 pages plus 818 MiB
```

NUMA node 1:

```text
48365 MiB total
-8192 MiB host reservation
-30720 MiB hugepage pool
---------
 9453 MiB remaining normal memory

Maximum pool: (48365 - 8192) // 1024 = 39 pages
Requested pool: 30 pages
Capacity below the maximum: 9 pages plus 237 MiB
```

Host-wide result:

| Resource | Amount |
| ---- | ----------- |
| OS-visible memory | `96287 MiB` |
| Host normal-memory reservation | `16384 MiB` |
| Configured hugepage pool | `60 pages`, or `61440 MiB` |
| Remaining normal memory | `18463 MiB` |

With the default `--reserved-hugepages-per-node 0`, all 60 pages are guest-available. For example, setting `--reserved-hugepages-per-node 2` would leave `(30 - 2) + (30 - 2) = 56` guest-available pages.

### Validation and safety behavior

- Sizing inputs cannot be negative.
- Host memory must be a whole number of GiB.
- In normal mode, at least one complete physical core and 1 GiB of memory are retained per NUMA node while reservations are distributed.
- Single-VM mode requires at least two NUMA nodes, one shared physical core on the target node, at least one target-node hugepage, and no non-target hugepages. When PCI devices are supplied, they must be local to the target node.
- Requested VM vCPUs cannot exceed the target node's dedicated logical CPUs. With `--with-smt`, the count must preserve complete sibling groups.
- Requested VM RAM must be a whole number of GiB and cannot exceed target-node guest-available hugepages.
- A requested hugepage count cannot exceed the memory left after that node's host-memory reservation.
- Reserved hugepages cannot exceed the configured hugepage count on any node.
- Explicit hugepage input must cover every detected NUMA node and contain at least one page in total.
- PCI binding guidance is blocked when the device has live addresses or routes, participates in a master or child interface, is attached to OVS, has enabled VFs, or shares its IOMMU group.
- When automated PCI checks find no live host use and the IOMMU group is isolated, the supplied `--pci-bdf` value is used to generate binding commands.
- Selected devices on the same NUMA node are highlighted because they compete for that node's dedicated CPUs and hugepages.

### Exit behavior

The script returns `0` after completing the assessment. It returns `2` for argument errors, missing required Python dependencies, unreadable topology or hugepage data, and infeasible CPU, memory, or hugepage sizing.

#### Verification

```bash
python3 -m unittest discover \
  -s 07-bash-scripts-handy/03-Tata_EIS/CPU-HG-pasth-check \
  -p 'test_*.py'
```

Expected result:

```text
Ran 39 tests

OK
```
