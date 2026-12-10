# ---------------------------------------------------------------------------
# Provider credentials (null => fall back to OS_* env vars / clouds.yaml)
# ---------------------------------------------------------------------------
variable "openstack_user_name" {
  description = "OpenStack user name."
  type        = string
  default     = null
}

variable "openstack_tenant_name" {
  description = "OpenStack project (tenant) name."
  type        = string
  default     = null
}

variable "openstack_password" {
  description = "OpenStack password."
  type        = string
  default     = null
  sensitive   = true
}

variable "openstack_auth_url" {
  description = "Keystone auth URL, e.g. <KEYSTONE_ENDPOINT>/v3."
  type        = string
  default     = null
}

variable "openstack_region" {
  description = "OpenStack region name."
  type        = string
  default     = null
}

# ---------------------------------------------------------------------------
# System settings  (Heat group: System Settings)
# ---------------------------------------------------------------------------
variable "custom_name" {
  description = "Equivalent of the Heat stack name. Instances are named <custom_name>-1 / -2; volumes and ports are prefixed with it."
  type        = string
}

variable "availability_zone" {
  description = "Nova availability zone for both instances (hardcoded in the Heat template)."
  type        = string
}

variable "image" {
  description = "Glance image name used to create the boot volumes."
  type        = string
}

variable "flavor" {
  description = "Nova flavor name for both instances."
  type        = string
}

variable "security_group" {
  description = "Security group name applied to the mgt0 ports."
  type        = string
}

variable "sbc_system_name" {
  description = "SBC system name."
  type        = string

  validation {
    condition     = length(var.sbc_system_name) <= 26 && can(regex("^[A-Za-z][-A-Za-z0-9]*[A-Za-z0-9]$", var.sbc_system_name))
    error_message = "sbc_system_name must be <= 26 chars and match ^[A-Za-z][-A-Za-z0-9]*[A-Za-z0-9]$."
  }
}

variable "personality" {
  description = "SBC personality: signalling (ssbc), media (msbc) or integrated (isbc)."
  type        = string
  default     = "isbc"

  validation {
    condition     = contains(["ssbc", "msbc", "isbc"], var.personality)
    error_message = "personality must be one of: ssbc, msbc, isbc."
  }
}

variable "enable_rest" {
  description = "Enable/disable the EMA REST component."
  type        = string
  default     = "enabled"

  validation {
    condition     = contains(["enabled", "disabled"], var.enable_rest)
    error_message = "enable_rest must be enabled or disabled."
  }
}

variable "enable_core_ema" {
  description = "Enable/disable the EMA core component."
  type        = string
  default     = "enabled"

  validation {
    condition     = contains(["enabled", "disabled"], var.enable_core_ema)
    error_message = "enable_core_ema must be enabled or disabled."
  }
}

variable "enable_ts" {
  description = "Enable/disable the EMA troubleshooting component."
  type        = string
  default     = "enabled"

  validation {
    condition     = contains(["enabled", "disabled"], var.enable_ts)
    error_message = "enable_ts must be enabled or disabled."
  }
}

variable "enable_ere" {
  description = "Enable/disable ERE."
  type        = string
  default     = "disabled"

  validation {
    condition     = contains(["enabled", "disabled"], var.enable_ere)
    error_message = "enable_ere must be enabled or disabled."
  }
}

variable "cinder_boot_volume_size" {
  description = "Boot volume size in GB."
  type        = number
  default     = 100
}

variable "cinder_volume_size" {
  description = "Secondary (DRBD) volume size in GB."
  type        = number
  default     = 300
}

variable "tipc_id" {
  description = "Unique ID for TIPC communication (must be unique across redundancy groups)."
  type        = string
  default     = "1501"
}

variable "add_ha_ip_suffix" {
  description = "Append the HA IP to the system name when true."
  type        = bool
  default     = true
}

# ---------------------------------------------------------------------------
# Instance specific settings
# ---------------------------------------------------------------------------
variable "sbc_active_name" {
  description = "SBC (assigned) active instance name (CEName)."
  type        = string

  validation {
    condition     = length(var.sbc_active_name) <= 63 && can(regex("^[A-Za-z][-A-Za-z0-9.]*[A-Za-z0-9]$", var.sbc_active_name))
    error_message = "sbc_active_name must be <= 63 chars and match ^[A-Za-z][-A-Za-z0-9.]*[A-Za-z0-9]$."
  }
}

