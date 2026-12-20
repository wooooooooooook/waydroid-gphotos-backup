#!/usr/bin/env python3
"""redroid-viewer — live H.264 screen streaming + remote control for redroid / Waydroid.

Pipeline: scrcpy-server (v5.1, pushes once to /data/local/tmp) -> adb forward ->
raw H.264 access units -> WebSocket -> browser WebCodecs VideoDecoder -> canvas.
Input goes back over the scrcpy control socket (touch / key / text / clipboard),
so taps, drags and long presses are real touch injections (no `input` round trip).

Binds only to BIND_ADDRS (default 127.0.0.1).

HTTP:
  GET  /                    UI (index.html)
  GET  /ws                  WebSocket: binary H.264 frames + JSON control
  GET  /api/status          JSON status (fps, size, clients, session, https_url)
  GET  /api/tap             x,y (device px)
  GET  /api/swipe           x1,y1,x2,y2,duration
  GET  /api/key             name=back|home|recents|...
  GET  /api/text            text=...
  GET  /api/quality         max_size=1080|1620|2400 (restarts encoder session)
  GET  /api/reset           force a fresh keyframe
  GET  /frame.png           one PNG snapshot (adb screencap, on demand)
  GET  /mjpeg?w=540         legacy MJPEG fallback (screencap pump, Pillow)

Sync tab API (gshare-sync + Google Photos; NEVER wakes the device):
  GET  /api/sync/status     timer/service state, next run, journal, mounts, config
  GET  /api/sync/photos     Photos process/db/WAL, mWakefulness, temp, load, RAM, eth0
  POST /api/sync/config     save /etc/gshare-sync.conf (+ timer interval override)
  POST /api/sync/toggle     {"enabled": true|false} gshare-sync.timer enable/disable
  POST /api/sync/run        start gshare-sync.service once now
  POST /api/sync/photos/restart  force-stop Google Photos, relaunch HomeActivity

Screen power (Waydroid): opening / or connecting /mjpeg or sending viewer input
(/ws or RPC tap/swipe/key/text/app) wakes an Asleep screen with keyevent 224.
When the last /mjpeg stream ends and AUTO_SLEEP_SECONDS (default 120) pass with
no new stream or input, an Awake screen is put to sleep with keyevent 223.
Health/internal queries (/api/status, /api/ping, /api/rpc/status|ui|screenshot,
/frame.png) never wake the device.

Agent RPC (Tailnet/localhost only, Android control actions — no shell):
  GET  /api/rpc/ui          uiautomator XML dump -> {ok, xml, width, height, focus, ms}
  POST /api/rpc/tap         {x, y}
  POST /api/rpc/longpress   {x, y, duration_ms}
  POST /api/rpc/swipe       {x1, y1, x2, y2, duration_ms}
  POST /api/rpc/text        {text}  (Korean via clipboard + PASTE)
  POST /api/rpc/key         {key}   (back|home|recents|enter|delete|... or keycode)
  POST /api/rpc/app         {package}
  GET  /api/rpc/screenshot  PNG (add ?json=1 for base64 JSON)
  POST /rpc                 {method, params} generic JSON-RPC (same methods)
"""
import base64
import hashlib
import http.client
import io
import json
import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time
import traceback
from html import escape as html_escape
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from urllib.parse import urlparse, parse_qs

ADB = os.environ.get("ADB_BIN", "adb")
SERIAL = os.environ.get("ADB_SERIAL", "127.0.0.1:5555")
BIND_ADDRS = [a.strip() for a in os.environ.get("BIND_ADDRS", "127.0.0.1").split(",") if a.strip()]
PORT = int(os.environ.get("PORT", "8088"))
HTTPS_URL = os.environ.get("HTTPS_URL", "")
HTTP_URL = os.environ.get("HTTP_URL", "http://127.0.0.1:%s/" % PORT)
# Per-device identity shown in the browser tab <title> and the page header.
# Both viewer containers share one image; these env vars tell them apart.
DEVICE_LABEL = os.environ.get("DEVICE_LABEL", "waydroid")
VIEWER_UNIT = os.environ.get("VIEWER_UNIT", "1")
VIEWER_TITLE = os.environ.get("VIEWER_TITLE") or ("Redroid Viewer — " + DEVICE_LABEL)
VIEWER_ACCENT = os.environ.get("VIEWER_ACCENT", "#4da3ff")
if not re.match(r"^#[0-9a-fA-F]{3,8}$", VIEWER_ACCENT):
    VIEWER_ACCENT = "#4da3ff"
VIDEO_STREAM = os.environ.get("VIDEO_STREAM", "1").lower() not in ("0", "false", "no", "off")  # waydroid: disable failing H.264 scrcpy session
MAX_SIZE = int(os.environ.get("MAX_SIZE", "1080"))          # long edge of the video stream
MAX_FPS = int(os.environ.get("MAX_FPS", "30"))
BITRATE = int(os.environ.get("VIDEO_BITRATE", "8000000"))
VIDEO_ENCODER = os.environ.get("VIDEO_ENCODER", "")
LEVELS = [int(v) for v in os.environ.get("LEVELS", "1080,1620,2400").split(",") if v.strip()]
# MJPEG fallback pump: target interval between raw screencap frames (s) and JPEG quality
MJPEG_INTERVAL = float(os.environ.get("MJPEG_INTERVAL", "0.20"))
MJPEG_QUALITY = int(os.environ.get("MJPEG_QUALITY", "72"))
# Screen power: auto wake on viewer activity, auto sleep after idle (see PowerManager)
AUTO_SLEEP_SECONDS = float(os.environ.get("AUTO_SLEEP_SECONDS", "120") or 0)  # 0 disables auto sleep
AUTO_WAKE = os.environ.get("AUTO_WAKE", "1").lower() not in ("0", "false", "no", "off")
AUTO_WAKE_CACHE_SECONDS = float(os.environ.get("AUTO_WAKE_CACHE_SECONDS", "5"))
AUTO_WAKE_COOLDOWN_SECONDS = float(os.environ.get("AUTO_WAKE_COOLDOWN_SECONDS", "5"))
WAKE_KEYCODE = int(os.environ.get("WAKE_KEYCODE", "224"))    # KEYCODE_WAKEUP
SLEEP_KEYCODE = int(os.environ.get("SLEEP_KEYCODE", "223"))  # KEYCODE_SLEEP (fallback: 26 toggle)
JAR_LOCAL = os.environ.get("SCRCPY_SERVER", "/app/scrcpy-server-v5.1")
JAR_REMOTE = "/data/local/tmp/scrcpy-server-v5.1.jar"
SCRCPY_VERSION = "5.1"
# ---- fast UI dump: resident uiautomator2 server (u2.apk on app_process) ----
# GET /api/rpc/ui calls the on-device JSON-RPC server (warm UiAutomation, tens of ms)
# via an adb forward on 127.0.0.1.UI_DAEMON_FWD_PORT, and falls back to
# `uiautomator dump --compressed` (fresh temp file per attempt) if the server is
# down / slow. UI_DAEMON_FWD_PORT defaults to 19008 for PORT=8088 and 19009 for 8089.
UI_DAEMON = os.environ.get("UI_DAEMON", "1").lower() not in ("0", "false", "no", "off")
UI_APK = os.environ.get("UI_APK", "/data/local/tmp/u2.apk")
UI_APK_LOCAL = os.environ.get("UI_APK_LOCAL", "/app/u2.apk")
UI_DAEMON_DEV_PORT = int(os.environ.get("UI_DAEMON_DEV_PORT", "9008"))
UI_DAEMON_FWD_PORT = int(os.environ.get("UI_DAEMON_FWD_PORT") or (19000 + PORT - 8080))
UI_DAEMON_CLASS = os.environ.get("UI_DAEMON_CLASS", "com.github.uiautomator2.Console")
UI_DAEMON_TIMEOUT = float(os.environ.get("UI_DAEMON_TIMEOUT", "8.0"))
UI_FALLBACK_TIMEOUT = float(os.environ.get("UI_FALLBACK_TIMEOUT", "25"))
UI_FALLBACK_RETRIES = int(os.environ.get("UI_FALLBACK_RETRIES", "2"))
HERE = os.path.dirname(os.path.abspath(__file__))
INDEX = os.path.join(HERE, "index.html")


def render_index():
    """Read index.html and fill per-device placeholders (title, header badge, URLs)."""
    with open(INDEX, "r", encoding="utf-8") as fh:
        html = fh.read()
    for token, value in (("__VIEWER_TITLE__", html_escape(VIEWER_TITLE)),
                         ("__VIEWER_UNIT__", html_escape(VIEWER_UNIT)),
                         ("__DEVICE_LABEL__", html_escape(DEVICE_LABEL)),
                         ("__VIEWER_ACCENT__", VIEWER_ACCENT),
                         ("__HTTP_URL__", html_escape(HTTP_URL)),
                         ("__HTTPS_URL__", html_escape(HTTPS_URL))):
        html = html.replace(token, value)
    return html.encode("utf-8")

ENV = dict(os.environ)
ENV.setdefault("HOME", "/root")
ENV.setdefault("ADB_VENDOR_KEYS", "/root/.android")

try:
    from PIL import Image
    HAVE_PIL = True
except Exception:  # pragma: no cover
    Image = None
    HAVE_PIL = False

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

# scrcpy control message types (v5.1, app/src/control_msg.h)
C_KEYCODE, C_TEXT, C_TOUCH, C_SCROLL = 0, 1, 2, 3
C_BACK_OR_SCREEN_ON, C_SET_CLIPBOARD, C_SET_DISPLAY_POWER, C_ROTATE = 4, 9, 10, 11
C_RESET_VIDEO = 17

A_DOWN, A_UP, A_MOVE, A_CANCEL = 0, 1, 2, 3

KEYMAP = {
    "back": 4, "home": 3, "recents": 187, "power": 26, "enter": 66, "delete": 67,
    "tab": 61, "escape": 111, "volume_up": 24, "volume_down": 25, "wake": 224,
    "menu": 82, "search": 84, "paste": 279, "app_switch": 187, "dpad_up": 19,
    "dpad_down": 20, "dpad_left": 21, "dpad_right": 22, "dpad_center": 23,
    "recent": 187, "del": 67, "backspace": 67, "return": 66, "return_key": 66,
    "volumeup": 24, "volumedown": 25, "sleep": 223,
}
KEY_ALIASES = {"recent": "recents", "recent_apps": "recents", "app_switch": "recents",
               "del": "delete", "backspace": "delete", "return": "enter", "ok": "enter"}
RPC_METHODS = ["ui", "tap", "longpress", "swipe", "text", "key", "app", "screenshot", "status"]
PKG_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$")


_LOGLOCK = threading.Lock()


def log(*a):
    with _LOGLOCK:
        print(time.strftime("%H:%M:%S"), *a, flush=True)


# ---------------------------------------------------------------- adb helpers
def adb(args, timeout=25, binary=False):
    try:
        p = subprocess.run([ADB, "-s", SERIAL] + list(args), capture_output=True,
                           timeout=timeout, env=ENV)
    except subprocess.TimeoutExpired:
        return 124, (b"" if binary else ""), "timeout"
    out = p.stdout if binary else p.stdout.decode("utf-8", "replace")
    err = p.stderr.decode("utf-8", "replace")
    return p.returncode, out, err


def adb_shell(cmd, timeout=25):
    return adb(["shell", cmd], timeout=timeout)


def adb_state():
    rc, out, _ = adb(["get-state"], timeout=8)
    return out.strip() if rc == 0 else ""


def adb_connect():
    if adb_state() == "device":
        return True
    adb(["connect", SERIAL], timeout=10)
    return adb_state() == "device"


def device_size():
    rc, out, _ = adb_shell("wm size", timeout=10)
    m = re.search(r"Override size:\s*(\d+)x(\d+)", out or "")
    if m:
        return int(m.group(1)), int(m.group(2))
    m = re.search(r"Physical size:\s*(\d+)x(\d+)", out or "")
    if m:
        return int(m.group(1)), int(m.group(2))
    return 1080, 2400


