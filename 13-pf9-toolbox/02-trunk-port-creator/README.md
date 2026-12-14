# trunk-port-creator

Creates VLAN provider networks, trunk sub-ports and Neutron trunks through the `openstack` CLI, and can describe an existing trunk. Two scripts: `trunk-port-create.py` (original, one trunk per VLAN) and `trunk-port-create-v2.py` (one trunk for all VLANs, rollback, adds VLANs to an existing trunk, attaches existing ports).

<!-- SENSITIVE-DATA NOTE: the script embeds no credentials, IPs or hostnames; it reads OS_CLOUD or OS_USERNAME / OS_PASSWORD / OS_AUTH_URL from the environment only. Every network name, UUID and MAC in the examples below is a placeholder sample, not from a real environment. Redact real UUIDs, network names and MACs before pasting live output into tickets. -->

---

## `trunk-port-create`

Given VLAN IDs, network names and a parent provider network, it builds one parent port plus one VLAN network (if missing), sub-port and trunk per VLAN, and renders the result as Rich tables. `--dry-run` previews the exact commands, `--trunk-port` inspects an existing trunk and `--list-trunk` lists all trunks. All cloud calls are `openstack ... -f json` run through `subprocess` (no shell).

**Dependencies (local):**

- `python3` (3.9+), `rich` — runtime and table rendering (`python3 -m pip install rich`)
- `openstack` (python-openstackclient) on `PATH` — every cloud operation
- OpenStack credentials in the environment: `OS_CLOUD`, or `OS_USERNAME` + `OS_PASSWORD` + `OS_AUTH_URL` (source your RC file first)
- A role allowed to filter networks by provider attributes and to create provider networks (typically admin)

**Dependencies (hypervisor / remote host):**

- None. The script talks only to the OpenStack APIs through the CLI.

**What it does (create mode):**

1. Validates arguments and runs the pre-checks (CLI on `PATH`, credentials set).
2. Looks up an existing VLAN network for every requested VLAN ID, whatever its name (restricted to `--provider-physical` when given).
3. Resolves `--parent-network` (name or UUID). If it is missing, or is not a provider network, the run stops with `no provider network found for the given name/UUID` before anything is created.
4. Creates the parent port once in the parent network: no IP, no security group, port security disabled.
5. For each VLAN: creates the VLAN provider network if none exists, creates one sub-port in it with the parent port's MAC (no IP, no security group, port security disabled), then creates one trunk binding the parent port and that sub-port with `segmentation-type=vlan`.
6. Renders PARENT NETWORK, PARENT PORT, VLAN PROVIDER NETWORKS, SUB-PORTS and TRUNKS tables. A failure on one VLAN is reported and the remaining VLANs continue.

### Usage

```bash
# Preview what would be created (read-only lookups only)
./trunk-port-create.py \
  --vlans <VLAN_ID>[,<VLAN_ID>...] \
  --net-names <NAME>[,<NAME>...] \
  --parent-network <PARENT_NETWORK_NAME_OR_UUID> \
  --dry-run

# Create the parent port, VLAN networks, sub-ports and trunks
./trunk-port-create.py \
  --vlans <VLAN_ID>[,<VLAN_ID>...] \
  --net-names <NAME>[,<NAME>...] \
  --parent-network <PARENT_NETWORK_NAME_OR_UUID> \
  [--provider-physical <PHYSICAL_NETWORK_LABEL>]

# Show the VLAN IDs, sub-port names and network names of an existing trunk
./trunk-port-create.py --trunk-port <TRUNK_NAME_OR_UUID>

# List every trunk with its UUID and status
./trunk-port-create.py --list-trunk
```

### Options

| Flag | Required | Description |
| ---- | -------- | ----------- |
| `--vlans VLANS` | Yes (create / dry-run) | Comma-separated VLAN IDs, 1–4094, no duplicates. A single value is accepted. |
| `--net-names NAMES` | Yes (create / dry-run) | Comma-separated network names, matched to `--vlans` by position; the counts must be equal. |
| `--parent-network NET` | Yes (create / dry-run) | Name or UUID of an existing provider network. Holds the parent port and supplies the physical network label for new VLAN networks. |
| `--provider-physical LABEL` | No | `provider:physical_network` label. Restricts the existing-VLAN lookup to it and is used when creating new VLAN networks. Without it the lookup spans all physical networks and creation uses the parent network's label. |
| `--trunk-port TRUNK` | No (separate mode) | Name or UUID of an existing trunk. Read-only; cannot be combined with `--vlans`, `--net-names`, `--parent-network`, `--provider-physical` or `--dry-run`. |
| `--list-trunk` | No (separate mode) | Read-only. Lists every trunk with its name, UUID and status (`openstack network trunk list --long`). Cannot be combined with `--trunk-port`, the create options or `--dry-run`. |
| `--dry-run` | No | Runs only the read-only lookups and shows each planned `openstack` command with placeholder UUIDs. Nothing is changed. |

### Examples

```bash
# Dry run: VLAN 1003 may already exist, VLAN 1004 would be created
./trunk-port-create.py \
  --vlans 1003,1004 \
  --net-names app-vlan1003,app-vlan1004 \
  --parent-network mgmt-provider \
  --dry-run

# Execute, creating new VLAN networks on a specific physical network label
./trunk-port-create.py \
  --vlans 1003,1004 \
  --net-names app-vlan1003,app-vlan1004 \
  --parent-network mgmt-provider \
  --provider-physical physnet2

# Single VLAN, parent network given by UUID
./trunk-port-create.py \
  --vlans 1003 \
  --net-names app-vlan1003 \
  --parent-network <PARENT_NETWORK_UUID>

# Inspect an existing trunk
./trunk-port-create.py --trunk-port trunk-port-4821

# List all trunks
./trunk-port-create.py --list-trunk
```

### Resource naming

One 4-digit number is generated per run and reused everywhere, so everything created in a run can be tied together.

| Resource | Name |
| -------- | ---- |
| Parent port | `<parent-network-name>-parent-port-<ID>` |
| Sub-port | `vlan-subport-<ID>` |
| Trunk | `trunk-port-<ID>` |
| New VLAN network | the name given in `--net-names` |

Because the sub-port and trunk names carry no VLAN or network name, a multi-VLAN run creates several resources with the same name. Neutron allows this and the script tracks everything by UUID, so use the UUIDs printed in the report (or `--trunk-port`) to tell them apart.

### The 4-digit ID: purpose and mapping resources

**What it is:**

- A random number from 1000 to 9999, drawn once at the start of each create run and appended to the parent port, every sub-port and every trunk of that run.
- It is the only thing in the names that links the three resource types, because the sub-port and trunk names carry no VLAN ID or network name.

**Why it matters:**

- It is the run tag. Everything created by one invocation shares the same ID, so you can find, audit or clean up one batch without touching other trunks.
- It is not a VLAN or network identifier. VLAN networks are not tagged with it, and a multi-VLAN run has several sub-ports (and several trunks) with the same ID, one per VLAN.
- It is unique only within a run. The script does not check the cloud for existing names, so two separate runs could in theory draw the same ID (about 1 in 9000), and `--dry-run` draws its own number, which differs from the number a real run will use. Always confirm by UUID before deleting anything.

**How the resources map together:**

