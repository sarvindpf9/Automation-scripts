# 03-victoriaMetrics-HA

Installs VictoriaMetrics single-node components, Grafana, and HA-oriented service configuration on one monitoring node at a time.

---

## `install-VictoriaMetrics.py`

The installer reads a shared YAML inventory, identifies the current node from the IPv4 addresses configured on `--ha-iface`, installs the required packages and VictoriaMetrics binaries, and deploys systemd units and rendered configuration files. Run the same command individually on every host listed under `vm_host_ip`.

<!-- Inventory files contain infrastructure IP addresses and cluster names. Treat production inventories as sensitive and do not commit them. The addresses below are RFC 5737 documentation examples only. -->

**Dependencies (local):**

- Ubuntu or Debian host with `apt-get` and systemd
- Root access for package installation, user creation, and system configuration
- `/usr/bin/python3`; the installer adds `python3-yaml` and `python3-jinja2` when unavailable
- Outbound HTTPS access to the Grafana repository and GitHub releases
- Debian or Ubuntu on x86_64 (checked at start-up)
- A VictoriaMetrics release tag, via `--vm-version` or `VM_VERSION`
- An Alertmanager version, via `--alertmanager-version` or `ALERTMANAGER_VERSION`; optional only if `/usr/local/bin/alertmanager` already exists
- The `templates/resources` and `templates/jinja` directories alongside the script

**What it does:**

1. Confirms that `--yaml` points to an existing `.yaml` or `.yml` file.
2. Confirms that every required resource and Jinja template exists.
3. Installs the Python YAML and Jinja dependencies when required.
4. Validates the YAML structure, IPv4 addresses, HA priorities, and global IP uniqueness.
5. Validates `--ha-iface` and finds its single matching `vm_host_ip`.
6. Installs the OS packages, Grafana repository, and Grafana.
7. Creates the `keepalived_script`, `victoriametrics`, and `alertmanager` system users and required directories.
8. Downloads and installs `victoria-metrics-prod`, `vmagent-prod`, `vmalert-prod`, `vmauth-prod`, and `vmbackup-prod`.
9. Renders `/etc/keepalived/keepalived.conf` with the selected interface address, its matching HA priority, the remaining VM hosts as unicast peers, the current hostname as `router_id`, and the configured virtual IP.
10. Copies static resources and renders the remaining systemd, YAML, and exporter target templates.
11. Runs `systemctl daemon-reload`. It does not start or enable services.

### Usage

1. Change to the installer directory:

   ```bash
   cd <REPOSITORY_ROOT>/10-monitoring-tools/03-victoriaMetrics-HA
   ```

2. Create an inventory file using the example below. Every address across `keepalived_ip`, `vm_host_ip`, and `hypervisor_nodes` must be unique.

3. Set the required VictoriaMetrics release tag:

   ```bash
   export VM_VERSION="<VM_VERSION>"
   export ALERTMANAGER_VERSION="<ALERTMANAGER_VERSION>"
   ```

4. Run the installer as root on each host listed under `vm_host_ip`:

   ```bash
   # Install and configure the current VictoriaMetrics node
   sudo -E ./install-VictoriaMetrics.py \
     --yaml ./victoriametrics-inventory.yaml \
     --ha-iface <HA_INTERFACE>
   ```

### Options

| Flag | Required | Description |
| ---- | -------- | ----------- |
| `--yaml PATH` | Yes | Installation inventory ending in `.yaml` or `.yml`. |
| `--ha-iface INTERFACE` | Yes | Existing interface carrying one `vm_host_ip`; its matching address becomes `unicast_src_ip`. |
| `--start` | No | Reserved; currently exits with a not-implemented error. |
| `--stop` | No | Reserved; currently exits with a not-implemented error. |
| `--status` | No | Reserved; currently exits with a not-implemented error. |
| `--check` | No | Reserved; currently exits with a not-implemented error. |
| `--sync` | No | Reserved; currently exits with a not-implemented error. |
| `--update` | No | Reserved; currently exits with a not-implemented error. |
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

`ha_prio` must be an integer from `1` through `255`, and `prefix_len` must be from `0` through `32`. Exactly one address under `vm_host_ip` must be configured on the interface passed through `--ha-iface`.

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

The source address is selected only from the interface provided with `--ha-iface`. The matching entry supplies both `unicast_src_ip` and `priority`, and that local address is omitted from `unicast_peer`. The template uses static `virtual_router_id 2` on every HA node.

### Pre-check behaviour

| Check | Applies to |
| ---- | ----------- |
| Input file exists and ends in `.yaml` or `.yml` | installation |
| All required templates and resources exist | installation |
| Script is running as root | installation |
| Required YAML keys and value types are valid | installation |
| All supplied addresses are valid IPv4 addresses | installation |
| No address is repeated anywhere in the inventory | installation |
| `--ha-iface` exists and has an IPv4 address | installation |
| Exactly one `vm_host_ip` belongs to `--ha-iface` | installation |
| VictoriaMetrics version is set and looks like `vX.Y.Z` | installation |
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
