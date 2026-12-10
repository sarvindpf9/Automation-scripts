# OpenStack credentials
openstack_user_name   = "pf9user@platform9.com"
openstack_tenant_name = "service"
openstack_password    = "Platform9!"
openstack_auth_url    = "https://hl-aug-ga.sa.pf9.io/keystone/v3"
openstack_region      = "Infra"

# Instance — VM and all its resources are named <name_prefix>-<vm_name>...
name_prefix = "u24-sbc"
vm_name     = "test"
# availability_zone = "<AVAILABILITY_ZONE>"   # optional; omit = scheduler default

# Trunks (one entry per trunk interface, in NIC order).
# Networks: give EITHER network_id OR network_name (resolved to the ID). Sub-port networks must differ from the parent.
trunks = [
  {
    name              = "trunk-a"
    parent_network_id = "76f499f6-5cb6-4955-88dc-e622c2cf5e0f"
    # mac_address     = "<FIXED_PARENT_MAC>" # optional; normally needs admin rights
    ip_cidr = "172.17.47.30/20" # applied by cloud-init on the parent NIC (matched by MAC)
    # gateway     = "172.17.32.1" # optional; at most one trunk may set a gateway
    # dns_servers = ["<DNS_IP>"]  # optional
    subports = [
      { network_id = "7bbc7d6a-5146-4d80-8370-c6e6ad7ead0a", segmentation_id = 520 }
      # { network_name = "<SUBPORT_NETWORK_NAME>", segmentation_id = <VLAN_ID> },
    ]
  },
  # Second trunk interface (optional)
  # {
  #   name                = "trunk-b"
  #   parent_network_name = "<PARENT_VLAN_NETWORK_NAME_B>"
  #   ip_cidr             = "<IP_B>/<PREFIX>"
  #   subports            = [{ network_id = "<SUBPORT_NETWORK_ID_3>", segmentation_id = <VLAN_ID_3> }]
  # },
]

# Additional (non-trunk) networks — port security ON, security groups applied
additional_networks = [
  # { network_name = "<NETWORK_NAME>", security_group_names = ["default"] },
  # { network_id = "<NETWORK_ID>", subnet_id = "<SUBNET_ID>", fixed_ip = "<IP>" },
]

# Flavor — option A: use an existing flavor
create_flavor = false
flavor_name   = "m1.small.vol"

# Flavor — option B: create a new flavor (requires admin endpoint access; comment out option A)
# create_flavor  = true
# flavor_name    = "custom.2c4g"
# flavor_vcpus   = 2
# flavor_ram_mb  = 4096
# flavor_disk_gb = 20

# Image — option A: use an existing Glance image
image_name   = "cirros-0.6.3"
deploy_image = false

# Image — option B: upload a local image file (file must exist in this directory)
# deploy_image      = true
# glance_image_name = "cirros-0.6.3-x86_64-disk.img"

# Boot volume (VM always boots from a Cinder volume built from the image)
boot_volume_size = 3
# boot_volume_type                = "<VOLUME_TYPE>"
boot_volume_delete_on_termination = true # set false to retain the boot volume when the VM is deleted

# Data volume (attached separately, independent of boot mode)
deploy_volume = false
# data_volume_size = 10
# volume_type      = "nfs-cinder"

# Access
# ssh_key_pair = "<KEY_PAIR_NAME>"
