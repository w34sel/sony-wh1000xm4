#!/usr/bin/env python3
"""
sonyctl_gui - a small desktop window for sonyctl (Sony WH-1000XM4/XM5/XM6 on Linux / SteamOS).

Keep this file next to sonyctl.py and run:
    python3 sonyctl_gui.py            # real headphones
    python3 sonyctl_gui.py --demo     # simulated headphones, to try the window

All Bluetooth work happens on a background thread; the window only talks to
it through queues, so it never freezes while waiting for the headphones.
"""
from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import queue
import random
import subprocess
import sys
import threading
import time

try:
    import tkinter as tk
    from tkinter import ttk, font as tkfont, messagebox
except ImportError:
    sys.exit("This window needs Tk (tkinter). Install it with your package manager, e.g.\n"
             "  Debian/Ubuntu: sudo apt install python3-tk\n"
             "  Arch/SteamOS:  sudo pacman -S tk\n"
             "or use the command-line tool: python3 sonyctl.py --help")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sonyctl as sc  # noqa: E402
import sonyctl_tray as traymod  # noqa: E402
import sonyctl_live as livemod  # noqa: E402

log = sc.log
MODES = [("nc", "Noise canceling"), ("ambient", "Ambient sound"), ("off", "Off")]

# --------------------------------------------------------------------------- settings

CONFIG_DIR = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config"))
SETTINGS_FILE = os.path.join(CONFIG_DIR, "sonyctl", "settings.json")
AUTOSTART_FILE = os.path.join(CONFIG_DIR, "autostart", "sonyctl.desktop")

DEFAULTS = {
    "tray": True,                # show an icon in the system tray
    "close_to_tray": True,       # window close button hides to the tray
    "start_minimized": False,    # start hidden in the tray
    "autostart": False,          # start on login (minimized)
    "auto_connect": True,        # connect on start when the headphones are connected to this PC
    "auto_reconnect": True,      # reconnect when they come back
    "low_battery_notify": True,
    "low_battery_level": 20,
    "full_notify": True,
    "connection_notify": False,
    "stc_keep_off": False,       # switch speak-to-chat off after connecting and whenever it gets switched on
    "live_updates": True,        # follow volume, codec, Bluetooth devices and battery changes as they happen
    "poll_minutes": 5,
    "tray_hint_shown": False,
}


def load_settings() -> dict:
    data = dict(DEFAULTS)
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            stored = json.load(f)
        data.update({k: v for k, v in stored.items() if k in DEFAULTS})
    except (OSError, ValueError):
        pass
    data["autostart"] = os.path.exists(AUTOSTART_FILE)  # the file is the truth
    return data


def save_settings(data: dict) -> None:
    try:
        os.makedirs(os.path.dirname(SETTINGS_FILE), exist_ok=True)
        tmp = SETTINGS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, SETTINGS_FILE)
    except OSError as e:
        log.warning("could not save settings: %s", e)


def launch_command() -> str:
    if getattr(sys, "frozen", False):  # the standalone binary
        return f'"{sys.executable}" gui --minimized'
    return f'"{sys.executable}" "{os.path.abspath(__file__)}" --minimized'


def set_autostart(on: bool) -> str | None:
    """Create or remove the login autostart entry. Returns an error message or None."""
    try:
        if on:
            os.makedirs(os.path.dirname(AUTOSTART_FILE), exist_ok=True)
            with open(AUTOSTART_FILE, "w", encoding="utf-8") as f:
                f.write("[Desktop Entry]\nType=Application\nName=NEX XM Control Center\n"
                        "Comment=Battery and noise canceling for Sony WH-1000XM4/XM5/XM6\n"
                        f"Exec={launch_command()}\nIcon=audio-headphones\nTerminal=false\n"
                        "X-GNOME-Autostart-enabled=true\nX-KDE-autostart-after=panel\n")
            log.info("autostart enabled: %s", AUTOSTART_FILE)
        elif os.path.exists(AUTOSTART_FILE):
            os.remove(AUTOSTART_FILE)
            log.info("autostart disabled")
    except OSError as e:
        return str(e)
    return None


# --------------------------------------------------------------------------- payload parsing
# (decode functions live in sonyctl so CLI and GUI agree on both protocol generations)


def parse_fw(p: bytes):
    if len(p) >= 3 and p[0] == 0x05:
        return p[3:3 + p[2]].decode("ascii", errors="replace")
    return None


# --------------------------------------------------------------------------- demo headphones

class FakeLink:
    """Behaves like SonyLink but simulates one of the known models (V1 or V2 protocol)."""

    def __init__(self, model: str = "wh-1000xm4"):
        self.mac, self.channel = "00:00:00:00:00:00", 9
        spec = sc.MODELS.get(model, sc.MODELS["wh-1000xm4"])
        self.model = model
        self.generation = spec["generation"]
        self.generation_locked = True
        self.asm_subtype = spec["asm_subtype"]
        self.inbox: list[sc.Frame] = []
        self.batt, self.charging = 72, False
        self.mode, self.level, self.voice = "nc", 12, False
        self.next_drain = time.monotonic() + 15

    @property
    def model_name(self) -> str:
        return sc.MODELS.get(self.model, sc.MODELS["wh-1000xm4"])["names"][0]

    def _frame(self, payload: bytes) -> sc.Frame:
        log.info("RX %s", sc.describe_payload(payload))
        return sc.Frame(sc.DT_MDR, 0, payload, True, b"")

    def _asm(self, cmd: int) -> bytes:
        if self.generation == sc.GEN_V2:
            enabled = 0 if self.mode == "off" else 1
            ambient = 1 if self.mode == "ambient" else 0
            return bytes([cmd, self.asm_subtype, 0x01, enabled, ambient,
                          int(self.voice), self.level])
        return bytes([cmd, 0x02, 0x00 if self.mode == "off" else 0x11, 0x02,
                      sc.ASM_MODES[self.mode], 0x01, int(self.voice), self.level])

    def connect(self):
        log.info("demo: connected to simulated %s (protocol %s)", self.model_name, self.generation)

    def init(self):
        self.request(b"\x00\x00", 0x01)

    def close(self):
        log.info("demo: disconnected")

    def battery(self) -> sc.Frame:
        gen = sc.GENERATIONS[self.generation]
        return self.request(sc.battery_request(self.generation), expect=gen.battery_reply)

    def asm_status(self) -> sc.Frame:
        return self.request(bytes([0x66, self.asm_subtype]), expect=0x67)

    def set_asm(self, mode: str, level: int, voice: bool):
        self.send(sc.build_asm(mode, level, voice, self.generation, self.asm_subtype))

    def request(self, payload: bytes, expect: int, dtype: int = sc.DT_MDR) -> sc.Frame:
        log.info("TX %s", sc.describe_payload(payload))
        time.sleep(0.15)
        replies = {
            0x01: bytes([0x01, 0x00]),
            0x11: bytes([0x11, 0x00, self.batt, int(self.charging)]),
            0x23: bytes([0x23, 0x00, self.batt, int(self.charging)]),
            0x67: self._asm(0x67),
            0x05: bytes([0x05, 0x02, 5]) + b"2.0.1",
        }
        if expect not in replies:
            raise sc.LinkTimeout(f"demo: no reply for {sc.hexs(payload)}")
        return self._frame(replies[expect])

    def send(self, payload: bytes, dtype: int = sc.DT_MDR, wait_ack: bool = True):
        log.info("TX %s", sc.describe_payload(payload))
        state = sc.parse_asm(payload)
        if state:
            self.mode, self.level, self.voice = state["mode"], state["level"], state["voice"]
            self.inbox.append(self._frame(self._asm(0x69)))

    def _read_some(self, deadline):
        time.sleep(max(0.0, min(0.2, deadline - time.monotonic())))
        if time.monotonic() > self.next_drain and self.generation == sc.GEN_V1:
            self.next_drain = time.monotonic() + 15
            self.batt = max(5, self.batt - 1)
            return [self._frame(bytes([0x13, 0x00, self.batt, int(self.charging)]))]
        if random.random() < 0.01:  # someone presses the headphones' NC button
            order = ["nc", "ambient", "off"]
            self.mode = order[(order.index(self.mode) + 1) % 3] if self.mode in order else "nc"
            return [self._frame(self._asm(0x69))]
        return []


# --------------------------------------------------------------------------- bluetooth management thread

