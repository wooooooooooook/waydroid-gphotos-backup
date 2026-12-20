#!/bin/bash
# Disable unneeded Android packages inside Waydroid (user 0) to save RAM/CPU.
#
# Developed against Waydroid 1.6.3 (LineageOS 20 / Android 13 GAPPS, arm64 and
# x86_64). Only packages in the list below are touched; anything not installed
# is simply skipped. Google Photos, GMS, GSF, the Magisk manager, SystemUI,
# launcher, Settings, WebView and MediaProvider are kept enabled, and the list
# is verified afterwards.
#
# Usage:
#   sudo ./debloat-apps.sh              # disable the default list
#   sudo ./debloat-apps.sh --dry-run    # only show what is installed / would change
#   sudo ./debloat-apps.sh --with-play-store
#                                       # also disable Play Store (com.android.vending)
#                                       # do this only AFTER Google login + Backup ON
#   sudo ./debloat-apps.sh --restore    # re-enable packages disabled by this list
#
# `pm disable-user --user 0` is reversible with `pm enable`; no APK is deleted.
set -uo pipefail

WAYDROID="waydroid"
SUDO=""
[ "$(id -u)" -ne 0 ] && SUDO="sudo"

# Kept enabled on purpose (never in the disable list below):
#   com.google.android.apps.photos  com.google.android.gms  com.google.android.gsf
#   io.github.jordan231111.magisk   com.android.systemui     launcher / settings
#   com.android.webview / com.google.android.webview         com.android.providers.media
KEEP_PKGS="com.google.android.apps.photos com.google.android.gms com.google.android.gsf"

DISABLE_PKGS="
com.android.bips
com.android.bookmarkprovider
com.android.calculator2
com.android.deskclock
com.android.dreams.basic
com.android.dreams.phototable
com.android.egg
com.android.emergency
com.android.gallery3d
com.android.htmlviewer
com.android.mms.service
com.android.nfc
com.android.printspooler
com.android.providers.blockednumber
com.android.providers.calendar
com.android.providers.contacts
com.android.providers.userdictionary
com.android.simappdialog
com.android.smspush
com.android.soundpicker
com.android.wallpaper
com.android.wallpaper.livepicker
com.android.wallpaperbackup
com.google.android.apps.googlecamera.fishfood
com.google.android.apps.messaging
com.google.android.apps.restore
com.google.android.contacts
com.google.android.contactkeys
com.google.android.feedback
com.google.android.gms.location.history
com.google.android.gms.supervision
com.google.android.googlequicksearchbox
com.google.android.ims
com.google.android.printservice.recommendation
com.google.android.projection.gearhead
com.google.android.syncadapters.calendar
com.google.android.tts
com.google.ar.core
com.stevesoltys.seedvault
org.calyxos.backup.contacts
org.lineageos.aperture
org.lineageos.backgrounds
org.lineageos.eleven
org.lineageos.etar
org.lineageos.jelly
org.lineageos.recorder
org.lineageos.waydroidupdater
"

DRY=0
RESTORE=0
WITH_PLAY_STORE=0
for a in "$@"; do
  case "$a" in
    --dry-run) DRY=1 ;;
    --restore) RESTORE=1 ;;
    --with-play-store) WITH_PLAY_STORE=1 ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) echo "unknown option: $a" >&2; exit 2 ;;
  esac
done

[ "$WITH_PLAY_STORE" = 1 ] && DISABLE_PKGS="$DISABLE_PKGS
com.android.vending"

echo "== installed packages =="
INSTALLED=$($SUDO $WAYDROID shell -- pm list packages 2>/dev/null | tr -d '\r' | sed 's/^package://' | sort)
if [ -z "$INSTALLED" ]; then
  echo "cannot list packages - is Waydroid running? (waydroid status)" >&2
  exit 1
fi

is_installed() { echo "$INSTALLED" | grep -qx "$1"; }

if [ "$DRY" = 1 ]; then
  echo "== would $( [ "$RESTORE" = 1 ] && echo enable || echo disable ) =="
  for p in $DISABLE_PKGS; do
    if is_installed "$p"; then
      echo "  $p"
    fi
  done
  exit 0
fi

for p in $DISABLE_PKGS; do
  if ! is_installed "$p"; then
    continue
  fi
  if [ "$RESTORE" = 1 ]; then
    echo "enable  $p"
    timeout 20 $SUDO $WAYDROID shell -- pm enable "$p" >/dev/null 2>&1 || true
  else
    echo "disable $p"
    timeout 20 $SUDO $WAYDROID shell -- pm disable-user --user 0 "$p" >/dev/null 2>&1 || true
  fi
done

echo
echo "== currently disabled =="
$SUDO $WAYDROID shell -- pm list packages -d 2>/dev/null | tr -d '\r' | sed 's/^package://' | sort

echo
echo "== must stay enabled =="
for k in $KEEP_PKGS; do
  if is_installed "$k"; then
    if $SUDO $WAYDROID shell -- pm list packages -e 2>/dev/null | tr -d '\r' | grep -qx "package:$k"; then
      echo "  ok  $k"
    else
      echo "  WARN disabled: $k"
    fi
  fi
done