# ---------------------------------------------------------------- screen power (auto wake / auto sleep)
class PowerManager:
    """Waydroid screen power via adb: `dumpsys power` (mWakefulness) + `input keyevent`.

    wake()  : only sends KEYCODE_WAKEUP (224) when the device reports Asleep.
    sleep() : only sends KEYCODE_SLEEP (223) when the device reports Awake; if 223
              has no effect after a verified Awake check, falls back to the
              KEYCODE_POWER toggle (26).
    A short state cache + cooldown keeps bursts of viewer input from spawning adb
    on every event.  Health/internal queries never call note_activity().
    """

    def __init__(self):
        self.lock = threading.RLock()
        self.state = ""                  # last known mWakefulness (Awake / Asleep / ...)
        self.state_at = 0.0
        self.last_wake_at = 0.0
        self.last_sleep_at = 0.0
        self.last_activity = time.time()
        self.last_reason = ""
        self.wake_count = 0
        self.sleep_count = 0
        self.last_error = ""

    def _query_locked(self):
        rc, out, err = adb_shell("dumpsys power 2>/dev/null | grep -m1 mWakefulness=", timeout=10)
        m = re.search(r"mWakefulness=(\w+)", out or "")
        if m:
            self.state = m.group(1)
            self.state_at = time.time()
            self.last_error = ""
            return self.state
        self.last_error = (err or "dumpsys power rc=%s" % rc).strip()[:160]
        return ""

    def wakefulness(self, max_age=0.0):
        """Return cached mWakefulness when fresh enough (max_age seconds), else query."""
        with self.lock:
            if self.state and max_age > 0 and time.time() - self.state_at < max_age:
                return self.state
            return self._query_locked()

    def note_activity(self, reason, wake=True):
        """Record viewer activity (page / mjpeg / viewer input); wake if Asleep."""
        with self.lock:
            self.last_activity = time.time()
        if wake:
            return self.wake(reason)
        return False

    def wake(self, reason="activity"):
        if not AUTO_WAKE:
            return False
        with self.lock:
            now = time.time()
            # Fresh Awake state, or a wake key was just sent: skip the adb round trip.
            if self.state == "Awake" and now - self.state_at < AUTO_WAKE_CACHE_SECONDS:
                return False
            if now - self.last_wake_at < AUTO_WAKE_COOLDOWN_SECONDS:
                return False
            if self._query_locked() == "Awake":
                return False
            if not self.state:
                return False             # adb/power state unavailable: do not guess
            rc, out, err = adb_shell("input keyevent %d" % WAKE_KEYCODE, timeout=10)
            self.last_wake_at = time.time()
            if rc == 0:
                time.sleep(0.3)
                st = self._query_locked()
                if st == "Awake":
                    self.last_reason = "wake:" + reason
                    self.wake_count += 1
                    log("auto-wake: keyevent %d (%s) -> Awake" % (WAKE_KEYCODE, reason))
                    return True
                err = "state after keyevent %d: %s" % (WAKE_KEYCODE, st or "?")
            self.last_error = (err or "keyevent %d rc=%s" % (WAKE_KEYCODE, rc)).strip()[:160]
            log("auto-wake failed (%s): %s" % (reason, self.last_error))
            return False

    def sleep(self, reason="idle"):
        with self.lock:
            if self._query_locked() != "Awake":
                return False
            rc, out, err = adb_shell("input keyevent %d" % SLEEP_KEYCODE, timeout=10)
            sent = SLEEP_KEYCODE
            st = self.state
            if rc == 0:
                # Confirm Asleep; 223 can take a moment, and 26 is a toggle, so only
                # use 26 after 223 is confirmed to have had no effect while Awake.
                for _ in range(4):
                    time.sleep(0.3)
                    st = self._query_locked()
                    if st == "Asleep":
                        break
                if st == "Awake":
                    log("auto-sleep: keyevent %d had no effect, trying keyevent 26" % SLEEP_KEYCODE)
                    rc, out, err = adb_shell("input keyevent 26", timeout=10)
                    sent = 26
                    if rc == 0:
                        time.sleep(0.5)
                        st = self._query_locked()
            if rc == 0 and st == "Asleep":
                self.last_sleep_at = time.time()
                self.last_reason = "sleep:" + reason
                self.sleep_count += 1
                log("auto-sleep: keyevent %d (%s) -> Asleep" % (sent, reason))
                return True
            self.last_error = (err or "sleep failed (state=%s)" % (st or "?" )).strip()[:160]
            log("auto-sleep failed (%s): %s" % (reason, self.last_error))
            return False

    def snapshot(self):
        with self.lock:
            now = time.time()
            return {
                "wakefulness": self.state or None,
                "state_age": round(now - self.state_at, 1) if self.state_at else None,
                "auto_sleep_seconds": AUTO_SLEEP_SECONDS,
                "auto_wake": AUTO_WAKE,
                "streams": LEGACY.stream_count(),
                "idle_seconds": round(now - self.last_activity, 1),
                "wake_count": self.wake_count,
                "sleep_count": self.sleep_count,
                "last_reason": self.last_reason,
                "error": self.last_error,
            }


POWER = PowerManager()


def power_idle_loop():
    """Sleep the screen once no /mjpeg viewer stream has been active for AUTO_SLEEP_SECONDS."""
    while True:
        try:
            if AUTO_SLEEP_SECONDS > 0 and LEGACY.stream_count() == 0:
                with POWER.lock:
                    idle = time.time() - POWER.last_activity
                if idle >= AUTO_SLEEP_SECONDS:
                    # While Asleep, trust the cached state for 30s instead of polling adb.
                    st = POWER.wakefulness(max_age=30.0 if POWER.state == "Asleep" else 0.0)
                    if st == "Awake":
                        POWER.sleep("idle %.0fs" % idle)
        except Exception as e:
            log("power idle loop error:", e)
        time.sleep(2.0)


# ---------------------------------------------------------------- websocket bits
def ws_accept(key):
    return base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()


def ws_frame(opcode, data):
    n = len(data)
    if n < 126:
        head = struct.pack("!BB", 0x80 | opcode, n)
    elif n < 65536:
        head = struct.pack("!BBH", 0x80 | opcode, 126, n)
    else:
        head = struct.pack("!BBQ", 0x80 | opcode, 127, n)
    return head + data


def ws_read(sock):
    """Read one client frame -> (opcode, payload). Raises on close/error."""

    def readn(n):
        buf = b""
        while len(buf) < n:
            d = sock.recv(n - len(buf))
            if not d:
                raise EOFError
            buf += d
        return buf

    h = readn(2)
    opcode = h[0] & 0x0F
    masked = h[1] & 0x80
    n = h[1] & 0x7F
    if n == 126:
        n = struct.unpack("!H", readn(2))[0]
    elif n == 127:
        n = struct.unpack("!Q", readn(8))[0]
    mask = readn(4) if masked else None
    data = readn(n) if n else b""
    if mask:
        data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
    return opcode, data


# ---------------------------------------------------------------- h264 helpers
def avc_codec_string(config):
    """SPS profile/compat/level -> 'avc1.42E01E' (fallback when parsing fails)."""
    try:
        i = config.find(b"\x00\x00\x00\x01\x67")
        if i < 0:
            i = config.find(b"\x00\x00\x01\x67")
            i = i - 1 if i >= 0 else -1
        if i >= 0:
            sps = config[i + 5:i + 8]
            if len(sps) == 3:
                return "avc1.%02X%02X%02X" % (sps[0], sps[1], sps[2])
    except Exception:
        pass
    return "avc1.42E01E"


# ---------------------------------------------------------------- stream
class Client:
    seq = 0

    def __init__(self, rfile, wfile, sock, addr):
        Client.seq += 1
        self.id = Client.seq
        self.rfile = rfile
        self.wfile = wfile
        self.sock = sock
        self.addr = addr
        self.wlock = threading.Lock()
        self.q = []                      # pending outbound messages
        self.cv = threading.Condition()
        self.alive = True
        self.dropped = 0
        self.sent = 0
        self.last_send = time.time()
        self.gesture = None          # touch gesture state for the adb input fallback

    def send(self, data):
        with self.wlock:
            self.wfile.write(data)
            self.wfile.flush()

    def offer(self, msg, limit=48):
        with self.cv:
            if not self.alive:
                return
            if len(self.q) >= limit:      # keep latency low on slow clients
                self.q.pop(0)
                self.dropped += 1
            self.q.append(msg)
            self.cv.notify()

    def close(self):
        with self.cv:
            self.alive = False
            self.cv.notify()
        try:
            self.sock.close()
        except OSError:
            pass


class FrameReader:
    """Minimal RFC6455 client-frame reader over the handler's buffered rfile."""

    def __init__(self, rfile):
        self.f = rfile

    def read(self):
        h = self.f.read(2)
        if not h or len(h) < 2:
            raise EOFError
        opcode = h[0] & 0x0F
        masked = h[1] & 0x80
        n = h[1] & 0x7F
        if n == 126:
            n = struct.unpack("!H", self.f.read(2))[0]
        elif n == 127:
            n = struct.unpack("!Q", self.f.read(8))[0]
        mask = self.f.read(4) if masked else None
        data = self.f.read(n) if n else b""
        if mask and data:
            data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        return opcode, data