class BtTasks:
    """Runs the slow Bluetooth management jobs (scan, pair, connect, ...) away from the Worker thread,
    so battery reports, button events and the window keep flowing while a 30 s pairing is running."""

    SCAN_SECONDS = 12

    def __init__(self, worker: "Worker"):
        self.w = worker
        self.q: queue.Queue = queue.Queue()
        self.scan_proc: list = []
        self.scanning = False
        threading.Thread(target=self._run, daemon=True, name="bt-tasks").start()

    def submit(self, fn, *args):
        self.q.put((fn, args))

    def _run(self):
        while True:
            fn, args = self.q.get()
            self._guard(fn, *args)

    def _guard(self, fn, *args):
        try:
            fn(*args)
        except sc.LinkError as e:
            log.error("%s", e)
            self.w.post("error", msg=str(e))
        except Exception as e:  # never let one bad job kill the thread
            log.exception("bluetooth job failed")
            self.w.post("error", msg=f"unexpected error: {e}")

    def rows(self, rows, scanning=None):
        self.w.post("bt_devices", rows=rows, scanning=scanning)

    # -- jobs
    def job_list(self):
        self.rows([sc.bt_device_state(m, n) for m, n in sc.paired_devices()])

    def job_power(self, on: bool):
        self.w.post("status", text=f"Turning the Bluetooth adapter {'on' if on else 'off'}…")
        log.info("%s", sc.bt_power(on))
        self.w.post("bt_state", powered=sc.adapter_powered())

    def job_audio(self, on: bool, mac: str):
        self.w.post("status", text=f"{'Connecting' if on else 'Disconnecting'} {mac}…")
        log.info("%s", sc.bt_audio(on, mac))
        self.w.post("status", text=f"{'Connected' if on else 'Disconnected'}: {mac}")
        self.rows([sc.bt_device_state(mac)])
        self.w.submit("bt_done", "audio_on" if on else "audio_off", mac)

    def job_pair(self, mac: str):
        self.w.post("status", text=f"Pairing {mac} — keep the headphones in pairing mode…")
        log.info("%s", sc.bt_pair(mac))
        self.w.post("bt_target", mac=mac)
        try:   # a paired headset that isn't connected is useless: connect right away
            log.info("%s", sc.bt_audio(True, mac))
            self.w.post("status", text=f"Paired and connected: {mac}")
        except sc.LinkError as e:
            log.warning("paired, but connecting failed: %s", e)
            self.w.post("status", text=f"Paired {mac}, but connecting failed: {e}")
        self.rows([sc.bt_device_state(mac)])
        self.w.submit("bt_done", "pair", mac)

    def job_unpair(self, mac: str):
        self.w.post("status", text=f"Removing {mac}…")
        log.info("%s", sc.bt_unpair(mac))
        self.w.post("status", text=f"Unpaired {mac}")
        self.w.post("bt_remove", mac=mac)

    def start_scan(self):
        if self.scanning:
            return
        self.scanning = True
        threading.Thread(target=lambda: self._guard(self._scan), daemon=True, name="bt-scan").start()

    def stop_scan(self):
        for p in list(self.scan_proc):
            try:
                p.terminate()
            except OSError:
                pass

    def _scan(self):
        try:
            self.w.post("status", text=f"Scanning for Bluetooth devices ({self.SCAN_SECONDS} s) — put the headphones in pairing mode…")
            self.job_list()
            self.rows([], scanning=True)
            found = {}

            def on_device(mac, name):
                found[mac] = name
                if name:   # BLE beacons without a name are noise: counted, not listed
                    self.rows([{"mac": mac, "name": name, "sony": sc.is_sony_name(name)}])

            sc.bt_scan(self.SCAN_SECONDS, on_device=on_device, proc_box=self.scan_proc)
            named = sum(1 for n in found.values() if n)
            hidden = len(found) - named
            self.w.post("status", text=f"Scan finished: {named} device(s)" + (f", {hidden} without a name hidden" if hidden else ""))
            self.job_list()    # real paired/connected state of everything we already know
        finally:
            self.scanning = False
            self.rows([], scanning=False)


# --------------------------------------------------------------------------- worker thread

