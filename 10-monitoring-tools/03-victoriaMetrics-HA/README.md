# 03-victoriaMetrics-HA

Installs VictoriaMetrics single-node components, Grafana, and HA-oriented service configuration on one monitoring node at a time.

---

## `install-VictoriaMetrics.py`

The installer reads a shared YAML inventory, identifies the current node by matching host interface IPv4 addresses against `vm_host_ip`, installs the required packages and VictoriaMetrics binaries, and deploys systemd units and rendered configuration files. Run the same command individually on every host listed under `vm_host_ip`.

<!-- Inventory files contain infrastructure IP addresses and cluster names. Treat production inventories as sensitive and do not commit them. The addresses below are RFC 5737 documentation examples only. -->

**Dependencies (local):**

- Ubuntu or Debian host with `apt-get` and systemd
- Root access for package installation, user creation, and system configuration
- `/usr/bin/python3`; the installer adds `python3-yaml` and `python3-jinja2` when unavailable
- Outbound HTTPS access to the Grafana repository and GitHub releases
- Debian or Ubuntu on x86_64 (checked at start-up)
- No version input: the component versions are pinned in the script (`VICTORIAMETRICS_VERSION`, `ALERTMANAGER_VERSION`, `GRAFANA_VERSION` near the top of `install-VictoriaMetrics.py`). To move to newer releases, edit those three constants
- The `templates/resources` and `templates/jinja` directories alongside the script

**What it does:**