class Stream:
    def __init__(self):
        self.lock = threading.RLock()
        self.clients = {}
        self.cv = threading.Condition()
        self.size = device_size()
        self.dev_size = device_size()      # real panel (1080x2400); stream may be smaller
        self.max_size = MAX_SIZE
        self.config = b""
        self.keyframe = None             # (pts, payload)
        self.codec = "h264"
        self.session = 0
        self.connected = False
        self.error = ""
        self.frames = 0
        self.fps = 0.0
        self.byte_rate = 0
        self.avg_size = 0
        self.last_frame_at = 0
        self.since = time.time()
        self._stamps = []
        self._bytes = []
        self._ctrl = None
        self._ctrl_lock = threading.Lock()
        self._video = None
        self._proc = None
        self._restart = threading.Event()
        self._quality = threading.Event()
        self._focus = ""
        self._meta_at = 0
        self._server_log = []
        self._size_at = 0

    # ---- status ---------------------------------------------------
    def status(self):
        if time.time() - self._size_at > 10:
            self._size_at = time.time()
            ds = device_size()
            if ds != (1080, 2400):
                self.dev_size = ds
                if self.frames == 0:
                    self.size = ds
        with self.lock:
            return {
                "connected": self.connected,
                "mode": "h264-ws",
                "codec": self.codec,
                "width": self.size[0], "height": self.size[1],
                "max_size": self.max_size,
                "fps": round(self.fps, 1),
                "byte_rate": self.byte_rate,
                "avg_kb": round(self.avg_size / 1024.0, 1),
                "frames": self.frames,
                "session": self.session,
                "age": round(time.time() - self.last_frame_at, 1) if self.last_frame_at else None,
                "clients": len(self.clients),
                "dropped": sum(c.dropped for c in self.clients.values()),
                "ws": [{"id": c.id, "sent": c.sent, "q": len(c.q), "dropped": c.dropped}
                       for c in self.clients.values()],
                "focus": self._focus,
                "pil": HAVE_PIL,
                "scrcpy": SCRCPY_VERSION,
                "levels": LEVELS,
                "title": VIEWER_TITLE,
                "unit": VIEWER_UNIT,
                "device_label": DEVICE_LABEL,
                "https_url": HTTPS_URL,
                "http_url": HTTP_URL,
                "rpc": RPC_METHODS,
                "ui": {"daemon_enabled": UI_DAEMON, "alive": _UI_STATE.get("alive"),
                       "backend": _UI_STATE.get("backend"), "fwd_port": UI_DAEMON_FWD_PORT,
                       "dev_port": UI_DAEMON_DEV_PORT, "restarts": _UI_STATE.get("restarts", 0),
                       "daemon_ok": _UI_STATE.get("daemon_ok", 0),
                       "fallback_ok": _UI_STATE.get("fallback_ok", 0),
                       "err": _UI_STATE.get("err", "")},
                "error": self.error,
                "power": POWER.snapshot(),
                "server_log": self._server_log[-6:],
            }

    # ---- control channel ------------------------------------------
    def _send_ctrl(self, buf):
        with self._ctrl_lock:
            c = self._ctrl
            if not c:
                return False
            try:
                c.sendall(buf)
                self._last_ctrl = time.time()
                return True
            except OSError as e:
                self.error = "control send failed: %s" % e
                return False

    def dev_to_stream(self, x, y):
        w, h = self.size
        dw, dh = self.dev_size
        if dw == w and dh == h:
            return x, y
        return x * w / float(dw or 1), y * h / float(dh or 1)

    def inject_touch(self, action, x, y, pointer=0, pressure=None, buttons=None):
        w, h = self.size
        try:
            x, y = float(x), float(y)
        except (TypeError, ValueError):
            x, y = 0.0, 0.0
        x = max(0, min(w - 1, int(round(x))))
        y = max(0, min(h - 1, int(round(y))))
        if pressure is None:
            pressure = 0xFFFF if action in (A_DOWN, A_MOVE) else 0
        if buttons is None:
            buttons = 1 if action in (A_DOWN, A_MOVE) else 0
        buf = (bytes([C_TOUCH, action]) + struct.pack(">Q", pointer)
               + struct.pack(">ii", x, y) + struct.pack(">HH", w, h)
               + struct.pack(">H", int(pressure)) + struct.pack(">I", int(buttons))
               + struct.pack(">I", int(buttons)))
        return self._send_ctrl(buf)

    def inject_keycode(self, code, action=None):
        code = int(code)
        if action is None:
            ok = self._send_ctrl(bytes([C_KEYCODE, A_DOWN]) + struct.pack(">III", code, 0, 0))
            ok = self._send_ctrl(bytes([C_KEYCODE, A_UP]) + struct.pack(">III", code, 0, 0)) and ok
            return bool(ok)
        return bool(self._send_ctrl(bytes([C_KEYCODE, action]) + struct.pack(">III", code, 0, 0)))

    def inject_key(self, name, action=None):
        key = str(name).lower()
        key = KEY_ALIASES.get(key, key)
        code = KEYMAP.get(key)
        if code is None:
            return False
        return self.inject_keycode(code, action)

    def inject_text(self, text):
        data = text.encode("utf-8")
        if len(data) > 300:
            data = data[:300]
        return self._send_ctrl(bytes([C_TEXT]) + struct.pack(">I", len(data)) + data)

    def set_clipboard(self, text, paste=True):
        data = text.encode("utf-8")
        if len(data) > 4096:
            data = data[:4096]
        seq = int(time.time() * 1000) & 0xFFFFFFFFFFFF
        return self._send_ctrl(bytes([C_SET_CLIPBOARD]) + struct.pack(">Q", seq)
                               + (b"\x01" if paste else b"\x00")
                               + struct.pack(">I", len(data)) + data)

    def inject_scroll(self, x, y, dx, dy):
        w, h = self.size
        buf = (bytes([C_SCROLL]) + struct.pack(">ii", int(x), int(y))
               + struct.pack(">HH", w, h)
               + struct.pack(">hh", max(-16, min(16, int(dx))), max(-16, min(16, int(dy))))
               + struct.pack(">I", 1))
        return self._send_ctrl(buf)

    def reset_video(self):
        return self._send_ctrl(bytes([C_RESET_VIDEO]))

    # ---- broadcast ------------------------------------------------
    def _broadcast(self, msg):
        cl = list(self.clients.values())
        for c in cl:
            c.offer(msg)
        if cl and self.frames % 300 == 0:
            log("broadcast to %d client(s)" % len(cl))

    def _frame_msg(self, flags, pts, payload):
        return b"\x01" + bytes([flags]) + struct.pack(">I", pts & 0xFFFFFFFF) + payload

    def add_client(self, client):
        with self.lock:
            self.clients[client.id] = client
            info = {"t": "info", "codec": avc_codec_string(self.config), "w": self.size[0],
                    "h": self.size[1], "max_size": self.max_size, "fps": round(self.fps, 1),
                    "scrcpy": SCRCPY_VERSION}
            cfg = self.config
            kf = self.keyframe
        client.offer(ws_frame(1, json.dumps(info).encode()))
        if cfg:
            client.offer(ws_frame(2, b"\x02" + cfg))
        if kf:
            client.offer(ws_frame(2, self._frame_msg(1, kf[0], kf[1])))
        # A static screen may have no fresh frame for minutes: nudge the encoder so a
        # newly opened viewer never starts on an outdated picture.
        stale = (not kf) or (time.time() - self.last_frame_at > 2.0)
        if stale and self.connected and time.time() - getattr(self, "_last_reset", 0) > 3:
            self._last_reset = time.time()
            self.reset_video()

    def remove_client(self, client):
        with self.lock:
            self.clients.pop(client.id, None)

    # ---- video pump -----------------------------------------------
    def _readn(self, s, n):
        buf = b""
        while len(buf) < n:
            d = s.recv(n - len(buf))
            if not d:
                raise EOFError("eof")
            buf += d
        return buf

    def _pump(self, sock, timeout=2.0):
        """Read packets until the session ends. A static screen may stay silent for
        minutes, so idle time is probed with RESET_VIDEO instead of dropping."""
        sock.settimeout(timeout)
        buf = b""
        last_rx = time.time()
        probe_at = 0.0

        def need(n):
            nonlocal buf
            while len(buf) < n:
                d = sock.recv(65536)
                if not d:
                    raise EOFError("eof")
                buf += d
            out, buf = buf[:n], buf[n:]
            return out

        while not self._restart.is_set():
            try:
                head = need(12)
            except socket.timeout:
                # A static screen produces no frames at all (the software encoder
                # ignores repeat-previous-frame), so idle is normal. Wake the
                # encoder now and then, and watch the server process instead.
                if self._proc is not None and self._proc.poll() is not None:
                    raise RuntimeError("scrcpy-server exited (rc=%s)" % self._proc.returncode)
                idle = time.time() - last_rx
                gap = 300 if probe_at else 45
                if idle > gap and self.clients and time.time() - probe_at > gap:
                    log("no frames for %.0fs -- nudging encoder" % idle)
                    self.reset_video()
                    probe_at = time.time()
                continue
            last_rx = time.time()
            probe_at = 0.0
            val = struct.unpack(">Q", head[:8])[0]
            if (val >> 63) & 1:                       # session packet
                w, h = struct.unpack(">II", head[4:12])
                with self.lock:
                    if (w, h) != self.size:
                        log("session size %dx%d" % (w, h))
                    self.size = (w, h)
                    self.session += 1
                    self.keyframe = None
                self._broadcast(ws_frame(1, json.dumps({"t": "session", "w": w, "h": h,
                                                        "n": self.session}).encode()))
                continue
            size = struct.unpack(">I", head[8:])[0]
            if size == 0 or size > 4 * 1024 * 1024:
                raise RuntimeError("bad packet size %d" % size)
            payload = need(size)
            now = time.time()
            is_config = bool((val >> 62) & 1)
            is_key = bool((val >> 61) & 1)
            pts = val & ((1 << 61) - 1)
            flags = (2 if is_config else 0) | (1 if is_key else 0)
            if is_config:
                with self.lock:
                    self.config = payload
                self._broadcast(ws_frame(2, b"\x02" + payload))
                continue
            with self.lock:
                if is_key:
                    self.keyframe = (pts // 1000, payload)
                self.frames += 1
                self.last_frame_at = now
                self._stamps = (self._stamps + [now])[-24:]
                self._bytes = (self._bytes + [size])[-24:]
                if len(self._stamps) > 1:
                    span = self._stamps[-1] - self._stamps[0]
                    if span > 0:
                        self.fps = (len(self._stamps) - 1) / span
                        self.byte_rate = int(sum(self._bytes[1:]) / span)
                self.avg_size = int(sum(self._bytes) / len(self._bytes))
            self._broadcast(ws_frame(2, self._frame_msg(flags, pts // 1000, payload)))
            if now - self._meta_at > 8:
                self._meta_at = now
                threading.Thread(target=self._refresh_meta, daemon=True).start()

    def _drain_ctrl(self, sock):
        """Device messages (clipboard, acks) arrive here; read and discard."""
        try:
            while True:
                h = sock.recv(1)
                if not h:
                    break
                t = h[0]
                if t == 0:            # clipboard
                    n = struct.unpack(">I", self._readn(sock, 4))[0]
                    self._readn(sock, n)
                elif t == 2:          # ack clipboard
                    self._readn(sock, 8)
        except Exception:
            pass

    def _push_jar(self):
        src = JAR_LOCAL
        if not os.path.exists(src):
            log("scrcpy-server missing at", src)
            return False
        rc, out, err = adb_shell("ls -l %s" % JAR_REMOTE, timeout=15)
        if str(os.path.getsize(src)) in (out or ""):
            return True
        rc, out, err = adb(["push", src, JAR_REMOTE], timeout=120)
        log("push server:", (out or err).strip()[:120])
        return rc == 0

    def _kill_server(self):
        adb_shell("pkill -f '[c]om.genymobile.scrcpy.Server'", timeout=15)
        adb(["forward", "--remove", "tcp:%d" % self.dev_port], timeout=15)

    def _start_session(self):
        """Start one scrcpy-server + socket pair. Returns when the stream ends."""
        self.dev_port = 27183 + (os.getpid() % 500)
        scid = int(time.time() * 1000) & 0x7FFFFFFF
        try:
            self.dev_size = device_size()
        except Exception:
            pass
        self._kill_server()
        rc, out, err = adb(["forward", "tcp:%d" % self.dev_port,
                            "localabstract:scrcpy_%08x" % scid], timeout=20)
        if rc != 0:
            raise RuntimeError("adb forward failed: %s" % (err or out))
        args = ["CLASSPATH=%s" % JAR_REMOTE, "app_process", "/",
                "com.genymobile.scrcpy.Server", SCRCPY_VERSION,
                "scid=%08x" % scid, "log_level=info", "audio=false", "control=true",
                "tunnel_forward=true", "send_device_meta=false", "video_codec=h264",
                "max_size=%d" % self.max_size, "max_fps=%d" % MAX_FPS,
                "video_bit_rate=%d" % BITRATE, "power_on=true", "cleanup=false",
                "stay_awake=true"] + (["video_encoder=" + VIDEO_ENCODER] if VIDEO_ENCODER else [])
        self._proc = subprocess.Popen([ADB, "-s", SERIAL, "shell"] + args,
                                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                      text=True, bufsize=1, env=ENV)
        threading.Thread(target=self._server_log_reader, args=(self._proc,), daemon=True).start()

        # video socket: the server writes a dummy byte right after accept()
        video = None
        deadline = time.time() + 20
        while time.time() < deadline and not self._restart.is_set():
            try:
                s = socket.create_connection(("127.0.0.1", self.dev_port), timeout=2)
                s.settimeout(3)
                d = s.recv(1)
            except OSError:
                d = b""
            if len(d) == 1:
                video = s
                break
            try:
                s.close()
            except OSError:
                pass
            time.sleep(0.2)
        if video is None:
            raise RuntimeError("video socket timeout (server did not accept)")

        # control socket: second connection to the same forward
        ctrl = socket.create_connection(("127.0.0.1", self.dev_port), timeout=3)
        with self._ctrl_lock:
            self._ctrl = ctrl
        threading.Thread(target=self._drain_ctrl, args=(ctrl,), daemon=True).start()

        codec = self._readn(video, 4)
        if codec not in (b"h264", b"h265"):
            raise RuntimeError("unexpected codec id %r" % codec)
        with self.lock:
            self.codec = codec.decode()
            self.connected = True
            self.error = ""
            self.keyframe = None
            self.config = b""
        log("stream up: codec=%s max_size=%d max_fps=%d bitrate=%d"
            % (self.codec, self.max_size, MAX_FPS, BITRATE))
        self._video = video
        try:
            self._pump(video)
        finally:
            self._video = None
            with self.lock:
                self.connected = False
            with self._ctrl_lock:
                self._ctrl = None
            try:
                video.close()
                ctrl.close()
            except OSError:
                pass

    def _server_log_reader(self, proc):
        try:
            for line in proc.stdout:
                line = line.rstrip()
                if not line:
                    continue
                self._server_log.append(line[-160:])
                del self._server_log[:-20]
                log("[server]", line[:200])
        except Exception:
            pass

    def _refresh_meta(self):
        rc, out, _ = adb_shell("dumpsys window 2>/dev/null | grep mCurrentFocus", timeout=15)
        focus = ""
        for m in re.finditer(r"mCurrentFocus=Window\{\S+ \S+ (\S+?)\}", out or ""):
            focus = m.group(1)
        with self.lock:
            self._focus = focus or (out or "").strip()[:80]

    def meta_loop(self):
        while True:
            try:
                self._refresh_meta()
            except Exception:
                pass
            time.sleep(3)

    def run(self):
        threading.Thread(target=self.meta_loop, daemon=True).start()
        while True:
            try:
                if not adb_connect():
                    raise RuntimeError("adb device not connected")
                self._push_jar()
                self._start_session()
            except Exception as e:
                self.error = "%s: %s" % (type(e).__name__, str(e)[:200])
                log("session error:", self.error)
                if os.environ.get("DEBUG_STREAM"):
                    traceback.print_exc()
            finally:
                with self.lock:
                    self.connected = False
                with self._ctrl_lock:
                    self._ctrl = None
                try:
                    if self._proc and self._proc.poll() is None:
                        self._proc.terminate()
                except Exception:
                    pass
                self._proc = None
                try:
                    self._kill_server()
                except Exception:
                    pass
                self._restart.clear()
            time.sleep(1.5)

    # ---- high level input -----------------------------------------
    def tap(self, x, y):
        ok1 = self.inject_touch(A_DOWN, x, y)
        time.sleep(0.05)
        ok2 = self.inject_touch(A_UP, x, y)
        return bool(ok1 and ok2)

    def longpress(self, x, y, duration=800):
        duration = max(100, min(10000, int(float(duration))))
        ok1 = self.inject_touch(A_DOWN, x, y)
        time.sleep(duration / 1000.0)
        ok2 = self.inject_touch(A_UP, x, y)
        return bool(ok1 and ok2)

    def swipe(self, x1, y1, x2, y2, duration=250):
        x1, y1, x2, y2 = float(x1), float(y1), float(x2), float(y2)
        duration = max(60, min(8000, int(float(duration))))
        steps = max(3, int(duration / 16.0))
        oks = [self.inject_touch(A_DOWN, x1, y1)]
        t0 = time.time()
        for i in range(1, steps + 1):
            f = i / float(steps)
            oks.append(self.inject_touch(A_MOVE, x1 + (x2 - x1) * f, y1 + (y2 - y1) * f))
            target = t0 + duration / 1000.0 * f
            dt = target - time.time()
            if dt > 0:
                time.sleep(dt)
        oks.append(self.inject_touch(A_UP, x2, y2))
        return all(oks)

    def text(self, s):
        s = s.replace("\r\n", "\n")
        ascii_ok = re.fullmatch(r"[\x20-\x7e\n]*", s) is not None
        if ascii_ok:
            parts = s.split("\n")
            ok = True
            for i, part in enumerate(parts):
                if i and not self.inject_key("enter"):
                    ok = False
                if part and not self._send_ctrl(bytes([C_TEXT]) + struct.pack(">I", len(part)) + part.encode()):
                    ok = False
            if ok:
                return 0, ""
            return 3, "텍스트 전송 실패(제어 채널 없음)"
        # 비ASCII(한글 등): 클립보드에 넣고 PASTE (scrcpy 5.1 SET_CLIPBOARD paste)
        if self.set_clipboard(s, paste=True):
            return 0, "clipboard+paste"
        return 3, "텍스트 전송 실패(제어 채널 없음)"

    def set_quality(self, max_size):
        max_size = int(max_size)
        if max_size not in LEVELS:
            return False, "지원하지 않는 화질: %s" % max_size
        with self.lock:
            if max_size == self.max_size:
                return True, "same"
            self.max_size = max_size
        self._restart.set()
        try:
            if self._video:
                self._video.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        log("quality ->", max_size)
        return True, "restarting"


STREAM = Stream()


# ---------------------------------------------------------------- agent RPC helpers
def _shq(s):
    return "'" + str(s).replace("'", "'\\''") + "'"


def rpc_device_size():
    try:
        w, h = STREAM.dev_size
        if w and h:
            return int(w), int(h)
    except Exception:
        pass
    w, h = device_size()
    return int(w), int(h)


# ---------------------------------------------------------------- fast UI dump
_UI_LOCK = threading.Lock()      # serialises daemon dump / ensure / kill
_UI_STATE = {"alive": None, "backend": "", "at": 0.0, "err": "", "restarts": 0,
             "daemon_ok": 0, "fallback_ok": 0}


def _ui_http(method, path, body=None, timeout=2.0):
    conn = http.client.HTTPConnection("127.0.0.1", UI_DAEMON_FWD_PORT, timeout=timeout)
    try:
        headers = {"Accept-Encoding": "", "Connection": "close"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body, headers)
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, data
    finally:
        conn.close()


def ui_daemon_ping(timeout=1.0):
    try:
        st, data = _ui_http("GET", "/ping", timeout=timeout)
        return st == 200 and data.strip() == b"pong"
    except Exception:
        return False


def ui_daemon_kill():
    """Kill a (possibly stuck) resident u2 server on the device.
    The bracket keeps pkill -f from matching this adb shell command itself."""
    pat = "com.github.uiautomator2.[C]onsole"
    try:
        adb_shell("pkill -f %s 2>/dev/null; true" % _shq(pat), timeout=8)
    except Exception:
        pass


def ui_daemon_ensure(restart=False):
    """Make the resident u2 server reachable on 127.0.0.1:UI_DAEMON_FWD_PORT.
    Caller holds _UI_LOCK. Returns True when /ping answers pong."""
    if not UI_DAEMON:
        return False
    if not restart and ui_daemon_ping(timeout=0.8):
        _UI_STATE["alive"] = True
        return True
    if adb_state() != "device" and not adb_connect():
        _UI_STATE["alive"] = False
        _UI_STATE["err"] = "adb device not connected"
        return False
    adb(["forward", "tcp:%d" % UI_DAEMON_FWD_PORT, "tcp:%d" % UI_DAEMON_DEV_PORT], timeout=10)
    if restart:
        ui_daemon_kill()
        time.sleep(0.4)
    else:
        # forward may have been stale (adb server restart) while the device side is up
        if ui_daemon_ping(timeout=1.0):
            _UI_STATE["alive"] = True
            return True
    # provision u2.apk from the viewer image when the device copy is missing
    rc, out, _ = adb_shell("ls %s 2>/dev/null" % _shq(UI_APK), timeout=8)
    if UI_APK not in (out or ""):
        if os.path.exists(UI_APK_LOCAL):
            adb(["push", UI_APK_LOCAL, UI_APK], timeout=40)
            adb_shell("chmod 644 %s" % _shq(UI_APK), timeout=8)
        else:
            _UI_STATE["alive"] = False
            _UI_STATE["err"] = "u2 apk missing on device and %s" % UI_APK_LOCAL
            return False
    cmd = ("CLASSPATH=%s nohup app_process / %s -p %d >/dev/null 2>&1 </dev/null &"
           % (_shq(UI_APK), UI_DAEMON_CLASS, UI_DAEMON_DEV_PORT))
    adb_shell(cmd, timeout=10)
    deadline = time.time() + 15.0
    while time.time() < deadline:
        if ui_daemon_ping(timeout=1.0):
            _UI_STATE["alive"] = True
            _UI_STATE["restarts"] = _UI_STATE.get("restarts", 0) + 1
            _UI_STATE["at"] = time.time()
            _UI_STATE["err"] = ""
            log("ui daemon up (fwd %d -> dev %d)" % (UI_DAEMON_FWD_PORT, UI_DAEMON_DEV_PORT))
            return True
        time.sleep(0.3)
    _UI_STATE["alive"] = False
    _UI_STATE["err"] = "u2 server did not answer /ping"
    return False


def _ui_daemon_restart_async():
    def work():
        try:
            with _UI_LOCK:
                ui_daemon_ensure(restart=False)
        except Exception as e:
            log("ui daemon restart failed:", e)
    threading.Thread(target=work, daemon=True).start()


def ui_daemon_loop():
    """Keep the resident UI server alive across device reboots / adb reconnects."""
    time.sleep(2.0)
    while True:
        if UI_DAEMON:
            try:
                with _UI_LOCK:
                    ui_daemon_ensure(restart=False)
            except Exception as e:
                log("ui daemon loop error:", e)
        time.sleep(8.0)


def ui_daemon_dump(timeout=None):
    timeout = UI_DAEMON_TIMEOUT if timeout is None else timeout
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "dumpWindowHierarchy",
                       "params": [False, 50]}).encode()
    st, data = _ui_http("POST", "/jsonrpc/0", body, timeout=timeout)
    if st != 200:
        raise RuntimeError("jsonrpc http %s" % st)
    j = json.loads(data.decode("utf-8", "replace"))
    if j.get("error"):
        raise RuntimeError("jsonrpc error: %s" % str(j.get("error"))[:160])
    xml = j.get("result") or ""
    if "<hierarchy" not in xml:
        raise RuntimeError("empty hierarchy")
    return xml


def device_ui_xml_fallback(retries=None, timeout=None):
    """`uiautomator dump --compressed` with a unique temp file per attempt.
    The file name is fresh (pid + ns + attempt) and removed before and after the
    dump, so a stale /sdcard/ui.xml or /sdcard/window_dump.xml can never be
    returned; if the dump fails we report the dump's own error instead."""
    retries = UI_FALLBACK_RETRIES if retries is None else max(1, int(retries))
    timeout = UI_FALLBACK_TIMEOUT if timeout is None else timeout
    last = ""
    for i in range(retries):
        path = "/sdcard/ui-%d-%d-%d.xml" % (os.getpid(), time.time_ns(), i)
        cmd = ("rm -f %(p)s; msg=$(uiautomator dump --compressed %(p)s 2>&1); "
               "if [ -s %(p)s ]; then cat %(p)s; else echo \"$msg\" >&2; fi; rm -f %(p)s") % {"p": path}
        try:
            rc, out, err = adb_shell(cmd, timeout=timeout)
        except Exception as e:
            rc, out, err = -1, "", "%s: %s" % (type(e).__name__, e)
        if "<hierarchy" in (out or ""):
            return out, ""
        last = (err or out or "uiautomator dump --compressed failed (rc=%s)" % rc).strip()[:300]
        time.sleep(0.3)
    return "", last or "uiautomator dump --compressed failed"


def device_ui_xml(retries=None, timeout=None):
    """Return (xml, err, backend). backend is "daemon" or "compressed-fallback".
    Fast path: resident uiautomator2 JSON-RPC server. If it fails/times out, the
    daemon is stopped (it holds UiAutomation, so `uiautomator dump` would be
    killed with rc=137 while it runs) and the compressed dump fallback is used."""
    derr = ""
    if UI_DAEMON:
        try:
            with _UI_LOCK:
                xml = ui_daemon_dump()
            _UI_STATE.update(alive=True, backend="daemon", at=time.time(), err="")
            _UI_STATE["daemon_ok"] = _UI_STATE.get("daemon_ok", 0) + 1
            return xml, "", "daemon"
        except Exception as e:
            derr = "%s: %s" % (type(e).__name__, str(e)[:160])
            _UI_STATE["alive"] = False
            _UI_STATE["err"] = "daemon: " + derr
            _UI_STATE["backend"] = "compressed-fallback"
            log("ui daemon failed (%s) -> compressed fallback" % derr)
    with _UI_LOCK:
        if UI_DAEMON:
            ui_daemon_kill()
            time.sleep(0.3)
        xml, err = device_ui_xml_fallback(retries=retries, timeout=timeout)
    if xml:
        _UI_STATE.update(alive=False, backend="compressed-fallback", at=time.time())
        _UI_STATE["fallback_ok"] = _UI_STATE.get("fallback_ok", 0) + 1
        if UI_DAEMON:
            _ui_daemon_restart_async()
        return xml, "", "compressed-fallback"
    return "", (err or derr or "uiautomator dump failed"), "none"


def _pnum(p, *keys, **kw):
    default = kw.get("default")
    for k in keys:
        if k in p and p[k] is not None and p[k] != "":
            try:
                return float(p[k])
            except (TypeError, ValueError):
                continue
    return default


def _pstr(p, *keys, **kw):
    for k in keys:
        if k in p and p[k] is not None:
            return str(p[k])
    return kw.get("default", "")


def rpc_action(name, p):
    """Android control actions for agents (no arbitrary shell).

    Returns (http_status, result_dict). Coordinates are device pixels (1080x2400).
    Prefers the live scrcpy control socket and falls back to `adb shell input`.
    """
    if not isinstance(p, dict):
        p = {}
    if name in ("tap", "longpress", "swipe", "text", "key", "app"):
        POWER.note_activity("rpc:" + name, wake=True)
    if name == "status":
        return 200, {"ok": True, "action": "status", "status": STREAM.status()}
    if name == "ui":
        t0 = time.time()
        xml, err, backend = device_ui_xml()
        if not xml or "<hierarchy" not in xml:
            return 502, {"ok": False, "action": "ui", "error": err or "uiautomator dump failed",
                         "backend": backend}
        w, h = rpc_device_size()
        st = STREAM.status()
        return 200, {"ok": True, "action": "ui", "xml": xml,
                     "bytes": len(xml.encode("utf-8")), "width": w, "height": h,
                     "focus": st.get("focus", ""), "ms": int((time.time() - t0) * 1000),
                     "backend": backend}

    dw, dh = rpc_device_size()

    def _pt(x, y):
        if x is None or y is None:
            return None
        x = int(round(x))
        y = int(round(y))
        if x < 0 or y < 0 or x >= dw or y >= dh:
            return None
        return x, y

    if name == "tap":
        pt = _pt(_pnum(p, "x"), _pnum(p, "y"))
        if not pt:
            return 400, {"ok": False, "action": "tap",
                         "error": "x,y required (0<=x<%d, 0<=y<%d)" % (dw, dh)}
        ok = False
        if STREAM.connected:
            sx, sy = STREAM.dev_to_stream(pt[0], pt[1])
            ok = bool(STREAM.tap(sx, sy))
        method = "scrcpy"
        if not ok:
            method = "adb"
            rc, out, err = adb_shell("input tap %d %d" % pt, timeout=15)
            ok = rc == 0
        return (200 if ok else 502), {"ok": bool(ok), "action": "tap", "x": pt[0],
                                      "y": pt[1], "method": method}

    if name == "longpress":
        pt = _pt(_pnum(p, "x"), _pnum(p, "y"))
        dur = int(_pnum(p, "duration_ms", "duration", "ms", default=800) or 800)
        dur = max(100, min(10000, dur))
        if not pt:
            return 400, {"ok": False, "action": "longpress",
                         "error": "x,y required (0<=x<%d, 0<=y<%d)" % (dw, dh)}
        ok = False
        if STREAM.connected:
            sx, sy = STREAM.dev_to_stream(pt[0], pt[1])
            ok = bool(STREAM.longpress(sx, sy, dur))
        method = "scrcpy"
        if not ok:
            method = "adb"
            rc, out, err = adb_shell("input swipe %d %d %d %d %d" %
                                     (pt[0], pt[1], pt[0], pt[1], dur), timeout=dur / 1000.0 + 15)
            ok = rc == 0
        return (200 if ok else 502), {"ok": bool(ok), "action": "longpress", "x": pt[0],
                                      "y": pt[1], "duration_ms": dur, "method": method}

    if name == "swipe":
        p1 = _pt(_pnum(p, "x1"), _pnum(p, "y1"))
        p2 = _pt(_pnum(p, "x2"), _pnum(p, "y2"))
        dur = int(_pnum(p, "duration_ms", "duration", "ms", default=300) or 300)
        dur = max(60, min(8000, dur))
        if not p1 or not p2:
            return 400, {"ok": False, "action": "swipe",
                         "error": "x1,y1,x2,y2 required (0<=x<%d, 0<=y<%d)" % (dw, dh)}
        ok = False
        if STREAM.connected:
            s1x, s1y = STREAM.dev_to_stream(p1[0], p1[1])
            s2x, s2y = STREAM.dev_to_stream(p2[0], p2[1])
            ok = bool(STREAM.swipe(s1x, s1y, s2x, s2y, dur))
        method = "scrcpy"
        if not ok:
            method = "adb"
            rc, out, err = adb_shell("input swipe %d %d %d %d %d" %
                                     (p1[0], p1[1], p2[0], p2[1], dur), timeout=dur / 1000.0 + 15)
            ok = rc == 0
        return (200 if ok else 502), {"ok": bool(ok), "action": "swipe", "x1": p1[0],
                                      "y1": p1[1], "x2": p2[0], "y2": p2[1],
                                      "duration_ms": dur, "method": method}

    if name == "text":
        s = _pstr(p, "text", "s")
        if s == "":
            return 400, {"ok": False, "action": "text", "error": "text required"}
        s = s[:4000]
        rc, note = STREAM.text(s)
        method = "clipboard+paste" if note == "clipboard+paste" else ("scrcpy" if rc == 0 else "")
        if rc != 0 and not STREAM.connected and re.fullmatch(r"[\x20-\x7e]*", s):
            rc2, out2, err2 = adb_shell("input text " + _shq(s.replace(" ", "%s")), timeout=20)
            if rc2 == 0:
                rc, note, method = 0, "adb input text", "adb"
        return (200 if rc == 0 else 503), {"ok": rc == 0, "action": "text", "length": len(s),
                                           "method": method or "none", "msg": note}

    if name == "key":
        raw = _pstr(p, "key", "k", "name").strip()
        if not raw:
            return 400, {"ok": False, "action": "key", "error": "key required"}
        keyname = ""
        code = None
        if re.fullmatch(r"\d+", raw):
            code = int(raw)
            if not (0 < code < 400):
                return 400, {"ok": False, "action": "key", "error": "keycode out of range"}
        else:
            keyname = KEY_ALIASES.get(raw.lower(), raw.lower())
            code = KEYMAP.get(keyname)
            if code is None:
                return 400, {"ok": False, "action": "key",
                             "error": "unknown key %r" % raw, "keys": sorted(KEYMAP)}
        ok = False
        if STREAM.connected:
            ok = STREAM.inject_keycode(code) if not keyname else STREAM.inject_key(keyname)
        method = "scrcpy"
        if not ok:
            method = "adb"
            rc, out, err = adb_shell("input keyevent %d" % code, timeout=15)
            ok = rc == 0
        return (200 if ok else 502), {"ok": bool(ok), "action": "key", "key": raw,
                                      "keycode": code, "method": method}

    if name == "app":
        pkg = _pstr(p, "package", "pkg", "app").strip()
        if not PKG_RE.fullmatch(pkg):
            return 400, {"ok": False, "action": "app", "error": "invalid package name"}
        rc, out, err = adb_shell(
            "monkey -p %s -c android.intent.category.LAUNCHER 1" % _shq(pkg), timeout=25)
        text = ((out or "") + (err or "")).strip()
        ok = "Events injected: 1" in text
        method = "monkey"
        if not ok:
            rc2, out2, err2 = adb_shell(
                "cmd package resolve-activity --brief %s | tail -1" % _shq(pkg), timeout=20)
            comp = ((out2 or "").strip().splitlines() or [""])[-1].strip()
            if "/" in comp and " " not in comp:
                rc3, out3, err3 = adb_shell("am start -n %s" % _shq(comp), timeout=20)
                ok = rc3 == 0 and "Error" not in ((out3 or "") + (err3 or ""))
                method = "am start -n %s" % comp
                text = ((out3 or "") + (err3 or "")).strip()[:200]
        return (200 if ok else 502), {"ok": bool(ok), "action": "app", "package": pkg,
                                      "method": method, "output": text[-200:]}
    return 404, {"ok": False, "error": "unknown rpc method: %s" % name, "methods": RPC_METHODS}


# ---------------------------------------------------------------- legacy MJPEG
class LegacyCapture:
    """screencap pump for environments without WebCodecs (only runs when watched)."""

    def __init__(self):
        self.cv = threading.Condition()
        self.frames = {lv: b"" for lv in [540, 720, 810, 1080]}
        self.seq = {lv: 0 for lv in self.frames}
        self.subs = {lv: 0 for lv in self.frames}
        self.png = b""
        self.fps = 0.0
        self._stamps = []
        self._thread = None

    def subscribe(self, level):
        level = level if level in self.frames else 540
        with self.cv:
            self.subs[level] += 1
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self.loop, daemon=True)
                self._thread.start()
        return level

    def unsubscribe(self, level):
        with self.cv:
            self.subs[level] = max(0, self.subs.get(level, 0) - 1)

    def active(self):
        with self.cv:
            return any(v > 0 for v in self.subs.values())

    def stream_count(self):
        with self.cv:
            return sum(self.subs.values())

    def wait_frame(self, level, last, timeout=6.0):
        with self.cv:
            if self.seq[level] <= last:
                self.cv.wait(timeout)
            return self.seq[level], self.frames[level]

    def grab_rgb(self):
        """Raw screencap (0.14s) instead of PNG (0.83s) for the JPEG fallback pump."""
        rc, out, _ = adb(["exec-out", "screencap"], timeout=20, binary=True)
        if rc != 0 or len(out) < 16:
            return None
        w, h, fmt = struct.unpack("<III", out[:12])   # screencap header is little-endian
        need = w * h * 4
        if w <= 0 or h <= 0 or len(out) < 12 + need:
            return None
        if not HAVE_PIL:
            return (w, h, out[12:12 + need])
        try:
            mode = "RGBA" if fmt in (1, 2) else "RGBX"
            im = Image.frombytes(mode, (w, h), out[12:12 + need]).convert("RGB")
            return im
        except Exception:
            return None

    def loop(self):
        while self.active():
            t0 = time.time()
            got = self.grab_rgb()
            if got is not None:
                if HAVE_PIL:
                    try:
                        im = got
                        w, h = im.size
                        with self.cv:
                            levels = [lv for lv, n in self.subs.items() if n > 0]
                        for lv in levels:
                            im2 = im if lv >= w else im.resize((lv, round(h * lv / w)), Image.BILINEAR)
                            buf = io.BytesIO()
                            im2.save(buf, "JPEG", quality=MJPEG_QUALITY)
                            with self.cv:
                                self.frames[lv] = buf.getvalue()
                                self.seq[lv] += 1
                                self.cv.notify_all()
                    except Exception:
                        pass
                with self.cv:
                    self._stamps = (self._stamps + [time.time()])[-8:]
                    if len(self._stamps) > 1:
                        self.fps = (len(self._stamps) - 1) / (self._stamps[-1] - self._stamps[0])
            dt = time.time() - t0
            time.sleep(max(0.0, MJPEG_INTERVAL - dt))
        with self.cv:
            self._thread = None


LEGACY = LegacyCapture()


# ---------------------------------------------------------------- gshare-sync / Google Photos (Sync tab)
# Everything in this section is read-only status or explicit user actions exposed
# through /api/sync/*. Nothing here calls POWER.wake()/note_activity() or sends a
# keyevent - querying the Sync tab must never wake the Waydroid screen.
SYNC_CONF = os.environ.get("GSHARE_SYNC_CONF", "/etc/gshare-sync.conf")
SYNC_STATE = os.environ.get("GSHARE_SYNC_STATE", "/var/lib/gshare-sync/state.json")
SYNC_DST_DIR = os.environ.get("GSHARE_SYNC_DST", "/root/.local/share/waydroid/data/media/0/DCIM/gshare")
SYNC_TIMER = "gshare-sync.timer"
SYNC_SERVICE = "gshare-sync.service"
SYNC_OVERRIDE_DIR = "/etc/systemd/system/gshare-sync.timer.d"
SYNC_OVERRIDE = os.path.join(SYNC_OVERRIDE_DIR, "override.conf")
SYNC_DEFAULTS = {"interval_min": 5, "max_age_days": 3, "include_video": True,
                 "exclude_exts": [], "src_root": "/mnt/nas-gshare", "max_depth": 6}
SYNC_INTERVALS = (5, 15, 30, 60)
SYNC_VIDEO_EXTS = (".mp4", ".mov", ".mkv", ".webm", ".3gp", ".m4v")
PHOTOS_PKG = "com.google.android.apps.photos"
PHOTOS_ACTIVITY = "com.google.android.apps.photos/.home.HomeActivity"
PHOTOS_DB_DIR = "/root/.local/share/waydroid/data/data/com.google.android.apps.photos/databases"
PAGE_KB = (os.sysconf("SC_PAGE_SIZE") // 1024) if hasattr(os, "sysconf") else 4
CLK_TCK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100


def _run(cmd, timeout=30):
    """Run a fixed argv (shell=False) and return (rc, stdout, stderr)."""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=ENV)
        return p.returncode, p.stdout or "", p.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except OSError as e:
        return 127, "", str(e)


def _read_text(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def _atomic_write(path, text, mode=0o644):
    d = os.path.dirname(path)
    tmp = os.path.join(d, ".%s.tmp.%d.%d" % (os.path.basename(path), os.getpid(), threading.get_ident()))
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def _sync_ordered(cfg):
    return {k: cfg.get(k, SYNC_DEFAULTS[k]) for k in
            ("interval_min", "max_age_days", "include_video", "exclude_exts", "src_root", "max_depth")}


def _sync_validate_config(cur, body):
    """Validate/merge a Sync config patch over cur. Returns (cfg, errors)."""
    cfg = _sync_ordered(dict(SYNC_DEFAULTS, **cur)) if cur else dict(SYNC_DEFAULTS)
    errors = []
    if not isinstance(body, dict):
        return cfg, ["JSON object required"]
    unknown = sorted(k for k in body if k not in SYNC_DEFAULTS)
    if unknown:
        errors.append("알 수 없는 항목: " + ", ".join(str(x)[:24] for x in unknown[:8]))
    if "interval_min" in body:
        v = body["interval_min"]
        if isinstance(v, bool) or not isinstance(v, int) or v not in SYNC_INTERVALS:
            errors.append("interval_min은 %s 중 하나여야 합니다" % "/".join(str(x) for x in SYNC_INTERVALS))
        else:
            cfg["interval_min"] = v
    if "max_age_days" in body:
        v = body["max_age_days"]
        if isinstance(v, bool) or not isinstance(v, int) or not (1 <= v <= 90):
            errors.append("max_age_days는 1~90 정수여야 합니다")
        else:
            cfg["max_age_days"] = v
    if "include_video" in body:
        v = body["include_video"]
        if not isinstance(v, bool):
            errors.append("include_video는 true/false여야 합니다")
        else:
            cfg["include_video"] = v
    if "max_depth" in body:
        v = body["max_depth"]
        if isinstance(v, bool) or not isinstance(v, int) or not (1 <= v <= 12):
            errors.append("max_depth는 1~12 정수여야 합니다")
        else:
            cfg["max_depth"] = v
    if "exclude_exts" in body:
        v = body["exclude_exts"]
        if isinstance(v, str):
            v = [x for x in re.split(r"[,\s]+", v) if x]
        if not isinstance(v, list) or len(v) > 32:
            errors.append("exclude_exts는 확장자 목록(최대 32개)이어야 합니다")
        else:
            exts = []
            for e in v:
                s = str(e).strip().lower()
                if not s:
                    continue
                if not s.startswith("."):
                    s = "." + s
                if not re.fullmatch(r"\.[a-z0-9]{1,8}", s):
                    errors.append("확장자 형식 오류: %r (예: .mp4)" % (e,))
                    continue
                if s not in exts:
                    exts.append(s)
            cfg["exclude_exts"] = exts
    if "src_root" in body:
        v = body["src_root"]
        if not isinstance(v, str) or not v.strip():
            errors.append("src_root는 비어 있지 않은 경로여야 합니다")
        else:
            p = v.strip()
            if len(p) > 255 or any(ord(ch) < 32 for ch in p):
                errors.append("src_root에 허용되지 않는 문자가 있습니다")
            elif not p.startswith("/"):
                errors.append("src_root는 절대 경로여야 합니다")
            elif os.path.normpath(p) == "/" or ".." in p.split("/"):
                errors.append("src_root 경로가 올바르지 않습니다")
            else:
                norm = os.path.normpath(p)
                if not os.path.isdir(norm):
                    errors.append("src_root 경로가 없거나 디렉터리가 아닙니다: %s" % norm)
                elif not os.path.ismount(norm):
                    errors.append("src_root는 마운트된 디렉터리여야 합니다: %s" % norm)
                else:
                    try:
                        os.listdir(norm)
                        cfg["src_root"] = norm
                    except OSError as e:
                        errors.append("src_root를 읽을 수 없습니다: %s" % e)
    return cfg, errors


def sync_conf_read():
    """Effective config: /etc/gshare-sync.conf over built-in defaults (invalid -> default)."""
    cfg = _sync_ordered(dict(SYNC_DEFAULTS))
    try:
        with open(SYNC_CONF, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except FileNotFoundError:
        return cfg, None
    except (OSError, ValueError) as e:
        return cfg, "config unreadable: %s" % e
    if not isinstance(raw, dict):
        return cfg, "config is not a JSON object"
    cleaned, errors = _sync_validate_config(cfg, {k: v for k, v in raw.items() if k in SYNC_DEFAULTS})
    return _sync_ordered(cleaned), ("; ".join(errors) if errors else None)


def _sync_write_override(interval_min):
    """Sync the timer drop-in with interval_min. Returns True when the file changed."""
    desired = None
    if interval_min != SYNC_DEFAULTS["interval_min"]:
        desired = "# managed by waydroid-viewer /api/sync/config\n[Timer]\nOnUnitActiveSec=\nOnUnitActiveSec=%dmin\n" % interval_min
    try:
        with open(SYNC_OVERRIDE, "r", encoding="utf-8") as fh:
            current = fh.read()
    except OSError:
        current = None
    if desired is None:
        if current is None:
            return False
        os.unlink(SYNC_OVERRIDE)
        try:
            os.rmdir(SYNC_OVERRIDE_DIR)
        except OSError:
            pass
        return True
    if current == desired:
        return False
    os.makedirs(SYNC_OVERRIDE_DIR, exist_ok=True)
    _atomic_write(SYNC_OVERRIDE, desired, 0o644)
    return True


def _sync_timer_info():
    info = {"enabled": False, "active": False, "state": "", "sub_state": "", "unit_file_state": "",
            "next_epoch": None, "next_in_s": None, "last_trigger_epoch": None,
            "override_path": SYNC_OVERRIDE, "override_present": os.path.exists(SYNC_OVERRIDE)}
    rc, out, err = _run(["systemctl", "show", SYNC_TIMER,
                         "-p", "UnitFileState", "-p", "ActiveState", "-p", "SubState"], timeout=15)
    props = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            props[k.strip()] = v.strip()
    info["unit_file_state"] = props.get("UnitFileState", "")
    info["enabled"] = props.get("UnitFileState", "") in ("enabled", "enabled-runtime", "static", "indirect", "generated")
    info["state"] = props.get("ActiveState", "")
    info["sub_state"] = props.get("SubState", "")
    info["active"] = info["state"] == "active"
    rc, out, err = _run(["systemctl", "list-timers", "--all", "--no-pager", "--output=json", SYNC_TIMER], timeout=15)
    try:
        arr = json.loads(out or "[]")
        if isinstance(arr, list) and arr:
            t = arr[0]
            for key, dst in (("next", "next_epoch"), ("last", "last_trigger_epoch")):
                v = t.get(key)
                if isinstance(v, (int, float)) and v > 0:
                    info[dst] = round(v / 1e6, 1)       # microseconds since epoch -> seconds
    except Exception:
        pass
    if info["next_epoch"]:
        info["next_in_s"] = round(info["next_epoch"] - time.time(), 1)
    return info


def _sync_service_info():
    info = {"active": False, "state": "", "sub_state": "", "result": "", "exit_status": None,
            "started_epoch": None, "finished_epoch": None}
    rc, out, err = _run(["systemctl", "show", "--timestamp=unix", SYNC_SERVICE,
                         "-p", "ActiveState", "-p", "SubState", "-p", "Result", "-p", "ExecMainStatus",
                         "-p", "ExecMainStartTimestamp", "-p", "ExecMainExitTimestamp"], timeout=15)
    props = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            props[k.strip()] = v.strip()

    def ts(v):
        v = (v or "").strip()
        if v.startswith("@"):
            try:
                return float(v[1:])
            except ValueError:
                return None
        return None

    info["state"] = props.get("ActiveState", "")
    info["sub_state"] = props.get("SubState", "")
    info["active"] = info["state"] in ("active", "activating")
    info["result"] = props.get("Result", "")
    try:
        info["exit_status"] = int(props.get("ExecMainStatus"))
    except (TypeError, ValueError):
        info["exit_status"] = None
    info["started_epoch"] = ts(props.get("ExecMainStartTimestamp"))
    info["finished_epoch"] = ts(props.get("ExecMainExitTimestamp"))
    return info


def _sync_journal(n=40):
    rc, out, err = _run(["journalctl", "-u", SYNC_SERVICE, "-n", str(int(n)), "--no-pager", "-o", "short-iso"], timeout=20)
    if rc != 0 and not out:
        return {"ok": False, "error": (err or "journalctl rc=%s" % rc).strip()[:200], "lines": []}
    return {"ok": True, "lines": out.splitlines()[-int(n):]}


def _gshare_mount_info():
    state = {}
    try:
        with open(SYNC_STATE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            state = data
    except (OSError, ValueError):
        pass
    mounted = set()
    for line in _read_text("/proc/mounts").splitlines():
        parts = line.split()
        if len(parts) > 1:
            mounted.add(parts[1].replace("\\040", " "))
    files = []
    total = 0
    for name, src in state.items():
        if not isinstance(name, str) or not isinstance(src, str):
            continue
        dst = os.path.join(SYNC_DST_DIR, name)
        item = {"name": name, "src": src, "mounted": dst in mounted, "size": 0, "mtime": 0}
        try:
            st = os.stat(src)
            item["size"], item["mtime"] = st.st_size, st.st_mtime
        except OSError:
            try:
                st = os.stat(dst)
                item["size"], item["mtime"] = st.st_size, st.st_mtime
            except OSError:
                pass
        total += item["size"]
        files.append(item)
    files.sort(key=lambda x: x["mtime"], reverse=True)
    return {"count": len(state), "mounted_count": sum(1 for f in files if f["mounted"]),
            "total_bytes": total, "files_total": len(files), "files": files[:30],
            "state_path": SYNC_STATE, "dst_dir": SYNC_DST_DIR}


def sync_status():
    cfg, cfg_err = sync_conf_read()
    return {"ok": True, "time": time.time(), "config": cfg, "defaults": dict(SYNC_DEFAULTS),
            "config_path": SYNC_CONF, "config_error": cfg_err,
            "intervals": list(SYNC_INTERVALS), "video_exts": list(SYNC_VIDEO_EXTS),
            "timer": _sync_timer_info(), "service": _sync_service_info(),
            "journal": _sync_journal(40), "mount": _gshare_mount_info(),
            "src_root_mounted": bool(cfg.get("src_root") and os.path.ismount(cfg["src_root"]))}


def _fmt_etime(sec):
    sec = int(max(0, sec))
    d, sec = divmod(sec, 86400)
    h, sec = divmod(sec, 3600)
    m, s = divmod(sec, 60)
    if d:
        return "%dd %02d:%02d:%02d" % (d, h, m, s)
    return "%02d:%02d:%02d" % (h, m, s)


def _photos_procs():
    """Google Photos processes (host /proc view). CPU% is average since process start."""
    try:
        up = float(_read_text("/proc/uptime").split()[0])
    except Exception:
        up = 0.0
    procs = []
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open("/proc/%s/cmdline" % pid, "rb") as fh:
                argv = [c.decode("utf-8", "replace") for c in fh.read().split(b"\x00") if c]
        except OSError:
            continue
        if not argv:
            continue
        if argv[0] != PHOTOS_PKG and not argv[0].startswith(PHOTOS_PKG + ":"):
            continue
        try:
            stat = _read_text("/proc/%s/stat" % pid).rsplit(")", 1)[1].split()
            utime, stime, start, rss_pages = int(stat[11]), int(stat[12]), int(stat[19]), int(stat[21])
        except Exception:
            continue
        cpu_s = (utime + stime) / float(CLK_TCK)
        elapsed = max(0.0, up - start / float(CLK_TCK)) or 1.0
        procs.append({"pid": int(pid), "name": argv[0], "main": argv[0] == PHOTOS_PKG,
                      "state": stat[0] if stat else "",
                      "cpu_pct": round(100.0 * cpu_s / elapsed, 1), "cpu_seconds": round(cpu_s, 1),
                      "rss_kb": rss_pages * PAGE_KB, "rss_mb": round(rss_pages * PAGE_KB / 1024.0, 1),
                      "elapsed_s": round(elapsed, 1), "etime": _fmt_etime(elapsed)})
    procs.sort(key=lambda p: (not p["main"], -p["rss_kb"]))
    main = next((p for p in procs if p["main"]), None)
    return procs, main


def _photos_db_status():
    out = {}
    for key, suffix in (("db", ""), ("wal", "-wal"), ("shm", "-shm")):
        p = os.path.join(PHOTOS_DB_DIR, "gphotos0.db" + suffix)
        try:
            st = os.stat(p)
            out[key] = {"path": p, "exists": True, "size": st.st_size, "mtime": st.st_mtime}
        except OSError:
            out[key] = {"path": p, "exists": False, "size": 0, "mtime": None}
    return out


def _wakefulness_now():
    """Read mWakefulness with dumpsys only (never sends a wake keyevent)."""
    rc, out, err = adb_shell("dumpsys power 2>/dev/null | grep -m1 mWakefulness=", timeout=10)
    m = re.search(r"mWakefulness=(\w+)", out or "")
    return (m.group(1) if m else "")


def _cpu_temp():
    rc, out, err = _run(["vcgencmd", "measure_temp"], timeout=5)
    m = re.search(r"temp=([0-9.]+)", out or "")
    if m:
        return float(m.group(1)), "vcgencmd"
    t = _read_text("/sys/class/thermal/thermal_zone0/temp").strip()
    if t.isdigit():
        return round(int(t) / 1000.0, 1), "thermal_zone0"
    return None, ""


def _free_m():
    rc, out, err = _run(["free", "-m"], timeout=5)
    res = {}
    for line in out.splitlines():
        p = line.split()
        if not p or p[0] not in ("Mem:", "Swap:"):
            continue
        vals = [int(x) for x in p[1:] if x.lstrip("-").isdigit()]
        if p[0] == "Mem:":
            if len(vals) >= 6:
                res["mem"] = {"total": vals[0], "used": vals[1], "free": vals[2],
                              "shared": vals[3], "buff_cache": vals[4], "available": vals[5]}
            elif len(vals) >= 3:
                res["mem"] = {"total": vals[0], "used": vals[1], "free": vals[2]}
        elif len(vals) >= 3:
            res["swap"] = {"total": vals[0], "used": vals[1], "free": vals[2]}
    return res


def _netdev_of_pid(pid):
    for line in _read_text("/proc/%s/net/dev" % pid).splitlines():
        if ":" not in line:
            continue
        name, rest = line.split(":", 1)
        if name.strip() != "eth0":
            continue
        f = rest.split()
        if len(f) < 16:
            return None
        try:
            return {"iface": "eth0", "pid": int(pid), "rx_bytes": int(f[0]), "rx_packets": int(f[1]),
                    "rx_drop": int(f[3]), "tx_bytes": int(f[8]), "tx_packets": int(f[9]), "tx_drop": int(f[11])}
        except ValueError:
            return None
    return None


def _container_eth0(prefer_pids):
    """eth0 counters inside the Waydroid container netns (/proc/<pid>/net/dev)."""
    for pid in prefer_pids:
        d = _netdev_of_pid(pid)
        if d:
            d["source"] = "pid:%d" % d["pid"]
            return d
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open("/proc/%s/cmdline" % pid, "rb") as fh:
                a0 = fh.read().split(b"\x00")[0].decode("utf-8", "replace")
        except OSError:
            continue
        if a0.startswith(("/system/bin/", "/vendor/bin/", "com.", "android.")):
            d = _netdev_of_pid(pid)
            if d:
                d["source"] = "android:" + a0[:60]
                return d
    return None


def _loadavg():
    try:
        return [float(x) for x in _read_text("/proc/loadavg").split()[:3]]
    except Exception:
        return []


def sync_photos_status():
    procs, main = _photos_procs()
    prefer = [(main or {}).get("pid")] + [p["pid"] for p in procs]
    prefer = [p for p in prefer if p]
    return {"ok": True, "time": time.time(), "processes": procs, "main": main,
            "db": _photos_db_status(), "wakefulness": _wakefulness_now() or None,
            "temp_c": _cpu_temp()[0], "loadavg": _loadavg(), "memory": _free_m(),
            "net": _container_eth0(prefer), "photos_pkg": PHOTOS_PKG,
            "photos_activity": PHOTOS_ACTIVITY}


def _sync_photos_restart():
    """Force-stop Google Photos, then relaunch HomeActivity (FGP spoof applies automatically)."""
    t0 = time.time()
    before = sync_photos_status()
    rc1, out1, err1 = adb_shell("am force-stop " + PHOTOS_PKG, timeout=20)
    t1 = time.time()
    while time.time() - t1 < 4.0:
        procs, main = _photos_procs()
        if not main:
            break
        time.sleep(0.25)
    time.sleep(0.4)
    rc2, out2, err2 = adb_shell("am start -n " + PHOTOS_ACTIVITY, timeout=25)
    t2 = time.time()
    main = None
    while time.time() - t2 < 6.0:
        procs, main = _photos_procs()
        if main:
            break
        time.sleep(0.5)
    after = sync_photos_status()
    ok = rc2 == 0 and bool(main)
    log("photos restart: force-stop rc=%s, start rc=%s, new pid=%s (%.1fs)" %
        (rc1, rc2, main["pid"] if main else None, time.time() - t0))
    return {"ok": ok, "elapsed_s": round(time.time() - t0, 1),
            "force_stop_rc": rc1, "force_stop_output": (out1 + err1).strip()[:200],
            "start_rc": rc2, "start_output": (out2 + err2).strip()[:300],
            "before": {"pid": before["main"]["pid"] if before["main"] else None,
                       "db": before["db"], "wakefulness": before["wakefulness"]},
            "after": {"pid": after["main"]["pid"] if after["main"] else None,
                      "db": after["db"], "wakefulness": after["wakefulness"],
                      "processes": after["processes"]}}


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "redroid-viewer/2.1"

    def log_message(self, fmt, *args):
        if "/api/status" in self.path or "/ws" in self.path:
            return
        log("%s %s" % (self.address_string(), fmt % args))

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.close_connection = True
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _png(self):
        rc, out, err = adb(["exec-out", "screencap", "-p"], timeout=25, binary=True)
        if rc == 0 and out.startswith(b"\x89PNG"):
            return out, ""
        return None, (err or str(rc))

    def screenshot(self, q):
        png, err = self._png()
        if png is None:
            return self._send(503, "screencap failed: %s" % err, "text/plain")
        if str(q.get("json") or q.get("b64") or "").lower() in ("1", "true", "yes"):
            w = h = 0
            if len(png) >= 24:
                w, h = struct.unpack(">II", png[16:24])
            body = {"ok": True, "action": "screenshot", "format": "png", "width": w,
                    "height": h, "bytes": len(png),
                    "data_b64": base64.b64encode(png).decode()}
            return self._send(200, json.dumps(body))
        return self._send(200, png, "image/png")

    def _params(self):
        u = urlparse(self.path)
        q = {k: v[-1] for k, v in parse_qs(u.query).items()}
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            raw = self.rfile.read(n)
            try:
                body = json.loads(raw.decode("utf-8"))
                if isinstance(body, dict):
                    q.update({k: str(v) for k, v in body.items()})
                    q["_body"] = body
            except Exception:
                q["_raw"] = raw.decode("utf-8", "replace")
        return u.path, q

    def do_GET(self):
        path, q = self._params()
        if path == "/ws":
            return self.websocket()
        if path in ("/", "/index.html"):
            # Default view is Sync: status only, never wake the device.
            # Only explicit ?view=screen / ?tab=screen wakes on initial GET /.
            if str(q.get("view") or q.get("tab") or "").lower() == "screen":
                POWER.note_activity("page", wake=True)
            try:
                html = render_index()
            except OSError:
                return self._send(500, "index.html missing", "text/plain")
            return self._send(200, html, "text/html; charset=utf-8")
        if path in ("/stream", "/mjpeg"):
            return self.mjpeg(q)
        if path in ("/frame.png", "/api/frame.png", "/api/rpc/screenshot"):
            return self.screenshot(q)
        if path == "/api/status":
            return self._send(200, json.dumps(STREAM.status(), ensure_ascii=False))
        if path == "/api/ping":
            return self._send(200, json.dumps({"ok": True, "t": time.time()}))
        if path.startswith("/api/"):
            return self.api(path, q)
        return self._send(404, "not found", "text/plain")

    def do_POST(self):
        if urlparse(self.path).path == "/rpc":
            return self.rpc_generic()
        path, q = self._params()
        if path.startswith("/api/"):
            return self.api(path, q)
        return self._send(404, "not found", "text/plain")

    def rpc_generic(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        try:
            req = json.loads(raw.decode("utf-8") or "{}")
            if not isinstance(req, dict):
                raise ValueError("JSON object required")
        except Exception as e:
            self.close_connection = True
            return self._send(400, json.dumps({"ok": False, "error": "invalid JSON: %s" % e}))
        method = str(req.get("method") or req.get("action") or "").strip()
        params = req.get("params") or {}
        jsonrpc = req.get("jsonrpc")
        rid = req.get("id")
        if not isinstance(params, dict):
            return self._send(400, json.dumps({"ok": False, "error": "params must be an object"}))
        if not method:
            code, res = 400, {"ok": False, "error": "method required", "methods": RPC_METHODS}
        elif method == "screenshot":
            png, err = self._png()
            if png is None:
                code, res = 503, {"ok": False, "action": "screenshot", "error": err}
            else:
                w = h = 0
                if len(png) >= 24:
                    w, h = struct.unpack(">II", png[16:24])
                code, res = 200, {"ok": True, "action": "screenshot", "format": "png",
                                 "width": w, "height": h, "bytes": len(png),
                                 "data_b64": base64.b64encode(png).decode()}
        elif method in RPC_METHODS:
            code, res = rpc_action(method, params)
        else:
            code, res = 404, {"ok": False, "error": "unknown method: %s" % method,
                              "methods": RPC_METHODS}
        if jsonrpc:
            if res.get("ok"):
                out = {"jsonrpc": "2.0", "id": rid, "result": res}
            else:
                out = {"jsonrpc": "2.0", "id": rid,
                       "error": {"code": -32601 if code == 404 else -32000,
                                 "message": res.get("error") or "failed"}}
            return self._send(200, json.dumps(out, ensure_ascii=False))
        return self._send(code, json.dumps(res, ensure_ascii=False))

    # ---- websocket
    def websocket(self):
        key = self.headers.get("Sec-WebSocket-Key")
        if not key:
            return self._send(400, "not a websocket request", "text/plain")
        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", ws_accept(key))
        self.end_headers()
        self.wfile.flush()
        self.close_connection = True
        client = Client(self.rfile, self.wfile, self.connection, self.client_address)
        STREAM.add_client(client)
        log("ws client #%d up (%d total, %s)" % (client.id, len(STREAM.clients), self.client_address[0]))

        def sender():
            while client.alive:
                with client.cv:
                    if not client.q:
                        client.cv.wait(1.0)
                    msgs, client.q = client.q, []
                for m in msgs:
                    if not client.alive:
                        return
                    try:
                        client.send(m)
                        client.sent += 1
                    except Exception as e:
                        log("ws #%d send failed: %s" % (client.id, e))
                        client.alive = False
                        return

        threading.Thread(target=sender, daemon=True).start()
        reader = FrameReader(self.rfile)
        try:
            while client.alive:
                op, data = reader.read()
                if op == 8:
                    break
                if op == 9:
                    client.send(ws_frame(10, data))
                    continue
                if op not in (1, 2):
                    continue
                self.ws_command(client, data)
        except (EOFError, OSError) as e:
            log("ws #%d read end: %s" % (client.id, e or type(e).__name__))
        except Exception as e:
            log("ws #%d loop error: %s" % (client.id, traceback.format_exc(limit=2)[-300:]))
        finally:
            client.alive = False
            client.close()
            STREAM.remove_client(client)
            log("ws client #%d down (%d total)" % (client.id, len(STREAM.clients)))

    def ws_command(self, client, data):
        try:
            msg = json.loads(data.decode("utf-8"))
        except Exception:
            return
        t = msg.get("t")
        try:
            if t in ("touch", "swipe", "key", "text", "scroll"):
                POWER.note_activity("ws:" + t, wake=True)
            if t == "ping":
                client.offer(ws_frame(1, json.dumps({"t": "pong", "ts": msg.get("ts")}).encode()))
            elif t == "touch":
                a = {"down": A_DOWN, "up": A_UP, "move": A_MOVE, "cancel": A_CANCEL}.get(msg.get("a"), A_MOVE)
                x, y = float(msg.get("x", 0)), float(msg.get("y", 0))
                if not STREAM.inject_touch(a, x, y):
                    self._adb_touch_fallback(client, a, x, y)
            elif t == "swipe":
                ok = STREAM.swipe(float(msg.get("x1", 0)), float(msg.get("y1", 0)),
                                  float(msg.get("x2", 0)), float(msg.get("y2", 0)),
                                  msg.get("ms", 250))
                if not ok:
                    x1, y1 = float(msg.get("x1", 0)), float(msg.get("y1", 0))
                    x2, y2 = float(msg.get("x2", 0)), float(msg.get("y2", 0))
                    ms = int(max(60, min(8000, float(msg.get("ms", 250) or 250))))
                    cmd = "input swipe %d %d %d %d %d" % (int(x1), int(y1), int(x2), int(y2), ms)
                    threading.Thread(target=lambda c=cmd: adb_shell(c, timeout=20), daemon=True).start()
            elif t == "key":
                k = msg.get("k", "")
                if not STREAM.inject_key(k, msg.get("a")) and msg.get("a") is None:
                    self._adb_key_fallback(k)
            elif t == "text":
                s = str(msg.get("s", ""))
                rc, note = STREAM.text(s)
                if rc and not self._adb_text_fallback(s):
                    client.offer(ws_frame(1, json.dumps({"t": "toast", "msg": note}, ensure_ascii=False).encode()))
            elif t == "scroll":
                STREAM.inject_scroll(float(msg.get("x", 0)), float(msg.get("y", 0)),
                                     float(msg.get("dx", 0)), float(msg.get("dy", 0)))
            elif t == "sync":
                STREAM.reset_video()
            elif t == "quality":
                STREAM.set_quality(msg.get("size"))
                client.offer(ws_frame(1, json.dumps({"t": "info", "max_size": STREAM.max_size}).encode()))
            elif t == "hello":
                client.offer(ws_frame(1, json.dumps({"t": "hello", "w": STREAM.size[0],
                                                     "h": STREAM.size[1],
                                                     "fps": round(STREAM.fps, 1)}).encode()))
        except Exception as e:
            log("command %s failed: %s" % (t, e))

    # ---- adb input fallback (used while the scrcpy control socket is restarting)
    def _adb_touch_fallback(self, client, action, x, y):
        g = getattr(client, "gesture", None)
        now = time.time()
        if action == A_DOWN:
            client.gesture = {"x0": x, "y0": y, "t0": now}
            return
        if action == A_CANCEL:
            client.gesture = None
            return
        if action != A_UP or not g:
            return
        client.gesture = None
        dur = int(max(50, min(8000, (now - g["t0"]) * 1000)))
        dist = ((x - g["x0"]) ** 2 + (y - g["y0"]) ** 2) ** 0.5
        if dist < 12 and dur < 700:
            cmd = "input tap %d %d" % (int(round(g["x0"])), int(round(g["y0"])))
        else:
            cmd = "input swipe %d %d %d %d %d" % (int(round(g["x0"])), int(round(g["y0"])),
                                                 int(round(x)), int(round(y)), dur)
        threading.Thread(target=lambda: adb_shell(cmd, timeout=20), daemon=True).start()

    def _adb_key_fallback(self, k):
        raw = str(k).lower()
        code = int(raw) if raw.isdigit() else KEYMAP.get(KEY_ALIASES.get(raw, raw))
        if code is None:
            return False
        threading.Thread(target=lambda: adb_shell("input keyevent %d" % code, timeout=15),
                         daemon=True).start()
        return True

    def _adb_text_fallback(self, s):
        if not re.fullmatch(r"[\x20-\x7e\n]*", s):
            return False
        payload = s.replace("\n", " ").replace(" ", "%s")
        if not payload:
            return False
        threading.Thread(target=lambda: adb_shell("input text " + _shq(payload), timeout=20),
                         daemon=True).start()
        return True

    # ---- mjpeg (legacy)
    def mjpeg(self, q):
        try:
            level = int(q.get("w") or 540)
        except ValueError:
            level = 540
        POWER.note_activity("mjpeg", wake=True)
        level = LEGACY.subscribe(level)
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, private")
        self.send_header("Pragma", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        # A dead or stalled client must not hold this handler thread forever.
        try:
            self.connection.settimeout(10.0)
        except OSError:
            pass
        seq = -1
        try:
            while True:
                seq, data = LEGACY.wait_frame(level, seq, timeout=5.0)
                if not data:
                    continue
                head = ("--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n"
                        % len(data)).encode()
                self.wfile.write(head + data + b"\r\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError, TimeoutError):
            pass
        finally:
            LEGACY.unsubscribe(level)
            POWER.note_activity("stream_end", wake=False)   # start the idle countdown at disconnect

    # ---- sync tab api (status/config/actions; never wakes the device)
    def sync_api(self, name, q):
        if self.command == "GET":
            if name == "sync/status":
                return self._send(200, json.dumps(sync_status(), ensure_ascii=False))
            if name == "sync/photos":
                return self._send(200, json.dumps(sync_photos_status(), ensure_ascii=False))
        elif self.command == "POST":
            if name == "sync/config":
                body = q.get("_body")
                if not isinstance(body, dict):
                    return self._send(400, json.dumps({"ok": False, "error": "JSON object body required"}))
                cur, _ = sync_conf_read()
                new, errors = _sync_validate_config(cur, body)
                if errors:
                    return self._send(400, json.dumps({"ok": False, "errors": errors,
                                                       "error": "; ".join(errors[:3]), "config": cur}, ensure_ascii=False))
                new = _sync_ordered(new)
                old_interval = cur.get("interval_min")
                _atomic_write(SYNC_CONF, json.dumps(new, ensure_ascii=False, indent=2) + "\n", 0o644)
                timer_changed = _sync_write_override(new["interval_min"])
                reload_rc = restart_rc = None
                if timer_changed:
                    reload_rc, ro, re_ = _run(["systemctl", "daemon-reload"], timeout=20)
                    restart_rc, so, se = _run(["systemctl", "try-restart", SYNC_TIMER], timeout=20)
                log("sync config saved: interval %s -> %s, timer_updated=%s reload=%s try-restart=%s" %
                    (old_interval, new["interval_min"], timer_changed, reload_rc, restart_rc))
                return self._send(200, json.dumps({"ok": True, "saved": True, "config": new,
                                                   "timer_updated": bool(timer_changed),
                                                   "interval_changed": old_interval != new["interval_min"],
                                                   "status": sync_status()}, ensure_ascii=False))
            if name == "sync/toggle":
                body = q.get("_body") if isinstance(q.get("_body"), dict) else {}
                en = body.get("enabled", q.get("enabled"))
                if isinstance(en, str):
                    en = en.strip().lower() in ("1", "true", "yes", "on")
                elif not isinstance(en, bool):
                    return self._send(400, json.dumps({"ok": False, "error": "enabled must be true/false"}))
                cmd = ["systemctl", "enable" if en else "disable", "--now", SYNC_TIMER]
                rc, out, err = _run(cmd, timeout=25)
                log("sync toggle: enabled=%s rc=%s" % (en, rc))
                res = {"ok": rc == 0, "enabled": en, "rc": rc,
                       "output": (out + err).strip()[:300], "status": sync_status()}
                return self._send(200 if rc == 0 else 500, json.dumps(res, ensure_ascii=False))
            if name == "sync/run":
                t0 = time.time()
                rc, out, err = _run(["systemctl", "start", SYNC_SERVICE], timeout=90)
                dur = round(time.time() - t0, 1)
                log("sync run: rc=%s %.1fs" % (rc, dur))
                res = {"ok": rc == 0, "rc": rc, "duration_s": dur,
                       "output": (out + err).strip()[:300], "status": sync_status()}
                return self._send(200 if rc == 0 else 500, json.dumps(res, ensure_ascii=False))
            if name == "sync/photos/restart":
                res = _sync_photos_restart()
                return self._send(200 if res.get("ok") else 502, json.dumps(res, ensure_ascii=False))
        if name in ("sync/status", "sync/photos", "sync/config", "sync/toggle", "sync/run", "sync/photos/restart"):
            return self._send(405, json.dumps({"ok": False, "error": "method not allowed"}))
        return self._send(404, json.dumps({"ok": False, "error": "unknown sync api"}))

    # ---- json api
    def api(self, path, q):
        name = path[len("/api/"):]
        if name.startswith("sync/"):
            try:
                return self.sync_api(name, q)
            except Exception as e:
                log("sync api error:", traceback.format_exc(limit=3)[-500:])
                return self._send(500, json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
        if name in ("tap", "swipe", "key", "text"):
            POWER.note_activity("api:" + name, wake=True)
        try:
            if name == "tap":
                x, y = STREAM.dev_to_stream(float(q["x"]), float(q["y"]))
                STREAM.tap(x, y)
                rc, msg = 0, "tap"
            elif name == "swipe":
                x1, y1 = STREAM.dev_to_stream(float(q["x1"]), float(q["y1"]))
                x2, y2 = STREAM.dev_to_stream(float(q["x2"]), float(q["y2"]))
                STREAM.swipe(x1, y1, x2, y2, q.get("duration", 250))
                rc, msg = 0, "swipe"
            elif name == "key":
                ok = STREAM.inject_key(q.get("name", ""))
                rc, msg = (0 if ok else 2), (q.get("name") or "unknown key")
            elif name == "text":
                _s = q.get("text", "")
                rc, msg = STREAM.text(_s)
                if rc and self._adb_text_fallback(_s):
                    rc, msg = 0, "adb input text"
            elif name == "quality":
                ok, msg = STREAM.set_quality(q.get("max_size", MAX_SIZE))
                rc = 0 if ok else 2
            elif name == "reset":
                STREAM.reset_video()
                rc, msg = 0, "reset"
            elif name == "connect":
                rc, msg = (0 if adb_connect() else 1), "connect " + SERIAL
            elif name == "screen_on":
                if not STREAM.inject_key("wake"):
                    POWER.wake("api:screen_on")
                rc, msg = 0, "wakeup"
            elif name == "rpc":
                return self._send(200, json.dumps({
                    "ok": True, "methods": RPC_METHODS, "https_url": HTTPS_URL,
                    "rest": ["GET /api/rpc/ui", "POST /api/rpc/tap", "POST /api/rpc/longpress",
                             "POST /api/rpc/swipe", "POST /api/rpc/text", "POST /api/rpc/key",
                             "POST /api/rpc/app", "GET /api/rpc/screenshot", "POST /rpc"]}))
            elif name.startswith("rpc/"):
                sub = name[4:]
                if sub == "screenshot":
                    return self.screenshot(q)
                if sub not in RPC_METHODS:
                    return self._send(404, json.dumps({"ok": False, "error": "unknown rpc method",
                                                       "methods": RPC_METHODS}))
                if sub == "ui" and str(q.get("format", "")).lower() == "xml":
                    xml, err, backend = device_ui_xml()
                    if not xml or "<hierarchy" not in xml:
                        return self._send(503, json.dumps({"ok": False, "error": err or "uiautomator dump failed"}))
                    return self._send(200, xml, "application/xml; charset=utf-8",
                                      extra={"X-UI-Backend": backend})
                code, res = rpc_action(sub, q)
                return self._send(code, json.dumps(res, ensure_ascii=False))
            else:
                return self._send(404, json.dumps({"ok": False, "error": "unknown api"}))
        except KeyError as e:
            return self._send(400, json.dumps({"ok": False, "error": "missing param %s" % e}))
        except Exception as e:
            return self._send(500, json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
        ok = rc == 0
        body = {"ok": ok, "rc": rc, "msg": (msg or "").strip()[:400], "action": name}
        return self._send(200 if ok else 400, json.dumps(body, ensure_ascii=False))


class Server(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    log("redroid-viewer 2.0 (scrcpy-server %s) starting" % SCRCPY_VERSION)
    if VIDEO_STREAM:
        threading.Thread(target=STREAM.run, daemon=True).start()
    else:
        threading.Thread(target=STREAM.meta_loop, daemon=True).start()  # keep status focus updated without the video session
        log("VIDEO_STREAM disabled: scrcpy H.264 session not started (RPC/screencap/MJPEG only)")
    if UI_DAEMON:
        threading.Thread(target=ui_daemon_loop, daemon=True).start()
    if AUTO_SLEEP_SECONDS > 0:
        threading.Thread(target=power_idle_loop, daemon=True).start()
        log("auto-sleep: %gs after last /mjpeg stream ends (AUTO_WAKE=%s)" % (AUTO_SLEEP_SECONDS, AUTO_WAKE))
    servers = {}

    def ensure():
        for ip in BIND_ADDRS:
            if ip in servers:
                continue
            try:
                srv = Server((ip, PORT), Handler)
            except OSError as e:
                log("bind %s:%d failed: %s (retry in 15s)" % (ip, PORT, e))
                continue
            servers[ip] = srv
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            log("listening on http://%s:%d" % (ip, PORT))

    ensure()
    while True:
        time.sleep(15)
        ensure()


if __name__ == "__main__":
    main()