variable "sbc_standby_name" {
  description = "SBC (assigned) standby instance name (CEName)."
  type        = string

  validation {
    condition     = length(var.sbc_standby_name) <= 63 && can(regex("^[A-Za-z][-A-Za-z0-9.]*[A-Za-z0-9]$", var.sbc_standby_name))
    error_message = "sbc_standby_name must be <= 63 chars and match ^[A-Za-z][-A-Za-z0-9.]*[A-Za-z0-9]$."
  }
}

variable "sbc_ce_mode" {
  description = "SBC configured CE mode."
  type        = string
  default     = "sbc"

  validation {
    condition     = contains(["sbc"], var.sbc_ce_mode)
    error_message = "sbc_ce_mode must be sbc."
  }
}

# ---------------------------------------------------------------------------
# Network settings (Neutron network IDs for mgt0/ha0; subnets are resolved from IP + prefix).
# pkt0/pkt1 are PCI-passthrough NICs attached by the flavor, so they take no network ID.
# ---------------------------------------------------------------------------
variable "provider_network_mgt0" {
  description = "Neutron network ID for mgt0."
  type        = string
}

variable "provider_network_ha" {
  description = "Neutron network ID for ha0."
  type        = string
}

variable "vlan_id_pkt0" {
  description = "Packet port 0 VLAN ID (string, to allow None)."
  type        = string
  default     = "3142"
}

variable "vlan_id_pkt1" {
  description = "Packet port 1 VLAN ID (string, to allow None)."
  type        = string
  default     = "3143"
}

# --- mgt0 ---
variable "is_dhcp_enabled_on_mgt0" {
  description = "Is DHCP enabled on the mgt0 subnet? (reported to the SBC via metadata)"
  type        = bool
  default     = false
}

variable "mgt0_ip_address_active" {
  description = "mgt0 IP, active instance."
  type        = string
}

variable "mgt0_ip_address_standby" {
  description = "mgt0 IP, standby instance."
  type        = string
}

variable "mgt0_subnet_prefix" {
  description = "mgt0 IPv4 subnet prefix length."
  type        = number
  default     = 24
}

variable "mgt0_gateway" {
  description = "mgt0 IPv4 gateway."
  type        = string
}

# --- ha0 ---
variable "is_dhcp_enabled_on_ha0" {
  description = "Is DHCP enabled on the ha0 subnet?"
  type        = bool
  default     = false
}

variable "ha0_ip_address_active" {
  description = "ha0 IP, active instance."
  type        = string
}

variable "ha0_ip_address_standby" {
  description = "ha0 IP, standby instance."
  type        = string
}

variable "ha0_subnet_prefix" {
  description = "ha0 IPv4 subnet prefix length."
  type        = number
  default     = 24
}

variable "ha0_gateway" {
  description = "ha0 IPv4 gateway."
  type        = string
}

# --- pkt0 ---
variable "is_dhcp_enabled_on_pkt0" {
  description = "Is DHCP enabled on the pkt0 subnet?"
  type        = bool
  default     = false
}

variable "pkt0_ip_address_active" {
  description = "pkt0 IP, active instance."
  type        = string
}

variable "pkt0_ip_address_standby" {
  description = "pkt0 IP, standby instance."
  type        = string
}

variable "pkt0_subnet_prefix" {
  description = "pkt0 IPv4 subnet prefix length."
  type        = number
  default     = 24
}

variable "pkt0_gateway" {
  description = "pkt0 IPv4 gateway."
  type        = string
}

variable "pkt0_mac_address_active" {
  description = "Physical MAC of the pkt0 passthrough NIC on the active instance. Cloud-init matches this MAC to apply the pkt0 IP."
  type        = string

  validation {
    condition     = can(regex("^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$", var.pkt0_mac_address_active))
    error_message = "pkt0_mac_address_active must be a colon-separated MAC, e.g. aa:bb:cc:dd:ee:ff."
  }
}

