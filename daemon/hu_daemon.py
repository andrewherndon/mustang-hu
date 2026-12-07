#!/usr/bin/env python3
"""Head-unit daemon: the bridge between the React shell and the system.

The shell is a web page, so it cannot move windows or touch hardware. It talks
to this daemon over a WebSocket instead.

App slot
--------
The screen has one "app slot": the 16:9 area at the top (SLOT_RECT). The shell
(Chromium, the only tiled window) fills the screen behind it and keeps the dock
in the strip below. The current layout is either "home" (slot empty) or the id
of the app shown in the slot. Apps that are running but not shown are parked in
Sway's scratchpad, so they keep running (phone session, video, login, ...).

Apps (APPS below):
  * "aa"       Android Auto. OpenAuto opens an X11 window titled
               "openauto-video" while a phone is connected and closes it on
               disconnect. Not launched by us (aa-supervisor runs OpenAuto).
  * web apps   e.g. "stremio": a Chromium --app window with its own profile,
               launched on first use via hu-webapp, identified by its app_id.

All other OpenAuto windows (its menu "MainWindow", "Warning" pop-ups) are hidden.

Protocol (JSON text frames on ws://localhost:8765)
--------------------------------------------------
  daemon -> shell  {"type": "state",
                    "layout": "home" | <app id>,
                    "apps": {<id>: {"title": str, "running": bool}},
                    "aa": {"connected": bool},                 (same as apps.aa.running)
                    "aaRect": {x, y, width, height},           (the app slot, keyboard closed)
                    "keyboard": {"open": bool, "available": bool, "height": int},
                    "volume": {"level": 0..1, "muted": bool},     (default PipeWire output)
                    "brightness": 0..1,                          (panel backlight)
                    "androidApps": [{pkg, title, icon}],          (installed in Waydroid)
                    "androidFront": pkg | null, "androidRecent": [pkg],   (for the dock)
                    "media": {source, package, app, title, artist, album, playing} | null,
                    "location": {lat, lon, accuracy, speed, bearing, altitude, provider,
                                 source, time} | null,   (phone GPS via hu-phonelink; null if
                                                           none in the last LOCATION_MAX_AGE s)
                    "screen": {width, height}}
  shell -> daemon  {"type": "setLayout", "layout": "home" | <app id>}
                   Opening an app that is not running launches it first.
                   {"type": "keyboard", "open": bool}
                   The shell draws its own on-screen keyboard in the bottom
                   KEYBOARD_HEIGHT px; the app in the slot is shrunk to the
                   space above it. Only for web apps (Android Auto has its own).
                   {"type": "key", "text": "a"}  or  {"type": "key", "key": "BackSpace"}
                   Type into the app in the slot: focus it, then inject the key
                   with ydotool ("key": BackSpace, Return, Tab, Left, Right).
                   {"type": "setVolume", "level": 0..1} / {"type": "setMute", "muted": bool}
                   {"type": "setBrightness", "level": 0..1}
                   {"type": "launchAndroid", "pkg": "com.google.android.youtube"}
                   Start Android if needed, open the app and show Android in the slot.
                   {"type": "setSetting", "key": "androidPreload", "value": bool}
                   {"type": "setSlot", "y": 0 | 300}   app slot at the top (default) or bottom
                   {"type": "media", "action": "play-pause" | "next" | "previous"}
                   Control whatever Android is playing (Spotify, YouTube, ...).
Volume and brightness are also polled, so changes from the hardware volume
buttons (bound in Sway) reach the shell.

Rectangles are in physical screen pixels (Sway runs at scale 1).
"""
import asyncio
import json
import re
import logging
import os
import time

import websockets

HOST, PORT = "127.0.0.1", 8765
SCREEN = {"width": 2880, "height": 1920}
# 16:9 at full width leaves a 300 px strip below for the dock.
SLOT_RECT = {"x": 0, "y": 0, "width": 2880, "height": 1620}
# The shell's keyboard panel replaces the dock and takes the bottom of the screen;
# while it is open the app is resized to the space above it.
KEYBOARD_HEIGHT = 760

# Keys are injected with ydotool: a kernel-level (uinput) virtual keyboard, so
# every app sees ordinary key presses in the normal US layout. (wtype's
# temporary per-character keymap broke punctuation in Chromium's own UI.)
YDOTOOL_ENV = {**os.environ, "YDOTOOL_SOCKET": "/run/ydotool/socket"}
BACKLIGHT = "backlight"            # /sys/class/backlight/<name>
MIN_BRIGHTNESS = 0.03              # never let the screen go fully dark
POLL_SECONDS = 1.0
LOCATION_FILE = "/run/headunit/location.json"   # written by hu-phonelink (phone GPS)
LOCATION_MAX_AGE = 120                          # seconds; older fixes are not reported

