terraform {
  required_version = ">= 1.5.0"
  required_providers {
    openstack = {
      source  = "terraform-provider-openstack/openstack"
      version = "~> 3.0.0"
    }
  }
}

# Credentials default to null so the provider falls back to OS_* environment
# variables / clouds.yaml. Keep passwords out of tfvars files that are committed.
provider "openstack" {
  insecure      = true
  endpoint_type = "public"
  user_name     = var.openstack_user_name
  tenant_name   = var.openstack_tenant_name
  password      = var.openstack_password
  auth_url      = var.openstack_auth_url
  region        = var.openstack_region
  domain_name   = "Default"
}