class Worker(threading.Thread):
    def __init__(self, ui: queue.Queue, demo: bool, timeout: float):
        super().__init__(daemon=True)
        self.ui,        self.demo, self.timeout = ui, demo, timeout
        self.cmds: queue.Queue = queue.Queue()
        self.link = None
        self.demo_codec = "LDAC"
        self.demo_vol = 65
        self._last_vol = None
        self.demo_stc = False
        self.stc_keep_off = False
        self.stc_level = "maybe"      # yes / no / maybe, see sonyctl.stc_support()
        self.live_poll = True         # re-read the NC/ambient state every few seconds (see do_configure)
        self.next_asm_poll = 0.0
        self._stc_forced_at = 0.0
        self.codec_target = ("", "")
        self.bt = BtTasks(self)
        # auto-reconnect: keep trying while the user wants a connection
        self.want_connected = False
        self.auto_reconnect = True
        self.retry_every = 15.0
        self.next_retry = 0.0
        self.last_target = ("", "")
        self.waiting_logged = False
        # battery polling (the headphones don't always report changes by itself)
        self.poll_every = 300.0
        self.next_poll = 0.0

    def submit(self, name: str, *args):
        self.cmds.put((name, args))

    def post(self, kind: str, **data):
        self.ui.put((kind, data))

    def run(self):
        while True:
            try:
                if self.link:
                    wait = 0.25
                elif self.want_connected and self.auto_reconnect:
                    wait = 1.0
                else:
                    wait = None
                name, args = self.cmds.get(timeout=wait)
            except queue.Empty:
                name, args = None, ()
            if name == "quit":
                self._drop()
                return
            try:
                if name:
                    getattr(self, "do_" + name)(*args)
                elif self.link:
                    for f in self.link._read_some(time.monotonic() + 0.2):
                        self.handle(f)
                    if self.link and time.monotonic() >= self.next_poll:
                        self.next_poll = time.monotonic() + self.poll_every
                        log.debug("periodic battery check")
                        self.handle(self.link.battery())
                    if self.link and self.live_poll and time.monotonic() >= self.next_asm_poll:
                        self.next_asm_poll = time.monotonic() + self.ASM_POLL_SECONDS
                        self._poll_asm()
                elif self.want_connected and self.auto_reconnect and time.monotonic() >= self.next_retry:
                    self.try_reconnect()
                self.drain()
            except sc.LinkTimeout as e:
                log.error("%s", e)
                self.post("error", msg=str(e))
            except ValueError as e:  # bad input, e.g. malformed hex
                log.error("%s", e)
                self.post("error", msg=str(e))
            except (sc.LinkError, OSError) as e:  # connection problem: drop the link
                if self.waiting_logged and not self.link:
                    log.info("reconnect attempt failed: %s", e)
                else:
                    log.error("%s", e)
                    self.post("error", msg=str(e))
                self._drop()
                self._schedule_retry()
            except Exception as e:  # keep the thread alive no matter what
                log.exception("unexpected error in worker")
                self.post("error", msg=f"unexpected error: {e}")

    # -- frame handling
    def handle(self, f: sc.Frame):
        if f.dtype == sc.DT_ACK:
            return
        b = sc.parse_battery(f.payload)
        if b and not b["lr"]:
            self.post("battery", level=b["level"], charging=b["charging"])
        a = sc.parse_asm(f.payload)
        if a:
            self.post("asm", mode=a["mode"], level=a["level"], voice=a["voice"])
        fw = parse_fw(f.payload)
        if fw:
            self.post("firmware", version=fw)
        if sc.parse_headset_volume(f) is not None:      # the headset says its volume changed
            self.submit("volume", True)
        stc = sc._parse_stc(f) if self.stc_level == "yes" else None
        if stc is not None:
            self.post("stc", on=stc, known=True)
            # keep-off: undo it when it gets switched on (gesture, phone app), at most every 5 s
            if stc and self.stc_keep_off and time.monotonic() - self._stc_forced_at > 5.0:
                self._stc_forced_at = time.monotonic()
                log.info("speak-to-chat was switched on; keeping it off as configured")
                self.submit("set_stc", False)

    def drain(self):
        while self.link and self.link.inbox:
            self.handle(self.link.inbox.pop(0))

    def _drop(self, by_user: bool = False):
        if self.link:
            try:
                self.link.close()
            finally:
                self.link = None
                self.post("disconnected", by_user=by_user)

    def _schedule_retry(self, delay: float | None = None):
        if self.want_connected and self.auto_reconnect:
            self.next_retry = time.monotonic() + (self.retry_every if delay is None else delay)
            if not self.waiting_logged:
                log.info("will reconnect automatically when the headphones are back")
                self.waiting_logged = True
            self.post("waiting")

    def try_reconnect(self):
        self.next_retry = time.monotonic() + self.retry_every
        mac, ch = self.last_target
        if not self.demo:
            mac = mac.strip() or sc.auto_mac() or ""
            if not mac:
                return
            # Only open the control channel when the headphones are already connected to this
            # computer; otherwise we could pull them away from a phone they're playing on.
            if sc.device_info(mac).get("Connected") != "yes":
                log.debug("reconnect: %s not connected to this computer yet", mac)
                return
        log.info("headphones are back, reconnecting")
        self.do_connect(mac, ch, auto=False, remember=False)

    def need_link(self):
        if not self.link:
            raise sc.LinkError("not connected")
        return self.link

    # -- commands
    def do_connect(self, mac: str, channel: str, auto: bool = False, remember: bool = True):
        self._drop()
        self.want_connected = True
        if remember:
            self.last_target = (mac, channel)
        if auto and not self.demo:
            # Started automatically: wait until the headphones are connected to this computer.
            target = mac.strip() or sc.auto_mac()
            if not target:
                self.post("status", text="No paired Sony headphones found")
                self.want_connected = False
                self.post("disconnected", by_user=True)
                return
            if sc.device_info(target).get("Connected") != "yes":
                self._schedule_retry(delay=self.retry_every)
                return
        if self.demo:
            link = FakeLink(self.demo if isinstance(self.demo, str) else "wh-1000xm4")
            name = f"{link.model_name} (demo)"
        else:
            self.post("status", text="Looking for headphones…")
            ns = argparse.Namespace(mac=mac.strip() or None, channel=int(channel) if channel.strip() else None)
            mac, ch, gen = sc.resolve_target(ns)
            self.post("status", text=f"Connecting to {mac}…")
            link = sc.SonyLink(mac, ch, self.timeout, generation=gen)
            link.model = sc.detect_model(sc.device_info(mac).get("Name", ""))
            try:
                name = sc.device_info(mac).get("Name", "Sony headphones")
            except Exception:
                name = "Sony headphones"
        link.connect()
        link.init()
        self.link = link
        self.stc_level = sc.stc_support(getattr(link, "model", None))
        self.waiting_logged = False
        self.next_poll = time.monotonic() + self.poll_every
        self.post("connected", name=name, mac=link.mac, channel=link.channel)
        self.do_refresh()

    def do_detect(self):
        """Find the paired headphones and the saved channel, without connecting."""
        if self.demo:
            self.post("detected", mac="00:00:00:00:00:00", channel=9, source="demo")
            return
        mac = sc.auto_mac()
        if not mac:
            self.post("detected", mac="", channel=None, source="no paired Sony headphones found")
            return
        ch = (sc.load_cache().get(mac) or {}).get("channel")
        self.post("detected", mac=mac, channel=ch,
                  source="saved channel" if ch else "channel will be found on connect")

    def do_disconnect(self):
        self.want_connected = False
        self.waiting_logged = False
        if self.link:
            self._drop(by_user=True)
        else:
            self.post("disconnected", by_user=True)

    ASM_POLL_SECONDS = 5.0

    def _poll_asm(self):
        """Safety net next to the headset's own notifications: NC/ambient changed by the phone app,
        the touch panel or a firmware quirk shows up within a few seconds even if no notify arrives."""
        try:
            self.handle(self.link.asm_status())
        except sc.LinkTimeout:
            log.debug("ambient poll: no answer")

    def do_configure(self, auto_reconnect: bool, poll_minutes: float, stc_keep_off: bool = False,
                     live: bool = True):
        self.live_poll = bool(live)
        self.auto_reconnect = auto_reconnect
        self.stc_keep_off = bool(stc_keep_off)
        self.poll_every = max(30.0, poll_minutes * 60)
        self.next_poll = min(self.next_poll, time.monotonic() + self.poll_every)

    def do_refresh(self):
        link = self.need_link()
        self.handle(link.battery())
        self.handle(link.asm_status())
        try:
            self.handle(link.request(bytes([0x04, 0x02]), expect=0x05))
        except sc.LinkTimeout as e:
            log.warning("firmware query: %s", e)
        try:
            self.do_codecs()
        except Exception as e:  # codec row is best-effort, never break the refresh
            log.debug("codec query: %s", e)
        try:
            self.do_volume()
        except Exception as e:
            log.debug("volume query: %s", e)
        try:
            self.do_stc()
        except Exception as e:
            log.debug("speak-to-chat query: %s", e)

    def _is_current(self, mac: str) -> bool:
        """Is `mac` the headset NEX is connected to / trying to reach?"""
        cur = (self.link.mac if self.link else self.last_target[0]) or ""
        return cur.strip().upper() == mac.upper()

    def do_bt(self, action: str, arg=""):
        """Bluetooth management. Quick things happen here; slow ones go to the BtTasks thread."""
        demo_row = {"mac": "00:00:00:00:00:00", "name": "WH-1000XM4 (demo)", "paired": True,
                    "connected": True, "trusted": True, "sony": True}
        if self.demo:
            self.post("status", text=f"demo: bluetooth {action}")
            self.post("bt_state", powered=True)
            self.post("bt_devices", rows=[demo_row], scanning=False)
            return
        if action == "state":
            self.post("bt_state", powered=sc.adapter_powered())
            self.bt.submit(self.bt.job_list)
        elif action == "power":
            self.bt.submit(self.bt.job_power, bool(arg))
        elif action == "scan":
            self.bt.start_scan()
        elif action == "scan_stop":
            self.bt.stop_scan()
        elif action in ("audio_on", "audio_off", "pair", "unpair"):
            if not arg and action in ("pair", "unpair"):
                raise sc.LinkError(f"{action}: select a device in the list first (Scan finds new ones)")
            mac = sc.check_mac(arg or sc.auto_mac() or "")
            if action in ("audio_off", "unpair") and self._is_current(mac):
                self.do_disconnect()          # end the Sony control link first, and stop auto-reconnect
            if action == "audio_on":
                self.bt.submit(self.bt.job_audio, True, mac)
            elif action == "audio_off":
                self.bt.submit(self.bt.job_audio, False, mac)
            elif action == "pair":
                self.bt.submit(self.bt.job_pair, mac)
            else:
                self.bt.submit(self.bt.job_unpair, mac)

    def do_bt_done(self, action: str, mac: str):
        """A connect / pair job succeeded: bring the Sony control link up, if the user wants that."""
        if action in ("audio_on", "pair") and not self.link:
            if self.auto_reconnect:
                self.want_connected = True
                self.last_target = (mac, self.last_target[1])
                self.next_retry = 0.0         # try_reconnect() picks it up within a second
            else:
                self.post("status", text="Audio is connected — press Connect for the Sony control link")

    # -- Output volume (PipeWire/PulseAudio) and speak-to-chat
    def do_volume(self, live: bool = False):
        """Read the output volume. live=True: triggered by the audio watcher, only report real changes."""
        if self.demo:
            self.post("volume", pct=self.demo_vol, muted=False)
            return
        cur = sc.audio_volume(sc.auto_mac())
        if cur is None or (live and cur == self._last_vol):
            return
        self._last_vol = cur
        self.post("volume", pct=cur[0], muted=cur[1], live=live)

    def do_battery(self):
        """Refresh the headset battery (BlueZ announced a battery change, or the window got focus)."""
        if self.link:
            self.handle(self.link.battery())

    def do_set_volume(self, pct):
        if self.demo:
            self.demo_vol = int(pct)
            self.post("volume", pct=int(pct), muted=False)
            return
        log.info("%s", sc.audio_volume_set(int(pct), sc.auto_mac()))

    def do_stc(self):
        if self.stc_level == "no":
            self.post("stc", on=None, known=False)   # this model has no speak-to-chat
            return
        if self.demo:
            self.post("stc", on=self.demo_stc, known=True)
            return
        if not self.link:
            return
        st = sc.stc_state(self.link)
        if st is not None:
            self.post("stc", on=st, known=True)
        else:
            self.post("stc", on=None, known=True, unsure=True)   # e.g. WH-1000XM4: state can't be read
        if self.stc_keep_off and self.stc_level == "yes" and st is not False:
            self._stc_forced_at = time.monotonic()
            self.do_set_stc(False)

    def do_set_stc(self, on):
        if self.demo:
            self.demo_stc = bool(on)
            self.post("stc", on=self.demo_stc, known=True)
            return
        if not self.link:
            raise sc.LinkError("connect first")
        if self.stc_level == "no":
            self.post("error", msg="speak-to-chat isn't available on this model")
            return
        res = sc.stc_set(self.link, bool(on))
        if res is None:
            # not confirmed: report it, but keep the connection (a LinkError here would drop the link)
            log.warning("the headphones did not confirm speak-to-chat (F9 05 01); this model may not support it")
            self.post("error", msg="speak-to-chat: no confirmation from the headphones")
            return
        if self.stc_level == "maybe":
            self.stc_level = "yes"   # an unlisted model confirmed it: trust it for this session
        self.post("stc", on=res, known=True)

    # -- Bluetooth audio codec (host side: PipeWire / PulseAudio profiles)
    def do_codecs(self):
        if self.demo:
            model = self.demo if isinstance(self.demo, str) else "wh-1000xm4"
            opts = sc.demo_codecs_for_model(model)
            if not sc.codec_supported_by(model, self.demo_codec):
                self.demo_codec = sc.codec_from_profile(*opts[-1])
            self.post("codecs", current=self.demo_codec, options=opts)
            return
        tool, target, current, opts = sc.audio_profiles()
        self.codec_target = (tool, target)
        model = getattr(self.link, "model", None) if self.link else sc.detect_audio_model(tool, target)
        hidden = [(p, d) for p, d in opts if not sc.codec_supported_by(model, sc.codec_from_profile(p, d))]
        if hidden:
            log.debug("not offered for %s: %s", model, ", ".join(sc.codec_from_profile(p, d) for p, d in hidden))
        opts = [(p, d) for p, d in opts if sc.codec_supported_by(model, sc.codec_from_profile(p, d))]
        self.post("codecs", current=current, options=opts)

    def do_set_codec(self, profile: str):
        if self.demo:
            self.demo_codec = sc.codec_from_profile(profile)
            log.info("demo: audio codec set to %s", self.demo_codec)
            self.do_codecs()
            return
        tool, target = getattr(self, "codec_target", ("", ""))
        if not tool:
            raise sc.LinkError("no Bluetooth audio output found")
        ok, msg = sc.set_audio_codec(tool, target, profile)
        log.info("audio codec %s → %s: %s", profile, "ok" if ok else "failed", msg)
        if not ok:
            self.post("error", msg=f"codec switch failed: {msg}")
        self.do_codecs()

    def do_set_asm(self, mode: str, level: int, voice: bool):
        self.need_link().set_asm(mode, level, voice)

    def do_raw(self, hex_text: str, expect: str, dtype: str):
        link = self.need_link()
        payload = sc.parse_hex(hex_text)
        dt = int(dtype or "0x0c", 0)
        if expect.strip():
            f = link.request(payload, expect=int(expect, 0), dtype=dt)
            self.handle(f)
            self.post("raw", text=f"reply: {sc.hexs(f.payload)}  →  {sc.describe_payload(f.payload)}")
        else:
            link.send(payload, dtype=dt)
            self.post("raw", text="sent and acknowledged")


