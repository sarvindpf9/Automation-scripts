# Two Neutron ports per node (mgt0, ha0). Port IPs are static; no DHCP.
# pkt0/pkt1 are PCI-passthrough NICs requested through the flavor, so they have
# no Neutron port; their IPs are applied in-guest by cloud-init (MAC match).
resource "openstack_networking_port_v2" "this" {
  for_each = local.ports

  name               = "${var.custom_name}-${each.key}"
  network_id         = local.interfaces[each.value.iface].network_id
  admin_state_up     = true
  security_group_ids = local.interfaces[each.value.iface].use_sg ? [data.openstack_networking_secgroup_v2.sbc.id] : null

  fixed_ip {
    subnet_id  = data.openstack_networking_subnet_v2.this[each.value.iface].id
    ip_address = each.value.ip
  }
}

# Boot volume created from the Glance image
resource "openstack_blockstorage_volume_v3" "boot" {
  for_each = local.nodes

  name     = "${var.custom_name}-${each.key}-root"
  size     = var.cinder_boot_volume_size
  image_id = data.openstack_images_image_v2.sbc.id
}

# Secondary volume used by the SBC for the DRBD disk
resource "openstack_blockstorage_volume_v3" "data" {
  for_each = local.nodes

  name = "${var.custom_name}-${each.value.index}-volume"
  size = var.cinder_volume_size
}

resource "openstack_compute_instance_v2" "sbc" {
  for_each = local.nodes

  name              = "${var.custom_name}-${each.value.index}"
  flavor_name       = var.flavor
  availability_zone = var.availability_zone

  # The SBC reads its per-interface metadata (IF0..IF3) and cloud-init from the config drive
  config_drive = true
  metadata     = local.instance_metadata[each.key]

  user_data = templatefile("${path.module}/templates/cloud-init.yaml.tftpl", {
    admin_ssh_key       = var.admin_ssh_key
    linux_admin_ssh_key = var.linux_admin_ssh_key
    user_data_json      = local.user_data_json[each.key]
    pkt_ip_script       = local.pkt_ip_script[each.key]
    is_active           = each.value.role == "ACTIVE"
  })

  block_device {
    uuid                  = openstack_blockstorage_volume_v3.boot[each.key].id
    source_type           = "volume"
    destination_type      = "volume"
    boot_index            = 0
    delete_on_termination = true
  }

  # Neutron NIC order: mgt0, ha0. pkt0/pkt1 are added by the flavor's PCI alias.
  dynamic "network" {
    for_each = local.interface_order
    content {
      port = openstack_networking_port_v2.this["${each.key}-${network.value}"].id
    }
  }
}

# Attached after boot, as in Heat (appears as the next virtio disk, /dev/vdb)
resource "openstack_compute_volume_attach_v2" "data" {
  for_each = local.nodes

  instance_id = openstack_compute_instance_v2.sbc[each.key].id
  volume_id   = openstack_blockstorage_volume_v3.data[each.key].id
}
