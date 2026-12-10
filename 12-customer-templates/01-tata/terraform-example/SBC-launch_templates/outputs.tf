output "instance1_name" {
  description = "Name of the active instance."
  value       = openstack_compute_instance_v2.sbc["active"].name
}

output "instance2_name" {
  description = "Name of the standby instance."
  value       = openstack_compute_instance_v2.sbc["standby"].name
}

output "instance_ids" {
  description = "Map of node role to Nova instance ID."
  value       = { for k, v in openstack_compute_instance_v2.sbc : k => v.id }
}

output "port_ip_map" {
  description = "Map of '<node>-<interface>' to the fixed IP assigned on that port."
  value       = { for k, v in openstack_networking_port_v2.this : k => v.all_fixed_ips[0] }
}

output "boot_volume_ids" {
  description = "Map of node role to boot volume ID."
  value       = { for k, v in openstack_blockstorage_volume_v3.boot : k => v.id }
}

output "data_volume_ids" {
  description = "Map of node role to secondary (DRBD) volume ID."
  value       = { for k, v in openstack_blockstorage_volume_v3.data : k => v.id }
}
