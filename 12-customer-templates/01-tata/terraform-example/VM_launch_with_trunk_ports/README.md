# VM_launch_with_trunk_ports

OpenTofu/Terraform module that launches one OpenStack instance, booted from a Cinder volume, with one or more Neutron trunks (parent port + VLAN sub-ports on user-supplied provider VLAN networks), optional additional networks, and cloud-init that binds a static IP to each trunk parent MAC.

---

## `main.tf` / `vars.tf` / `locals.tf` / `cloud-init.yaml.tpl`

**Dependencies (local):**

- `opentofu` (or `terraform`) ≥ 1.3 (`optional()` object attributes), provider `terraform-provider-openstack/openstack` `~> 3.0.0`
- OpenStack credentials with Neutron (ports, trunks, tags), Nova, Cinder and Glance access in the target project
- Admin endpoint access only when `deploy_image = true`, `create_flavor = true`, or when pinning `trunks[*].mac_address` (Neutron policy default)

**Dependencies (OpenStack / guest):**

- Neutron `trunk` extension enabled; trunk parent and sub-port networks must be existing VLAN provider networks
- Guest image must use **netplan** (Ubuntu) and **cloud-init**; the netplan file is written via `write_files` and applied with `netplan apply`. The default `image_name` (`cirros-0.6.3`) will not honour this; use an Ubuntu image.

> **Sensitive data:** `testdeploy-template.tfvars` contains live OpenStack credentials (username, password, Keystone URL) and real network IDs / IPs. They are intentionally not reproduced here. Move credentials to `TF_VAR_*` environment variables or a gitignored tfvars file. `cloud-init.yaml.tpl` also sets a plaintext default password for `ubuntu`; change it before production use.

**What it does:**

1. **Naming** — the VM is `<name_prefix>-<vm_name>`; every associated resource (ports, trunks, volume) is prefixed `<name_prefix>-<vm_name>-...`.
2. **Network resolution** — every network reference takes either `network_id` or `network_name`. All are looked up through a data source, so names resolve to IDs and IDs resolve to names (used for tags).
3. **Parent ports** — per trunk, one port on the parent network with no fixed IP, no security group and port security disabled. Its MAC is the trunk's MAC and is preserved for the port's life; `trunks[*].mac_address` pins a specific one.
4. **Child ports** — per sub-port, one port with no IP, no security group, port security disabled and the **parent port's MAC**.
5. **Trunks** — one `openstack_networking_trunk_v2` per `trunks` entry, parent = its parent port, each child port a `vlan` sub-port with the given `segmentation_id`.
6. **Additional networks** — one port per `additional_networks` entry with port security **on**, the listed security groups (looked up by name **only within the project in `openstack_tenant_name`**), and an optional fixed IP (`subnet_id` + `fixed_ip`); otherwise DHCP.
7. **Instance** — boot-from-volume only (`boot_volume_size` GB from the image) in `availability_zone`. NICs are attached in order: trunk parent ports (list order), then additional-network ports. No instance-level `security_groups` (Nova rejects them with pre-created ports).
8. **Cloud-init** — renders `/etc/netplan/60-trunk.yaml`: per trunk, the static `ip_cidr` (plus optional gateway/DNS) on the NIC matched by the parent MAC, and a `trunk<N>.<VLAN_ID>` interface (no IP) per sub-port.
9. **Labels** — see below.
10. **Boot volume lifecycle** — `boot_volume_delete_on_termination = true` deletes the volume with the VM; `false` retains it.

The `openstack` and `openstack.admin_interface` provider blocks in `provider.tf` are unchanged; only `required_version` was raised to `>= 1.3.0`.

### Usage

```bash
tofu init
tofu plan  -var-file testdeploy-template.tfvars
tofu apply -var-file testdeploy-template.tfvars
tofu destroy -var-file testdeploy-template.tfvars

# Offline checks (mocked provider, no OpenStack access)
tofu validate
tofu test
```

### Options

| Variable | Required | Default | Description |
| -------- | -------- | ------- | ----------- |
| `openstack_user_name` / `openstack_tenant_name` / `openstack_password` / `openstack_auth_url` / `openstack_region` | Yes | — | Provider credentials (see sensitive-data note) |
| `name_prefix` | Yes | — | Prefix for the VM and all associated resources |
| `vm_name` | No | `node` | VM is named `<name_prefix>-<vm_name>` |
| `availability_zone` | No | `null` | Nova AZ for the instance and the data volume |
| `trunks` | Yes | — | List of trunks (≥ 1), in NIC order; see below |
| `additional_networks` | No | `[]` | Extra non-trunk networks; see below |
| `flavor_name` / `create_flavor` / `flavor_vcpus` / `flavor_ram_mb` / `flavor_disk_gb` | No | `m1.tiny` / `false` / … | Look up or create a flavor |
| `image_name` / `deploy_image` / `glance_image_name` | No | `cirros-0.6.3` / `false` / … | Look up or upload the image |
| `boot_volume_size` | No | `20` | Boot volume size in GB |
| `boot_volume_type` | No | `""` | Cinder type for the boot volume; empty = default |
| `boot_volume_delete_on_termination` | No | `true` | `true` = delete boot volume with the VM; `false` = retain |
| `deploy_volume` / `data_volume_size` / `volume_type` | No | `false` / `10` / `nfs-cinder` | Optional extra data volume |
| `ssh_key_pair` | No | `""` | Key pair to inject; empty = none |

