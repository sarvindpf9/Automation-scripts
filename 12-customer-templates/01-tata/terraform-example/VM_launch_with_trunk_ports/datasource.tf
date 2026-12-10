data "openstack_images_image_v2" "existing_image" {
  count = var.deploy_image ? 0 : 1
  name  = var.image_name
}

# Look up flavor details for output when using an existing flavor
data "openstack_compute_flavor_v2" "flavor" {
  count = var.create_flavor ? 0 : 1
  name  = var.flavor_name
}

# Resolve every referenced network (by ID or by name) so both ID and name are known.
# Keys are "id:<ID>" or "name:<NAME>" - see local.net_lookup_keys.
data "openstack_networking_network_v2" "net" {
  for_each   = local.net_lookup_keys
  network_id = startswith(each.key, "id:") ? trimprefix(each.key, "id:") : null
  name       = startswith(each.key, "name:") ? trimprefix(each.key, "name:") : null
}

# Project the provider is scoped to (openstack_tenant_name). The token already carries it,
# so no extra Keystone permission is needed.
data "openstack_identity_auth_scope_v3" "current" {
  name = "scope"
}

# Security groups for additional-network ports, restricted to the scoped project so a
# same-named group in another project (visible to admin/RBAC-shared) is never picked up
data "openstack_networking_secgroup_v2" "sg" {
  for_each  = toset(flatten([for n in var.additional_networks : n.security_group_names]))
  name      = each.key
  tenant_id = data.openstack_identity_auth_scope_v3.current.project_id
}
