#!/bin/bash
# Make `suspend_action = none` in /var/lib/waydroid/waydroid.cfg really mean
# "do nothing when Android requests suspend".
#
# Problem: Waydroid 1.6.3 (hardware_manager.py) only special-cases
# suspend_action == "stop"; every other value (including "none") executes
# `container_manager.freeze` (lxc-freeze). A frozen container stops answering
# adb, so the web viewer can no longer wake the screen and background sync
# stalls.
#
# Effect after patch:
#   stop   -> stop the session
#   freeze -> lxc-freeze the container
#   none   -> keep the container running (no-op)
#
# Idempotent. Keeps the first backup as <file>.orig.
set -euo pipefail

F=/usr/lib/waydroid/tools/services/hardware_manager.py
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

$SUDO python3 - "$F" <<'PY'
import os
import sys

p = sys.argv[1]
s = open(p).read()
old = '''    def suspend():
        cfg = tools.config.load(args)
        if cfg["waydroid"]["suspend_action"] == "stop":
            tools.actions.session_manager.stop(args)
        else:
            tools.actions.container_manager.freeze(args)
'''
new = '''    def suspend():
        cfg = tools.config.load(args)
        action = cfg["waydroid"]["suspend_action"]
        if action == "stop":
            tools.actions.session_manager.stop(args)
        elif action == "freeze":
            tools.actions.container_manager.freeze(args)
        # action == "none": keep the container running
'''
if new in s:
    print("already patched")
    sys.exit(0)
if old not in s:
    print("pattern not found - this Waydroid version may differ; inspect %s" % p, file=sys.stderr)
    sys.exit(2)
tmp = p + ".new"
open(tmp, "w").write(s.replace(old, new))
os.replace(tmp, p)
print("patched")
PY

$SUDO chown root:root "$F"
$SUDO chmod 644 "$F"
echo "== verify =="
grep -n -A9 'def suspend' "$F" | head -12
echo
echo "Now ensure /var/lib/waydroid/waydroid.cfg has: suspend_action = none"
echo "  grep suspend_action /var/lib/waydroid/waydroid.cfg"
echo "then restart: systemctl restart waydroid-session.service"