**`trunks[*]` fields:** `name` (unique), `parent_network_id` *or* `parent_network_name`, `mac_address` (optional), `ip_cidr` (`<IP>/<PREFIX>`), `gateway` (optional; at most one trunk), `dns_servers` (optional), `subports` (required, at least one) list of `{ network_id | network_name, segmentation_id }`.

**`additional_networks[*]` fields:** `network_id` *or* `network_name`, `security_group_names` (default `["default"]`), `subnet_id` + `fixed_ip` (set together, optional).

### Examples

```hcl
name_prefix = "<NAME_PREFIX>"
vm_name     = "<VM_NAME>"

trunks = [
  {
    name              = "trunk-a"
    parent_network_id = "<PARENT_VLAN_NETWORK_ID>"
    ip_cidr           = "<IP>/<PREFIX>"
    gateway           = "<GATEWAY_IP>"
    subports = [
      { network_id = "<SUBPORT_NETWORK_ID>", segmentation_id = <VLAN_ID_1> },
      { network_name = "<SUBPORT_NETWORK_NAME>", segmentation_id = <VLAN_ID_2> },
    ]
  },
  {
    name                = "trunk-b"
    parent_network_name = "<PARENT_VLAN_NETWORK_NAME_B>"
    ip_cidr             = "<IP_B>/<PREFIX>"
  },
]

additional_networks = [
  { network_name = "<NETWORK_NAME>", security_group_names = ["<SECURITY_GROUP>"] },
]

boot_volume_delete_on_termination = false # keep the boot volume after the VM is deleted
```

### Labels

| Resource | Mechanism | Content |
| -------- | --------- | ------- |
| Instance | `tags` | `vm=<name_prefix>-<vm_name>` + one `net=<name>` per attached network |
| Parent / child / additional ports | `tags` | `vm=...` + `net=<port's network>` |
| Trunks | `tags` | `vm=...` + parent and sub-port network names |
| Data volume | `metadata` | `vm`, `networks` (Cinder has no tags) |
| Uploaded image | `tags` | `vm=...` |

Tags are capped at 60 characters and `/` `,` are replaced with `_`. Not labelled: pre-existing networks (shared), flavors (no tag support), and the boot volume (created by Nova from the image; no label hook).

### Behavioural notes

**Child ports reuse the parent MAC.** Neutron enforces MAC uniqueness per network, so a sub-port network must differ from its trunk's parent network (a plan-time precondition enforces this). Setting `mac_address` is admin-only under Neutron's default policy; a 403 on port creation means your role lacks it (not verified against your cloud).

**Single default route.** At most one trunk may set `gateway`.

**One VM per run.** Deploy more VMs with separate state or workspaces.

**Config drive.** The instance sets `config_drive = true`. Trunk parent ports have no IP, so the guest may have no NIC that can reach the metadata service (169.254.169.254); without a config drive cloud-init finds no datasource and silently skips user-data. The hypervisor/Nova must support config drive (`force_config_drive` or per-instance request).

**Netplan precedence.** cloud-init's own `50-cloud-init.yaml` also defines each trunk NIC (by MAC, named `ensN`). systemd-networkd applies the first matching `.network` file by name, so the template names its netplan IDs `00-trunk<N>` to sort first. If the IP is still missing, check `ls /etc/netplan`, `netplan get` and `networkctl status` in the guest.

**Unverified on a live cloud:** AZ placement of the boot volume (depends on Nova `cross_az_attach`/Cinder AZ settings), and how cloud-init's metadata-generated network config coexists with `60-trunk.yaml` for the IP-less trunk NICs. Confirm on first boot.

**Breaking change vs. earlier version:** `parent_network_id`, `subport_networks`, `trunk_ip_cidr`, `trunk_gateway`, `trunk_dns_servers`, `trunk_mac_address` are replaced by `trunks`; `name_prefix` is now required (previously a hard-coded `demo`); outputs `trunk_id`, `trunk_mac_address`, `trunk_ip`, `parent_port_id` are replaced by the per-trunk `trunks` output.

### Outputs

`instance_name`, `instance_id`, `trunks` (trunk ID, parent port ID, MAC, IP per trunk), `child_ports`, `additional_ports`, `instance_tags`, `image_name`, `flavor_details`, `data_volume_names`, `boot_mode`.
