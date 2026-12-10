data "openstack_images_image_v2" "sbc" {
  name = var.image
}

data "openstack_networking_secgroup_v2" "sbc" {
  name = var.security_group
}

# Heat only takes an IP per port and lets Neutron pick the subnet. The provider
# needs a subnet_id, so resolve it from network ID + the CIDR derived from the
# active node's IP and the prefix variable (IPv4 only). Neutron-managed
# interfaces only (mgt0, ha0).
data "openstack_networking_subnet_v2" "this" {
  for_each   = local.interfaces
  network_id = each.value.network_id
  ip_version = 4
  cidr       = cidrsubnet("${local.nodes.active.ips[each.key]}/${each.value.prefix}", 0, 0)
}