1. Requires `--install` with `--yaml`, and confirms that `--yaml` points to an existing `.yaml` or `.yml` file. `--yaml` on its own does not install; it prints the available flags and exits with code `2`.
2. Confirms that every required resource and Jinja template exists.
3. Installs the Python YAML and Jinja dependencies when required.
4. Validates the YAML structure, IPv4 addresses, HA priorities, and global IP uniqueness.
   If this node is already installed, stops here: see [Re-running `--install`](#re-running---install).
5. Finds the single host interface whose IPv4 address matches `vm_host_ip`.
6. Installs the OS packages, the Grafana repository, and the pinned Grafana package.
7. Creates the `keepalived_script`, `victoriametrics`, and `alertmanager` system users and required directories.
8. Downloads and installs the pinned `victoria-metrics-prod`, `vmagent-prod`, `vmalert-prod`, `vmauth-prod`, and `vmbackup-prod` release, and the pinned Alertmanager release, verifying their SHA-256 checksums.
9. Renders `/etc/keepalived/keepalived.conf` with the selected interface address, its matching HA priority, the remaining VM hosts as unicast peers, the current hostname as `router_id`, and the configured virtual IP.
10. Copies static resources (including `alertmanager.yml`, whose webhook receiver is the static `http://127.0.0.1:5001`) and renders the remaining systemd, YAML, and exporter target templates.
11. Runs `systemctl daemon-reload`. It does not start or enable services.

### Usage

1. Change to the installer directory:

   ```bash
   cd <REPOSITORY_ROOT>/10-monitoring-tools/03-victoriaMetrics-HA
   ```

2. Create an inventory file using the example below. Every address across `keepalived_ip`, `vm_host_ip`, and `hypervisor_nodes` must be unique.

3. Run the installer as root on each host listed under `vm_host_ip`:

   ```bash
   # Install and configure the current VictoriaMetrics node
   sudo ./install-VictoriaMetrics.py --install \
     --yaml ./victoriametrics-inventory.yaml
   ```

   When the run finishes it prints the additional flags that work with the same `--yaml` (`--dry-run`, `--start`, `--status`, `--check`, `--stop`, `--update`) with an example for each.

   Preview the installation without changing the host:

   ```bash
   sudo ./install-VictoriaMetrics.py --install --dry-run \
     --yaml ./victoriametrics-inventory.yaml
   ```

### Standard operations

Run commands individually on every applicable VictoriaMetrics node. The installer configures only the local node; it does not provide multi-host orchestration. Use the same inventory path and run the installer consistently with `sudo` so that installation and update state remains under `/root/.config/vm-installer/`.

#### First-time setup of three nodes

Create one inventory containing the VIP, all three `vm_host_ip` entries, and the required `hypervisor_nodes`. Each `vm_host_ip` entry must have a unique `ha_prio`.

Run the installation preview on each of the three nodes:

```bash
# Validate the inventory and preview installation on the current node
sudo ./install-VictoriaMetrics.py --install --dry-run \
  --yaml ./victoriametrics-inventory.yaml
```

Install the current node:

```bash
# Install packages, binaries and configuration on the current node
sudo ./install-VictoriaMetrics.py --install \
  --yaml ./victoriametrics-inventory.yaml
```

Start the services after installation:

```bash
# Start the VictoriaMetrics HA services on the current node
sudo ./install-VictoriaMetrics.py --start
```

Repeat the preceding commands on all three nodes, then verify each node:

```bash
# Verify services, HA state and rendered configuration on the current node
sudo ./install-VictoriaMetrics.py --check \
  --yaml ./victoriametrics-inventory.yaml
```

Exactly one local interface must match one address under `vm_host_ip`. Keepalived unicast traffic must be permitted between the three node addresses, and Alertmanager TCP port `9094` must be reachable between the nodes.

#### Add a node to an existing two-node setup

Add the new node and its unique `ha_prio` to `vm_host_ip` in the existing inventory. A newly added node cannot use an existing priority or a priority higher than the highest priority in the stored two-node inventory.

Preview the host update on each existing node:

```bash
# Preview the vm_host_ip change on an existing node
sudo ./install-VictoriaMetrics.py --update --hosts --dry-run \
  --yaml ./victoriametrics-inventory.yaml
```

Apply the host update on each existing node:

```bash
# Add the new HA peer to an existing node
sudo ./install-VictoriaMetrics.py --update --hosts \
  --yaml ./victoriametrics-inventory.yaml
```

Install and start the newly added node using the updated inventory:

```bash
# Install the newly added node
sudo ./install-VictoriaMetrics.py --install \
  --yaml ./victoriametrics-inventory.yaml

# Start the services on the newly added node
sudo ./install-VictoriaMetrics.py --start
```

Verify all three nodes after the update:

```bash
# Verify the current node against the updated inventory
sudo ./install-VictoriaMetrics.py --check \
  --yaml ./victoriametrics-inventory.yaml
```

Do not use `--install` to update either existing node. An existing installation with a changed inventory is rejected and must be updated with `--update --hosts`.

#### Remove a node from `vm_host_ip`

Stop the node being removed while its address is still present in the inventory:

```bash
# Stop the VictoriaMetrics HA services on the node being removed
sudo ./install-VictoriaMetrics.py --stop
```

Remove that node's entry from `vm_host_ip`, then preview the change on each remaining VictoriaMetrics node:

```bash
# Preview removal of the HA peer on a remaining node
sudo ./install-VictoriaMetrics.py --update --hosts --dry-run \
  --yaml ./victoriametrics-inventory.yaml
```

Apply the change on each remaining node:

```bash
# Remove the HA peer from the current remaining node
sudo ./install-VictoriaMetrics.py --update --hosts \
  --yaml ./victoriametrics-inventory.yaml
```

Verify each remaining node against the updated inventory:

```bash
# Verify that the removed peer is absent from active configuration
sudo ./install-VictoriaMetrics.py --check \
  --yaml ./victoriametrics-inventory.yaml
```

Do not run `--update --hosts` on the removed node after deleting its address from `vm_host_ip`. The installer identifies the local node by matching an interface address with `vm_host_ip`; after removal it cannot identify that host. The command updates only the node where it runs, so decommissioning or uninstalling the removed node remains a separate operator action.

On each remaining node, the update removes the peer from `keepalived.conf`, `vmagent.service`, `vmalert.service`, `alertmanager.service`, `vmauth.yml` and `scrape.yml`. Affected running services are reloaded or restarted, and the inventory and rendered copies in `/root/.config/vm-installer/` are refreshed.

#### Update target hosts

Edit `hypervisor_nodes` when adding or removing exporter targets or changing cluster membership. Run the target update on every VictoriaMetrics node so that a node taking over after failover does not use stale target files.

Preview the target update:

```bash
# Preview hypervisor_nodes target changes on the current node
sudo ./install-VictoriaMetrics.py --update --targets --dry-run \
  --yaml ./victoriametrics-inventory.yaml
```

Apply the target update:

```bash
# Update exporter target files on the current node
sudo ./install-VictoriaMetrics.py --update --targets \
  --yaml ./victoriametrics-inventory.yaml
```

Verify the resulting configuration:

```bash
# Verify the current node against the updated target inventory
sudo ./install-VictoriaMetrics.py --check \
  --yaml ./victoriametrics-inventory.yaml
```

The target update changes only `node-exporter.json` and `libvirt-exporter.json`, then reloads `vmagent` when it is running. If both `vm_host_ip` and `hypervisor_nodes` change, apply them as separate operations:

```bash
# Apply HA node membership changes
sudo ./install-VictoriaMetrics.py --update --hosts \
  --yaml ./victoriametrics-inventory.yaml

# Apply exporter target changes
sudo ./install-VictoriaMetrics.py --update --targets \
  --yaml ./victoriametrics-inventory.yaml
```

To remove an exporter target, delete its address from the appropriate cluster under `hypervisor_nodes`. To remove an entire cluster, delete that cluster mapping. Preview, apply and verify the removal on every VictoriaMetrics node using the same `--update --targets` commands above. The removed entries are deleted from the active `node-exporter.json` and `libvirt-exporter.json` files, `vmagent` is reloaded when running, and the inventory and rendered copies in `/root/.config/vm-installer/` are refreshed. A stopped `vmagent`, such as on a BACKUP node, uses the updated target files when it next starts.

#### Update backups and stored state

When an active managed file changes, the installer retains its previous content as `<filename>.bak`. Files in `/root/.config/vm-installer/` are updated in the same way, so a previous rendered copy may also remain as `<filename>.bak`. A removed host or target can therefore still appear in a `.bak` rollback file even though it is absent from the active configuration and current stored inventory.

The `.bak` files are not active configuration. Confirm a removal by checking the current files and inventory, not by recursively searching the directory without excluding files ending in `.bak`.

### Options

| Flag | Required | Description |
| ---- | -------- | ----------- |
| `--yaml PATH` | Install: yes | Installation inventory ending in `.yaml` or `.yml`. It is the only input an installation needs. With `--check` it is optional and enables the inventory validation and comparison. On its own it does not install: the script prints the available flags and exits with `2`. |
| `--install` | Install: yes | Root. Needs `--yaml`; cannot be combined with `--update`, `--start`, `--stop`, `--status` or `--check`. Runs the installation, then prints the additional flags available with `--yaml`. |
| `--start` | No | Root. Enables and starts `victoria-metrics`, `vmauth`, `alertmanager` and `keepalived`; verifies the `vmagent` and `vmalert` unit files. Cannot be combined with `--stop`. |
| `--stop` | No | Root. Stops `keepalived`, `alertmanager`, `vmalert`, `vmagent`, `vmauth` and `victoria-metrics`, then reports their state. Units are stopped, not disabled. |
| `--status` | No | Read-only report: keepalived role, VIP, priority and peers; listening ports of victoria-metrics, vmauth, vmagent, vmalert, alertmanager and grafana; vmui and Grafana portal links. |
| `--check` | No | Read-only report: local YAML and templates, service state, functional verification of victoria-metrics, vmauth, alertmanager and keepalived, file mode/ownership, and the content of each deployed file. |
| `--dry-run` | No | Needs `--yaml` (use it with `--install` or `--update`). Validates and reports planned installation or `--update` changes without installing packages, writing files, saving state, or changing services. |
| `--sync` | No | Reserved; currently exits with a not-implemented error. |
| `--update` | No | Root. Needs `--yaml`; cannot be combined with `--start`, `--stop`, `--status` or `--check`. Applies the changes of one yaml section compared with the inventory stored in `~/.config/vm-installer/`; choose the section with `--hosts` or `--targets` (default `--hosts`). See [Update](#update-vm_host_ip-and-hypervisor_nodes-changes). |
| `--hosts` | No | Only with `--update`. Looks at `vm_host_ip` only (`ip` and `ha_prio`); other sections are ignored. Cannot be combined with `--targets`. |
| `--targets` | No | Only with `--update`. Looks at `hypervisor_nodes` only; rewrites `node-exporter.json` and `libvirt-exporter.json` and reloads `vmagent`. Cannot be combined with `--hosts`. |
| `--info` | No | Reserved; currently exits with a not-implemented error. |
| `-h`, `--help` | No | Displays command-line help. |

### Example inventory

```yaml
keepalived_ip:
  ip: 192.0.2.100
  prefix_len: 24

vm_host_ip:
  - ip: 192.0.2.11
    ha_prio: "50"
  - ip: 192.0.2.12
    ha_prio: "45"
  - ip: 192.0.2.13
    ha_prio: "35"

hypervisor_nodes:
  cluster-alpha:
    - 198.51.100.11
    - 198.51.100.12
    - 198.51.100.13
  cluster-beta:
    - 203.0.113.11
    - 203.0.113.12
    - 203.0.113.13
```

Inventory fields are applied as follows:

- `keepalived_ip.ip` and `keepalived_ip.prefix_len` form the Keepalived virtual address and prefix.
- `vm_host_ip[].ip` lists every VictoriaMetrics HA node address.
- `vm_host_ip[].ha_prio` sets the Keepalived priority for its associated node address.
- `hypervisor_nodes` groups exporter targets by cluster name.

`ha_prio` must be a unique integer from `1` through `255`, and `prefix_len` must be from `1` through `32`. Exactly one host interface must have an IPv4 address listed under `vm_host_ip`.

### Local state

Every install copies the supplied inventory YAML and all rendered Jinja templates (`keepalived.conf`, `vmagent.service`, `vmalert.service`, `alertmanager.service`, `vmauth.yml`, `scrape.yml`, `node-exporter.json`, `libvirt-exporter.json`) into `~/.config/vm-installer/` of the user running the installer (`/root/.config/vm-installer/` under `sudo`, so use the same invocation for install and update). An existing directory is reused; a new one is `0700` and files are `0600` because `vmauth.yml` may hold credentials. Only one inventory copy is kept.

### Re-running `--install`

`--install` on a node that is already installed never reinstalls. A node counts as installed when the inventory copy in `~/.config/vm-installer/` exists and every file the installer deploys is still on the host (a missing file means a partial install, which a repeat `--install` may repair). The supplied YAML is then compared with the stored copy by content (comments, key order and quoting are ignored):

| Supplied YAML | Result | Exit code |
| ------------- | ------ | --------- |
| Identical | `Installation is already applied and running. No changes done` | `0` |
| Different | Refused: `to update the configuration, use --update --hosts flag` (`--update --targets` for `hypervisor_nodes` changes) | `1` |

`--install --dry-run` reports the same two outcomes.

### Update: `vm_host_ip` and `hypervisor_nodes` changes

Edit the YAML, then run on each existing node. Exactly one section is applied per run, and anything outside it is neither compared nor written:

```bash
# vm_host_ip: added/removed hosts and ha_prio changes
sudo ./install-VictoriaMetrics.py --update --hosts \
  --yaml ./victoriametrics-inventory.yaml

# hypervisor_nodes: new or removed hypervisors to scrape
sudo ./install-VictoriaMetrics.py --update --targets \
  --yaml ./victoriametrics-inventory.yaml
```

`--update` without `--hosts` or `--targets` behaves as `--hosts`. `--hosts` and `--targets` cannot be combined; when one YAML changes both sections, run both commands. The inventory copy in `~/.config/vm-installer/` only takes over the section that was applied, so the other section's changes stay pending until its own run.

Preview either one without changing the host. The preview lists the detected changes, each file that would be rewritten with its `+added/-removed` line count, and the service actions that would run:

```bash
sudo ./install-VictoriaMetrics.py --update --hosts --dry-run \
  --yaml ./victoriametrics-inventory.yaml
sudo ./install-VictoriaMetrics.py --update --targets --dry-run \
  --yaml ./victoriametrics-inventory.yaml
```

**`--hosts`** compares `vm_host_ip` with the stored copy (added IPs, removed IPs, changed `ha_prio`) and then:

1. Stops with `keepalived prio for the new host IP <ip> cannot be same, it should be less than the existing highest prio value set` if an added host's `ha_prio` equals an existing one or is higher than the highest existing one. Duplicate `ha_prio` values anywhere in the supplied list are rejected.
2. Stops with `configuration drift detected: the new IP is already found in the current <path>` if an added IP already appears in any stored template copy or in its live file (whole-address match, so `192.0.2.14` does not match `192.0.2.140`).
3. Re-renders `keepalived.conf`, `vmagent.service`, `vmalert.service`, `alertmanager.service`, `vmauth.yml` and `scrape.yml`, rewrites the changed ones (keeping `<name>.bak`), refreshes `~/.config/vm-installer/`, runs `daemon-reload` when a unit file changed, and restarts only the affected services that are running: `alertmanager`, `vmagent`, `vmalert` (unit files changed) are restarted; `vmauth`, `keepalived` and (when only `alertmanager.yml` changed) `alertmanager` are reloaded (`keepalived -t` runs first). Stopped units, such as `vmagent`/`vmalert` on a BACKUP node, are reported as INFO.

**`--targets`** compares `hypervisor_nodes` (clusters and their IPs), rewrites only `node-exporter.json` and `libvirt-exporter.json`, and reloads `vmagent` so the new hypervisors are scraped. No other file is touched and no `daemon-reload` runs. A stopped `vmagent` (BACKUP node) is reported as INFO and uses the new targets when it starts.

Both finish by printing the updated files, service results, keepalived, port, portal, file-state and inventory-render sections for the files in scope. If the section has no change, nothing is modified and the command exits 0. Run the installer on a new `vm_host_ip` node itself with a normal install.

### Start and stop

```bash
sudo ./install-VictoriaMetrics.py --start   # then optionally add --status / --check
sudo ./install-VictoriaMetrics.py --stop
```

`--start` runs, in order: `systemctl daemon-reload`; `enable --now` for `victoria-metrics` and `vmauth`; `systemd-analyze verify` plus `daemon-reload` for `vmagent` and `vmalert`; `enable --now alertmanager` followed by a 5 second wait; `enable --now grafana-server`; `keepalived -t -f /etc/keepalived/keepalived.conf`; `enable --now keepalived`. It stops at the first failed step and skips the rest, so keepalived (and the VIP) is only started once the backends are up. `vmagent` and `vmalert` are deliberately not enabled or started: `vm-active-role.sh` starts them on the node that takes the VIP and stops them on a BACKUP node. Grafana is optional: if `grafana-server` is not installed, or does not come up, `--start` reports `INFO` and carries on; `--stop` reports `INFO` when it is not installed or not running. `--status` and `--check` likewise report Grafana as `INFO`, never `FAIL`, when it is not running or not installed. Right after `--start`, the VIP and the vmagent/vmalert state can still be settling, so a `--check` run immediately afterwards may show transitional rows; repeat it after a few seconds.

`--stop` stops keepalived first (Grafana is stopped after alertmanager) so the VIP is released before the backends go down. With `--start` or `--stop` the exit code is `1` if any step is `FAIL`.

### Status and check reports

Both reports are read-only, use the same Rich table layout as `hostinfo_check.py`, and exit `1` when any row is `FAIL` or `ERROR`. They need `rich` (installed as `python3-rich` when run as root; otherwise `python3 -m pip install rich`). Run as root: the `0640` files are not readable by other users.

```bash
sudo ./install-VictoriaMetrics.py --status
sudo ./install-VictoriaMetrics.py --check
# Also compare every file with the render of the inventory:
sudo ./install-VictoriaMetrics.py --check --yaml ./victoriametrics-inventory.yaml
```

`--status` reads the deployed `/etc/keepalived/keepalived.conf` for the VIP, priority and peers. The role is `MASTER` when the VIP is configured on the VIP interface of this host and keepalived is active, otherwise `BACKUP`. `vmagent` and `vmalert` only run on the VIP holder, so a stopped `vmagent` or `vmalert` is `INFO` on a BACKUP node and `FAIL` on the MASTER. The vmui link is `http://<VIP>:8427/vmui` (through vmauth, the HA entry point) and Grafana is `http://<VIP>:3000/`.

`--check` first reports a **LOCAL INPUT FILES** section: the `templates/`, `templates/resources/` and `templates/jinja/` directories; every resource and Jinja template the installer deploys (`FAIL` when missing or empty); and the `--yaml` inventory (must exist, end in `.yaml`/`.yml` and pass the same validation as an install). Without `--yaml` the section reports the inventory copy stored in `~/.config/vm-installer/` as `INFO`. A failure here is reported as a row and does not stop the remaining checks; the inventory render comparison is skipped and the exit code is `1`.

In addition to service state, `--check` verifies behaviour (loopback requests, no proxy):

- **victoria-metrics / vmauth:** ports `8428` and `8427` listening, `GET /health` on both, and `GET /api/v1/query?query=1` through vmauth returning `status: success`.
- **alertmanager:** ports `9093` and `9094` listening, `GET /-/healthy`, and `GET /api/v2/status` for the cluster status and peer addresses. Peers listed in `keepalived.conf` that are missing from the cluster raise a `WARN`.
- **keepalived:** `keepalived -t -f /etc/keepalived/keepalived.conf`, whether the VIP is on the VIP interface (MASTER) or not (BACKUP), and the `vmagent` and `vmalert` state. They must be `active` on the MASTER and `inactive` on a BACKUP node; anything else is `FAIL`. When a BACKUP node is running `vmagent` or `vmalert`, the row is `FAIL` and also prints a message with the command to stop them on that node only (`systemctl stop vmagent.service`); the command is never run for you and is never suggested on a MASTER or when the role is unknown.

`--check` does not print the contents of `libvirt-exporter.json`, `node-exporter.json`, `prometheus-alerts.yaml` and `prometheus-rules.yaml` because they can be very large; the report says so and shows the `cat` command instead. Content shown may include receiver URLs from `alertmanager.yml`; treat the output as sensitive.

### Keepalived rendering

For the inventory above, running the installer on the node where `ens192` owns `192.0.2.11` produces these node-specific values:

```conf
global_defs {
    router_id <CURRENT_HOSTNAME>
    enable_script_security
    script_user keepalived_script
}

vrrp_instance VI_VM {
    state BACKUP
    interface ens192
    virtual_router_id 2
    priority 50
    advert_int 1
    nopreempt
    unicast_src_ip 192.0.2.11
    unicast_peer {
        192.0.2.12
        192.0.2.13
    }
    virtual_ipaddress {
        192.0.2.100/24 dev ens192
    }
}
```

The source address and interface are selected by comparing host interface IPv4 addresses only with entries under `vm_host_ip`. The matching entry supplies both `unicast_src_ip` and `priority`, and that local address is omitted from `unicast_peer`. The template uses static `virtual_router_id 2` on every HA node.

### Pre-check behaviour

| Check | Applies to |
| ---- | ----------- |
| Input file exists and ends in `.yaml` or `.yml` | installation |
| All required templates and resources exist | installation |
| Script is running as root | installation |
| Required YAML keys and value types are valid | installation |
| All supplied addresses are valid IPv4 addresses | installation |
| No address is repeated anywhere in the inventory | installation |
| Exactly one host interface has an IPv4 address listed in `vm_host_ip` | installation |
| `--install` is given with `--yaml` (`--yaml` alone does not install) | installation |
| `ha_prio` values are unique integers (1-255); `prefix_len` is 1-32 | installation |
| Cluster names contain only letters, digits, `.`, `_`, `-` | installation |
| `vm_host_ip` addresses are inside the `keepalived_ip` subnet | installation |
| OS is Debian/Ubuntu and CPU is x86_64 | installation |
| Alertmanager version set, or binary already present | installation |

### Generated files

The installer creates or replaces the following configuration:

- `/etc/systemd/system/victoria-metrics.service`
- `/etc/systemd/system/vmauth.service`
- `/etc/systemd/system/vmagent.service`
- `/etc/systemd/system/vmalert.service`
- `/etc/systemd/system/alertmanager.service`
- `/etc/victoriametrics/vmauth.yml`
- `/etc/victoriametrics/scrape.yml`
- `/etc/victoriametrics/rules/prometheus-rules.yaml`
- `/etc/victoriametrics/rules/prometheus-alerts.yaml`
- `/etc/victoriametrics/targets/node-exporter.json`
- `/etc/victoriametrics/targets/libvirt-exporter.json`
- `/etc/alertmanager/alertmanager.yml`
- `/etc/keepalived/keepalived.conf`
- `/usr/local/sbin/vm-active-role.sh`

Release archives are verified against the published SHA-256 checksum files before installation, and binaries are replaced by rename so a re-run on a live node does not fail with "Text file busy". Changed config files keep a `<name>.bak` copy; unchanged files are not rewritten. `alertmanager.yml` and `vmauth.yml` are written `0640` (group `alertmanager` / `victoriametrics`). The Grafana APT key is fetched over TLS but its fingerprint is not pinned.

### Tests

```bash
# Install test dependencies and run the offline rendering tests
python3 -m pip install -r requirements-test.txt
python3 -m pytest tests -q
```

The tests render all Jinja templates using `tests/fixtures/fake-inventory.yaml` without changing system files or services.
