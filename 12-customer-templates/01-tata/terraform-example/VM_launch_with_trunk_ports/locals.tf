locals {
  vm_full = "${var.name_prefix}-${var.vm_name}"

  selected_image_id = var.deploy_image ? openstack_images_image_v2.image[0].id : data.openstack_images_image_v2.existing_image[0].id

  # When create_flavor = true the resource name is authoritative; otherwise pass the variable through
  selected_flavor_name = var.create_flavor ? openstack_compute_flavor_v2.flavor[0].name : var.flavor_name

  # ---- Network reference resolution -------------------------------------------------------------
  # A reference is looked up as "id:<ID>" when network_id is given, else "name:<NAME>".
  trunks = { for t in var.trunks : t.name => t }

  trunk_parent_key = {
    for t in var.trunks :
    t.name => (t.parent_network_id != null ? "id:${t.parent_network_id}" : "name:${t.parent_network_name}")
  }

  trunk_subports = {
    for t in var.trunks :
    t.name => [
      for s in t.subports : {
        key             = s.network_id != null ? "id:${s.network_id}" : "name:${s.network_name}"
        segmentation_id = s.segmentation_id
      }
    ]
  }

  additional_key = [
    for n in var.additional_networks :
    n.network_id != null ? "id:${n.network_id}" : "name:${n.network_name}"
  ]

  net_lookup_keys = toset(concat(
    values(local.trunk_parent_key),
    flatten([for subs in values(local.trunk_subports) : [for s in subs : s.key]]),
    local.additional_key,
  ))

  # lookup key => { id, name }
  # Neutron allows empty network names, so fall back to the ID for naming/tagging
  net = {
    for k, d in data.openstack_networking_network_v2.net :
    k => { id = d.id, name = (d.name != null && d.name != "") ? d.name : d.id }
  }

  # One entry per sub-port: "<trunk>:<network_id>" => { trunk, net, segmentation_id }
  child_ports = merge({}, [
    for t in var.trunks : {
      for s in local.trunk_subports[t.name] :
      "${t.name}:${local.net[s.key].id}" => {
        trunk           = t.name
        net             = local.net[s.key]
        segmentation_id = s.segmentation_id
      }
    }
  ]...)

  additional_ports = { for i, n in var.additional_networks : tostring(i) => merge(n, { net = local.net[local.additional_key[i]] }) }

  # ---- Tags / metadata ---------------------------------------------------------------------------
  # Neutron/Nova tags: max 60 chars, no '/' or ','
  vm_tag  = substr(replace("vm=${local.vm_full}", "/[/,]/", "_"), 0, 60)
  net_tag = { for k, n in local.net : k => substr(replace("net=${n.name}", "/[/,]/", "_"), 0, 60) }

  trunk_tags = {
    for t in var.trunks :
    t.name => distinct(concat(
      [local.vm_tag, local.net_tag[local.trunk_parent_key[t.name]]],
      [for s in local.trunk_subports[t.name] : local.net_tag[s.key]],
    ))
  }

  instance_tags = distinct(concat(
    [local.vm_tag],
    [for k in local.net_lookup_keys : local.net_tag[k]],
  ))

  attached_network_names = distinct([for k in local.net_lookup_keys : local.net[k].name])

  # ---- Instance NIC order: trunk parents first (in list order), then additional networks ----------
  instance_port_ids = concat(
    [for t in var.trunks : openstack_networking_port_v2.parent[t.name].id],
    [for i in range(length(var.additional_networks)) : openstack_networking_port_v2.additional[tostring(i)].id],
  )

  # ---- cloud-init -----------------------------------------------------------------------------------
  # Parent port MAC == trunk MAC (Neutron trunks have none of their own)
  cloud_init_data = templatefile("${path.module}/cloud-init.yaml.tpl", {
    trunks = [
      for t in var.trunks : {
        mac         = openstack_networking_port_v2.parent[t.name].mac_address
        ip_cidr     = t.ip_cidr
        gateway     = t.gateway
        dns_servers = t.dns_servers
        vlans       = [for s in local.trunk_subports[t.name] : s.segmentation_id]
      }
    ]
  })
}
