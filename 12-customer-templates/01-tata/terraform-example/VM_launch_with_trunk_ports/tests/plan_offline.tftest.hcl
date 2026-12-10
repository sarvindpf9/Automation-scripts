# Offline plan test: mocked providers, no OpenStack access needed. Run: tofu test
mock_provider "openstack" {
}

# Distinct IDs per lookup (a shared mock ID would trip the parent/sub-port precondition)
override_data {
  target = data.openstack_networking_network_v2.net["id:11111111-1111-1111-1111-111111111111"]
  values = { id = "11111111-1111-1111-1111-111111111111" }
}
override_data {
  target = data.openstack_networking_network_v2.net["id:22222222-2222-2222-2222-222222222222"]
  values = { id = "22222222-2222-2222-2222-222222222222" }
}
override_data {
  target = data.openstack_networking_network_v2.net["name:net-b"]
  values = { id = "44444444-4444-4444-4444-444444444444" }
}
override_data {
  target = data.openstack_networking_network_v2.net["name:mgmt"]
  values = { id = "55555555-5555-5555-5555-555555555555" }
}
mock_provider "openstack" {
  alias = "admin_interface"
}

variables {
  openstack_user_name   = "u"
  openstack_tenant_name = "t"
  openstack_password    = "p"
  openstack_auth_url    = "http://localhost/v3"
  openstack_region      = "r"
  name_prefix           = "pfx"
  vm_name               = "vm"
  availability_zone     = "az1"
  trunks = [
    {
      name              = "a"
      parent_network_id = "11111111-1111-1111-1111-111111111111"
      ip_cidr           = "10.0.0.5/24"
      gateway           = "10.0.0.1"
      subports = [
        { network_id = "22222222-2222-2222-2222-222222222222", segmentation_id = 100 },
      ]
    },
    {
      name                = "b"
      parent_network_name = "net-b"
      ip_cidr             = "10.1.0.5/24"
      subports = [
        { network_id = "22222222-2222-2222-2222-222222222222", segmentation_id = 200 },
      ]
    },
  ]
  additional_networks = [{ network_name = "mgmt" }]
}

run "valid_multi_trunk" {
  command = plan
  assert {
    condition     = openstack_compute_instance_v2.vm.name == "pfx-vm"
    error_message = "VM name must be <prefix>-<vm_name>"
  }
  assert {
    condition     = openstack_compute_instance_v2.vm.config_drive == true
    error_message = "config_drive must be on so cloud-init works without a DHCP-reachable metadata NIC"
  }
  assert {
    condition     = length(openstack_networking_trunk_v2.trunk) == 2
    error_message = "expected 2 trunks"
  }
  assert {
    condition     = length(openstack_networking_port_v2.additional) == 1
    error_message = "expected 1 additional port"
  }
}

run "two_gateways_rejected" {
  command = plan
  variables {
    trunks = [
      { name = "a", parent_network_id = "11111111-1111-1111-1111-111111111111", ip_cidr = "10.0.0.5/24", gateway = "10.0.0.1", subports = [{ network_id = "22222222-2222-2222-2222-222222222222", segmentation_id = 100 }] },
      { name = "b", parent_network_id = "33333333-3333-3333-3333-333333333333", ip_cidr = "10.1.0.5/24", gateway = "10.1.0.1", subports = [{ network_id = "22222222-2222-2222-2222-222222222222", segmentation_id = 100 }] },
    ]
  }
  expect_failures = [var.trunks]
}

run "empty_subports_rejected" {
  command = plan
  variables {
    trunks = [
      { name = "a", parent_network_id = "11111111-1111-1111-1111-111111111111", ip_cidr = "10.0.0.5/24", subports = [] },
    ]
  }
  expect_failures = [var.trunks]
}