# Android (Waydroid): installed apps come from the .desktop shortcuts Waydroid
# writes for every app; their icons are served by hu-ui-server at /android-icons/.
ANDROID_DESKTOP_DIR = os.path.expanduser("~/.local/share/applications")
ANDROID_HIDDEN = {"com.android.documentsui", "com.android.gallery3d", "org.lineageos.jelly",
                  "org.lineageos.recorder", "org.lineageos.etar", "com.android.contacts"}
ANDROID_POLL_SECONDS = 2.0

# Head-unit settings changed from the shell's settings sheet (persisted here).
SETTINGS_FILE = os.path.expanduser("~/.config/headunit/settings.json")
DEFAULT_SETTINGS = {
    "androidPreload": False,   # boot Android in the background at startup
    "androidSplit": True,      # Android Auto-style split: Maps one third, media/other app two thirds
}

# Split view inside Android (its display is a fixed 2880x1620). Built with
# Android 13's own split screen (WMShell `splitscreen moveToSideStage`); the
# divider only ever rests at one third or two thirds, the daemon puts it back.
SPLIT_LEFT_PKG = "com.google.android.apps.maps"           # always the left pane
SPLIT_DEFAULT_RIGHT = ("com.spotify.music", "com.google.android.apps.youtube.music")
ANDROID_W, ANDROID_H = 2880, 1620
SPLIT_SMALL = ANDROID_W // 3                              # 960: the narrow pane
SPLIT_TOLERANCE = 40                                      # px the divider may sit off its stop
WMSHELL = ("dumpsys", "activity", "service", "SystemUIService", "WMShell")

KEYCODES = {"BackSpace": 14, "Tab": 15, "Return": 28, "Left": 105, "Right": 106}   # linux/input-event-codes.h
AUTO_OPEN_AA = True   # switch to Android Auto when a phone connects

def web_app(title, url, profile):
    """A Chromium --app window. Its app_id is "chrome-<host>__<path>-<profile>",
    with "/" in the path turned into "_" and no port (e.g. www.chess.com/play
    -> "chrome-www.chess.com__play-Default"), so match on host and path."""
    rest = url.split("://", 1)[1]
    host, _, path = rest.partition("/")
    host = host.split(":")[0]                    # Chromium leaves the port out
    prefix = f"chrome-{host}__{path.replace('/', '_')}"
    return {
        "title": title,
        "match": lambda props, app_id, t, prefix=prefix: (app_id or "").startswith(prefix),
        "launch": f"hu-webapp {profile} {url}",
    }


# Order here is the order the shell shows them in.
APPS = {
    "aa": {
        "title": "Android Auto",
        "match": lambda props, app_id, title: props.get("class") == "autoapp" and title == "openauto-video",
        "launch": None,
    },
    "stremio": web_app("Stremio", "https://web.stremio.com/", "stremio"),
    "youtube": web_app("YouTube", "https://www.youtube.com/", "google"),
    "gmail": web_app("Gmail", "https://mail.google.com/", "google"),
    "calendar": web_app("Calendar", "https://calendar.google.com/", "google"),
    "chess": web_app("Chess.com", "https://www.chess.com/play", "chess"),
    # Offline chess vs Stockfish (ui/chess/), served by hu-ui-server on the Surface.
    "chess-offline": web_app("Chess", "http://localhost:8080/chess/", "chess-offline"),
    # Five in a row (gomoku), offline too (ui/gomoku/).
    "gomoku": web_app("Five in a Row", "http://localhost:8080/gomoku/", "gomoku"),
    # Android apps (Google Maps, ...) in Waydroid, GPU-accelerated; one window for all of Android.
    "android": {
        "title": "Android",
        "match": lambda props, app_id, title: app_id == "Waydroid",
        "launch": "hu-android",
    },
    # A normal browser window (tabs, address bar); plain Chromium windows have app_id "chromium".
    "browser": {
        "title": "Chrome",
        "match": lambda props, app_id, title: app_id == "chromium",
        "launch": "hu-webapp browser --browser https://www.google.com/",
    },
}

log = logging.getLogger("hu-daemon")


