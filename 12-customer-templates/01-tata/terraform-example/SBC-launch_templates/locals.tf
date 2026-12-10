locals {
  # Neutron-managed NICs. Order on the instance matters (mgt0 = first NIC).
  # Maps iterate alphabetically in Terraform, so the order is pinned here.
  interface_order = ["mgt0", "ha0"]

  # PCI-passthrough NICs, attached via the flavor (pci_passthrough:alias).
  # No Neutron port exists for these; the guest sees the physical MAC.
  passthrough_order = ["pkt0", "pkt1"]

  # Per-interface settings for the Neutron-managed NICs, shared by both nodes.
  # mgt0 gets var.security_group; ha0 is left at the project default.
  interfaces = {
    mgt0 = {
      network_id = var.provider_network_mgt0
      prefix     = var.mgt0_subnet_prefix
      use_sg     = true
    }
    ha0 = {
      network_id = var.provider_network_ha
      prefix     = var.ha0_subnet_prefix
      use_sg     = false
    }
  }

  nodes = {
    active = {
      index   = 1
      role    = "ACTIVE"
      ce_name = var.sbc_active_name
      peer    = "standby"
      ips = {
        mgt0 = var.mgt0_ip_address_active
        ha0  = var.ha0_ip_address_active
        pkt0 = var.pkt0_ip_address_active
        pkt1 = var.pkt1_ip_address_active
      }
      macs = {
        pkt0 = lower(var.pkt0_mac_address_active)
        pkt1 = lower(var.pkt1_mac_address_active)
      }
    }
    standby = {
      index   = 2
      role    = "STANDBY"
      ce_name = var.sbc_standby_name
      peer    = "active"
      ips = {
        mgt0 = var.mgt0_ip_address_standby
        ha0  = var.ha0_ip_address_standby
        pkt0 = var.pkt0_ip_address_standby
        pkt1 = var.pkt1_ip_address_standby
      }
      macs = {
        pkt0 = lower(var.pkt0_mac_address_standby)
        pkt1 = lower(var.pkt1_mac_address_standby)
      }
    }
  }

  # One entry per node x Neutron interface, keyed "<node>-<iface>"
  ports = merge([
    for node_key, node in local.nodes : {
      for iface in local.interface_order :
      "${node_key}-${iface}" => {
        node  = node_key
        iface = iface
        ip    = node.ips[iface]
      }
    }
  ]...)

  # pkt0/pkt1 address + MAC per node, consumed by the cloud-init script.
  prefixes = {
    pkt0 = var.pkt0_subnet_prefix
    pkt1 = var.pkt1_subnet_prefix
  }

  pkt_ip_script = {
    for node_key, node in local.nodes : node_key => templatefile("${path.module}/templates/pkt-ip.sh.tftpl", {
      pkt_interfaces = [
        for iface in local.passthrough_order : {
          name = iface
          mac  = node.macs[iface]
          cidr = "${node.ips[iface]}/${local.prefixes[iface]}"
        }
      ]
    })
  }

  # Heat passes "True"/"False" strings; keep that casing for the SBC.
  dhcp_flag = {
    mgt0 = title(tostring(var.is_dhcp_enabled_on_mgt0))
    ha0  = title(tostring(var.is_dhcp_enabled_on_ha0))
  }

  # Nova metadata (delivered via config drive). Values must be strings.
  # pkt0/pkt1 advertise the virtual IP on both nodes, as in Heat.
  instance_metadata = {
    for node_key, node in local.nodes : node_key => {
      IF0 = jsonencode({
        Port = "Mgt0"
        DHCP = local.dhcp_flag.mgt0
        GWV4 = var.mgt0_gateway
        IPV4 = "${node.ips.mgt0}/${var.mgt0_subnet_prefix}"
      })
      IF1 = jsonencode({
        Port = "Ha0"
        DHCP = local.dhcp_flag.ha0
        GWV4 = var.ha0_gateway
        IPV4 = "${node.ips.ha0}/${var.ha0_subnet_prefix}"
      })
      IF2 = jsonencode({
        Port   = "Pkt0"
        GWV4   = var.pkt0_gateway
        IPV4   = "${var.pkt0_virtual_ip_address}/${var.pkt0_subnet_prefix}"
        VlanId = var.vlan_id_pkt0
      })
      IF3 = jsonencode({
        Port   = "Pkt1"
        GWV4   = var.pkt1_gateway
        IPV4   = "${var.pkt1_virtual_ip_address}/${var.pkt1_subnet_prefix}"
        VlanId = var.vlan_id_pkt1
      })
      # Peer's HA IP
      ClusterIp = local.nodes[node.peer].ips.ha0
    }
  }

  # Contents of /opt/sonus/conf/userData.json
  # Peer prefixes use the ha0/mgt0 prefix variables (Heat hardcodes "24").
  user_data_json = {
    for node_key, node in local.nodes : node_key => jsonencode({
      CERole                   = node.role
      CEMode                   = var.sbc_ce_mode
      CEName                   = node.ce_name
      SystemName               = var.sbc_system_name
      SbcPersonalityType       = var.personality
      SbcHaMode                = "1to1"
      enableREST               = var.enable_rest
      enableCoreEMA            = var.enable_core_ema
      enableTS                 = var.enable_ts
      enableERE                = var.enable_ere
      PeerCEName               = local.nodes[node.peer].ce_name
      PeerCEHa0IPv4Prefix      = tostring(var.ha0_subnet_prefix)
      PeerCEHa0IPv4Address     = local.nodes[node.peer].ips.ha0
      PeerCEMgt0IPv4Prefix     = tostring(var.mgt0_subnet_prefix)
      PeerCEMgt0IPv4Address    = local.nodes[node.peer].ips.mgt0
      UseGpuForTranscoding     = tostring(var.use_gpu_for_transcoding)
      EmsUsername              = var.ems_user_name
      EmsPassword              = var.ems_password
      EmsFqdn                  = var.ems_fqdn
      EmsIP                    = [var.ems_ip_1, var.ems_ip_2]
      EmsDownloadConfig        = title(tostring(var.download_config))
      EmsPrivateNodeParameters = { cluster_id = var.cluster_id, vnfc_id = "${var.custom_name}-${var.cluster_id}-${node.index}" }
      TipcID                   = var.tipc_id
      addHaIPSuffix            = title(tostring(var.add_ha_ip_suffix))
      oldToNewHostnameMap      = var.old_to_new_hostname_map
    })
  }
}
