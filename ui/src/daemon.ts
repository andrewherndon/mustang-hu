import { useCallback, useEffect, useRef, useState } from "react";
import type { KeyPress } from "./components/Keyboard";
import { setCarLocation } from "./weather";

/** Mirrors the daemon protocol (daemon/hu_daemon.py). Rects are physical pixels. */
/** App ids come from the daemon's APPS registry ("aa", "stremio", "youtube", ...). */
export type AppId = string;
/** "home", or the app shown in the slot (the 16:9 area above the dock). */
export type Layout = "home" | AppId;
export interface Rect { x: number; y: number; width: number; height: number }
export interface AppState { title: string; running: boolean }
export interface AndroidApp { pkg: string; title: string; icon: string }
export interface Media {
  source: "android"; package: string; app: string;
  title: string; artist: string; album: string; playing: boolean;
}
export interface Location {
  lat: number; lon: number; accuracy: number;
  speed: number | null; bearing: number | null; altitude: number | null;
  provider: string; source: "phone"; time: number;
}
export type MediaAction = "play-pause" | "next" | "previous";

/** Android app icons are served by hu-ui-server on the Surface (also from the dev server). */
export const ANDROID_ICON_BASE = "http://localhost:8080";

export interface DaemonState {
  aa: { connected: boolean };
  apps: Record<AppId, AppState>;
  layout: Layout;
  aaRect: Rect;
  /** The shell's keyboard: open, allowed for the current app, height in physical px. */
  keyboard: { open: boolean; available: boolean; height: number };
  /** Default audio output (0..1) and panel backlight (0..1). */
  volume: { level: number; muted: boolean };
  brightness: number;
  /** Apps installed in Android (Waydroid) and what Android is playing. */
  androidApps: AndroidApp[];
  media: Media | null;
  /** Android is starting up (the slot shows a loading screen). */
  androidBooting: boolean;
  /** Android app in front and recently used Android apps (newest first). */
  androidFront: string | null;
  androidRecent: string[];
  settings: { androidPreload: boolean; androidSplit: boolean };
  /** Android Auto-style split inside Android: Maps on the left, `right` app beside it. */
  split: { active: boolean; left: string; right: string | null; big: "left" | "right" };
  /** Phone GPS (hu-phonelink), null when no recent fix. Speed m/s, bearing degrees. */
  location?: Location | null;
  screen: { width: number; height: number };
}

const DAEMON_URL = "ws://localhost:8765";

function MOCK_ANDROID_APPS(): AndroidApp[] {
  if (!new URLSearchParams(location.search).has("mock")) return [];
  return ["Maps", "Spotify", "YouTube", "Play Store", "Waze", "Messages"].map((title) => ({
    pkg: `mock.${title.toLowerCase().replace(/\s/g, "")}`, title, icon: "",
  }));
}

/** Defaults match the Surface; used until the daemon answers, and in mock mode. */
export const DEFAULT_STATE: DaemonState = {
  aa: { connected: false },
  apps: {
    aa: { title: "Android Auto", running: false },
    stremio: { title: "Stremio", running: false },
    youtube: { title: "YouTube", running: false },
    gmail: { title: "Gmail", running: false },
    calendar: { title: "Calendar", running: false },
    chess: { title: "Chess.com", running: false },
    "chess-offline": { title: "Chess", running: false },
    gomoku: { title: "Five in a Row", running: false },
    android: { title: "Android", running: false },
    browser: { title: "Chrome", running: false },
  },
  layout: "home",
  aaRect: { x: 0, y: 0, width: 2880, height: 1620 },
  keyboard: { open: false, available: false, height: 760 },
  volume: { level: 0.5, muted: false },
  brightness: 0.6,
  androidApps: MOCK_ANDROID_APPS(),
  media: null,
  androidBooting: false,
  androidFront: null,
  androidRecent: [],
  settings: { androidPreload: false, androidSplit: true },
  split: { active: false, left: "com.google.android.apps.maps", right: null, big: "right" },
  screen: { width: 2880, height: 1920 },
};

/**
 * Mock mode (open the app with ?mock) simulates the daemon so the UI can be
 * designed in a desktop browser on the Mac: a phone can be "connected" from
 * the dev toolbar and layout changes apply locally.
 */
export const MOCK = new URLSearchParams(location.search).has("mock");

/** Mock-only URL switches for screenshots: &layout=<app> &aa &media &kb */
function mockInitial(): DaemonState {
  const q = new URLSearchParams(location.search);
  if (!MOCK) return DEFAULT_STATE;
  const s: DaemonState = { ...DEFAULT_STATE };
  if (q.has("aa")) s.aa = { connected: true };
  const layout = q.get("layout");
  if (layout) {
    s.layout = layout;
    if (s.apps[layout]) s.apps = { ...s.apps, [layout]: { ...s.apps[layout], running: true } };
    s.keyboard = { ...s.keyboard, available: layout !== "aa", open: q.has("kb") };
  }
  if (q.has("media")) {
    s.media = { source: "android", package: "mock.spotify", app: "Spotify", title: "Midnight City", artist: "M83", album: "Hurry Up, We're Dreaming", playing: true };
    s.androidRecent = ["mock.spotify", "mock.maps"];
  }
  return s;
}

