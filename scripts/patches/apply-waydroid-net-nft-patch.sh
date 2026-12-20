#!/bin/bash
# Force Waydroid's network setup script (waydroid-net.sh) to use nftables.
#
# Waydroid 1.6.3 ships LXC_USE_NFT="false", so waydroid-net.sh drives
# iptables-legacy. On kernels without the legacy ip_tables module (e.g. the
# Raspberry Pi Debian 13 kernel in this repo) that fails with
# "Module ip_tables not found" and the container leaves without NAT/forward
# rules. Setting LXC_USE_NFT="true" makes it use the nftables backend that is
# already present (and that Docker also uses).
#
# Idempotent. Keeps the first backup as <file>.orig.
set -euo pipefail

F=/usr/lib/waydroid/data/scripts/waydroid-net.sh
SUDO=""
[ "$(id -u)" -ne 0 ] && SUDO="sudo"

if [ ! -f "$F" ]; then
  echo "not found: $F (is Waydroid installed?)" >&2
  exit 1
fi
if [ ! -f "$F.orig" ]; then
  $SUDO cp -a "$F" "$F.orig"
  echo "backup: $F.orig"
fi

if grep -q '^LXC_USE_NFT="true"' "$F"; then
  echo "already patched"
else
  $SUDO sed -i 's/^LXC_USE_NFT="false"/LXC_USE_NFT="true"/' "$F"
  echo "patched"
fi

echo "== verify =="
grep -n '^LXC_USE_NFT' "$F"
echo
echo "Restart Waydroid after this: systemctl restart waydroid-container waydroid-session"
