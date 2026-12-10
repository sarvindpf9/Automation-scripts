# Offline plan test: mocked provider, no OpenStack access needed.
# Run: terraform test   (requires Terraform >= 1.7)
mock_provider "openstack" {
  # Mock ports return no addresses by default; outputs.tf indexes all_fixed_ips[0].
  mock_resource "openstack_networking_port_v2" {
    defaults = {
      all_fixed_ips = ["192.0.2.1"]
    }
  }
}

variables {
  custom_name              = "test"
  availability_zone        = "az1"
  image                    = "img"
  flavor                   = "flv"
  security_group           = "sg"
  sbc_system_name          = "sbctest"
  sbc_active_name          = "sbctest1"
  sbc_standby_name         = "sbctest2"
  provider_network_mgt0    = "n-mgt0"
  provider_network_ha      = "n-ha"
  mgt0_gateway             = "192.0.2.1"
  mgt0_ip_address_active   = "192.0.2.10"
  mgt0_ip_address_standby  = "192.0.2.11"
  ha0_gateway              = "198.51.100.1"
  ha0_ip_address_active    = "198.51.100.10"
  ha0_ip_address_standby   = "198.51.100.11"
  pkt0_gateway             = "203.0.113.1"
  pkt0_ip_address_active   = "203.0.113.10"
  pkt0_ip_address_standby  = "203.0.113.11"
  pkt0_virtual_ip_address  = "203.0.113.12"
  pkt0_mac_address_active  = "AA:BB:CC:00:00:10"
  pkt0_mac_address_standby = "AA:BB:CC:00:00:11"
  pkt1_gateway             = "203.0.114.1"
  pkt1_ip_address_active   = "203.0.114.10"
  pkt1_ip_address_standby  = "203.0.114.11"
  pkt1_virtual_ip_address  = "203.0.114.12"
  pkt1_mac_address_active  = "AA:BB:CC:00:01:10"
  pkt1_mac_address_standby = "AA:BB:CC:00:01:11"
  admin_ssh_key            = "ssh-rsa AAAA test"
  linux_admin_ssh_key      = "ssh-rsa AAAA test"
}

run "plan_creates_ha_pair" {
  command = plan

  assert {
    condition     = length(openstack_networking_port_v2.this) == 4
    error_message = "Expected 2 Neutron ports per node (mgt0, ha0); pkt0/pkt1 are flavor passthrough."
  }

  assert {
    condition     = alltrue([for k, _ in openstack_networking_port_v2.this : !strcontains(k, "pkt")])
    error_message = "No Neutron port may be created for pkt0/pkt1."
  }

  assert {
    condition     = strcontains(openstack_compute_instance_v2.sbc["active"].user_data, "aa:bb:cc:00:00:10") && strcontains(openstack_compute_instance_v2.sbc["standby"].user_data, "203.0.114.11/24")
    error_message = "cloud-init must carry the lower-cased pkt MACs and per-node pkt IP/prefix."
  }

  assert {
    condition     = length(openstack_compute_instance_v2.sbc) == 2
    error_message = "Expected an active and a standby instance."
  }

  assert {
    condition     = openstack_compute_instance_v2.sbc["active"].config_drive == true
    error_message = "config_drive must be enabled."
  }
}

run "rejects_bad_personality" {
  command = plan
  variables {
    personality = "xsbc"
  }
  expect_failures = [var.personality]
}
