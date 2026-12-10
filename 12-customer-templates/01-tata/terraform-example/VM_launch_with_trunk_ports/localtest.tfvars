
# Provider credentials (or supply via TF_VAR_* env vars)
openstack_user_name   = "pf9user@platform9.com"
openstack_tenant_name = "service"
openstack_password    = "Platform9!"
openstack_auth_url    = "https://hl-aug-ga.sa.pf9.io/keystone/v3"
openstack_region      = "Infra"

name_prefix = "u24-sbc"
vm_name     = "test"

# Defaults are m1.tiny and cirros-0.6.3; cirros has no netplan, so set an Ubuntu image
flavor_name = "m1.small.vol"
image_name  = "ubuntu24-lts"

boot_volume_size = 4
boot_volume_type = "hl-nfsv4-backend1"
boot_volume_delete_on_termination = true

# Trunk interface: the IP is applied by cloud-init on the parent NIC, matched by the trunk MAC
trunks = [
  {
    name              = "u24-trunk0"
    parent_network_id = "76f499f6-5cb6-4955-88dc-e622c2cf5e0f" # or parent_network_name = "<NAME>"
    ip_cidr           = "172.17.47.30/20"
    # Add `subports` (see below) if you need VLAN sub-interfaces; a parent-only trunk is valid
  },
]

# Normal provider-network interface (port security on, DHCP-assigned)
additional_networks = [
  { network_name = "test-net-local" }, # or network_id = "<ID>"
]
