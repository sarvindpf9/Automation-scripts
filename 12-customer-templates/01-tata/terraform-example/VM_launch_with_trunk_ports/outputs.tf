output "instance_name" {
  value       = openstack_compute_instance_v2.vm.name
  description = "Name of the deployed instance"
}

output "instance_id" {
  value       = openstack_compute_instance_v2.vm.id
  description = "ID of the deployed instance"
}

output "trunks" {
  value = {
    for name, t in openstack_networking_trunk_v2.trunk :
    name => {
      trunk_id       = t.id
      parent_port_id = openstack_networking_port_v2.parent[name].id
      mac_address    = openstack_networking_port_v2.parent[name].mac_address
      ip_cidr        = local.trunks[name].ip_cidr
    }
  }
  description = "Per-trunk ID, parent port ID, trunk MAC (bound to the static IP by cloud-init) and configured IP"
}

output "child_ports" {
  value = {
    for k, p in openstack_networking_port_v2.child :
    k => {
      port_id         = p.id
      mac_address     = p.mac_address
      network_name    = local.child_ports[k].net.name
      segmentation_id = local.child_ports[k].segmentation_id
    }
  }
  description = "Sub-port details keyed by <trunk>:<network_id>"
}

output "additional_ports" {
  value = {
    for k, p in openstack_networking_port_v2.additional :
    k => {
      port_id      = p.id
      network_name = local.additional_ports[k].net.name
      fixed_ips    = p.all_fixed_ips
    }
  }
  description = "Ports created for additional networks, keyed by list index"
}

output "instance_tags" {
  value       = local.instance_tags
  description = "Tags applied to the instance (VM name + attached network names)"
}

output "image_name" {
  value       = var.deploy_image ? openstack_images_image_v2.image[0].name : data.openstack_images_image_v2.existing_image[0].name
  description = "Glance image used for the boot volume"
}

output "flavor_details" {
  value = var.create_flavor ? {
    name  = openstack_compute_flavor_v2.flavor[0].name
    vcpus = openstack_compute_flavor_v2.flavor[0].vcpus
    ram   = openstack_compute_flavor_v2.flavor[0].ram
    disk  = openstack_compute_flavor_v2.flavor[0].disk
    } : {
    name  = data.openstack_compute_flavor_v2.flavor[0].name
    vcpus = data.openstack_compute_flavor_v2.flavor[0].vcpus
    ram   = data.openstack_compute_flavor_v2.flavor[0].ram
    disk  = data.openstack_compute_flavor_v2.flavor[0].disk
  }
  description = "Flavor name, vCPUs, RAM (MB), and root disk (GB)"
}

output "data_volume_names" {
  value       = openstack_blockstorage_volume_v3.volume[*].name
  description = "Cinder data volume names (empty list when deploy_volume = false)"
}

output "boot_mode" {
  value       = "boot-from-volume (${var.boot_volume_size} GB, delete_on_termination=${var.boot_volume_delete_on_termination})"
  description = "Boot mode of the instance"
}