# --------------------------------------------------------------------------- logging into the window

class QueueHandler(logging.Handler):
    def __init__(self, q: queue.Queue):
        super().__init__(logging.INFO)
        self.q = q
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S"))

    def emit(self, record):
        try:
            self.q.put(("log", {"text": self.format(record), "level": record.levelno}))
        except Exception:
            pass


# --------------------------------------------------------------------------- window

# Midnight palette: blue-tinted anthracite, card surfaces, one electric-blue
# accent as the only saturated moment, GitHub-dark signal colours.
BG, CARD, FIELD, HOVER, PRESS, SEL = "#0d1117", "#161b22", "#1c2128", "#262c34", "#2d333b", "#262c36"
FG, MUTED = "#e6edf3", "#8b949e"
ACCENT = "#4f7cff"
OK, WARN, BAD = "#3fb950", "#d29922", "#f85149"
BATT_OK = ACCENT


class App:
    def __init__(self, root: tk.Tk, worker: Worker, ui: queue.Queue, handler: QueueHandler, log_file,
                 settings: dict | None = None):
        self.root, self.worker, self.ui, self.handler, self.log_file = root, worker, ui, handler, log_file
        self.settings = settings if settings is not None else dict(DEFAULTS)
        self.tray = None
        self.visible = True
        self.waiting = False
        self.battery = None
        self.charging = False
        self.low_notified = False
        self.full_notified = False
        self.icon_img = None
        self.connected = False
        self.suppress = False
        self.level_job = None

        root.title("NEX XM Control Center")
        root.geometry("450x590")
        root.minsize(410, 540)
        root.configure(bg=BG)
        self.expanded = False
        self.model_name = "Sony headphones"
        self._style()

        outer = ttk.Frame(root, padding=(22, 18, 22, 14), style="Bg.TFrame")
        outer.pack(fill="both", expand=True)

        # header: NEX / Control Center, quiet Connect button on the right
        head = ttk.Frame(outer, style="Bg.TFrame")
        head.pack(fill="x")
        brand = ttk.Frame(head, style="Bg.TFrame")
        brand.pack(side="left")
        ttk.Label(brand, text="NEX XM", style="Brand.TLabel").pack(anchor="w")
        ttk.Label(brand, text="Control Center", style="Sub.TLabel").pack(anchor="w")
        self.connect_btn = ttk.Button(head, text="Connect", style="Accent.TButton", command=self.toggle_connect)
        self.connect_btn.pack(side="right", ipadx=10)

        statusrow = ttk.Frame(outer, style="Bg.TFrame")
        statusrow.pack(fill="x", pady=(16, 12))
        self.dot = tk.Label(statusrow, text="●", fg=MUTED, bg=BG, font=("TkDefaultFont", 9))
        self.dot.pack(side="left")
        self.status = ttk.Label(statusrow, text="Not connected", style="Muted.TLabel")
        self.status.pack(side="left", padx=(6, 0))

        # battery card: big number, one thin quiet line
        batt_card = ttk.Frame(outer, style="Card.TFrame", padding=(16, 12))
        batt_card.pack(fill="x", pady=(4, 0))
        self.batt_lbl = ttk.Label(batt_card, text="—", style="CardBig.TLabel")
        self.batt_lbl.pack(side="right", padx=(12, 0))
        self.charge_lbl = ttk.Label(batt_card, text="", style="Card.TLabel")
        self.charge_lbl.pack(side="left")
        self.batt_bar = ttk.Progressbar(batt_card, maximum=100, style="Batt.Horizontal.TProgressbar")
        self.batt_bar.pack(fill="x", pady=(8, 0))

        # sound card: one segmented control, level and voice directly below
        self.mode = tk.StringVar(value="nc")
        sound_card = ttk.Frame(outer, style="Card.TFrame", padding=(16, 14))
        sound_card.pack(fill="x", pady=(14, 0))
        mrow = ttk.Frame(sound_card, style="Card.TFrame")
        mrow.pack(fill="x")
        self.mode_btns = []
        for key, label in MODES:
            b = ttk.Radiobutton(mrow, text=label, value=key, variable=self.mode,
                                style="Seg.Toolbutton", command=self.mode_changed)
            b.pack(side="left", fill="x", expand=True, padx=(0, 3) if key != MODES[-1][0] else 0)
            self.mode_btns.append(b)
        lrow = ttk.Frame(sound_card, style="Card.TFrame")
        lrow.pack(fill="x", pady=(14, 0))
        ttk.Label(lrow, text="Ambient level", style="Card.TLabel").pack(side="left")
        self.level_val = ttk.Label(lrow, text="20", style="Card.TLabel", width=3, anchor="e")
        self.level_val.pack(side="right")
        self.level = tk.IntVar(value=20)
        self.level_scale = ttk.Scale(sound_card, from_=1, to=20, variable=self.level,
                                     command=self.level_moved, style="Card.Horizontal.TScale")
        self.level_scale.pack(fill="x", pady=(8, 0))
        self.voice = tk.BooleanVar(value=False)
        self.voice_chk = ttk.Checkbutton(sound_card, text="Focus on voice", variable=self.voice,
                                         style="Card.TCheckbutton", command=self.apply_asm)
        self.voice_chk.pack(anchor="w", pady=(10, 0))
        ttk.Separator(sound_card, orient="horizontal").pack(fill="x", pady=(12, 0))

        # Bluetooth audio codec (host side: PipeWire/PulseAudio select the A2DP profile)
        crow = ttk.Frame(sound_card, style="Card.TFrame")
        crow.pack(fill="x", pady=(12, 0))
        self.codec_lbl = ttk.Label(crow, text="Bluetooth audio", style="Card.TLabel")
        self.codec_lbl.pack(side="left")
        self.codec = ttk.Combobox(crow, state="disabled", width=30)
        self.codec.pack(side="right")
        self.codec.bind("<<ComboboxSelected>>", self.codec_changed)
        self.codec_opts: list[tuple[str, str]] = []

        # Output volume of the headphones (the system's A2DP sink volume)
        vrow = ttk.Frame(sound_card, style="Card.TFrame")
        vrow.pack(fill="x", pady=(14, 0))
        ttk.Label(vrow, text="Volume", style="Card.TLabel").pack(side="left")
        self.vol_val = ttk.Label(vrow, text="—", style="Card.TLabel", width=6, anchor="e")
        self.vol_val.pack(side="right")
        self.vol = tk.IntVar(value=65)
        self._voljob = None
        self._vol_touch = 0.0          # last time the user moved the slider (live updates keep off it)
        self.vol_scale = ttk.Scale(sound_card, from_=0, to=130, variable=self.vol,
                                   command=self.volume_moved, style="Card.Horizontal.TScale")
        self.vol_scale.pack(fill="x", pady=(8, 0))

        # Speak-to-chat (headset feature: pauses music when you start speaking)
        self.stc = tk.BooleanVar(value=False)
        self.stc_chk = ttk.Checkbutton(sound_card, text="Speak-to-chat (pause when you speak)",
                                       variable=self.stc, style="Card.TCheckbutton",
                                       command=self.stc_toggled)
        self.stc_chk.pack(anchor="w", pady=(12, 0))

        # details: everything advanced (device, settings, log, raw) hidden by default
        self.details_btn = ttk.Button(outer, text="Details", style="Ghost.TButton", command=self.toggle_details)
        self.details_btn.pack(anchor="w", pady=(16, 0))

        foot = ttk.Frame(outer, style="Bg.TFrame")
        foot.pack(fill="x", side="bottom", pady=(12, 0))
        self.fw_lbl = ttk.Label(foot, text=f"NEX XM Control Center v{sc.VERSION} · Windows-style utility", style="Muted.TLabel")
        self.fw_lbl.pack(side="left")

        self.details = ttk.Frame(outer, style="Bg.TFrame")
        nb = ttk.Notebook(self.details)
        nb.pack(fill="both", expand=True, pady=(12, 0))
        devtab = ttk.Frame(nb, padding=(2, 12), style="Bg.TFrame")
        bttab = ttk.Frame(nb, padding=(2, 12), style="Bg.TFrame")
        settab = ttk.Frame(nb, padding=(2, 12), style="Bg.TFrame")
        logtab = ttk.Frame(nb, padding=(2, 8), style="Bg.TFrame")
        rawtab = ttk.Frame(nb, padding=(2, 12), style="Bg.TFrame")
        nb.add(devtab, text="Device")
        nb.add(bttab, text="Bluetooth")
        nb.add(settab, text="Settings")
        nb.add(logtab, text="Log")
        nb.add(rawtab, text="Raw")

        conn = ttk.Frame(devtab, style="Bg.TFrame")
        conn.pack(fill="x")
        ttk.Label(conn, text="MAC", style="Muted.TLabel").pack(side="left")
        self.mac = ttk.Entry(conn, width=19)
        self.mac.pack(side="left", padx=(6, 14))
        ttk.Label(conn, text="Channel", style="Muted.TLabel").pack(side="left")
        self.channel = ttk.Entry(conn, width=4)
        self.channel.pack(side="left", padx=(6, 0))
        self.conn_hint = ttk.Label(conn, text="detecting…", style="Muted.TLabel")
        self.conn_hint.pack(side="left", padx=8)
        self.refresh_btn = ttk.Button(devtab, text="Refresh", style="Ghost.TButton",
                                      command=lambda: (self.worker.submit("refresh"), self.worker.submit("codecs"),
                                                       self.worker.submit("volume"), self.worker.submit("stc"),
                                                       self.worker.submit("bt", "state")))
        self.refresh_btn.pack(anchor="w", pady=(14, 0))

        # Bluetooth management: adapter power, discovery, pairing, audio profile
        btrow = ttk.Frame(bttab, style="Bg.TFrame")
        btrow.pack(fill="x")
        ttk.Label(btrow, text="Bluetooth adapter", style="Muted.TLabel").pack(side="left")
        self.bt_state_lbl = ttk.Label(btrow, text="unknown", style="Muted.TLabel")
        self.bt_state_lbl.pack(side="left", padx=(8, 0))
        for txt, on_ in (("Off", False), ("On", True)):
            ttk.Button(btrow, text=txt, style="Small.TButton",
                       command=lambda o=on_: self.worker.submit("bt", "power", o)).pack(side="right", padx=(4, 0))
        self.scanning = False
        self.bt_rows: dict = {}
        devrow = ttk.Frame(bttab, style="Bg.TFrame")
        devrow.pack(fill="x", pady=(10, 0))
        self.scan_btn = ttk.Button(devrow, text="Scan", style="Small.TButton", command=self.scan_clicked)
        self.scan_btn.pack(side="left", padx=(0, 4))
        self.pair_btn = ttk.Button(devrow, text="Pair", style="Small.TButton",
                                   command=lambda: self.bt_action("pair"))
        self.pair_btn.pack(side="left", padx=(0, 4))
        self.unpair_btn = ttk.Button(devrow, text="Unpair", style="Small.TButton",
                                     command=lambda: self.bt_action("unpair"))
        self.unpair_btn.pack(side="left", padx=(0, 4))
        self.audio_btn = ttk.Button(devrow, text="Connect audio", style="Small.TButton",
                                    command=self.bt_audio_clicked)
        self.audio_btn.pack(side="left")
        self.dev_tree = ttk.Treeview(bttab, columns=("name", "mac", "state"), show="headings",
                                     height=4, selectmode="browse")
        for col, text, width in (("name", "Device", 170), ("mac", "MAC", 150), ("state", "State", 140)):
            self.dev_tree.heading(col, text=text, anchor="w")
            self.dev_tree.column(col, width=width, anchor="w", stretch=(col == "name"))
        self.dev_tree.tag_configure("conn", foreground=OK)
        self.dev_tree.pack(fill="x", pady=(8, 0))
        self.dev_tree.bind("<<TreeviewSelect>>", self.dev_selected)
        self.mac.bind("<KeyRelease>", lambda _e: self.bt_update_buttons())
        ttk.Label(bttab, text="Click a device to make it the target. Disconnect audio also ends NEX's control link.",
                  style="Muted.TLabel", wraplength=560, justify="left").pack(anchor="w", pady=(8, 0))

        self._build_settings(settab)

        tools = ttk.Frame(logtab, style="Bg.TFrame")
        tools.pack(fill="x", pady=(0, 6))
        ttk.Label(tools, text="Detail", style="Muted.TLabel").pack(side="left")
        self.detail = ttk.Combobox(tools, values=["Info", "Debug (raw bytes)"], state="readonly", width=15)
        self.detail.current(0)
        self.detail.bind("<<ComboboxSelected>>", self.detail_changed)
        self.detail.pack(side="left", padx=6)
        ttk.Button(tools, text="Open log", style="Small.TButton", command=self.open_log).pack(side="right")
        ttk.Button(tools, text="Copy", style="Small.TButton", command=self.copy_log).pack(side="right", padx=4)
        ttk.Button(tools, text="Clear", style="Small.TButton",
                   command=lambda: self.logbox.delete("1.0", "end")).pack(side="right")
        box = ttk.Frame(logtab, style="Bg.TFrame")
        box.pack(fill="both", expand=True)
        self.logbox = tk.Text(box, height=10, bg="#0a0e14", fg="#c9d1d9", insertbackground=FG, relief="flat",
                              font=("monospace", 9), wrap="word", padx=6, pady=4, borderwidth=0,
                              highlightthickness=1, highlightbackground="#30363d")
        sb = ttk.Scrollbar(box, command=self.logbox.yview)
        self.logbox.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.logbox.pack(side="left", fill="both", expand=True)
        self.logbox.tag_configure("DEBUG", foreground="#6e7681")
        self.logbox.tag_configure("WARNING", foreground=WARN)
        self.logbox.tag_configure("ERROR", foreground=BAD)

        for r, (lbl, default) in enumerate([("Payload (hex)", "10 00"), ("Expect reply", "0x11"),
                                            ("Frame type", "0x0c")]):
            ttk.Label(rawtab, text=lbl, style="Muted.TLabel").grid(row=r, column=0, sticky="w", pady=3)
            e = ttk.Entry(rawtab, width=28)
            e.insert(0, default)
            e.grid(row=r, column=1, sticky="we", padx=8, pady=3)
            setattr(self, ["raw_payload", "raw_expect", "raw_type"][r], e)
        rawtab.columnconfigure(1, weight=1)
        self.raw_btn = ttk.Button(rawtab, text="Send", style="TButton", command=self.send_raw)
        self.raw_btn.grid(row=3, column=1, sticky="e", pady=(6, 0))
        self.raw_out = ttk.Label(rawtab, text="Leave “Expect reply” empty to send without waiting for an answer.",
                                 style="Muted.TLabel", wraplength=440)
        self.raw_out.grid(row=4, column=0, columnspan=2, sticky="w", pady=(8, 0))

        self.set_controls(False)
        self.set_window_icon()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.live: list = []
        self._focus_refresh = 0.0
        root.bind("<FocusIn>", self._focus_in)
        root.bind("<Control-q>", lambda _e: self.quit())
        root.bind("<Escape>", lambda _e: self.on_close())
        root.after(100, self.pump)

    def toggle_details(self):
        """Popup behaviour: the window stays small; advanced tools appear on demand."""
        self.expanded = not self.expanded
        if self.expanded:
            self.details.pack(fill="both", expand=True)
            self.root.geometry("640x900")
            self.details_btn.configure(text="Hide details")
        else:
            self.details.forget()
            self.root.geometry("450x590")
            self.details_btn.configure(text="Details")

    # -- settings panel
    def _build_settings(self, tab):
        self.vars: dict = {}
        self.setting_widgets = {}
        cols = [("Tray & startup", [("tray", "Tray icon"), ("close_to_tray", "Close to tray"),
                                     ("start_minimized", "Start minimized"), ("autostart", "Start on login"),
                                     ("auto_connect", "Connect on start")]),
                ("Connection & alerts", [("auto_reconnect", "Auto-reconnect"), ("low_battery_notify", "Low battery at"),
                                         ("full_notify", "Fully charged alert"),
                                         ("connection_notify", "Connect / disconnect alerts"),
                                         ("stc_keep_off", "Keep speak-to-chat off"),
                                         ("live_updates", "Live updates (volume, devices, battery)")])]
        for c, (heading, rows) in enumerate(cols):
            frame = ttk.Frame(tab, style="Bg.TFrame")
            frame.grid(row=0, column=c, sticky="nw", padx=(0, 24))
            ttk.Label(frame, text=heading, style="Sub.TLabel").pack(anchor="w", pady=(0, 6))
            for key, text in rows:
                line = ttk.Frame(frame, style="Bg.TFrame")
                line.pack(anchor="w", pady=2)
                v = tk.BooleanVar(value=bool(self.settings[key]))
                self.vars[key] = v
                w = ttk.Checkbutton(line, text=text, variable=v, style="Bg.TCheckbutton",
                                    command=lambda k=key: self.setting_changed(k))
                w.pack(side="left")
                self.setting_widgets[key] = w
                if key == "low_battery_notify":
                    self.low_level = tk.IntVar(value=int(self.settings["low_battery_level"]))
                    sp = ttk.Spinbox(line, from_=5, to=50, increment=5, width=3, textvariable=self.low_level,
                                     command=lambda: self.setting_changed("low_battery_level"))
                    sp.pack(side="left", padx=(6, 2))
                    sp.bind("<FocusOut>", lambda _e: self.setting_changed("low_battery_level"))
                    ttk.Label(line, text="%", style="Muted.TLabel").pack(side="left")
            if c == 1:
                line = ttk.Frame(frame, style="Bg.TFrame")
                line.pack(anchor="w", pady=(3, 0))
                ttk.Label(line, text="Check battery every", style="Muted.TLabel").pack(side="left")
                self.poll = tk.IntVar(value=int(self.settings["poll_minutes"]))
                sp2 = ttk.Spinbox(line, from_=1, to=60, width=3, textvariable=self.poll,
                                  command=lambda: self.setting_changed("poll_minutes"))
                sp2.pack(side="left", padx=6)
                sp2.bind("<FocusOut>", lambda _e: self.setting_changed("poll_minutes"))
                ttk.Label(line, text="min", style="Muted.TLabel").pack(side="left")
        self.tray_lbl = ttk.Label(tab, text="", style="Muted.TLabel", wraplength=500, justify="left")
        self.tray_lbl.grid(row=1, column=0, columnspan=2, sticky="w", pady=(12, 0))

    def _int(self, var, default, lo, hi):
        try:
            return max(lo, min(hi, int(var.get())))
        except (tk.TclError, ValueError):
            return default

    def setting_changed(self, key):
        for k, v in self.vars.items():
            self.settings[k] = bool(v.get())
        self.settings["low_battery_level"] = self._int(self.low_level, 20, 5, 50)
        self.settings["poll_minutes"] = self._int(self.poll, 5, 1, 60)
        if key == "autostart":
            err = set_autostart(self.settings["autostart"])
            if err:
                log.error("autostart: %s", err)
                self.settings["autostart"] = not self.settings["autostart"]
                self.vars["autostart"].set(self.settings["autostart"])
        if key == "tray":
            self.start_tray()
            if not self.settings["tray"] and not self.visible:
                self.show_window()
        if key in ("auto_reconnect", "poll_minutes"):
            self.apply_worker_settings()
        if key == "live_updates":
            self.start_live()
            self.apply_worker_settings()
        if key == "low_battery_level":
            self.low_notified = False
        save_settings(self.settings)
        self.refresh_tray_label()

    # -- live updates: follow changes made outside the window (system volume, phone, gestures, ...)
    def start_live(self):
        self.stop_live()
        if self.worker.demo or not self.settings["live_updates"]:
            return
        self.live = [livemod.AudioWatcher(self._live_audio), livemod.BluezWatcher(self._live_bluez)]
        for w in self.live:
            w.start()
        log.debug("live updates on")

    def stop_live(self):
        for w in getattr(self, "live", []):
            w.stop()
        self.live = []

    def _live_audio(self, tags):          # runs in the watcher thread: only queue worker commands here
        if "volume" in tags:
            self.worker.submit("volume", True)
        if "codec" in tags:
            self.worker.submit("codecs")

    def _live_bluez(self, tags):          # same: no Tk calls
        if "battery" in tags:
            self.worker.submit("battery")
        if tags & {"adapter", "device"} and not (self.worker.bt.scanning and tags == {"device"}):
            self.worker.submit("bt", "state")      # a running scan refreshes the list itself when done

    def _focus_in(self, event):
        """Catch-all for anything the watchers can't see: refresh when the window gets focus."""
        if event.widget is not self.root or self.worker.demo or time.monotonic() - self._focus_refresh < 3.0:
            return
        self._focus_refresh = time.monotonic()
        for cmd in (("volume", True), ("codecs",), ("battery",), ("bt", "state")):
            self.worker.submit(*cmd)

    def apply_worker_settings(self):
        self.worker.submit("configure", self.settings["auto_reconnect"], float(self.settings["poll_minutes"]),
                           bool(self.settings["stc_keep_off"]), bool(self.settings["live_updates"]))

    # -- tray and window
    def start_tray(self):
        if self.tray:
            self.tray.stop()
        self.tray = traymod.Tray(lambda action, **kw: self.ui.put(("tray", dict(action=action, **kw))))
        self.tray.start(register=bool(self.settings["tray"]))
        self.push_tray_state()
        self.refresh_tray_label()

    def tray_ok(self) -> bool:
        return bool(self.tray and self.tray.available)

    def refresh_tray_label(self):
        if self.tray_ok():
            text = "Tray icon active. Left-click it to show/hide this window, middle-click to switch mode, " \
                   "scroll on it to change the ambient level."
        elif self.settings["tray"]:
            text = f"Tray icon not available: {self.tray.reason if self.tray else 'not started'}."
        else:
            text = "Tray icon is off."
        self.tray_lbl.configure(text=text)
        tray_on = self.settings["tray"]
        for k in ("close_to_tray", "start_minimized"):
            self.setting_widgets[k].state(["!disabled"] if tray_on else ["disabled"])

    def push_tray_state(self):
        if self.tray:
            self.tray.update(connected=self.connected, waiting=self.waiting, battery=self.battery,
                             charging=self.charging, mode=self.mode.get() if self.connected else None,
                             window_visible=self.visible, name=self.model_name)

    def notify(self, summary, body="", urgency=1):
        if self.tray:
            self.tray.notify(summary, body, urgency)

    def set_window_icon(self):
        try:
            png = traymod.to_png(traymod.icon_rows(48, self.battery, self.connected))
            self.icon_img = tk.PhotoImage(data=base64.b64encode(png))
            self.root.iconphoto(True, self.icon_img)
        except tk.TclError as e:
            log.debug("window icon: %s", e)
        title = "NEX XM"
        if self.connected and self.battery is not None:
            title = f"NEX XM · {self.battery}%"
        self.root.title(title)

    def hide_window(self):
        self.root.withdraw()
        self.visible = False
        self.push_tray_state()

    def show_window(self):
        self.root.deiconify()
        self.root.lift()
        try:
            self.root.focus_force()
        except tk.TclError:
            pass
        self.visible = True
        self.push_tray_state()

    def toggle_window(self):
        self.hide_window() if self.visible else self.show_window()

    def ensure_visible_without_tray(self):
        if not self.visible and not self.tray_ok():
            log.info("no tray icon available, showing the window")
            self.show_window()

    def on_close(self):
        if self.tray_ok() and self.settings["close_to_tray"]:
            self.hide_window()
            if not self.settings["tray_hint_shown"]:
                self.notify("Still running in the tray",
                            "Click the headphones icon to open the window. Quit from its menu.")
                self.settings["tray_hint_shown"] = True
                save_settings(self.settings)
        else:
            self.quit()

    def on_tray(self, action, **kw):
        if action in ("tray_ready", "tray_lost"):
            if action == "tray_lost":
                self.ensure_visible_without_tray()
            self.push_tray_state()
            self.refresh_tray_label()
        elif action == "toggle_window":
            self.toggle_window()
        elif action == "quit":
            self.quit()
        elif action == "connect_toggle":
            self.toggle_connect()
        elif action == "mode" and self.connected:
            self.mode.set(kw["mode"])
            self.mode_changed()
        elif action == "cycle_mode" and self.connected:
            order = [m for m, _ in MODES]
            cur = self.mode.get()
            self.mode.set(order[(order.index(cur) + 1) % len(order)] if cur in order else "nc")
            self.mode_changed()
        elif action == "scroll" and self.connected and self.mode.get() == "ambient":
            if kw.get("orientation", "vertical") == "vertical" and kw.get("delta"):
                new = max(1, min(20, int(self.level.get()) + (1 if kw["delta"] > 0 else -1)))
                self.level.set(new)
                self.level_moved(new)

    # -- styling (Ultra Minimal: flat surfaces, subtle hover, no colour noise)
    FONT_CANDIDATES = ("Segoe UI Variable Text", "Segoe UI Variable Display", "Segoe UI Variable",
                       "Segoe UI", "Inter", "Cantarell", "Noto Sans", "DejaVu Sans")

    def _font(self):
        try:
            fams = {f.lower(): f for f in tkfont.families(self.root)}
        except tk.TclError:
            return "TkDefaultFont"
        for cand in self.FONT_CANDIDATES:
            if cand.lower() in fams:
                return fams[cand.lower()]
        return "TkDefaultFont"

    def _style(self):
        fam = self.font_family = self._font()
        s = ttk.Style(self.root)
        s.theme_use("clam")
        s.configure(".", background=BG, foreground=FG, fieldbackground=FIELD, bordercolor="#30363d",
                    lightcolor=BG, darkcolor=BG, troughcolor="#21262d", focuscolor=CARD,
                    font=(fam, 10))
        s.configure("Bg.TFrame", background=BG)
        s.configure("Card.TFrame", background=CARD)
        s.configure("TLabel", background=BG, foreground=FG)
        s.configure("Card.TLabel", background=CARD, foreground=FG)
        s.configure("Brand.TLabel", background=BG, foreground=FG, font=(fam, 20, "bold"))
        s.configure("Sub.TLabel", background=BG, foreground=MUTED, font=(fam, 9))
        s.configure("Muted.TLabel", background=BG, foreground=MUTED)
        s.configure("Big.TLabel", background=BG, foreground=FG, font=(fam, 24, "bold"))
        s.configure("CardBig.TLabel", background=CARD, foreground=FG, font=(fam, 24, "bold"))
        # buttons: flat surfaces a hair brighter than the background; only hover tells you
        s.configure("TButton", background="#21262d", foreground=FG, padding=(12, 6),
                    borderwidth=0, relief="flat", font=(fam, 10))
        s.map("TButton", background=[("disabled", "#151a21"), ("pressed", PRESS), ("active", HOVER)],
              foreground=[("disabled", "#545d68")])
        s.configure("Ghost.TButton", background=BG, foreground=MUTED, padding=(2, 4))
        s.map("Ghost.TButton", background=[("active", BG), ("pressed", BG)],
              foreground=[("active", ACCENT), ("pressed", ACCENT)])
        s.configure("Small.TButton", padding=(8, 3))
        # the one bright moment: electric-blue Connect button
        s.configure("Accent.TButton", background=ACCENT, foreground="#ffffff", font=(fam, 10, "bold"))
        s.map("Accent.TButton",
              background=[("disabled", "#2d3646"), ("pressed", "#3f66d6"), ("active", "#628cff")],
              foreground=[("disabled", "#7d8590"), ("pressed", "#ffffff"), ("active", "#ffffff")])
        # segmented mode control: selected = solid accent, everything else stays quiet
        s.configure("Seg.Toolbutton", background=FIELD, foreground=MUTED, padding=(8, 9),
                    anchor="center", borderwidth=0, focuscolor=CARD, font=(fam, 10))
        s.map("Seg.Toolbutton",
              background=[("disabled", "#151a21"), ("selected", ACCENT), ("active", HOVER)],
              foreground=[("disabled", "#545d68"), ("selected", "#ffffff"), ("active", FG)])
        s.configure("Bg.TCheckbutton", background=BG, foreground=FG, focuscolor=BG)
        s.map("Bg.TCheckbutton", background=[("active", BG)], foreground=[("disabled", "#545d68")])
        s.configure("Card.TCheckbutton", background=CARD, foreground=FG)
        s.map("Card.TCheckbutton", background=[("active", CARD)], foreground=[("disabled", "#545d68")])
        s.configure("TSeparator", background="#30363d")
        # battery: one thin quiet line in the accent colour; only low battery changes hue
        s.configure("Batt.Horizontal.TProgressbar", background=BATT_OK, troughcolor="#21262d",
                    thickness=6, borderwidth=0, lightcolor=BATT_OK, darkcolor=BATT_OK)
        # tabs: text only, a faint highlight when selected
        s.configure("TNotebook", background=BG, borderwidth=0)
        s.configure("TNotebook.Tab", background=BG, foreground=MUTED, padding=(4, 6),
                    lightcolor=BG, bordercolor=BG, focuscolor=BG, font=(fam, 10))
        s.map("TNotebook.Tab", background=[("selected", CARD)],
              foreground=[("selected", FG), ("active", ACCENT)],
              bordercolor=[("selected", CARD)], lightcolor=[("selected", CARD)])
        s.configure("Treeview", background=FIELD, fieldbackground=FIELD, foreground=FG, rowheight=24,
                    borderwidth=0, font=(fam, 10))
        s.map("Treeview", background=[("selected", SEL)], foreground=[("selected", FG)])
        s.configure("Treeview.Heading", background=CARD, foreground=MUTED, relief="flat", font=(fam, 9))
        s.map("Treeview.Heading", background=[("active", CARD)])
        s.configure("TEntry", fieldbackground=FIELD, foreground=FG, insertcolor=FG,
                    borderwidth=1, relief="flat", padding=5)
        s.map("TEntry", bordercolor=[("focus", ACCENT)], fieldbackground=[("disabled", "#151a21")])
        s.configure("TSpinbox", fieldbackground=FIELD, foreground=FG, arrowcolor=MUTED, borderwidth=1)
        s.configure("TCombobox", fieldbackground=FIELD, background="#21262d", foreground=FG,
                    arrowcolor=MUTED, borderwidth=1)
        s.map("TCombobox", fieldbackground=[("readonly", FIELD)], foreground=[("readonly", FG)],
              selectbackground=[("readonly", ACCENT)], selectforeground=[("readonly", "#ffffff")])
        s.configure("TScale", background=BG, troughcolor="#21262d")
        s.configure("Horizontal.TScale", background=BG, troughcolor="#21262d")
        s.configure("Card.Horizontal.TScale", background=CARD, troughcolor="#21262d")
        self.root.option_add("*TCombobox*Listbox.background", FIELD)
        self.root.option_add("*TCombobox*Listbox.foreground", FG)
        self.root.option_add("*TCombobox*Listbox.selectBackground", SEL)
        self.root.option_add("*TCombobox*Listbox.selectForeground", FG)

    # -- state helpers
    def set_status(self, text, color=MUTED):
        self.status.configure(text=text)
        self.dot.configure(fg=color)

    def set_controls(self, on: bool):
        state = ["!disabled"] if on else ["disabled"]
        for w in self.mode_btns + [self.refresh_btn, self.raw_btn, self.voice_chk]:
            w.state(state)
        self.update_ambient_controls(on)

    def update_ambient_controls(self, on=None):
        on = self.connected if on is None else on
        amb = on and self.mode.get() == "ambient"
        self.level_scale.state(["!disabled"] if amb else ["disabled"])
        self.voice_chk.state(["!disabled"] if amb else ["disabled"])

    # -- user actions
    def toggle_connect(self):
        if self.connected or self.waiting:
            self.worker.submit("disconnect")
        else:
            self.start_connect(auto=False)

    def start_connect(self, auto: bool):
        self.connect_btn.state(["disabled"])
        self.set_status("Connecting…", WARN)
        self.worker.submit("connect", self.mac.get(), self.channel.get(), auto)

    def mode_changed(self):
        self.update_ambient_controls()
        self.apply_asm()
        self.push_tray_state()

    def level_moved(self, _value):
        self.level_val.configure(text=str(int(float(self.level.get()))))
        if self.suppress:
            return
        if self.level_job:
            self.root.after_cancel(self.level_job)
        self.level_job = self.root.after(350, self.apply_asm)  # debounce slider drags

    def volume_moved(self, _value):
        pct = int(float(self.vol.get()))
        self.vol_val.configure(text=f"{pct}%")
        if self.suppress:
            return
        self._vol_touch = time.monotonic()
        if self._voljob:
            self.root.after_cancel(self._voljob)
        self._voljob = self.root.after(350, lambda: self.worker.submit("set_volume", pct))

    def stc_toggled(self):
        if self.suppress:
            return
        self.worker.submit("set_stc", self.stc.get())

    def apply_asm(self):
        self.level_job = None
        if self.suppress or not self.connected:
            return
        self.worker.submit("set_asm", self.mode.get(), int(float(self.level.get())), bool(self.voice.get()))

    def send_raw(self):
        self.raw_out.configure(text="sending…")
        self.worker.submit("raw", self.raw_payload.get(), self.raw_expect.get(), self.raw_type.get())

    def detail_changed(self, _e=None):
        self.handler.setLevel(logging.DEBUG if self.detail.current() == 1 else logging.INFO)

    def copy_log(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.logbox.get("1.0", "end"))
        self.set_status("Log copied to clipboard", self.dot.cget("fg"))

    def open_log(self):
        if not self.log_file:
            return
        try:
            subprocess.Popen(["xdg-open", os.path.dirname(self.log_file)],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            log.warning("could not open %s; the full log is at that path", self.log_file)

    def quit(self):
        self.stop_live()
        if self.tray:
            self.tray.stop()
        self.worker.submit("quit")
        self.root.after(150, self.root.destroy)

    # -- messages from the worker
    def pump(self):
        try:
            while True:
                kind, d = self.ui.get_nowait()
                getattr(self, "on_" + kind)(**d)
        except queue.Empty:
            pass
        self.root.after(100, self.pump)

    def on_log(self, text, level):
        tag = logging.getLevelName(level)
        self.logbox.insert("end", text + "\n", tag)
        if int(self.logbox.index("end-1c").split(".")[0]) > 3000:
            self.logbox.delete("1.0", "500.0")
        self.logbox.see("end")

    def on_status(self, text):
        self.set_status(text, WARN)

    def _fill(self, entry, value):
        entry.delete(0, "end")
        if value not in (None, ""):
            entry.insert(0, str(value))

    def on_detected(self, mac, channel, source):
        if not self.mac.get().strip():
            self._fill(self.mac, mac)
        if not self.channel.get().strip():
            self._fill(self.channel, channel)
        self.conn_hint.configure(text=source)

    def on_connected(self, name, mac, channel):
        self._fill(self.mac, mac)
        self._fill(self.channel, channel)
        self.conn_hint.configure(text="in use")
        self.connected = True
        self.waiting = False
        self.model_name = name
        self.set_status(f"{name} · {mac} · channel {channel}", OK)
        self.connect_btn.configure(text="Disconnect")
        self.connect_btn.state(["!disabled"])
        self.set_controls(True)
        if self.settings["connection_notify"]:
            self.notify("Headphones connected", name)
        self.set_window_icon()
        self.push_tray_state()

    def on_disconnected(self, by_user: bool = True):
        was = self.connected
        self.connected = False
        if by_user:
            self.waiting = False
        self.set_status("Not connected", MUTED)
        self.connect_btn.configure(text="Connect")
        self.connect_btn.state(["!disabled"])
        self.set_controls(False)
        if was and not by_user and self.settings["connection_notify"]:
            self.notify("Headphones disconnected", "Will reconnect when they're back."
                        if self.settings["auto_reconnect"] else "")
        self.set_window_icon()
        self.push_tray_state()

    def on_waiting(self):
        self.waiting = True
        self.set_status("Waiting for the headphones to connect to this computer…", WARN)
        self.connect_btn.configure(text="Stop")
        self.connect_btn.state(["!disabled"])
        self.push_tray_state()

    def on_volume(self, pct, muted, live=False):
        if live and time.monotonic() - self._vol_touch < 1.5:
            return        # the user is dragging the slider: don't fight them with stale readings
        self.suppress = True
        self.vol.set(int(pct))
        self.vol_val.configure(text=f"{int(pct)}%" + (" · muted" if muted else ""))
        self.root.after(50, lambda: setattr(self, "suppress", False))

    def on_stc(self, on, known=True, unsure=False):
        self.suppress = True
        if on is not None:
            self.stc.set(bool(on))
        base = "Speak-to-chat (pause when you speak)"
        self.stc_chk.configure(text=base + (" — not available on this model" if not known else
                                            " — state unknown until toggled" if unsure else ""))
        self.stc_chk.state(["!disabled"] if known else ["disabled"])
        self.root.after(50, lambda: setattr(self, "suppress", False))

    # -- device list (Device tab)
    def _bt_target(self) -> str:
        return self.mac.get().strip().upper().replace("-", ":")

    def scan_clicked(self):
        self.worker.submit("bt", "scan_stop" if self.scanning else "scan")

    def bt_action(self, action):
        mac = self._bt_target()
        if not mac:
            self.set_status("Select a device in the list first (Scan finds new ones)", WARN)
            return
        if action == "unpair":
            name = (self.bt_rows.get(mac) or {}).get("name") or mac
            if not messagebox.askyesno("Unpair", f"Remove {name}?\n\nThe pairing keys are deleted; to use it "
                                       "again the device has to be put in pairing mode and paired anew.",
                                       icon="warning", parent=self.root):
                return
        self.worker.submit("bt", action, mac)

    def bt_audio_clicked(self):
        row = self.bt_rows.get(self._bt_target())
        self.bt_action("audio_off" if row and row.get("connected") else "audio_on")

    def dev_selected(self, _e=None):
        sel = self.dev_tree.selection()
        if not sel:
            return
        if sel[0] != self._bt_target():
            self._fill(self.mac, sel[0])
            self._fill(self.channel, "")          # the saved channel belongs to the previous device
            self.conn_hint.configure(text="channel will be found on connect")
        self.bt_update_buttons()

    def bt_update_buttons(self):
        row = self.bt_rows.get(self._bt_target())
        self.audio_btn.configure(text="Disconnect audio" if row and row.get("connected") else "Connect audio")
        self.pair_btn.state(["disabled"] if row and row.get("paired") else ["!disabled"])
        self.unpair_btn.state(["disabled"] if row and not row.get("paired") else ["!disabled"])

    def render_devices(self):
        keep = self._bt_target()
        order = sorted(self.bt_rows.items(),
                       key=lambda kv: (not kv[1].get("connected"), not kv[1].get("sony"),
                                       not kv[1].get("paired"), (kv[1].get("name") or "~").lower()))
        self.dev_tree.delete(*self.dev_tree.get_children())
        for mac, r in order:
            state = "connected" if r.get("connected") else "paired" if r.get("paired") else "not paired"
            if r.get("sony"):
                state += " · Sony"
            self.dev_tree.insert("", "end", iid=mac, values=(r.get("name") or "(no name)", mac, state),
                                 tags=("conn",) if r.get("connected") else ())
        if keep in self.bt_rows:
            self.dev_tree.selection_set(keep)
        self.bt_update_buttons()

    def on_bt_devices(self, rows, scanning=None):
        for r in rows:
            cur = self.bt_rows.setdefault(r["mac"], {"name": "", "paired": False, "connected": False,
                                                    "trusted": False, "sony": False})
            cur.update({k: v for k, v in r.items() if not (k == "name" and not v)})
        if scanning is not None:
            self.scanning = scanning
            self.scan_btn.configure(text="Stop scan" if scanning else "Scan")
        self.render_devices()

    def on_bt_remove(self, mac):
        self.bt_rows.pop(mac, None)
        self.render_devices()

    def on_bt_target(self, mac):
        self._fill(self.mac, mac)
        self.render_devices()

    def on_bt_state(self, powered):
        self.bt_state_lbl.configure(
            text="on" if powered else "off — nothing is reachable" if powered is False else "unknown",
            foreground=OK if powered else BAD if powered is False else MUTED)

    def on_error(self, msg):
        if not self.connected:
            self.on_disconnected()
        self.set_status(msg if len(msg) < 90 else msg[:87] + "…", BAD)
        self.raw_out.configure(text=msg)

    def on_battery(self, level, charging):
        self.batt_bar.configure(value=level)
        self.batt_lbl.configure(text=f"{level}%")
        self.charge_lbl.configure(text="Charging" if charging else "On battery")
        color = BATT_OK if level > 30 else WARN if level > 15 else BAD
        ttk.Style(self.root).configure("Batt.Horizontal.TProgressbar", background=color)
        changed = (level, charging) != (self.battery, self.charging)
        self.battery, self.charging = level, charging
        threshold = int(self.settings["low_battery_level"])
        if charging or level > threshold + 5:
            self.low_notified = False
        elif level <= threshold and not self.low_notified and self.settings["low_battery_notify"]:
            self.notify("Headphones battery low", f"{level}% left", urgency=2)
            self.low_notified = True
        if not charging:
            self.full_notified = False
        elif level >= 100 and not self.full_notified and self.settings["full_notify"]:
            self.notify("Headphones fully charged", "100%")
            self.full_notified = True
        if changed:
            self.set_window_icon()
            self.push_tray_state()

    def on_asm(self, mode, level, voice):
        if self.level_job:      # the level slider is being dragged: a stale reading would yank it back
            return
        self.suppress = True
        try:
            self.mode.set(mode if mode in dict(MODES) else "nc")
            self.level.set(max(1, level))
            self.level_val.configure(text=str(max(1, level)))
            self.voice.set(voice)
            self.update_ambient_controls()
        finally:
            self.suppress = False
        self.push_tray_state()

    def on_firmware(self, version):
        self.fw_lbl.configure(text=f"NEX XM Control Center v{sc.VERSION} · firmware {version}")

    def on_codecs(self, current, options):
        self.codec_opts = list(options)
        sel = next((i for i, (p, d) in enumerate(self.codec_opts)
                    if p == current or sc.codec_from_profile(p, d) == current), -1)
        if not self.codec_opts:
            self.codec.configure(values=[], state="disabled")
            self.codec_lbl.configure(text="Bluetooth audio")
            return
        names = [d if d and sc.codec_from_profile(p, d) in d else (d or sc.codec_from_profile(p, d))
                 for p, d in self.codec_opts]
        self.codec.configure(values=names, state="readonly")
        if sel >= 0:
            self.codec.current(sel)
            self.codec_lbl.configure(text=f"Bluetooth audio · {sc.codec_from_profile(*self.codec_opts[sel])}")
        else:
            self.codec_lbl.configure(text="Bluetooth audio")

    def codec_changed(self, _e=None):
        i = self.codec.current()
        if i >= 0 and self.codec_opts:
            profile = self.codec_opts[i][0]
            self.codec.state(["disabled"])
            self.worker.submit("set_codec", profile)

    def on_raw(self, text):
        self.raw_out.configure(text=text)


def main():
    p = argparse.ArgumentParser(description="Small window for controlling Sony WH-1000XM4/XM5/XM6 headphones.")
    p.add_argument("--demo", nargs="?", const="wh-1000xm4", default=None, metavar="MODEL",
                   choices=sorted(sc.MODELS),
                   help="simulate headphones (no Bluetooth needed); optional model, e.g. --demo wh-1000xm5")
    p.add_argument("--timeout", type=float, default=5.0)
    p.add_argument("--log-file", default=sc.DEFAULT_LOG)
    p.add_argument("--no-log-file", action="store_true")
    p.add_argument("--connect", action="store_true", help="connect on start")
    p.add_argument("--minimized", action="store_true", help="start hidden in the tray (used by autostart)")
    p.add_argument("--no-tray", action="store_true", help="don't show a tray icon this time")
    args = p.parse_args()

    log_file = None if args.no_log_file else args.log_file
    sc.setup_logging(0, log_file)  # file gets everything; console stays quiet
    ui: queue.Queue = queue.Queue()
    handler = QueueHandler(ui)
    log.addHandler(handler)

    settings = load_settings()
    if args.no_tray:
        settings["tray"] = False
    worker = Worker(ui, args.demo, args.timeout)
    worker.start()
    root = tk.Tk()
    app = App(root, worker, ui, handler, log_file, settings)
    app.apply_worker_settings()
    app.start_live()
    app.start_tray()
    log.info("sonyctl GUI %s started%s; full log: %s", sc.VERSION, " in demo mode" if args.demo else "",
             log_file or "(disabled)")
    if (args.minimized or settings["start_minimized"]) and settings["tray"]:
        app.hide_window()
        # if no tray shows up (e.g. the panel isn't running), don't stay invisible
        root.after(10000, app.ensure_visible_without_tray)
    worker.submit("detect")
    worker.submit("bt", "state")
    worker.submit("volume")
    if args.connect or args.demo:
        root.after(300, lambda: app.start_connect(auto=False))
    elif settings["auto_connect"]:
        root.after(300, lambda: app.start_connect(auto=True))
    root.mainloop()


if __name__ == "__main__":
    main()
