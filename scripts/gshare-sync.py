#!/usr/bin/env python3
"""Recent-file selector for Waydroid gshare (NAS -> Google Photos).

Scans a NAS photo tree (NFS ro mount) for media files modified within
WINDOW_DAYS, bind-mounts each one into the Waydroid Android storage
`/storage/emulated/0/DCIM/gshare` (a real directory inside the Android data
partition) and triggers a MediaStore scan per file. Expired entries are
unmounted, removed and rescanned.

Why bind mounts instead of symlinks?
    Android's Media FUSE storage hides symlinked files, so they never reach
    MediaStore and Google Photos. Per-file bind mounts ARE indexed and show up
    in the camera roll (verified 2026-12-19 on Waydroid 1.6.3 / Android 13).

Why an mtime scan instead of inotify?
    The NAS is mounted over NFS, where inotify events do not propagate. A short
    periodic scan of recently-modified directories is simple and recovers from
    missed events, at the cost of a small NFS lookup burst and possibly waking
    sleeping HDDs (tune max_age_days and the timer interval).

Configuration (/etc/gshare-sync.conf, JSON; optional — missing file or invalid
values fall back to the defaults below; the viewer's Sync tab edits the same
file via GET/POST /api/sync/*):
    interval_min      timer interval in minutes (5/15/30/60; applied by the viewer)
    max_age_days      include files modified within N days (default: 3)
    include_video     include video extensions (default: true)
    exclude_exts      extensions to skip, e.g. [".mp4"] (default: [])
    src_root          NAS photo root (default: /mnt/nas-gshare)
    max_depth         directory depth limit under the root (default: 6)
Run with --dry-run to only print what would change.
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import time

# Optional overrides written by the viewer Sync tab (GET/POST /api/sync/*).
# Missing file or invalid values fall back to the built-in defaults below.
CONF = os.environ.get("GSHARE_SYNC_CONF", "/etc/gshare-sync.conf")
SRC_ROOT = "/mnt/nas-gshare"
EXCLUDE_TOP = {"@eaDir"}
DST_DIR = "/root/.local/share/waydroid/data/media/0/DCIM/gshare"
STATE = "/var/lib/gshare-sync/state.json"
ADB_SERIAL = "192.168.240.112:5555"
WINDOW_DAYS = 3
DIR_MTIME_DAYS = 4
MAX_DEPTH = 6
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".gif"}
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".3gp", ".m4v"}
MEDIA_EXT = IMAGE_EXT | VIDEO_EXT
DRY = "--dry-run" in sys.argv


def load_conf(path=None):
    """Read the JSON config; empty dict when absent/unreadable (backward compatible)."""
    try:
        with open(path or CONF, "r", encoding="utf-8") as fh:
            conf = json.load(fh)
        return conf if isinstance(conf, dict) else {}
    except (OSError, ValueError):
        return {}


def apply_conf(conf):
    """Apply validated config values over the defaults; anything invalid is ignored."""
    global SRC_ROOT, WINDOW_DAYS, DIR_MTIME_DAYS, MAX_DEPTH, MEDIA_EXT
    SRC_ROOT, WINDOW_DAYS, DIR_MTIME_DAYS, MAX_DEPTH = "/mnt/nas-gshare", 3, 4, 6
    if not isinstance(conf, dict):
        conf = {}
    v = conf.get("src_root")
    if isinstance(v, str) and v.startswith("/") and os.path.isdir(v):
        SRC_ROOT = v
    v = conf.get("max_age_days")
    if isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 90:
        WINDOW_DAYS = v
        DIR_MTIME_DAYS = v + 1
    v = conf.get("max_depth")
    if isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 12:
        MAX_DEPTH = v
    inc_video = conf.get("include_video", True)
    exts = set(IMAGE_EXT)
    if inc_video is not False:
        exts |= VIDEO_EXT
    ex = conf.get("exclude_exts")
    if isinstance(ex, list):
        for e in ex:
            if isinstance(e, str) and re.fullmatch(r"\.[a-z0-9]{1,8}", e.strip().lower()):
                exts.discard(e.strip().lower())
    MEDIA_EXT = exts
    # interval_min is a timer setting handled by the viewer (systemd override).


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def run(cmd, timeout=30):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def scan_recent():
    """Dirs (depth<=MAX_DEPTH) modified recently -> media files in window."""
    cutoff_dir = time.time() - DIR_MTIME_DAYS * 86400
    cutoff_file = time.time() - WINDOW_DAYS * 86400
    found = {}
    for top in sorted(os.listdir(SRC_ROOT)):
        if top in EXCLUDE_TOP or top.startswith(("@", ".", "#")):
            continue
        top_path = os.path.join(SRC_ROOT, top)
        if not os.path.isdir(top_path):
            continue
        for dirpath, dirnames, filenames in os.walk(top_path):
            depth = dirpath[len(SRC_ROOT):].count(os.sep)
            dirnames[:] = [d for d in dirnames
                           if not d.startswith(("@", ".", "#"))]
            if depth >= MAX_DEPTH:
                dirnames[:] = []
            try:
                if os.stat(dirpath).st_mtime < cutoff_dir:
                    continue
            except OSError:
                continue
            for name in filenames:
                if os.path.splitext(name)[1].lower() not in MEDIA_EXT:
                    continue
                path = os.path.join(dirpath, name)
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                if st.st_mtime >= cutoff_file and st.st_size > 0:
                    found[path] = st.st_mtime
    return found


def placeholder_name(src, taken):
    base = os.path.basename(src)
    if base not in taken or taken[base] == src:
        return base
    stem, ext = os.path.splitext(base)
    return f"{stem}-{hashlib.sha1(src.encode()).hexdigest()[:8]}{ext}"


def is_mounted(path):
    with open("/proc/mounts") as f:
        return any(line.split()[1] == path for line in f)


def scan_broadcast(name):
    uri = f"file:///storage/emulated/0/DCIM/gshare/{name}"
    run(["adb", "-s", ADB_SERIAL, "shell", "am", "broadcast",
         "-a", "android.intent.action.MEDIA_SCANNER_SCAN_FILE",
         "-d", uri], timeout=20)


def main():
    apply_conf(load_conf())
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    os.makedirs(DST_DIR, exist_ok=True)
    if not os.path.ismount(SRC_ROOT):
        log("NFS not mounted, abort (keeping existing mounts)")
        return 1
    try:
        with open(STATE) as f:
            state = json.load(f)  # placeholder name -> source path
    except (OSError, ValueError):
        state = {}

    t0 = time.time()
    recent = scan_recent()
    log(f"scan: {len(recent)} recent files in {time.time()-t0:.1f}s")

    taken = dict(state)
    desired = {}
    for src in sorted(recent):
        desired[placeholder_name(src, taken)] = src
        taken = {**taken, **desired}

    added = removed = 0
    for name, src in desired.items():
        dst = os.path.join(DST_DIR, name)
        if state.get(name) == src and is_mounted(dst):
            continue
        log("add", name, "<-", src)
        if not DRY:
            if is_mounted(dst):
                run(["umount", dst])
            open(dst, "a").close()
            r = run(["mount", "--bind", src, dst])
            if r.returncode != 0:
                log("mount failed", name, r.stderr.strip())
                continue
            scan_broadcast(name)
        added += 1

    for name, src in list(state.items()):
        if name in desired:
            continue
        dst = os.path.join(DST_DIR, name)
        log("remove", name)
        if not DRY:
            if is_mounted(dst):
                run(["umount", dst])
            try:
                os.unlink(dst)
            except OSError:
                pass
            scan_broadcast(name)
        removed += 1

    if not DRY:
        with open(STATE, "w") as f:
            json.dump(desired, f, ensure_ascii=False, indent=1)
    log(f"done: +{added} -{removed}, active {len(desired)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
