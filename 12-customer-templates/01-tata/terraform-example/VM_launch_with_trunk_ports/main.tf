# Upload image from local file when deploy_image = true
resource "openstack_images_image_v2" "image" {
  count            = var.deploy_image ? 1 : 0
  provider         = openstack.admin_interface
  name             = var.glance_image_name
  tags             = [local.vm_tag]
  local_file_path  = "${path.module}/${var.glance_image_name}"
  container_format = "bare"
  disk_format      = "qcow2"
}

# Create flavor when create_flavor = true; requires admin endpoint access
resource "openstack_compute_flavor_v2" "flavor" {
  count    = var.create_flavor ? 1 : 0
  provider = openstack.admin_interface
  name     = var.flavor_name
  vcpus    = var.flavor_vcpus
  ram      = var.flavor_ram_mb
  disk     = var.flavor_disk_gb
}

# Parent port per trunk: no IP, no security group, port security disabled.
# IP is configured inside the guest by cloud-init, bound to this port's MAC.
resource "openstack_networking_port_v2" "parent" {
  for_each              = local.trunks
  name                  = "${local.vm_full}-${each.key}-parent"
  network_id            = local.net[local.trunk_parent_key[each.key]].id
  mac_address           = each.value.mac_address # null = Neutron generates one; it then stays fixed for the port's life
  admin_state_up        = true
  no_fixed_ip           = true
  no_security_groups    = true
  port_security_enabled = false
  tags                  = [local.vm_tag, local.net_tag[local.trunk_parent_key[each.key]]]
}

# Child port per trunk sub-port: no IP, no SG, port security off, and the parent port's MAC
resource "openstack_networking_port_v2" "child" {
  for_each              = local.child_ports
  name                  = "${local.vm_full}-${each.value.trunk}-child-${substr(each.value.net.id, 0, 8)}"
  network_id            = each.value.net.id
  mac_address           = openstack_networking_port_v2.parent[each.value.trunk].mac_address # unique per network, so no clash
  admin_state_up        = true
  no_fixed_ip           = true
  no_security_groups    = true
  port_security_enabled = false
  tags                  = [local.vm_tag, "net=${substr(replace(each.value.net.name, "/[/,]/", "_"), 0, 56)}"]

  lifecycle {
    precondition {
      condition     = each.value.net.id != local.net[local.trunk_parent_key[each.value.trunk]].id
      error_message = "Trunk '${each.value.trunk}': a sub-port network must differ from the trunk's parent network (same MAC would clash)."
    }
  }
}

# One trunk per entry: parent port + one VLAN sub-port per child port
resource "openstack_networking_trunk_v2" "trunk" {
  for_each       = local.trunks
  name           = "${local.vm_full}-${each.key}-trunk"
  admin_state_up = true
  port_id        = openstack_networking_port_v2.parent[each.key].id
  tags           = local.trunk_tags[each.key]

  dynamic "sub_port" {
    for_each = { for k, c in local.child_ports : k => c if c.trunk == each.key }
    content {
      port_id           = openstack_networking_port_v2.child[sub_port.key].id
      segmentation_id   = sub_port.value.segmentation_id
      segmentation_type = "vlan"
    }
  }
}

# Ports for additional (non-trunk) networks: port security ON, security groups applied here
resource "openstack_networking_port_v2" "additional" {
  for_each           = local.additional_ports
  name               = "${local.vm_full}-net${each.key}"
  network_id         = each.value.net.id
  admin_state_up     = true
  security_group_ids = [for n in each.value.security_group_names : data.openstack_networking_secgroup_v2.sg[n].id]
  tags               = [local.vm_tag, local.net_tag[local.additional_key[tonumber(each.key)]]]

  dynamic "fixed_ip" {
    for_each = each.value.fixed_ip != null ? [1] : []
    content {
      subnet_id  = each.value.subnet_id
      ip_address = each.value.fixed_ip
    }
  }
}

# Optional separate data volume
resource "openstack_blockstorage_volume_v3" "volume" {
  count             = var.deploy_volume ? 1 : 0
  name              = "${local.vm_full}-vol"
  size              = var.data_volume_size
  volume_type       = var.volume_type
  availability_zone = var.availability_zone

  # Cinder has no tags; metadata carries the VM and network names
  metadata = {
    vm       = local.vm_full
    networks = join(",", local.attached_network_names)
  }
}

# Launch instance: always boot-from-volume, trunk parent ports (then additional-network ports) attached at launch.
# security_groups is intentionally omitted - Nova rejects it when a pre-created port is supplied.
resource "openstack_compute_instance_v2" "vm" {
  name              = local.vm_full
  flavor_name       = local.selected_flavor_name
  availability_zone = var.availability_zone
  user_data         = local.cloud_init_data
  # Deliver user-data and network metadata via config drive. The trunk parent port has no IP, so the
  # guest may have no DHCP-reachable NIC to fetch it from 169.254.169.254 and cloud-init would never run.
  config_drive = true
  key_pair     = var.ssh_key_pair != "" ? var.ssh_key_pair : null
  tags         = local.instance_tags

  block_device {
    uuid                  = local.selected_image_id
    source_type           = "image"
    destination_type      = "volume"
    volume_size           = var.boot_volume_size
    volume_type           = var.boot_volume_type != "" ? var.boot_volume_type : null
    boot_index            = 0
    delete_on_termination = var.boot_volume_delete_on_termination
  }

  # NIC order: trunk parent ports first (in trunks order), then additional networks
  dynamic "network" {
    for_each = local.instance_port_ids
    content {
      port = network.value
    }
  }

  # Trunks must exist (sub-ports bound) before the VM boots
  depends_on = [openstack_networking_trunk_v2.trunk]
}

resource "openstack_compute_volume_attach_v2" "attach" {
  count       = var.deploy_volume ? 1 : 0
  instance_id = openstack_compute_instance_v2.vm.id
  volume_id   = openstack_blockstorage_volume_v3.volume[0].id
}
