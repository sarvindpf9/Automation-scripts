variable "openstack_user_name" {}
variable "openstack_tenant_name" {}
variable "openstack_region" {}
variable "openstack_password" {}
variable "openstack_auth_url" {}

variable "name_prefix" {
  description = "Prefix for the VM name and every resource associated with the VM, e.g. <prefix>-<vm_name>-..."
  type        = string

  validation {
    condition     = can(regex("^[A-Za-z0-9_-]+$", var.name_prefix))
    error_message = "name_prefix may contain only letters, digits, '-' and '_'."
  }
}

variable "vm_name" {
  description = "Instance name; the VM is named <name_prefix>-<vm_name>"
  type        = string
  default     = "node"

  validation {
    condition     = can(regex("^[A-Za-z0-9_-]+$", var.vm_name))
    error_message = "vm_name may contain only letters, digits, '-' and '_'."
  }
}

variable "availability_zone" {
  description = "Nova availability zone name for the instance and the optional data volume; null = scheduler default"
  type        = string
  default     = null
}

# --- Flavor ---

variable "flavor_name" {
  description = "Flavor name — used for both creation (create_flavor = true) and direct lookup (create_flavor = false)"
  type        = string
  default     = "m1.tiny"
}

variable "create_flavor" {
  description = "true = create a new flavor with the settings below; false = use an existing flavor by flavor_name"
  type        = bool
  default     = false
}

variable "flavor_vcpus" {
  description = "vCPU count for the new flavor (create_flavor = true)"
  type        = number
  default     = 1
}

variable "flavor_ram_mb" {
  description = "RAM in MB for the new flavor (create_flavor = true)"
  type        = number
  default     = 512
}

variable "flavor_disk_gb" {
  description = "Root disk in GB for the new flavor (create_flavor = true)"
  type        = number
  default     = 1
}

# --- Trunks (one entry per trunk interface on the VM) ---
# Every network reference takes EITHER network_id OR network_name (name is resolved to the ID).

variable "trunks" {
  description = <<-EOT
    Trunk interfaces for the VM, in NIC order. Per trunk: one parent port (no IP, no SG, port security off)
    and one child port + VLAN sub-port per entry in subports. Child ports reuse the parent port's MAC.
    cloud-init applies ip_cidr to the parent NIC (matched by MAC) and creates a VLAN interface per sub-port.
  EOT
  type = list(object({
    name                = string
    parent_network_id   = optional(string)
    parent_network_name = optional(string)
    mac_address         = optional(string) # null = Neutron generated, then preserved for the port's life
    ip_cidr             = string           # <IP>/<PREFIX>
    gateway             = optional(string, "")
    dns_servers         = optional(list(string), [])
    subports = optional(list(object({
      network_id      = optional(string)
      network_name    = optional(string)
      segmentation_id = number # VLAN ID
    })), [])
  }))

  validation {
    condition     = length(var.trunks) >= 1
    error_message = "At least one trunk is required."
  }
  validation {
    condition     = alltrue([for t in var.trunks : can(regex("^[A-Za-z0-9_-]+$", t.name))])
    error_message = "Trunk names may contain only letters, digits, '-' and '_'."
  }
  validation {
    condition     = length(distinct([for t in var.trunks : t.name])) == length(var.trunks)
    error_message = "Trunk names must be unique."
  }
  validation {
    condition     = alltrue([for t in var.trunks : (t.parent_network_id != null) != (t.parent_network_name != null)])
    error_message = "Each trunk needs exactly one of parent_network_id or parent_network_name."
  }
  validation {
    condition     = alltrue([for t in var.trunks : length(t.subports) >= 1])
    error_message = "Each trunk needs a parent port and at least one sub-port (subports must not be empty)."
  }
  validation {
    condition     = alltrue(flatten([for t in var.trunks : [for s in t.subports : (s.network_id != null) != (s.network_name != null)]]))
    error_message = "Each sub-port needs exactly one of network_id or network_name."
  }
  validation {
    condition     = alltrue([for t in var.trunks : length(distinct([for s in t.subports : s.segmentation_id])) == length(t.subports)])
    error_message = "segmentation_id (VLAN ID) must be unique within a trunk."
  }
  validation {
    condition     = alltrue(flatten([for t in var.trunks : [for s in t.subports : s.segmentation_id >= 1 && s.segmentation_id <= 4094]]))
    error_message = "segmentation_id must be between 1 and 4094."
  }
  validation {
    condition     = alltrue([for t in var.trunks : can(cidrhost(t.ip_cidr, 0))])
    error_message = "Each trunk ip_cidr must be a valid <IP>/<PREFIX>."
  }
  validation {
    condition     = length([for t in var.trunks : t if t.gateway != ""]) <= 1
    error_message = "Set a gateway on at most one trunk (multiple default routes would conflict)."
  }
}

# --- Additional (non-trunk) networks ---

variable "additional_networks" {
  description = <<-EOT
    Extra networks to attach besides the trunks. One port per entry, with port security ON and the listed
    security groups. fixed_ip and subnet_id must be set together; omit both for DHCP-assigned addressing.
  EOT
  type = list(object({
    network_id           = optional(string)
    network_name         = optional(string)
    subnet_id            = optional(string)
    fixed_ip             = optional(string)
    security_group_names = optional(list(string), ["default"])
  }))
  default = []

  validation {
    condition     = alltrue([for n in var.additional_networks : (n.network_id != null) != (n.network_name != null)])
    error_message = "Each additional network needs exactly one of network_id or network_name."
  }
  validation {
    condition     = alltrue([for n in var.additional_networks : (n.fixed_ip != null) == (n.subnet_id != null)])
    error_message = "fixed_ip and subnet_id must be set together."
  }
}

# --- Image ---

variable "image_name" {
  description = "Glance image name to look up when deploy_image = false"
  type        = string
  default     = "cirros-0.6.3"
}

variable "deploy_image" {
  description = "true = upload a local image file to Glance; false = look up existing image by image_name"
  type        = bool
  default     = false
}

variable "glance_image_name" {
  description = "Local image filename to upload when deploy_image = true (file must exist in the module directory)"
  type        = string
  default     = "cirros-0.6.3-x86_64-disk.img"
}

# --- Boot volume (VM always boots from a Cinder volume created from the image) ---

variable "boot_volume_size" {
  description = "Boot volume size in GB"
  type        = number
  default     = 20
}

variable "boot_volume_type" {
  description = "Cinder volume type for the boot volume; empty = cluster default"
  type        = string
  default     = ""
}

variable "boot_volume_delete_on_termination" {
  description = "true = delete the boot volume when the instance is deleted; false = retain it"
  type        = bool
  default     = true
}

# --- Data volume (separate from boot) ---

variable "deploy_volume" {
  description = "Attach a separate Cinder data volume to the instance"
  type        = bool
  default     = false
}

variable "data_volume_size" {
  description = "Data volume size in GB"
  type        = number
  default     = 10
}

variable "volume_type" {
  description = "Cinder volume type for data volumes"
  type        = string
  default     = "nfs-cinder"
}

# --- Access ---

variable "ssh_key_pair" {
  description = "Key pair name to inject; leave empty to skip"
  type        = string
  default     = ""
}