variable "pkt0_mac_address_standby" {
  description = "Physical MAC of the pkt0 passthrough NIC on the standby instance. Cloud-init matches this MAC to apply the pkt0 IP."
  type        = string

  validation {
    condition     = can(regex("^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$", var.pkt0_mac_address_standby))
    error_message = "pkt0_mac_address_standby must be a colon-separated MAC, e.g. aa:bb:cc:dd:ee:ff."
  }
}

variable "pkt0_virtual_ip_address" {
  description = "Virtual IP assigned on pkt0 (published to the SBC via metadata IF2)."
  type        = string
}

# --- pkt1 ---
variable "is_dhcp_enabled_on_pkt1" {
  description = "Is DHCP enabled on the pkt1 subnet?"
  type        = bool
  default     = false
}

variable "pkt1_ip_address_active" {
  description = "pkt1 IP, active instance."
  type        = string
}

variable "pkt1_ip_address_standby" {
  description = "pkt1 IP, standby instance."
  type        = string
}

variable "pkt1_subnet_prefix" {
  description = "pkt1 IPv4 subnet prefix length."
  type        = number
  default     = 24
}

variable "pkt1_gateway" {
  description = "pkt1 IPv4 gateway."
  type        = string
}

variable "pkt1_mac_address_active" {
  description = "Physical MAC of the pkt1 passthrough NIC on the active instance. Cloud-init matches this MAC to apply the pkt1 IP."
  type        = string

  validation {
    condition     = can(regex("^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$", var.pkt1_mac_address_active))
    error_message = "pkt1_mac_address_active must be a colon-separated MAC, e.g. aa:bb:cc:dd:ee:ff."
  }
}

variable "pkt1_mac_address_standby" {
  description = "Physical MAC of the pkt1 passthrough NIC on the standby instance. Cloud-init matches this MAC to apply the pkt1 IP."
  type        = string

  validation {
    condition     = can(regex("^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$", var.pkt1_mac_address_standby))
    error_message = "pkt1_mac_address_standby must be a colon-separated MAC, e.g. aa:bb:cc:dd:ee:ff."
  }
}

variable "pkt1_virtual_ip_address" {
  description = "Virtual IP assigned on pkt1 (published to the SBC via metadata IF3)."
  type        = string
}

# ---------------------------------------------------------------------------
# EMS settings
# ---------------------------------------------------------------------------
variable "ems_user_name" {
  description = "User name for registering with EMS."
  type        = string
  default     = "None"
}

variable "ems_password" {
  description = "EMS registration password."
  type        = string
  default     = "None"
  sensitive   = true
}

variable "ems_fqdn" {
  description = "EMS FQDN, e.g. instance1._ems._tcp.example.com. Empty string if unused."
  type        = string
  default     = ""
}

variable "ems_ip_1" {
  description = "EMS IP address 1."
  type        = string
  default     = ""
}

variable "ems_ip_2" {
  description = "EMS IP address 2."
  type        = string
  default     = ""
}

variable "cluster_id" {
  description = "Cluster/VNF ID value from EMS Cluster Management."
  type        = string
  default     = ""
}

variable "download_config" {
  description = "Download configuration from EMS."
  type        = bool
  default     = true
}

# ---------------------------------------------------------------------------
# GPU settings
# ---------------------------------------------------------------------------
variable "use_gpu_for_transcoding" {
  description = "Activate the GPU profile for transcoding. The flavor must carry the GPU PCI alias."
  type        = bool
  default     = false
}

# ---------------------------------------------------------------------------
# SBC login credentials
# ---------------------------------------------------------------------------
variable "admin_ssh_key" {
  description = "Public key for the SBC CLI 'admin' user."
  type        = string
}

variable "linux_admin_ssh_key" {
  description = "Public key for the SBC shell 'linuxadmin' user."
  type        = string
}

variable "old_to_new_hostname_map" {
  description = "oldToNewHostnameMap passed in userData.json. Defaults reproduce the placeholder values in the Heat template."
  type        = map(string)
  default = {
    sbc1_oldHostname = "sbc1_newHostnameWithOrWithoutHaIp"
    sbc2_oldHostname = "sbc2_newHostnameWithOrWithoutHaIp"
  }
}