export function useDaemon() {
  const [state, setState] = useState<DaemonState>(mockInitial);
  const [online, setOnline] = useState(MOCK);
  const ws = useRef<WebSocket | null>(null);

  useEffect(() => {
    if (MOCK) return;
    let closed = false;
    let retry: number | undefined;

    const connect = () => {
      const socket = new WebSocket(DAEMON_URL);
      ws.current = socket;
      socket.onopen = () => setOnline(true);
      socket.onmessage = (e) => {
        const msg = JSON.parse(e.data);
        if (msg.type === "state") {
          setState(msg as DaemonState);
          setCarLocation(msg.location ?? null);
        }
      };
      socket.onclose = () => {
        setOnline(false);
        if (!closed) retry = window.setTimeout(connect, 1000);
      };
    };
    connect();
    return () => {
      closed = true;
      window.clearTimeout(retry);
      ws.current?.close();
    };
  }, []);

  const setLayout = useCallback((layout: Layout) => {
    if (MOCK) {
      setState((s) => {
        const kb = { ...s.keyboard, open: false, available: layout !== "home" && layout !== "aa" };
        if (layout === "aa" && !s.aa.connected) return { ...s, layout: "home", keyboard: { ...kb, available: false } };
        if (layout === "home" || layout === "aa") return { ...s, layout, keyboard: kb };
        // Web apps "launch" on first open, like the real daemon.
        return { ...s, layout, keyboard: kb, apps: { ...s.apps, [layout]: { ...s.apps[layout], running: true } } };
      });
      return;
    }
    ws.current?.send(JSON.stringify({ type: "setLayout", layout }));
  }, []);

  const [mockTyped, setMockTyped] = useState("");

  const setKeyboard = useCallback((open: boolean) => {
    if (MOCK) {
      setState((s) => ({ ...s, keyboard: { ...s.keyboard, open: open && s.keyboard.available } }));
      return;
    }
    ws.current?.send(JSON.stringify({ type: "keyboard", open }));
  }, []);

  const sendKey = useCallback((k: KeyPress) => {
    if (MOCK) {
      setMockTyped((t) => ("text" in k ? t + k.text : k.key === "BackSpace" ? t.slice(0, -1) : t));
      return;
    }
    ws.current?.send(JSON.stringify({ type: "key", ...k }));
  }, []);

  const setVolume = useCallback((level: number) => {
    if (MOCK) setState((s) => ({ ...s, volume: { level, muted: level === 0 ? s.volume.muted : false } }));
    else ws.current?.send(JSON.stringify({ type: "setVolume", level }));
  }, []);

  const setMute = useCallback((muted: boolean) => {
    if (MOCK) setState((s) => ({ ...s, volume: { ...s.volume, muted } }));
    else ws.current?.send(JSON.stringify({ type: "setMute", muted }));
  }, []);

  const setBrightness = useCallback((level: number) => {
    if (MOCK) setState((s) => ({ ...s, brightness: level }));
    else ws.current?.send(JSON.stringify({ type: "setBrightness", level }));
  }, []);

  const launchAndroid = useCallback((pkg: string) => {
    if (MOCK) {
      setState((s) => ({
        ...s, layout: "android", apps: { ...s.apps, android: { ...s.apps.android, running: true } },
        androidFront: pkg, androidRecent: [pkg, ...s.androidRecent.filter((p) => p !== pkg)],
        media: pkg.includes("spotify") ? { source: "android", package: pkg, app: "Spotify", title: "Blinding Lights", artist: "The Weeknd", album: "After Hours", playing: true } : s.media,
      }));
      return;
    }
    ws.current?.send(JSON.stringify({ type: "launchAndroid", pkg }));
  }, []);

  /** Move the app slot to the top (0) or bottom (300) of the screen (physical px). */
  const setSlot = useCallback((y: 0 | 300) => {
    if (MOCK) setState((s) => ({ ...s, aaRect: { ...s.aaRect, y } }));
    else ws.current?.send(JSON.stringify({ type: "setSlot", y }));
  }, []);

  const setSetting = useCallback((key: "androidPreload" | "androidSplit", value: boolean) => {
    if (MOCK) setState((s) => ({ ...s, settings: { ...s.settings, [key]: value } }));
    else ws.current?.send(JSON.stringify({ type: "setSetting", key, value }));
  }, []);

  const mediaControl = useCallback((action: MediaAction) => {
    if (MOCK) {
      setState((s) => (s.media && action === "play-pause" ? { ...s, media: { ...s.media, playing: !s.media.playing } } : s));
      return;
    }
    ws.current?.send(JSON.stringify({ type: "media", action }));
  }, []);

  /** Mock only: simulate plugging the phone in or out (the daemon auto-opens AA). */
  const mockSetConnected = useCallback((connected: boolean) => {
    setState((s) => ({
      ...s,
      aa: { connected },
      apps: { ...s.apps, aa: { ...s.apps.aa, running: connected } },
      layout: connected ? "aa" : s.layout === "aa" ? "home" : s.layout,
    }));
  }, []);

  return { state, online, setLayout, setKeyboard, sendKey, setVolume, setMute, setBrightness, launchAndroid, mediaControl, setSetting, setSlot, mockTyped, mockSetConnected };
}