class Daemon:
    def __init__(self):
        self.windows = {}        # app id -> Sway container id of its window
        self.layout = "home"
        self.clients = set()
        self.launching = set()   # app ids launched but whose window has not appeared yet
        self.keyboard = False
        # The app most recently asked for and when: some apps (Waydroid) show a
        # splash window, close it and open the real one; that window should
        # still be shown even though the layout fell back to "home" meanwhile.
        self.wanted = (None, 0.0)
        self.scanning = False    # picking up existing windows at startup (no auto-open)
        self.volume = {"level": 0.0, "muted": False}
        self.brightness = 1.0
        self.max_brightness = int(open(f"/sys/class/backlight/{BACKLIGHT}/max_brightness").read())
        self.type_lock = asyncio.Lock()   # keeps injected keystrokes in order
        self.android_apps = []            # [{"pkg", "title", "icon"}]
        self.launch_seq = 0               # newest Android launch request wins
        self.android_front = None         # package of the Android app in front
        # The app slot; a shell design may move it to the bottom of the screen
        # (setSlot). Size stays 2880x1620: Android's display is fixed at that size.
        self.slot = dict(SLOT_RECT)
        self.android_recent = []          # recently used Android apps, newest first
        self.android_booting = False      # Android is starting; the shell shows a loading screen
        self.android_lock = asyncio.Lock()
        try:
            self.settings = {**DEFAULT_SETTINGS, **json.load(open(SETTINGS_FILE))}
        except (OSError, ValueError):
            self.settings = dict(DEFAULT_SETTINGS)
        self.media = None                 # what Android is playing, if anything
        self.location = None              # latest phone GPS fix, if recent
        # Split view: which app is on the right and which pane is the big one.
        self.split = {"active": False, "left": SPLIT_LEFT_PKG, "right": None, "big": "right"}
        self.split_lock = asyncio.Lock()  # one split change at a time (focus events are ignored meanwhile)

    # ---------- state ----------
    def state(self):
        return {
            "type": "state",
            "layout": self.layout,
            "apps": {app: {"title": spec["title"], "running": app in self.windows}
                     for app, spec in APPS.items()},
            "aa": {"connected": "aa" in self.windows},
            "aaRect": self.slot,
            "keyboard": {"open": self.keyboard, "available": self.keyboard_available(),
                         "height": KEYBOARD_HEIGHT},
            "volume": self.volume,
            "brightness": self.brightness,
            "androidApps": self.android_apps,
            "androidBooting": self.android_booting,
            "androidFront": self.android_front,
            "androidRecent": self.android_recent,
            "settings": self.settings,
            "media": self.media,
            "location": self.location,
            "split": self.split,
            "screen": SCREEN,
        }

    def keyboard_available(self):
        """A keyboard makes sense for a web app shown in the slot."""
        return self.layout in self.windows and APPS[self.layout]["launch"] is not None

    def slot_rect(self):
        if self.keyboard:
            return {**self.slot, "y": 0, "height": SCREEN["height"] - KEYBOARD_HEIGHT}
        return self.slot

    async def broadcast(self):
        message = json.dumps(self.state())
        for ws in list(self.clients):
            try:
                await ws.send(message)
            except websockets.ConnectionClosed:
                self.clients.discard(ws)

    # ---------- sway ----------
    @staticmethod
    async def sway(command):
        proc = await asyncio.create_subprocess_exec(
            "swaymsg", command,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, _ = await proc.communicate()
        if proc.returncode != 0:
            log.warning("swaymsg %r failed: %s", command, out.decode().strip())

    async def window_rect(self, con):
        """Current rect of a Sway container, or None if not visible."""
        proc = await asyncio.create_subprocess_exec(
            "swaymsg", "-r", "-t", "get_tree", stdout=asyncio.subprocess.PIPE)
        out, _ = await proc.communicate()
        stack = [json.loads(out)]
        while stack:
            n = stack.pop()
            if n.get("id") == con:
                return n["rect"] if n.get("visible") else None
            stack += n.get("nodes", []) + n.get("floating_nodes", [])
        return None

    async def place(self, app, con):
        """Show one app's window in the slot."""
        r = self.slot_rect()
        command = (f"[con_id={con}] move to workspace current, floating enable, border none, "
                   f"resize set {r['width']} {r['height']}, "
                   f"move absolute position {r['x']} {r['y']}, focus")
        # Apps (OpenAuto in particular) may resize themselves right after
        # appearing, so re-apply the placement a few times while they settle.
        # Only touch the window when it is not already exactly in place: every
        # move/resize is a configure event, which Android (Waydroid) reacts to
        # with a visible glitch (its notification shade flashes).
        for wait in (0, 0.5, 1.0, 1.5):          # checked at 0, 0.5, 1.5, 3 s
            await asyncio.sleep(wait)
            if self.windows.get(app) != con or self.layout != app:
                return
            cur = await self.window_rect(con)
            if cur and all(cur[k] == r[k] for k in ("x", "y", "width", "height")):
                continue
            await self.sway(command)

    async def apply_layout(self):
        for app, con in list(self.windows.items()):
            if app != self.layout:
                await self.sway(f"[con_id={con}] move scratchpad")
        if self.layout == "home":
            await self.sway("[tiling] focus")      # the shell (Chromium) is the only tiled window
        elif self.layout in self.windows:
            await self.place(self.layout, self.windows[self.layout])

    async def set_layout(self, layout):
        if layout != "home" and layout not in APPS:
            return
        if layout == "android" and "android" not in self.windows and not self.android_booting:
            asyncio.create_task(self.open_android())
            return
        if layout != "home" and layout not in self.windows:
            launch = APPS[layout]["launch"]
            if launch is None:
                layout = "home"                   # Android Auto: nothing to show without a phone
            elif layout not in self.launching:
                log.info("launching %s", layout)
                self.launching.add(layout)
                await self.sway(f"exec {launch}")
        self.layout = layout
        self.wanted = (layout, time.monotonic())
        self.keyboard = False                     # the keyboard belongs to one app session
        log.info("layout -> %s", layout)
        await self.broadcast()
        # In the background: placement retries for a few seconds and must not
        # block the Sway event stream or other clients meanwhile.
        asyncio.create_task(self.apply_layout())

    def identify(self, con):
        props = con.get("window_properties") or {}
        app_id = con.get("app_id")
        title = con.get("name") or props.get("title")
        for app, spec in APPS.items():
            if spec["match"](props, app_id, title):
                return app
        if props.get("class") == "autoapp":
            return "openauto-other"
        return None

    async def on_window(self, change, con):
        app = self.identify(con)
        if app is None:
            return
        if app == "openauto-other":
            # OpenAuto's menu ("MainWindow"), "Warning" pop-ups etc.: the shell replaces them.
            if change in ("new", "title") and con.get("scratchpad_state", "none") == "none":
                await self.sway(f"[con_id={con['id']}] move scratchpad")
            return

        if change in ("new", "title") and self.windows.get(app) != con["id"]:
            log.info("%s window appeared (%s)", app, con["id"])
            self.windows[app] = con["id"]
            self.launching.discard(app)
            wanted_app, wanted_at = self.wanted
            if app == "aa" and AUTO_OPEN_AA and not self.scanning:
                await self.set_layout("aa")
            elif app == wanted_app and time.monotonic() - wanted_at < 30 and self.layout == "home":
                await self.set_layout(app)
            else:
                await self.broadcast()
                asyncio.create_task(self.apply_layout())
        elif change == "close" and self.windows.get(app) == con["id"]:
            log.info("%s window closed", app)
            del self.windows[app]
            if app == "android" and self.android_booting:
                await self.broadcast()                # Waydroid's splash window; the real one follows
                return
            if self.layout == app:
                wanted = self.wanted
                await self.set_layout("home")
                self.wanted = wanted                  # a replacement window may follow
            else:
                await self.broadcast()

    async def scan_existing(self):
        """Pick up windows that already exist when the daemon starts."""
        proc = await asyncio.create_subprocess_exec(
            "swaymsg", "-r", "-t", "get_tree", stdout=asyncio.subprocess.PIPE)
        out, _ = await proc.communicate()

        def walk(node):
            yield node
            for child in node.get("nodes", []) + node.get("floating_nodes", []):
                yield from walk(child)

        self.scanning = True      # a daemon restart is not a new phone connection
        for node in walk(json.loads(out)):
            if node.get("type") in ("con", "floating_con") and node.get("pid"):
                await self.on_window("new", node)
        self.scanning = False

    async def watch_sway(self):
        while True:
            proc = await asyncio.create_subprocess_exec(
                "swaymsg", "-r", "-m", "-t", "subscribe", '["window"]',
                stdout=asyncio.subprocess.PIPE)
            async for line in proc.stdout:
                try:
                    event = json.loads(line)
                    await self.on_window(event.get("change"), event.get("container") or {})
                except Exception:
                    log.exception("bad sway event")
            log.warning("sway subscription ended; retrying")
            await asyncio.sleep(2)

    # ---------- on-screen keyboard (drawn by the shell, typed via ydotool) ----------
    async def set_keyboard(self, open_):
        open_ = bool(open_) and self.keyboard_available()
        if open_ == self.keyboard:
            return
        self.keyboard = open_
        log.info("keyboard %s", "open" if open_ else "closed")
        await self.broadcast()
        asyncio.create_task(self.apply_layout())   # resize the app around the keyboard

    async def type_key(self, msg):
        """Inject one key into the app in the slot.

        Tapping the keyboard focuses the shell, so first hand focus back to the
        app; Chromium keeps the caret in the text field it had focused."""
        if not self.keyboard or self.layout not in self.windows:
            return
        text, key = msg.get("text"), msg.get("key")
        if isinstance(text, str) and text and text.isascii() and text.isprintable():
            args = ["type", "--key-delay", "2", "--key-hold", "2", "--", text]
        elif key in KEYCODES:
            code = KEYCODES[key]
            args = ["key", "--key-delay", "2", f"{code}:1", f"{code}:0"]
        else:
            return
        async with self.type_lock:
            await self.sway(f"[con_id={self.windows[self.layout]}] focus")
            proc = await asyncio.create_subprocess_exec(
                "ydotool", *args, env=YDOTOOL_ENV, stderr=asyncio.subprocess.PIPE)
            _, err = await proc.communicate()
            if proc.returncode != 0:
                log.warning("ydotool %s failed: %s", args, err.decode().strip())

    # ---------- volume (PipeWire via wpctl) and brightness (logind) ----------
    @staticmethod
    async def cmd(*args):
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await proc.communicate()
        if proc.returncode != 0:
            log.warning("%s failed: %s", args, err.decode().strip())
        return out.decode().strip()

    async def read_volume(self):
        out = await self.cmd("wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@")   # "Volume: 0.45 [MUTED]"
        try:
            return {"level": min(float(out.split()[1]), 1.0), "muted": "MUTED" in out}
        except (IndexError, ValueError):
            return self.volume

    def read_brightness(self):
        raw = int(open(f"/sys/class/backlight/{BACKLIGHT}/brightness").read())
        return round(raw / self.max_brightness, 3)

    async def set_volume(self, level):
        level = max(0.0, min(1.0, float(level)))
        await self.cmd("wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", f"{level:.3f}")
        if level > 0 and self.volume["muted"]:
            await self.cmd("wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "0")
        await self.refresh_controls()

    async def set_mute(self, muted):
        await self.cmd("wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "1" if muted else "0")
        await self.refresh_controls()

    async def set_brightness(self, level):
        level = max(MIN_BRIGHTNESS, min(1.0, float(level)))
        # logind lets the active session's user set the backlight without root.
        await self.cmd("busctl", "call", "org.freedesktop.login1", "/org/freedesktop/login1/session/auto",
                       "org.freedesktop.login1.Session", "SetBrightness", "ssu",
                       "backlight", BACKLIGHT, str(round(level * self.max_brightness)))
        await self.refresh_controls()

    @staticmethod
    def read_location():
        try:
            with open(LOCATION_FILE) as f:
                loc = json.load(f)
        except (OSError, ValueError):
            return None
        return loc if time.time() - loc.get("time", 0) < LOCATION_MAX_AGE else None

    async def refresh_controls(self):
        volume, brightness = await self.read_volume(), self.read_brightness()
        location = self.read_location()
        if volume != self.volume or brightness != self.brightness or location != self.location:
            self.volume, self.brightness, self.location = volume, brightness, location
            await self.broadcast()

    async def poll_controls(self):
        while True:
            try:
                await self.refresh_controls()
            except Exception:
                log.exception("polling volume/brightness failed")
            await asyncio.sleep(POLL_SECONDS)

    # ---------- Android apps and media (Waydroid) ----------
    @staticmethod
    def read_android_apps():
        apps = []
        try:
            names = sorted(os.listdir(ANDROID_DESKTOP_DIR))
        except FileNotFoundError:
            return apps
        for name in names:
            if not (name.startswith("waydroid.") and name.endswith(".desktop")):
                continue
            pkg = name[len("waydroid."):-len(".desktop")]
            if pkg in ANDROID_HIDDEN:
                continue
            title = pkg
            with open(os.path.join(ANDROID_DESKTOP_DIR, name), errors="replace") as f:
                for line in f:
                    if line.startswith("Name="):
                        title = line[5:].strip()
                        break
            apps.append({"pkg": pkg, "title": title, "icon": f"/android-icons/{pkg}.png"})
        return sorted(apps, key=lambda a: a["title"].lower())

    async def android_shell(self, *args, timeout=8):
        proc = await asyncio.create_subprocess_exec(
            "sudo", "-n", "waydroid", "shell", "--", *args,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            return ""
        return out.decode(errors="replace")

    def parse_media(self, dump):
        """Pick the playing (else most recently active) session from `dumpsys media_session`."""
        sessions, cur = [], None
        for raw in dump.splitlines():
            line = raw.strip()
            if line.startswith("package="):
                cur = {"package": line[8:], "state": None, "description": None, "active": False}
                sessions.append(cur)
            elif cur is None:
                continue
            elif line.startswith("active="):
                cur["active"] = line.endswith("true")
            elif line.startswith("state=PlaybackState {state="):
                cur["state"] = int(line.split("state=")[2].split(",")[0])
            elif line.startswith("metadata:") and "description=" in line:
                cur["description"] = line.split("description=", 1)[1]
        sessions = [x for x in sessions if x["description"] and x["description"] != "null"]
        if not sessions:
            return None
        x = sorted(sessions, key=lambda x: (x["state"] != 3, not x["active"]))[0]   # 3 = STATE_PLAYING
        parts = [p.strip() for p in x["description"].split(",")]
        titles = {a["pkg"]: a["title"] for a in self.android_apps}
        return {"source": "android", "package": x["package"], "app": titles.get(x["package"], x["package"]),
                "title": parts[0], "artist": parts[1] if len(parts) > 1 else "",
                "album": parts[2] if len(parts) > 2 else "", "playing": x["state"] == 3}

    def note_android_front(self, pkg):
        """Track the app in front and the recently used list (for the dock).
        Only apps with a home-screen entry count (not launchers, Settings dialogs...)."""
        if pkg and not any(a["pkg"] == pkg for a in self.android_apps):
            pkg = None
        changed = pkg != self.android_front
        self.android_front = pkg
        if pkg and (not self.android_recent or self.android_recent[0] != pkg):
            self.android_recent = [pkg] + [p for p in self.android_recent if p != pkg][:7]
            changed = True
        return changed

    async def poll_android(self):
        while True:
            try:
                apps = self.read_android_apps()
                media = None
                front_changed = False
                if "android" in self.windows:
                    media = self.parse_media(await self.android_shell("dumpsys", "media_session"))
                    front_changed = self.note_android_front(await self.resumed_android_package())
                    await self.enforce_split()
                elif self.android_recent or self.android_front:
                    self.android_recent, self.android_front, front_changed = [], None, True
                if apps != self.android_apps or media != self.media or front_changed:
                    self.android_apps, self.media = apps, media
                    await self.broadcast()
            except Exception:
                log.exception("polling Android failed")
            await asyncio.sleep(ANDROID_POLL_SECONDS)

    async def resumed_android_package(self):
        out = await self.android_shell("dumpsys", "activity", "activities", timeout=4)
        for line in out.splitlines():
            if "mResumedActivity" in line or "topResumedActivity" in line:
                for word in line.split():
                    if "/" in word:
                        return word.split("/")[0]
        return None

    async def start_android_app(self, pkg):
        """Bring an app to the front inside Android. (`waydroid app launch`
        would close and reopen the whole Android window, which flashes the
        notification shade and briefly shows the wrong size.)"""
        comp = getattr(self, "_components", {}).get(pkg)
        if not comp:
            out = await self.android_shell("cmd", "package", "resolve-activity", "--brief",
                                           "-c", "android.intent.category.LAUNCHER", pkg)
            lines = [l.strip() for l in out.splitlines() if "/" in l]
            comp = lines[-1] if lines else None
            if comp:
                self._components = {**getattr(self, "_components", {}), pkg: comp}
        if comp:
            await self.android_shell("am", "start", "-n", comp)
        else:
            await self.cmd("waydroid", "app", "launch", pkg)    # fallback

    # ---------- split view (Android Auto-style tiling inside Android) ----------
    def split_enabled(self):
        return self.settings.get("androidSplit") and any(a["pkg"] == SPLIT_LEFT_PKG for a in self.android_apps)

    def split_right_default(self):
        """The app for the right pane when none was chosen: last right app, a music app, else a recent one."""
        installed = {a["pkg"] for a in self.android_apps}
        if self.split["right"] in installed:
            return self.split["right"]
        for pkg in SPLIT_DEFAULT_RIGHT + tuple(self.android_recent):
            if pkg in installed and pkg != SPLIT_LEFT_PKG:
                return pkg
        return None

    async def android_tasks(self):
        """App tasks in Android: pkg -> {"id", "visible", "mode", "bounds": (l, t, r, b)}."""
        out = await self.android_shell("dumpsys", "activity", "activities", timeout=5)
        tasks = {}
        for m in re.finditer(r"\* Task\{\w+ #(\d+) [^\n]*?A=\d+:([\w.]+)[^\n]*?visible=(\w+)[^\n]*?mode=([\w-]+)", out):
            if m.group(2) in tasks:
                continue
            b = re.search(r"mBounds=Rect\((\d+), (\d+) - (\d+), (\d+)\)", out[m.end():m.end() + 4000])
            tasks[m.group(2)] = {"id": int(m.group(1)), "visible": m.group(3) == "true", "mode": m.group(4),
                                 "bounds": tuple(map(int, b.groups())) if b else None}
        return tasks

    def split_divider(self, tasks):
        """x of the divider when Maps (left) and the right app are side by side, else None."""
        l, r = tasks.get(self.split["left"]), tasks.get(self.split["right"])
        if not (l and r and l["visible"] and r["visible"] and l["bounds"] and r["bounds"]
                and l["mode"] == r["mode"] == "multi-window"):
            return None
        if l["bounds"][0] != 0 or r["bounds"][2] != ANDROID_W:
            return None
        return (l["bounds"][2] + r["bounds"][0]) // 2

    async def wait_task(self, pkg, tries=12):
        for _ in range(tries):
            if pkg in await self.android_tasks():
                return True
            await asyncio.sleep(0.25)
        return False

    async def snap_divider(self, x):
        """Drag the split divider to its stop for the big pane (one third or two thirds)."""
        target = SPLIT_SMALL if self.split["big"] == "right" else ANDROID_W - SPLIT_SMALL
        if abs(x - target) > SPLIT_TOLERANCE:
            await self.android_shell("input", "swipe", str(x), str(ANDROID_H // 2), str(target), str(ANDROID_H // 2), "450")
            await asyncio.sleep(0.6)

    async def show_split(self, right, big):
        """Maps on the left, `right` on the right, `big` pane two thirds wide. Builds the
        split if it isn't there (right app first, Maps in front, right into the side stage)."""
        if not right:
            return False
        async with self.split_lock:
            self.split = {**self.split, "right": right, "big": big}
            x = None
            for _ in range(2):
                tasks = await self.android_tasks()
                x = self.split_divider(tasks)
                if x is not None:
                    break
                await self.start_android_app(right)
                await self.wait_task(right)
                await self.start_android_app(SPLIT_LEFT_PKG)
                await self.wait_task(SPLIT_LEFT_PKG)
                await asyncio.sleep(0.5)
                tasks = await self.android_tasks()
                if right in tasks:
                    await self.android_shell(*WMSHELL, "splitscreen", "moveToSideStage", str(tasks[right]["id"]), "1")
                await asyncio.sleep(1.2)
            if x is None:
                log.warning("split view: could not put %s next to Maps", right)
                self.split["active"] = False
            else:
                await self.snap_divider(x)
                # focus the big pane, so the first touch on the narrow one counts as a switch
                await self.start_android_app(self.split[big])
                await asyncio.sleep(0.3)
                self.split["active"] = True
                log.info("split view: maps | %s (%s big)", right, big)
        await self.broadcast()
        return self.split["active"]

    async def exit_split(self):
        async with self.split_lock:
            tasks = await self.android_tasks()
            for pkg in (self.split["right"], self.split["left"]):
                if pkg in tasks:
                    await self.android_shell(*WMSHELL, "splitscreen", "removeFromSideStage", str(tasks[pkg]["id"]))
            self.split["active"] = False
        await self.broadcast()

    async def on_android_focus(self, pkg):
        """Touching the narrow pane makes it the big one, like Android Auto."""
        if (not self.split_enabled() or not self.split["active"] or self.split_lock.locked()
                or self.layout != "android" or self.android_booting):
            return
        side = "left" if pkg == self.split["left"] else "right" if pkg == self.split["right"] else None
        if side and side != self.split["big"]:
            await self.show_split(self.split["right"], side)

    async def watch_android_focus(self):
        """Follow which Android app the user last touched (event log, no polling)."""
        while True:
            if "android" not in self.windows:
                await asyncio.sleep(2)
                continue
            proc = await asyncio.create_subprocess_exec(
                "sudo", "-n", "waydroid", "shell", "--", "logcat", "-b", "events", "-T", "1",
                "-s", "wm_set_resumed_activity", "wm_on_top_resumed_gained_called",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            async for raw in proc.stdout:
                m = re.search(r"(?:wm_set_resumed_activity|wm_on_top_resumed_gained_called): \[[^,]*,([\w.]+)/",
                              raw.decode(errors="replace"))
                if m:
                    asyncio.create_task(self.on_android_focus(m.group(1)))
            await proc.wait()
            await asyncio.sleep(2)

    async def enforce_split(self):
        """Keep the divider rigid: put it back at its stop, rebuild the split if it was dragged away."""
        if (not self.split_enabled() or not self.split["active"] or self.split_lock.locked()
                or self.layout != "android" or self.android_booting):
            return
        x = self.split_divider(await self.android_tasks())
        if x is None:
            await self.show_split(self.split["right"], self.split["big"])
        else:
            target = SPLIT_SMALL if self.split["big"] == "right" else ANDROID_W - SPLIT_SMALL
            if abs(x - target) > SPLIT_TOLERANCE:
                async with self.split_lock:
                    await self.snap_divider(x)

    async def android_ready(self):
        return (await self.android_shell("getprop", "sys.boot_completed", timeout=3)).strip() == "1"

    async def ensure_android(self):
        """Make sure Android is booted and its window exists. While it starts,
        androidBooting is set so the shell can show a loading screen in the
        slot. Returns True when Android is ready."""
        async with self.android_lock:
            if "android" in self.windows and await self.android_ready():
                return True
            self.android_booting = True
            self.layout = "android"                    # the slot shows the loading screen
            await self.broadcast()
            try:
                if "android" not in self.windows:
                    await self.sway("exec hu-android")
                for _ in range(180):                    # up to ~90 s on a cold start
                    if "android" in self.windows and await self.android_ready():
                        break
                    await asyncio.sleep(0.5)
                else:
                    log.warning("Android did not start in time")
                    return False
                await asyncio.sleep(1)                  # let the launcher settle
                return True
            finally:
                self.android_booting = False

    async def open_android(self):
        """Show Android itself (the "Android" tile)."""
        if await self.ensure_android():
            if self.split_enabled():
                await self.show_split(self.split_right_default(), self.split["big"])
            self.layout = "home"                        # force a fresh placement
            await self.set_layout("android")
        else:
            await self.set_layout("home")

    async def launch_android(self, pkg):
        """Open an Android app: start Android if needed (loading screen meanwhile),
        bring the app to the front, then show Android. Rapid taps: only the
        newest request is carried out."""
        if not any(a["pkg"] == pkg for a in self.android_apps):
            return
        self.launch_seq += 1
        mine = self.launch_seq
        if not await self.ensure_android():
            await self.set_layout("home")
            return
        if mine != self.launch_seq:
            return                                         # a newer tap took over
        if self.split_enabled():
            if pkg == SPLIT_LEFT_PKG:
                right, big = self.split_right_default(), "left"
            else:
                right, big = pkg, "right"
            if right and await self.show_split(right, big):
                self.note_android_front(pkg)
                if mine == self.launch_seq:
                    if self.layout == "android":
                        asyncio.create_task(self.apply_layout())
                    else:
                        await self.set_layout("android")
                return
        await self.start_android_app(pkg)
        for _ in range(12):                                # up to ~3 s
            if mine != self.launch_seq:
                return
            if await self.resumed_android_package() == pkg:
                self.note_android_front(pkg)
                break
            await asyncio.sleep(0.25)
        if mine == self.launch_seq:
            if self.layout == "android":
                asyncio.create_task(self.apply_layout())
            else:
                await self.set_layout("android")

    async def preload_android(self):
        """Boot Android in the background at startup (setting androidPreload):
        the session only, no window, so it doesn't cover the shell."""
        await asyncio.sleep(8)                              # let the shell and OpenAuto start first
        if not self.settings.get("androidPreload") or "android" in self.windows:
            return
        status = (await self.cmd("waydroid", "status"))
        if "RUNNING" not in status.split("Session:")[-1].split("\n")[0]:
            log.info("preloading Android")
            await self.sway("exec waydroid session start")

    async def set_setting(self, key, value):
        if key not in DEFAULT_SETTINGS or type(value) is not type(DEFAULT_SETTINGS[key]):
            return
        self.settings[key] = value
        os.makedirs(os.path.dirname(SETTINGS_FILE), exist_ok=True)
        with open(SETTINGS_FILE, "w") as f:
            json.dump(self.settings, f)
        await self.broadcast()
        if key == "androidPreload" and value:
            asyncio.create_task(self.preload_android())
        if key == "androidSplit":
            if value and "android" in self.windows:
                asyncio.create_task(self.show_split(self.split_right_default(), self.split["big"]))
            elif not value and self.split["active"]:
                asyncio.create_task(self.exit_split())

    async def media_control(self, action):
        if action in ("play-pause", "next", "previous") and "android" in self.windows:
            await self.android_shell("cmd", "media_session", "dispatch", action)
            await asyncio.sleep(0.4)
            self.media = self.parse_media(await self.android_shell("dumpsys", "media_session"))
            await self.broadcast()

    # ---------- websocket ----------
    async def handle_client(self, ws):
        self.clients.add(ws)
        log.info("shell connected (%d)", len(self.clients))
        try:
            await ws.send(json.dumps(self.state()))
            async for raw in ws:
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if msg.get("type") == "setLayout":
                    await self.set_layout(msg.get("layout"))
                elif msg.get("type") == "keyboard":
                    await self.set_keyboard(msg.get("open"))
                elif msg.get("type") == "key":
                    await self.type_key(msg)
                elif msg.get("type") == "setVolume" and isinstance(msg.get("level"), (int, float)):
                    await self.set_volume(msg["level"])
                elif msg.get("type") == "setMute":
                    await self.set_mute(bool(msg.get("muted")))
                elif msg.get("type") == "launchAndroid" and isinstance(msg.get("pkg"), str):
                    asyncio.create_task(self.launch_android(msg["pkg"]))
                elif msg.get("type") == "setSlot" and msg.get("y") in (0, SCREEN["height"] - SLOT_RECT["height"]):
                    if self.slot["y"] != msg["y"]:
                        self.slot = {**SLOT_RECT, "y": msg["y"]}
                        await self.broadcast()
                        asyncio.create_task(self.apply_layout())
                elif msg.get("type") == "setSetting":
                    await self.set_setting(msg.get("key"), msg.get("value"))
                elif msg.get("type") == "media":
                    await self.media_control(msg.get("action"))
                elif msg.get("type") == "setBrightness" and isinstance(msg.get("level"), (int, float)):
                    await self.set_brightness(msg["level"])
        except websockets.ConnectionClosed:
            pass                                   # shell reloaded or went away
        finally:
            self.clients.discard(ws)

    async def run(self):
        await self.scan_existing()
        await self.refresh_controls()
        asyncio.create_task(self.poll_controls())
        self.android_apps = self.read_android_apps()
        asyncio.create_task(self.poll_android())
        asyncio.create_task(self.preload_android())
        asyncio.create_task(self.watch_android_focus())
        async with websockets.serve(self.handle_client, HOST, PORT):
            log.info("listening on ws://%s:%d", HOST, PORT)
            await self.watch_sway()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(Daemon().run())