| Link | Joined by | Where to read it |
| ---- | --------- | ---------------- |
| Parent port to its trunks | Trunk's parent port UUID | `Parent port:` in the TRUNKS row, or `--trunk-port` |
| Trunk to sub-port and VLAN | Each trunk binds one sub-port with one `segmentation-id` | `Sub-port: <UUID> (vlan <ID>)` in the TRUNKS row, or the TRUNK SUB-PORTS table |
| Sub-port to VLAN network | The sub-port's network | `Network UUID:` in the SUB-PORTS row |
| Sub-port to parent port | Same MAC address (sub-ports are created with the parent port's MAC) | `MAC:` in the PARENT PORT and SUB-PORTS rows |

For the sample execute output below (ID `9020`), the chain for each VLAN is:

```
parent port  mgmt-provider-parent-port-9020  00000000-...-000000000001   MAC fa:16:3e:aa:bb:cc
  |
  +-- trunk trunk-port-9020  ...000000000003 --> sub-port vlan-subport-9020 ...000000000002
  |                                               VLAN 1003, network legacy-vlan1003 (22222222-...)
  |
  +-- trunk trunk-port-9020  ...000000000006 --> sub-port vlan-subport-9020 ...000000000005
                                                  VLAN 1004, network app-vlan1004   (...000000000004)
```

**Steps to map and verify one run:**

1. Note the ID from the report, for example `9020` from `mgmt-provider-parent-port-9020`.
2. List everything that carries it:

   ```bash
   openstack port list -f value -c ID -c Name | grep -- '-<ID>$'
   openstack network trunk list -f value -c ID -c Name | grep -- '-<ID>$'
   ```

3. Because trunk and sub-port names repeat within a multi-VLAN run, select by UUID from here on. The `openstack` CLI refuses an ambiguous name, so `--trunk-port trunk-port-<ID>` only works when exactly one trunk has that name; otherwise pass the trunk UUID:

   ```bash
   ./trunk-port-create.py --trunk-port <TRUNK_UUID>
   ```

4. Read the VLAN ID, sub-port and network name from the TRUNK SUB-PORTS table, and the parent port from the TRUNK row.

### Behaviour notes

A VLAN that already has a network is not recreated: the VLAN PROVIDER NETWORKS row is `WARN` with the matching network name and UUID, and the sub-port and trunk are still created in that existing network. If several networks match one VLAN, the first is used and the row says so.

There is no rollback and no idempotency check. If a step fails, resources created earlier in the run are left in place. Re-running finds the VLAN networks created earlier (and skips creating them) but creates a new parent port, sub-ports and trunks.

If the `network trunk show` output of your client prints `sub_ports` as a pre-formatted string instead of JSON, `--trunk-port` parses that form as well. I am less than certain how every OpenStack release renders it (the same applies to the `Status` column that `--list-trunk` requests with `--long`), and the exact `openstack` flags used (`--no-fixed-ip`, `--provider-segment`, `--provider-physical-network` on `network list`) were not exercised against a live cloud; try one VLAN with `--dry-run` first.

### Pre-check behaviour

| Check | Applies to |
| ----- | ---------- |
| `openstack` on `PATH` and credentials exported (exit code 2 if not) | create + dry-run + `--trunk-port` + `--list-trunk` |
| `--vlans`, `--net-names`, `--parent-network` present; counts match; VLAN IDs valid and unique | create + dry-run |
| `--parent-network` exists and is a provider network | create + dry-run |
| Per-VLAN existing-network lookup | create + dry-run |
| Trunk exists; parent port, sub-ports and networks resolve | `--trunk-port` only |

### Exit codes

| Code | Meaning |
| ---- | ------- |
| `0` | Completed; no row failed. `WARN` and `INFO` rows do not fail the run. |
| `1` | At least one `FAIL` (parent network missing, a create step failed, trunk not found, trunk list call failed). |
| `2` | Pre-check failed (`openstack` not found or credentials missing). Argument errors from `argparse` also exit 2. |

### Status colours

| Status | Colour | Meaning |
| ------ | ------ | ------- |
| `OK` | green | Done (or a read-only lookup succeeded) |
| `WARN` | yellow | Skipped or noteworthy, e.g. VLAN network already present |
| `INFO` | cyan | Dry-run: planned, not executed |
| `FAIL` | red | Step failed |

### Verification

```bash
# Confirm what a run created
./trunk-port-create.py --trunk-port <TRUNK_NAME_OR_UUID>

# Native CLI cross-check
openstack network trunk show <TRUNK_NAME_OR_UUID>
```

### Example outputs

Dry run (`--dry-run`):

```
trunk-port-create
╭────────────────┬─────────────────────────┬───────────────────────────╮
│ Parent Network │ Report Time             │ Mode                      │
├────────────────┼─────────────────────────┼───────────────────────────┤
│ mgmt-provider  │ 2026-12-09 21:19:13 IST │ DRY-RUN (no changes made) │
╰────────────────┴─────────────────────────┴───────────────────────────╯

PARENT NETWORK
╭───────────────┬──────────┬────────────────────────────────────────────╮
│ Network       │  Status  │ Output                                     │
├───────────────┼──────────┼────────────────────────────────────────────┤
│ mgmt-provider │    OK    │ Network: mgmt-provider                     │
│               │          │ UUID: 11111111-1111-1111-1111-111111111111 │
│               │          │ Physical network: physnet1                 │
╰───────────────┴──────────┴────────────────────────────────────────────╯

PARENT PORT
╭────────────────────────────────┬──────────┬──────────────────────────────────────────────────────────╮
│ Port Name                      │  Status  │ Output                                                   │
├────────────────────────────────┼──────────┼──────────────────────────────────────────────────────────┤
│ mgmt-provider-parent-port-4380 │   INFO   │ DRY-RUN, would run:                                      │
│                                │          │ openstack port create --network                          │
│                                │          │ 11111111-1111-1111-1111-111111111111 --no-fixed-ip       │
│                                │          │ --no-security-group --disable-port-security              │
│                                │          │ mgmt-provider-parent-port-4380 -f json                   │
│                                │          │                                                          │
│                                │          │ UUID: <uuid:mgmt-provider-parent-port-4380>              │
│                                │          │ MAC: <PARENT_PORT_MAC>                                   │
│                                │          │ Network: mgmt-provider                                   │
╰────────────────────────────────┴──────────┴──────────────────────────────────────────────────────────╯

VLAN PROVIDER NETWORKS
╭───────────┬──────────┬───────────────────────────────────────────────────────────────────────────────╮
│ VLAN      │  Status  │ Output                                                                        │
├───────────┼──────────┼───────────────────────────────────────────────────────────────────────────────┤
│ VLAN 1003 │   WARN   │ network already present for VLAN ID 1003; skipping creation                   │
│           │          │                                                                               │
│           │          │ Network: legacy-vlan1003                                                      │
│           │          │ UUID: 22222222-2222-2222-2222-222222222222                                    │
├───────────┼──────────┼───────────────────────────────────────────────────────────────────────────────┤
│ VLAN 1004 │   INFO   │ DRY-RUN, would run:                                                           │
│           │          │ openstack network create --provider-network-type vlan                         │
│           │          │ --provider-physical-network physnet1 --provider-segment 1004 app-vlan1004 -f  │
│           │          │ json                                                                          │
│           │          │                                                                               │
│           │          │ Network: app-vlan1004                                                         │
│           │          │ UUID: <uuid:app-vlan1004>                                                     │
│           │          │ Physical network: physnet1                                                    │
╰───────────┴──────────┴───────────────────────────────────────────────────────────────────────────────╯

SUB-PORTS
╭───────────────────┬──────────┬───────────────────────────────────────────────────────────────────────╮
│ Port Name         │  Status  │ Output                                                                │
├───────────────────┼──────────┼───────────────────────────────────────────────────────────────────────┤
│ vlan-subport-4380 │   INFO   │ DRY-RUN, would run:                                                   │
│                   │          │ openstack port create --network 22222222-2222-2222-2222-222222222222  │
│                   │          │ --mac-address '<PARENT_PORT_MAC>' --no-fixed-ip --no-security-group   │
│                   │          │ --disable-port-security vlan-subport-4380 -f json                     │
│                   │          │                                                                       │
│                   │          │ UUID: <uuid:vlan-subport-4380>                                        │
│                   │          │ MAC: <PARENT_PORT_MAC>                                                │
│                   │          │ Network UUID: 22222222-2222-2222-2222-222222222222                    │
├───────────────────┼──────────┼───────────────────────────────────────────────────────────────────────┤
│ vlan-subport-4380 │   INFO   │ DRY-RUN, would run:                                                   │
│                   │          │ openstack port create --network '<uuid:app-vlan1004>' --mac-address   │
│                   │          │ '<PARENT_PORT_MAC>' --no-fixed-ip --no-security-group                 │
│                   │          │ --disable-port-security vlan-subport-4380 -f json                     │
│                   │          │                                                                       │
│                   │          │ UUID: <uuid:vlan-subport-4380>                                        │
│                   │          │ MAC: <PARENT_PORT_MAC>                                                │
│                   │          │ Network UUID: <uuid:app-vlan1004>                                     │
╰───────────────────┴──────────┴───────────────────────────────────────────────────────────────────────╯

TRUNKS
╭─────────────────┬──────────┬─────────────────────────────────────────────────────────────────────────╮
│ Trunk Name      │  Status  │ Output                                                                  │
├─────────────────┼──────────┼─────────────────────────────────────────────────────────────────────────┤
│ trunk-port-4380 │   INFO   │ DRY-RUN, would run:                                                     │
│                 │          │ openstack network trunk create --parent-port                            │
│                 │          │ '<uuid:mgmt-provider-parent-port-4380>' --subport                       │
│                 │          │ 'port=<uuid:vlan-subport-4380>,segmentation-type=vlan,segmentation-id=1 │
│                 │          │ 003' trunk-port-4380 -f json                                            │
│                 │          │                                                                         │
│                 │          │ UUID: <uuid:trunk-port-4380>                                            │
│                 │          │ Parent port: <uuid:mgmt-provider-parent-port-4380>                      │
│                 │          │ Sub-port: <uuid:vlan-subport-4380> (vlan 1003)                          │
├─────────────────┼──────────┼─────────────────────────────────────────────────────────────────────────┤
│ trunk-port-4380 │   INFO   │ DRY-RUN, would run:                                                     │
│                 │          │ openstack network trunk create --parent-port                            │
│                 │          │ '<uuid:mgmt-provider-parent-port-4380>' --subport                       │
│                 │          │ 'port=<uuid:vlan-subport-4380>,segmentation-type=vlan,segmentation-id=1 │
│                 │          │ 004' trunk-port-4380 -f json                                            │
│                 │          │                                                                         │
│                 │          │ UUID: <uuid:trunk-port-4380>                                            │
│                 │          │ Parent port: <uuid:mgmt-provider-parent-port-4380>                      │
│                 │          │ Sub-port: <uuid:vlan-subport-4380> (vlan 1004)                          │
╰─────────────────┴──────────┴─────────────────────────────────────────────────────────────────────────╯
```

Execute (`--provider-physical physnet2`):

```
trunk-port-create
╭────────────────┬─────────────────────────┬─────────╮
│ Parent Network │ Report Time             │ Mode    │
├────────────────┼─────────────────────────┼─────────┤
│ mgmt-provider  │ 2026-12-09 21:19:14 IST │ EXECUTE │
╰────────────────┴─────────────────────────┴─────────╯

PARENT NETWORK
╭───────────────┬──────────┬────────────────────────────────────────────╮
│ Network       │  Status  │ Output                                     │
├───────────────┼──────────┼────────────────────────────────────────────┤
│ mgmt-provider │    OK    │ Network: mgmt-provider                     │
│               │          │ UUID: 11111111-1111-1111-1111-111111111111 │
│               │          │ Physical network: physnet1                 │
╰───────────────┴──────────┴────────────────────────────────────────────╯

PARENT PORT
╭────────────────────────────────┬──────────┬────────────────────────────────────────────╮
│ Port Name                      │  Status  │ Output                                     │
├────────────────────────────────┼──────────┼────────────────────────────────────────────┤
│ mgmt-provider-parent-port-9020 │    OK    │ UUID: 00000000-0000-0000-0000-000000000001 │
│                                │          │ MAC: fa:16:3e:aa:bb:cc                     │
│                                │          │ Network: mgmt-provider                     │
╰────────────────────────────────┴──────────┴────────────────────────────────────────────╯

VLAN PROVIDER NETWORKS
╭───────────┬──────────┬─────────────────────────────────────────────────────────────╮
│ VLAN      │  Status  │ Output                                                      │
├───────────┼──────────┼─────────────────────────────────────────────────────────────┤
│ VLAN 1003 │   WARN   │ network already present for VLAN ID 1003; skipping creation │
│           │          │                                                             │
│           │          │ Network: legacy-vlan1003                                    │
│           │          │ UUID: 22222222-2222-2222-2222-222222222222                  │
├───────────┼──────────┼─────────────────────────────────────────────────────────────┤
│ VLAN 1004 │    OK    │ Network: app-vlan1004                                       │
│           │          │ UUID: 00000000-0000-0000-0000-000000000004                  │
│           │          │ Physical network: physnet2                                  │
╰───────────┴──────────┴─────────────────────────────────────────────────────────────╯

SUB-PORTS
╭───────────────────┬──────────┬────────────────────────────────────────────────────╮
│ Port Name         │  Status  │ Output                                             │
├───────────────────┼──────────┼────────────────────────────────────────────────────┤
│ vlan-subport-9020 │    OK    │ UUID: 00000000-0000-0000-0000-000000000002         │
│                   │          │ MAC: fa:16:3e:aa:bb:cc                             │
│                   │          │ Network UUID: 22222222-2222-2222-2222-222222222222 │
├───────────────────┼──────────┼────────────────────────────────────────────────────┤
│ vlan-subport-9020 │    OK    │ UUID: 00000000-0000-0000-0000-000000000005         │
│                   │          │ MAC: fa:16:3e:aa:bb:cc                             │
│                   │          │ Network UUID: 00000000-0000-0000-0000-000000000004 │
╰───────────────────┴──────────┴────────────────────────────────────────────────────╯

TRUNKS
╭─────────────────┬──────────┬────────────────────────────────────────────────────────────╮
│ Trunk Name      │  Status  │ Output                                                     │
├─────────────────┼──────────┼────────────────────────────────────────────────────────────┤
│ trunk-port-9020 │    OK    │ UUID: 00000000-0000-0000-0000-000000000003                 │
│                 │          │ Parent port: 00000000-0000-0000-0000-000000000001          │
│                 │          │ Sub-port: 00000000-0000-0000-0000-000000000002 (vlan 1003) │
├─────────────────┼──────────┼────────────────────────────────────────────────────────────┤
│ trunk-port-9020 │    OK    │ UUID: 00000000-0000-0000-0000-000000000006                 │
│                 │          │ Parent port: 00000000-0000-0000-0000-000000000001          │
│                 │          │ Sub-port: 00000000-0000-0000-0000-000000000005 (vlan 1004) │
╰─────────────────┴──────────┴────────────────────────────────────────────────────────────╯
```

Inspect a trunk (`--trunk-port`):

```
trunk-port-create
╭─────────────────┬─────────────────────────┬───────────────────╮
│ Trunk           │ Report Time             │ Mode              │
├─────────────────┼─────────────────────────┼───────────────────┤
│ trunk-port-4821 │ 2026-12-09 21:19:14 IST │ QUERY (read-only) │
╰─────────────────┴─────────────────────────┴───────────────────╯

TRUNK
╭─────────────────┬──────────┬─────────────────────────────────────────────────────────────────────────╮
│ Trunk           │  Status  │ Output                                                                  │
├─────────────────┼──────────┼─────────────────────────────────────────────────────────────────────────┤
│ trunk-port-4821 │    OK    │ UUID: 55555555-5555-5555-5555-555555555555                              │
│                 │          │ Trunk status: ACTIVE                                                    │
│                 │          │ Parent port: mgmt-provider-parent-port-4821                             │
│                 │          │ (66666666-6666-6666-6666-666666666666)                                  │
│                 │          │ Parent network: mgmt-provider (11111111-1111-1111-1111-111111111111)    │
╰─────────────────┴──────────┴─────────────────────────────────────────────────────────────────────────╯

TRUNK SUB-PORTS
╭─────────┬──────────┬──────────────────────────────────────┬──────────────────────────────────────╮
│ VLAN ID │  Status  │ Port Name                            │ Network Name                         │
├─────────┼──────────┼──────────────────────────────────────┼──────────────────────────────────────┤
│ 1003    │    OK    │ vlan-subport-4821                    │ legacy-vlan1003                      │
│         │          │ 88888888-8888-8888-8888-888888888888 │ 22222222-2222-2222-2222-222222222222 │
├─────────┼──────────┼──────────────────────────────────────┼──────────────────────────────────────┤
│ 1004    │    OK    │ vlan-subport-4821                    │ app-vlan1004                         │
│         │          │ 77777777-7777-7777-7777-777777777777 │ 44444444-4444-4444-4444-444444444444 │
╰─────────┴──────────┴──────────────────────────────────────┴──────────────────────────────────────╯
```

List all trunks (`--list-trunk`). Status is green for `ACTIVE`, red for `ERROR` and yellow for anything else (`DOWN`, `BUILD`, `DEGRADED`); an empty cloud prints a `WARN` row "no trunks found":

```
trunk-port-create
╭─────────────────┬─────────────────────────┬───────────────────╮
│ Action          │ Report Time             │ Mode              │
├─────────────────┼─────────────────────────┼───────────────────┤
│ list all trunks │ 2026-12-09 21:35:25 IST │ QUERY (read-only) │
╰─────────────────┴─────────────────────────┴───────────────────╯

TRUNK PORTS (2)
╭─────────────────┬──────────────────────────────────────┬────────────╮
│ Trunk Name      │ Trunk ID                             │   Status   │
├─────────────────┼──────────────────────────────────────┼────────────┤
│ trunk-port-4821 │ 55555555-5555-5555-5555-555555555555 │   ACTIVE   │
├─────────────────┼──────────────────────────────────────┼────────────┤
│ trunk-port-7310 │ 99999999-9999-9999-9999-999999999999 │    DOWN    │
╰─────────────────┴──────────────────────────────────────┴────────────╯
```

Parent network is not a provider network (exit code 1):

```
trunk-port-create
╭────────────────┬─────────────────────────┬─────────╮
│ Parent Network │ Report Time             │ Mode    │
├────────────────┼─────────────────────────┼─────────┤
│ tenant-vxlan   │ 2026-12-09 21:19:15 IST │ EXECUTE │
╰────────────────┴─────────────────────────┴─────────╯

PARENT NETWORK
╭──────────────┬──────────┬────────────────────────────────────────────────────────────────────────────╮
│ Network      │  Status  │ Output                                                                     │
├──────────────┼──────────┼────────────────────────────────────────────────────────────────────────────┤
│ tenant-vxlan │   FAIL   │ no provider network found for the given name/UUID (network exists but is   │
│              │          │ not a provider network)                                                    │
╰──────────────┴──────────┴────────────────────────────────────────────────────────────────────────────╯
```

Pre-check failure (exit code 2):

```
trunk-port-create
╭───────┬─────────────────────────┬───────────────────╮
│ Trunk │ Report Time             │ Mode              │
├───────┼─────────────────────────┼───────────────────┤
│ x     │ 2026-12-09 21:19:04 IST │ QUERY (read-only) │
╰───────┴─────────────────────────┴───────────────────╯

PRECHECKS
╭───────────────┬──────────┬───────────────────────────────────────────────────────────────────────────╮
│ Check         │  Status  │ Output                                                                    │
├───────────────┼──────────┼───────────────────────────────────────────────────────────────────────────┤
│ openstack CLI │   FAIL   │ 'openstack' not found in PATH                                             │
├───────────────┼──────────┼───────────────────────────────────────────────────────────────────────────┤
│ Credentials   │   FAIL   │ OS_USERNAME, OS_PASSWORD, OS_AUTH_URL not set; export the OpenStack RC    │
│               │          │ file or set OS_CLOUD                                                      │
╰───────────────┴──────────┴───────────────────────────────────────────────────────────────────────────╯
```

---

## `trunk-port-create-v2.py`

Successor to `trunk-port-create.py`, same Rich table output. It creates one parent port and **one** trunk carrying every requested VLAN as a sub-port, rolls back what a failed run created, can add VLANs to an existing trunk (creating the network and sub-port itself, or attaching ports you already created with `--subports`), and still offers the read-only `--trunk-port` and `--list-trunk` lookups. All cloud calls are `openstack ...` run through `subprocess` (no shell), with a 120 s timeout per call.

**Dependencies (local):**

- `python3` (3.9+), `rich` — runtime and table rendering (`python3 -m pip install rich`)
- `openstack` (python-openstackclient) on `PATH` — every cloud operation
- OpenStack credentials in the environment: `OS_CLOUD`, or `OS_USERNAME` + `OS_PASSWORD` + `OS_AUTH_URL` (source your RC file first)
- A role allowed to filter networks by provider attributes, create provider networks and ports, and modify trunks (typically admin)

**Dependencies (hypervisor / remote host):**

- None. The script talks only to the OpenStack APIs through the CLI.

**What it does (create mode):**

1. Validates arguments and runs the pre-checks (CLI on `PATH`, credentials set).
2. Looks up an existing VLAN network for every requested VLAN ID, whatever its name (restricted to `--provider-physical` when given).
3. Resolves `--parent-network` (name or UUID). If it is missing or not a provider network, the run stops before anything is created.
4. Draws a 4-digit run ID whose derived names (parent port, trunk, one sub-port per VLAN) are all unused in the cloud; it redraws up to 5 times, then fails before any change.
5. Creates the parent port (no IP, no security group, port security disabled) and one trunk on it.
6. For each VLAN: creates the VLAN provider network if none exists, creates a sub-port in it with the parent port's MAC, and attaches it to the trunk with `openstack network trunk set --subport port=<PORT>,segmentation-type=vlan,segmentation-id=<VLAN> <TRUNK>`.
7. Renders PARENT NETWORK, PARENT PORT, TRUNKS, VLAN PROVIDER NETWORKS, SUB-PORTS and, for real runs, CREATED RESOURCES tables.

**What it does (add mode, `--trunk-port` with `--vlans`):**

1. Reads the trunk (`network trunk show`), its parent port and the VLANs already bound (`openstack network subport list --trunk <TRUNK>`). The parent network is taken from the trunk, so `--parent-network` is rejected.
2. VLANs already on the trunk are skipped with a `WARN` row, so re-running is safe.
3. Without `--subports`: looks up each remaining VLAN's network on the parent port's physical network (or `--provider-physical`), creates it if missing, creates a sub-port with the parent port's MAC and attaches it. A same-VLAN network on a different physical network is not reused; a new one is created on the parent's physical network.
4. With `--subports`: attaches the ports you supply instead of creating any (see "Attaching existing ports").

### Usage

```bash
# Preview a create run (read-only lookups only)
./trunk-port-create-v2.py \
  --vlans <VLAN_ID>[,<VLAN_ID>...] \
  --net-names <NAME>[,<NAME>...] \
  --parent-network <PARENT_NETWORK_NAME_OR_UUID> \
  --dry-run

# Create the parent port, one trunk, VLAN networks and sub-ports
./trunk-port-create-v2.py \
  --vlans <VLAN_ID>[,<VLAN_ID>...] \
  --net-names <NAME>[,<NAME>...] \
  --parent-network <PARENT_NETWORK_NAME_OR_UUID> \
  [--provider-physical <PHYSICAL_NETWORK_LABEL>] [--no-rollback]

# Add VLANs to an existing trunk; the script creates the network and sub-port
./trunk-port-create-v2.py \
  --trunk-port <TRUNK_NAME_OR_UUID> \
  --vlans <VLAN_ID>[,<VLAN_ID>...] \
  --net-names <NAME>[,<NAME>...] \
  [--provider-physical <PHYSICAL_NETWORK_LABEL>] [--dry-run] [--no-rollback]

# Attach ports you already created to an existing trunk (no --net-names)
./trunk-port-create-v2.py \
  --trunk-port <TRUNK_NAME_OR_UUID> \
  --vlans <VLAN_ID>[,<VLAN_ID>...] \
  --subports <PORT_NAME_OR_UUID>[,<PORT_NAME_OR_UUID>...] \
  [--provider-physical <PHYSICAL_NETWORK_LABEL>] [--dry-run]

# Show the VLAN IDs, sub-port names and network names of an existing trunk
./trunk-port-create-v2.py --trunk-port <TRUNK_NAME_OR_UUID>

# List every trunk with its UUID and status
./trunk-port-create-v2.py --list-trunk
```

### Options

| Flag | Required | Description |
| ---- | -------- | ----------- |
| `--vlans VLANS` | Yes (create, dry-run, add) | Comma-separated VLAN IDs, 1–4094, no duplicates. A single value is accepted. |
| `--net-names NAMES` | Yes (create, dry-run, add without `--subports`) | Comma-separated network names, matched to `--vlans` by position; the counts must be equal. Not allowed with `--subports`. |
| `--parent-network NET` | Yes (create, dry-run) | Name or UUID of an existing provider network. Holds the parent port and supplies the physical network label for new VLAN networks. Not allowed with `--trunk-port`. |
| `--trunk-port TRUNK` | Add mode and query mode | Name or UUID of an existing trunk. Alone: read-only lookup. With `--vlans`: add mode (VLANs already on the trunk are skipped). |
| `--subports PORTS` | No (add mode only) | Comma-separated names or UUIDs of existing ports, matched to `--vlans` by position; counts must be equal and a port may appear only once. Requires `--trunk-port` and `--vlans`; rejected with `--net-names`, `--parent-network`, `--list-trunk` or in create mode. |
| `--provider-physical LABEL` | No | `provider:physical_network` label. Restricts the existing-VLAN lookup to it and is used when creating new VLAN networks. Without it, create mode looks on all physical networks and creates on the parent network's label; add mode uses the parent port's label for both. |
| `--list-trunk` | No (separate mode) | Read-only. Lists every trunk with its name, UUID and status. Cannot be combined with `--trunk-port`, the create options or `--dry-run` / `--no-rollback`. |
| `--dry-run` | No | Runs only the read-only lookups and shows each planned `openstack` command with placeholder UUIDs. Nothing is changed. Not allowed with `--trunk-port` alone or `--list-trunk`. |
| `--no-rollback` | No | On failure keep the resources created in this run instead of deleting them (for debugging); they are listed under CREATED RESOURCES. Not allowed with `--trunk-port` alone or `--list-trunk`. |

### Examples

```bash
# Dry run: VLAN 1003 may already exist, VLAN 1004 would be created
./trunk-port-create-v2.py \
  --vlans 1003,1004 \
  --net-names legacy-vlan1003,app-vlan1004 \
  --parent-network mgmt-provider \
  --dry-run

# Execute, creating new VLAN networks on a specific physical network label
./trunk-port-create-v2.py \
  --vlans 1003,1004 \
  --net-names legacy-vlan1003,app-vlan1004 \
  --parent-network mgmt-provider \
  --provider-physical physnet2

# Add VLANs 1004 (already on the trunk, skipped) and 1006 (new) to an existing trunk
./trunk-port-create-v2.py \
  --trunk-port trunk-port-9020 \
  --vlans 1004,1006 \
  --net-names app-vlan1004,app-vlan1006

# Attach an existing port to VLAN 1005 of an existing trunk (preview first)
./trunk-port-create-v2.py \
  --trunk-port trunk-port-9020 \
  --vlans 1005 \
  --subports app-port-1005 \
  --dry-run

# Attach two existing ports, one by name and one by UUID
./trunk-port-create-v2.py \
  --trunk-port <TRUNK_UUID> \
  --vlans 1005,1006 \
  --subports app-port-1005,<PORT_UUID>

# Inspect an existing trunk
./trunk-port-create-v2.py --trunk-port trunk-port-9020

# List all trunks
./trunk-port-create-v2.py --list-trunk
```

### Resource naming

One 4-digit run ID is drawn per create run and reused for the parent port, the trunk and every sub-port. The script checks the cloud first, so the derived names are unused when the run starts.

| Resource | Name |
| -------- | ---- |
| Parent port | `<parent-network-name>-parent-port-<ID>` |
| Trunk | `trunk-port-<ID>` |
| Sub-port | `vlan-subport-<VLAN>-<ID>` |
| New VLAN network | the name given in `--net-names` |

Add mode draws its own ID for the sub-port names it creates (`vlan-subport-<VLAN>-<ID>`), so those names are not the trunk's original ID. Ports attached with `--subports` keep their own names.

### Attaching existing ports (`--subports`)

Use this when the ports already exist. The script creates no network and no port, runs no rollback and never deletes your port; a port that cannot be attached is reported `FAIL` and left untouched. A bad VLAN does not stop the others.

The network is found from the VLAN ID (`--net-names` is not used), and each port must belong to it. If several networks carry the same VLAN ID, the port's own network picks the match; `--provider-physical` narrows the lookup.

Each port is checked before `openstack network trunk set --subport` runs:

| Check | Result |
| ----- | ------ |
| Port exists (name or UUID resolves to one port) | `FAIL` if not found or ambiguous |
| VLAN network exists and the port is in it | `FAIL` otherwise, naming the network(s) found |
| Port is not the trunk's parent port | `FAIL` otherwise |
| VLAN not already on the trunk | `WARN` and skipped if it is bound to this same port; `FAIL` if bound to a different port |
| Port is not already on this trunk under another VLAN | `FAIL` otherwise |
| Port is not a sub-port (`device_owner=trunk:subport`) or parent port (`trunk_details`) of another trunk | `FAIL` otherwise |

Anything else Neutron refuses is shown as `trunk set --subport failed: <error>`.

### Rollback and timeouts

- A VLAN that fails removes only the network (if this run created it) and sub-port this run created for that VLAN; the trunk and the VLANs already attached stay.
- If no VLAN reaches the trunk in create mode, the empty trunk and parent port are removed too.
- Only UUIDs recorded in the run ledger are ever deleted, so an existing network or trunk is never removed. A failed delete is reported `FAIL` and stays in CREATED RESOURCES for manual cleanup.
- `--no-rollback` keeps everything and lists it under CREATED RESOURCES.
- If a create or attach call hits the 120 s CLI timeout, the script looks the resource up (by name, or by VLAN for a network and by the trunk's sub-port list for an attach) and adopts it with the note `found after the CLI timed out; verify the resource`. If it cannot be confirmed the step is `FAIL`.
- Add mode with `--subports` creates nothing, so it has no ROLLBACK or CREATED RESOURCES tables.

### Pre-check behaviour

| Check | Applies to |
| ----- | ---------- |
| `openstack` on `PATH` and credentials exported (exit code 2 if not) | create, dry-run, add, `--subports`, `--trunk-port`, `--list-trunk` |
| `--vlans`, `--net-names`, `--parent-network` present; counts match; VLAN IDs valid and unique | create, dry-run |
| `--vlans` and `--net-names` present with matching counts; no `--parent-network` | add |
| `--vlans` and `--subports` present with matching counts; no `--net-names` | `--subports` |
| `--parent-network` exists and is a provider network | create, dry-run |
| Trunk exists and its sub-port list can be read; a non-`ACTIVE`/`DOWN` trunk status gives a `WARN` (sub-port changes may be refused) | add, `--subports` |
| Parent port readable; parent network resolves (or `--provider-physical` given) | add (not `--subports`) |
| Per-VLAN existing-network lookup (VLANs already on the trunk are not looked up) | create, dry-run, add |
| Unused run ID found | create, dry-run, add (not `--subports`) |
| Per-port and per-VLAN checks in the table above | `--subports` |
| Trunk exists; parent port, sub-ports and networks resolve | `--trunk-port` only |

### Exit codes

| Code | Meaning |
| ---- | ------- |
| `0` | Completed; no row failed. `WARN` and `INFO` rows do not fail the run. |
| `1` | At least one `FAIL` (parent network missing, a create or attach step failed, trunk not found, a port or network check failed). |
| `2` | Pre-check failed (`openstack` not found or credentials missing). Argument errors from `argparse` also exit 2. |

Status colours are the same as for `trunk-port-create.py` (`OK` green, `WARN` yellow, `INFO` cyan, `FAIL` red).

### Compatibility notes

The sub-port commands used are `openstack network subport list --trunk <TRUNK>` and `openstack network trunk set --subport ...`; the older `network trunk subport list|add` forms are not used. I am less than certain that every OpenStack release prints the same `-f json` field names for these calls (for example `Segmentation ID`) and for `port show` (`device_owner`, `trunk_details`); they were exercised against a simulated CLI, not a live cloud. Try one VLAN with `--dry-run`, then a real single-VLAN run, before relying on it.

### Verification

```bash
# Confirm what a run created or attached
./trunk-port-create-v2.py --trunk-port <TRUNK_NAME_OR_UUID>

# Native CLI cross-check
openstack network subport list --trunk <TRUNK_NAME_OR_UUID>
openstack network trunk show <TRUNK_NAME_OR_UUID>
```

### Example outputs

Every UUID in these transcripts is a placeholder sample.

Create (`--vlans 1003,1004 --net-names legacy-vlan1003,app-vlan1004 --parent-network mgmt-provider`):

```
trunk-port-create
╭────────────────┬─────────────────────────┬─────────╮
│ Parent Network │ Report Time             │ Mode    │
├────────────────┼─────────────────────────┼─────────┤
│ mgmt-provider  │ 2026-12-14 16:59:06 IST │ EXECUTE │
╰────────────────┴─────────────────────────┴─────────╯

PARENT NETWORK
╭───────────────┬──────────┬────────────────────────────────────────────╮
│ Network       │  Status  │ Output                                     │
├───────────────┼──────────┼────────────────────────────────────────────┤
│ mgmt-provider │    OK    │ Network: mgmt-provider                     │
│               │          │ UUID: 11111111-1111-1111-1111-111111111111 │
│               │          │ Physical network: physnet1                 │
╰───────────────┴──────────┴────────────────────────────────────────────╯

PARENT PORT
╭────────────────────────────────┬──────────┬────────────────────────────────────────────╮
│ Port Name                      │  Status  │ Output                                     │
├────────────────────────────────┼──────────┼────────────────────────────────────────────┤
│ mgmt-provider-parent-port-9020 │    OK    │ UUID: 00000000-0000-0000-0000-000000000001 │
│                                │          │ MAC: fa:16:3e:00:00:01                     │
│                                │          │ Network: mgmt-provider                     │
╰────────────────────────────────┴──────────┴────────────────────────────────────────────╯

TRUNKS
╭─────────────────┬──────────┬───────────────────────────────────────────────────╮
│ Trunk Name      │  Status  │ Output                                            │
├─────────────────┼──────────┼───────────────────────────────────────────────────┤
│ trunk-port-9020 │    OK    │ UUID: 00000000-0000-0000-0000-000000000002        │
│                 │          │ Parent port: 00000000-0000-0000-0000-000000000001 │
│                 │          │ VLANs: 1003, 1004                                 │
╰─────────────────┴──────────┴───────────────────────────────────────────────────╯

VLAN PROVIDER NETWORKS
╭───────────┬──────────┬─────────────────────────────────────────────────────────────╮
│ VLAN      │  Status  │ Output                                                      │
├───────────┼──────────┼─────────────────────────────────────────────────────────────┤
│ VLAN 1003 │   WARN   │ network already present for VLAN ID 1003; skipping creation │
│           │          │                                                             │
│           │          │ Network: legacy-vlan1003                                    │
│           │          │ UUID: 22222222-2222-2222-2222-222222222222                  │
├───────────┼──────────┼─────────────────────────────────────────────────────────────┤
│ VLAN 1004 │    OK    │ Network: app-vlan1004                                       │
│           │          │ UUID: 00000000-0000-0000-0000-000000000004                  │
│           │          │ Physical network: physnet1                                  │
╰───────────┴──────────┴─────────────────────────────────────────────────────────────╯

SUB-PORTS
╭────────────────────────┬──────────┬────────────────────────────────────────────────────╮
│ Port Name              │  Status  │ Output                                             │
├────────────────────────┼──────────┼────────────────────────────────────────────────────┤
│ vlan-subport-1003-9020 │    OK    │ UUID: 00000000-0000-0000-0000-000000000003         │
│                        │          │ VLAN: 1003                                         │
│                        │          │ MAC: fa:16:3e:00:00:01                             │
│                        │          │ Network UUID: 22222222-2222-2222-2222-222222222222 │
│                        │          │ Trunk: trunk-port-9020                             │
├────────────────────────┼──────────┼────────────────────────────────────────────────────┤
│ vlan-subport-1004-9020 │    OK    │ UUID: 00000000-0000-0000-0000-000000000005         │
│                        │          │ VLAN: 1004                                         │
│                        │          │ MAC: fa:16:3e:00:00:01                             │
│                        │          │ Network UUID: 00000000-0000-0000-0000-000000000004 │
│                        │          │ Trunk: trunk-port-9020                             │
╰────────────────────────┴──────────┴────────────────────────────────────────────────────╯

CREATED RESOURCES
╭──────────────────────────────────────┬──────────┬────────────────────────────────────────────╮
│ Resource                             │  Status  │ Output                                     │
├──────────────────────────────────────┼──────────┼────────────────────────────────────────────┤
│ port: mgmt-provider-parent-port-9020 │    OK    │ UUID: 00000000-0000-0000-0000-000000000001 │
├──────────────────────────────────────┼──────────┼────────────────────────────────────────────┤
│ trunk: trunk-port-9020               │    OK    │ UUID: 00000000-0000-0000-0000-000000000002 │
├──────────────────────────────────────┼──────────┼────────────────────────────────────────────┤
│ port: vlan-subport-1003-9020         │    OK    │ UUID: 00000000-0000-0000-0000-000000000003 │
├──────────────────────────────────────┼──────────┼────────────────────────────────────────────┤
│ network: app-vlan1004                │    OK    │ UUID: 00000000-0000-0000-0000-000000000004 │
├──────────────────────────────────────┼──────────┼────────────────────────────────────────────┤
│ port: vlan-subport-1004-9020         │    OK    │ UUID: 00000000-0000-0000-0000-000000000005 │
╰──────────────────────────────────────┴──────────┴────────────────────────────────────────────╯
```

Add VLANs to an existing trunk (`--trunk-port trunk-port-9020 --vlans 1004,1006 --net-names app-vlan1004,app-vlan1006`); 1004 is already bound, 1006 is created:

```
trunk-port-create
╭─────────────────┬─────────────────────────┬─────────────────────╮
│ Trunk           │ Report Time             │ Mode                │
├─────────────────┼─────────────────────────┼─────────────────────┤
│ trunk-port-9020 │ 2026-12-14 16:59:06 IST │ ADD VLANS (EXECUTE) │
╰─────────────────┴─────────────────────────┴─────────────────────╯

TRUNK
╭─────────────────┬──────────┬───────────────────────────────────────────────────╮
│ Trunk           │  Status  │ Output                                            │
├─────────────────┼──────────┼───────────────────────────────────────────────────┤
│ trunk-port-9020 │    OK    │ UUID: 00000000-0000-0000-0000-000000000002        │
│                 │          │ Status: ACTIVE                                    │
│                 │          │ Parent port: 00000000-0000-0000-0000-000000000001 │
│                 │          │ MAC: fa:16:3e:00:00:01                            │
│                 │          │ VLANs already bound: 1003, 1004                   │
╰─────────────────┴──────────┴───────────────────────────────────────────────────╯

VLAN PROVIDER NETWORKS
╭───────────┬──────────┬────────────────────────────────────────────╮
│ VLAN      │  Status  │ Output                                     │
├───────────┼──────────┼────────────────────────────────────────────┤
│ VLAN 1006 │    OK    │ Network: app-vlan1006                      │
│           │          │ UUID: 00000000-0000-0000-0000-000000000006 │
│           │          │ Physical network: physnet1                 │
╰───────────┴──────────┴────────────────────────────────────────────╯

SUB-PORTS
╭────────────────────────┬──────────┬────────────────────────────────────────────────────────────────────────╮
│ Port Name              │  Status  │ Output                                                                 │
├────────────────────────┼──────────┼────────────────────────────────────────────────────────────────────────┤
│ VLAN 1004              │   WARN   │ VLAN already on trunk trunk-port-9020 (port                            │
│                        │          │ 00000000-0000-0000-0000-000000000005); skipped                         │
├────────────────────────┼──────────┼────────────────────────────────────────────────────────────────────────┤
│ vlan-subport-1006-9031 │    OK    │ UUID: 00000000-0000-0000-0000-000000000007                             │
│                        │          │ VLAN: 1006                                                             │
│                        │          │ MAC: fa:16:3e:00:00:01                                                 │
│                        │          │ Network UUID: 00000000-0000-0000-0000-000000000006                     │
│                        │          │ Trunk: trunk-port-9020                                                 │
╰────────────────────────┴──────────┴────────────────────────────────────────────────────────────────────────╯

CREATED RESOURCES
╭──────────────────────────────┬──────────┬────────────────────────────────────────────╮
│ Resource                     │  Status  │ Output                                     │
├──────────────────────────────┼──────────┼────────────────────────────────────────────┤
│ network: app-vlan1006        │    OK    │ UUID: 00000000-0000-0000-0000-000000000006 │
├──────────────────────────────┼──────────┼────────────────────────────────────────────┤
│ port: vlan-subport-1006-9031 │    OK    │ UUID: 00000000-0000-0000-0000-000000000007 │
╰──────────────────────────────┴──────────┴────────────────────────────────────────────╯
```

Attach an existing port, dry run (`--trunk-port trunk-port-9020 --vlans 1005 --subports app-port-1005 --dry-run`):

```
trunk-port-create
╭─────────────────┬─────────────────────────┬──────────────────────────────────────╮
│ Trunk           │ Report Time             │ Mode                                 │
├─────────────────┼─────────────────────────┼──────────────────────────────────────┤
│ trunk-port-9020 │ 2026-12-14 16:59:07 IST │ ADD VLANS (DRY-RUN, no changes made) │
╰─────────────────┴─────────────────────────┴──────────────────────────────────────╯

TRUNK
╭─────────────────┬──────────┬───────────────────────────────────────────────────╮
│ Trunk           │  Status  │ Output                                            │
├─────────────────┼──────────┼───────────────────────────────────────────────────┤
│ trunk-port-9020 │    OK    │ UUID: 00000000-0000-0000-0000-000000000002        │
│                 │          │ Status: ACTIVE                                    │
│                 │          │ Parent port: 00000000-0000-0000-0000-000000000001 │
│                 │          │ VLANs already bound: 1003, 1004                   │
╰─────────────────┴──────────┴───────────────────────────────────────────────────╯

VLAN PROVIDER NETWORKS
╭───────────┬──────────┬───────────────────────────────────────────────╮
│ VLAN      │  Status  │ Output                                        │
├───────────┼──────────┼───────────────────────────────────────────────┤
│ VLAN 1005 │    OK    │ port app-port-1005 is in network app-vlan1005 │
│           │          │ UUID: 33333333-3333-3333-3333-333333333333    │
╰───────────┴──────────┴───────────────────────────────────────────────╯

SUB-PORTS
╭───────────────┬──────────┬─────────────────────────────────────────────────────────────────────────────────╮
│ Port Name     │  Status  │ Output                                                                          │
├───────────────┼──────────┼─────────────────────────────────────────────────────────────────────────────────┤
│ app-port-1005 │   INFO   │ DRY-RUN, would run:                                                             │
│               │          │ openstack network trunk set --subport                                           │
│               │          │ port=44444444-4444-4444-4444-444444444444,segmentation-type=vlan,segmentation-i │
│               │          │ d=1005 00000000-0000-0000-0000-000000000002                                     │
│               │          │                                                                                 │
│               │          │ UUID: 44444444-4444-4444-4444-444444444444                                      │
│               │          │ VLAN: 1005                                                                      │
│               │          │ Network UUID: 33333333-3333-3333-3333-333333333333                              │
│               │          │ Trunk: trunk-port-9020                                                          │
╰───────────────┴──────────┴─────────────────────────────────────────────────────────────────────────────────╯
```

Attach an existing port, execute (same options without `--dry-run`):

```
trunk-port-create
╭─────────────────┬─────────────────────────┬─────────────────────╮
│ Trunk           │ Report Time             │ Mode                │
├─────────────────┼─────────────────────────┼─────────────────────┤
│ trunk-port-9020 │ 2026-12-14 16:59:07 IST │ ADD VLANS (EXECUTE) │
╰─────────────────┴─────────────────────────┴─────────────────────╯

TRUNK
╭─────────────────┬──────────┬───────────────────────────────────────────────────╮
│ Trunk           │  Status  │ Output                                            │
├─────────────────┼──────────┼───────────────────────────────────────────────────┤
│ trunk-port-9020 │    OK    │ UUID: 00000000-0000-0000-0000-000000000002        │
│                 │          │ Status: ACTIVE                                    │
│                 │          │ Parent port: 00000000-0000-0000-0000-000000000001 │
│                 │          │ VLANs already bound: 1003, 1004                   │
╰─────────────────┴──────────┴───────────────────────────────────────────────────╯

VLAN PROVIDER NETWORKS
╭───────────┬──────────┬───────────────────────────────────────────────╮
│ VLAN      │  Status  │ Output                                        │
├───────────┼──────────┼───────────────────────────────────────────────┤
│ VLAN 1005 │    OK    │ port app-port-1005 is in network app-vlan1005 │
│           │          │ UUID: 33333333-3333-3333-3333-333333333333    │
╰───────────┴──────────┴───────────────────────────────────────────────╯

SUB-PORTS
╭───────────────┬──────────┬────────────────────────────────────────────────────╮
│ Port Name     │  Status  │ Output                                             │
├───────────────┼──────────┼────────────────────────────────────────────────────┤
│ app-port-1005 │    OK    │ UUID: 44444444-4444-4444-4444-444444444444         │
│               │          │ VLAN: 1005                                         │
│               │          │ Network UUID: 33333333-3333-3333-3333-333333333333 │
│               │          │ Trunk: trunk-port-9020                             │
╰───────────────┴──────────┴────────────────────────────────────────────────────╯
```

Port is in a different network than the VLAN's (`--vlans 1007 --subports app-port-1005`, exit code 1):

```
trunk-port-create
╭─────────────────┬─────────────────────────┬─────────────────────╮
│ Trunk           │ Report Time             │ Mode                │
├─────────────────┼─────────────────────────┼─────────────────────┤
│ trunk-port-9020 │ 2026-12-14 16:59:07 IST │ ADD VLANS (EXECUTE) │
╰─────────────────┴─────────────────────────┴─────────────────────╯

TRUNK
╭─────────────────┬──────────┬───────────────────────────────────────────────────╮
│ Trunk           │  Status  │ Output                                            │
├─────────────────┼──────────┼───────────────────────────────────────────────────┤
│ trunk-port-9020 │    OK    │ UUID: 00000000-0000-0000-0000-000000000002        │
│                 │          │ Status: ACTIVE                                    │
│                 │          │ Parent port: 00000000-0000-0000-0000-000000000001 │
│                 │          │ VLANs already bound: 1003, 1004                   │
╰─────────────────┴──────────┴───────────────────────────────────────────────────╯

VLAN PROVIDER NETWORKS
╭───────────┬──────────┬─────────────────────────────────────────────────────────────────────────────────────╮
│ VLAN      │  Status  │ Output                                                                              │
├───────────┼──────────┼─────────────────────────────────────────────────────────────────────────────────────┤
│ VLAN 1007 │   FAIL   │ port 44444444-4444-4444-4444-444444444444 is in network                             │
│           │          │ 33333333-3333-3333-3333-333333333333, not in a VLAN 1007 network; found:            │
│           │          │ other-vlan1007 (55555555-5555-5555-5555-555555555555)                               │
╰───────────┴──────────┴─────────────────────────────────────────────────────────────────────────────────────╯
```

Inspect a trunk (`--trunk-port trunk-port-9020`):

```
trunk-port-create
╭─────────────────┬─────────────────────────┬───────────────────╮
│ Trunk           │ Report Time             │ Mode              │
├─────────────────┼─────────────────────────┼───────────────────┤
│ trunk-port-9020 │ 2026-12-14 16:59:08 IST │ QUERY (read-only) │
╰─────────────────┴─────────────────────────┴───────────────────╯

TRUNK
╭─────────────────┬──────────┬───────────────────────────────────────────────────────────────────────────────╮
│ Trunk           │  Status  │ Output                                                                        │
├─────────────────┼──────────┼───────────────────────────────────────────────────────────────────────────────┤
│ trunk-port-9020 │    OK    │ UUID: 00000000-0000-0000-0000-000000000002                                    │
│                 │          │ Trunk status: ACTIVE                                                          │
│                 │          │ Parent port: mgmt-provider-parent-port-9020                                   │
│                 │          │ (00000000-0000-0000-0000-000000000001)                                        │
│                 │          │ Parent network: mgmt-provider (11111111-1111-1111-1111-111111111111)          │
╰─────────────────┴──────────┴───────────────────────────────────────────────────────────────────────────────╯

TRUNK SUB-PORTS
╭─────────┬──────────┬──────────────────────────────────────┬──────────────────────────────────────╮
│ VLAN ID │  Status  │ Port Name                            │ Network Name                         │
├─────────┼──────────┼──────────────────────────────────────┼──────────────────────────────────────┤
│ 1003    │    OK    │ vlan-subport-1003-9020               │ legacy-vlan1003                      │
│         │          │ 00000000-0000-0000-0000-000000000003 │ 22222222-2222-2222-2222-222222222222 │
├─────────┼──────────┼──────────────────────────────────────┼──────────────────────────────────────┤
│ 1004    │    OK    │ vlan-subport-1004-9020               │ app-vlan1004                         │
│         │          │ 00000000-0000-0000-0000-000000000005 │ 00000000-0000-0000-0000-000000000004 │
╰─────────┴──────────┴──────────────────────────────────────┴──────────────────────────────────────╯
```
