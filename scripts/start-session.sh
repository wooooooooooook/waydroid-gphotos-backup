#!/bin/bash
# Headless Waydroid session: weston (headless, 720x1280) + pipewire + dbus,
# then `waydroid session start` in the foreground for waydroid-session.service.
export XDG_RUNTIME_DIR=/run/user/0
export WAYLAND_DISPLAY=wayland-1
mkdir -p /run/user/0; chmod 700 /run/user/0
if [ ! -S /run/user/0/bus ]; then
  dbus-daemon --session --address=unix:path=/run/user/0/bus --fork
fi
export DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/0/bus
pgrep -x weston >/dev/null || weston --backend=headless-backend.so --socket=wayland-1 --idle-time=0 --width=720 --height=1280 > /root/weston.log 2>&1 &
pgrep -x pipewire >/dev/null || pipewire > /root/pipewire.log 2>&1 &
sleep 1
pgrep -x wireplumber >/dev/null || wireplumber > /root/wireplumber.log 2>&1 &
pgrep -x pipewire-pulse >/dev/null || pipewire-pulse > /root/pipewire-pulse.log 2>&1 &
sleep 2
exec waydroid session start
