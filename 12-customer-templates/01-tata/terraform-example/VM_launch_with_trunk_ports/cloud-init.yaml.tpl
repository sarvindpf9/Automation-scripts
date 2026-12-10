#cloud-config
# Rendered by templatefile() in locals.tf. Netplan matches each trunk parent NIC by MAC,
# so the static IP survives interface-name changes. Ubuntu/netplan guests only.
# The netplan IDs are prefixed '00-' on purpose: cloud-init's own 50-cloud-init.yaml also defines this NIC
# (by MAC, as ensN) and systemd-networkd applies the first matching .network file by name, so ours must sort first.
users:
  - name: ubuntu
    plain_text_passwd: "password"   # NOTE: plaintext default password - change before production use
    lock_passwd: false
    shell: /bin/bash
    sudo: ["ALL=(ALL) NOPASSWD:ALL"]
chpasswd:
  expire: false
write_files:
  - path: /etc/netplan/60-trunk.yaml
    permissions: "0600"
    content: |
      network:
        version: 2
        ethernets:
%{ for idx, t in trunks ~}
          00-trunk${idx}:
            match:
              macaddress: "${t.mac}"
            dhcp4: false
            dhcp6: false
            addresses: ["${t.ip_cidr}"]
%{ if t.gateway != "" ~}
            routes:
              - to: default
                via: "${t.gateway}"
%{ endif ~}
%{ if length(t.dns_servers) > 0 ~}
            nameservers:
              addresses: ${jsonencode(t.dns_servers)}
%{ endif ~}
%{ endfor ~}
%{ if length(flatten([for t in trunks : t.vlans])) > 0 ~}
        vlans:
%{ for idx, t in trunks ~}
%{ for vid in t.vlans ~}
          trunk${idx}.${vid}:
            id: ${vid}
            link: 00-trunk${idx}
            dhcp4: false
            dhcp6: false
%{ endfor ~}
%{ endfor ~}
%{ endif ~}
runcmd:
  - netplan apply
