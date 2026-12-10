# terraform-example

Terraform (OpenStack provider) equivalent of `heatHA11templateNoDhcp_SRIOV_VIO_v5.yaml`: a 1:1 active/standby vSBC pair with static-IP Neutron ports on mgt0/ha0, flavor-attached passthrough NICs for pkt0/pkt1, Cinder boot and DRBD volumes, and a config drive carrying the per-interface metadata.

---

## Layout

| File | Purpose |
| ---- | ------- |
| `provider.tf` | Terraform/provider versions and the `openstack` provider |
| `variables.tf` | All inputs, grouped as in the Heat `parameter_groups`; Heat constraints are ported as `validation` blocks |
| `locals.tf` | Interface/node definitions, port map, instance metadata (`IF0`-`IF3`, `ClusterIp`) and `userData.json` |
| `datasource.tf` | Image, security group and per-interface subnet lookups |
| `main.tf` | Ports, boot/data volumes, instances, volume attachments |
| `outputs.tf` | Instance names/IDs, port IPs, volume IDs |
| `templates/cloud-init.yaml.tftpl` | cloud-init user data (users, `userData.json`, pkt IP script, active-only `bootcmd`) |
| `templates/pkt-ip.sh.tftpl` | Per-boot script that finds the pkt NICs by MAC and applies their IPs |
| `terraform.tfvars.example` | Placeholder values for every variable |
| `tests/plan.tftest.hcl` | Offline plan test using a mocked provider |

**Dependencies (local):** Terraform >= 1.5 (>= 1.7 for `terraform test`), network access to Keystone and the Nova/Neutron/Cinder/Glance endpoints.

## Usage

```bash
cp terraform.tfvars.example terraform.tfvars   # fill in every <PLACEHOLDER>
export OS_USERNAME=... OS_PASSWORD=... OS_AUTH_URL=... OS_PROJECT_NAME=... OS_REGION_NAME=...
export TF_VAR_ems_password=...                  # keep the EMS password out of files
terraform init
terraform plan -out tfplan
terraform apply tfplan
```

Credentials are optional variables that default to `null`, so the provider falls back to `OS_*` variables or `clouds.yaml`.

## Heat parameter to Terraform variable

Names are snake_case. Heat parameters not listed here keep the same name.

| Heat | Terraform |
| ---- | --------- |
| stack name (`OS::stack_name`) | `custom_name` |
| hardcoded `availability_zone` | `availability_zone` (required) |
| `image`, `flavor`, `security_group` | `image`, `flavor`, `security_group` |
| `enableREST` / `enableCoreEMA` / `enableTS` / `enableERE` | `enable_rest` / `enable_core_ema` / `enable_ts` / `enable_ere` |
| `sbc_ceMode`, `addHaIPSuffix`, `useGpuForTranscoding` | `sbc_ce_mode`, `add_ha_ip_suffix`, `use_gpu_for_transcoding` |
| `isDhcpEnabledOn{Mgt0,Ha0,Pkt0,Pkt1}` | `is_dhcp_enabled_on_{mgt0,ha0,pkt0,pkt1}` (bool) |
| `<if>IPAddress{Active,Standby}` | `<if>_ip_address_{active,standby}` |
| `<if>SubnetPrefix`, `<if>Gateway`, `vlanIdPkt{0,1}` | `<if>_subnet_prefix`, `<if>_gateway`, `vlan_id_pkt{0,1}` |
| `pkt{0,1}VirtualIpAddress` | `pkt{0,1}_virtual_ip_address` |
| `adminSshKey`, `linuxAdminSshKey` | `admin_ssh_key`, `linux_admin_ssh_key` |
| `pkt{0,1}` Neutron ports / `binding:vnic_type: direct` | removed; NICs come from the flavor. New: `pkt{0,1}_mac_address_{active,standby}` |

## pkt0 / pkt1 (flavor passthrough)

The flavor must carry the PCI alias for two passthrough NICs. Terraform creates Neutron ports for mgt0 and ha0 only, so the instance boots with mgt0, ha0 from Neutron, then the two passthrough devices.

Terraform cannot learn the passthrough NIC MACs, so they are inputs (`pkt{0,1}_mac_address_{active,standby}`). At boot, cloud-init drops `/var/lib/cloud/scripts/per-boot/10-pkt-ip.sh`, which scans `/sys/class/net/*/address`, matches each MAC, brings the link up and runs `ip addr replace <ip>/<prefix>`. It exits non-zero if a MAC is not found, and the failure shows in `/var/log/cloud-init-output.log`. The IPs are not reserved in Neutron, so keep them out of any allocation pool on those subnets.

## Behaviour that differs from the Heat template

- **Subnet resolution.** Heat gives each port only an IP. The provider requires a `subnet_id`, so `datasource.tf` finds the subnet by network ID plus the CIDR derived from the active node's IP and `<if>_subnet_prefix`. This is IPv4 only. Heat's `PrefixV4,PrefixV6` form is not supported.
- **Peer prefixes.** `PeerCEHa0IPv4Prefix` and `PeerCEMgt0IPv4Prefix` follow `ha0_subnet_prefix` and `mgt0_subnet_prefix`. Heat hardcodes `"24"`.
- **Peer IPs** in `userData.json` come from the input variables, not from the port attributes. The values are identical.
- **Not ported** (commented out in Heat): `mgt1`, `pkt0S`/`pkt1S` ports, `pkt{0,1}AdditionalIPs`, and the `adminPassword` options.
- **`oldToNewHostnameMap`** is exposed as `old_to_new_hostname_map`. Its default reproduces the Heat placeholder strings. Set it only if the image uses it.
- The standby has no `configureSecondaryDisk.sh` bootcmd, same as Heat. The data volume is attached after the instance boots, also as in Heat.

## Notes

- `insecure = true` and `domain_name = "Default"` are hardcoded in `provider.tf` (repo convention). Review the TLS setting before production use.
- The `ems_password`, SSH keys and the rendered `user_data` end up in Terraform state. Use a protected remote backend. No `backend.tf` is provided.
- `terraform.tfvars` and state files are git-ignored.
- `tipc_id` defaults to `1501`. It must be unique per redundancy group.
