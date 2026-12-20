#!/bin/sh
set -e
# Ensure waydroid0 (192.168.240.0/24) has NAT masquerade + forward rules under nftables.
if nft list chain ip lxc postrouting >/dev/null 2>&1; then
  nft list chain ip lxc postrouting | grep -q "192.168.240.0/24" ||     nft add rule ip lxc postrouting ip saddr 192.168.240.0/24 ip daddr != 192.168.240.0/24 counter masquerade
fi
if nft list chain inet lxc input >/dev/null 2>&1; then
  nft list chain inet lxc input | grep -q "waydroid0" || {
    nft add rule inet lxc input iifname "waydroid0" udp dport { 53, 67 } accept
    nft add rule inet lxc input iifname "waydroid0" tcp dport { 53, 67 } accept
  }
fi
if nft list chain inet lxc forward >/dev/null 2>&1; then
  nft list chain inet lxc forward | grep -q "waydroid0" || {
    nft add rule inet lxc forward iifname "waydroid0" accept
    nft add rule inet lxc forward oifname "waydroid0" accept
  }
fi
