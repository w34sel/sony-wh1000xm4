"""Live change watchers: tell the window when something it shows has changed outside of it.

Nothing here touches the UI. Each watcher runs in its own daemon thread and calls a plain
callback with a set of "what changed" tags; the GUI turns those into queued worker commands.

  AudioWatcher  `pactl subscribe` (PipeWire-pulse and PulseAudio): output volume / mute, default
                sink and Bluetooth profile (codec) changes. Falls back to light polling when pactl
                is missing or keeps failing.
  BluezWatcher  BlueZ's D-Bus signals (via jeepney, the same optional package the tray uses):
                device connect / pair / trust / rename / removal, adapter power and the headset's
                battery percentage. Falls back to polling when D-Bus isn't reachable.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import threading
import time

log = logging.getLogger("sonyctl")

# --------------------------------------------------------------------------- pure helpers (tested)

_PACTL_EVENT = re.compile(r"'(new|change|remove)'.*?\b(sink-input|source-output|sink|source|card|server)\b", re.I)


def parse_pactl_event(line: str) -> set[str]:
    """Map one `pactl subscribe` line to {"volume", "codec"} (empty set = irrelevant).

    Run with LC_ALL=C: pactl translates "Event 'change' on sink #5" (German: "Ereignis ... bei"),
    the quoted verb and the object name stay stable."""
    m = _PACTL_EVENT.search(line or "")
    if not m:
        return set()
    verb, obj = m.group(1), m.group(2).lower()
    if obj == "sink":
        return {"volume"}                 # volume, mute, state and port changes of an output
    if obj == "card":
        return {"codec", "volume"}        # Bluetooth profile switch: new codec, new sink
    if obj == "server":
        return {"codec", "volume"}        # default sink changed / server restarted
    return set()


_DEVICE_PROPS = frozenset({"Connected", "Paired", "Trusted", "Name", "Alias", "Blocked"})


def classify_bluez(member: str, path: str, body) -> str | None:
    """Reduce a BlueZ D-Bus signal to "adapter", "device", "battery" or None (ignore).

    RSSI, ManufacturerData, TxPower and friends fire constantly while scanning and are ignored."""
    try:
        if member == "InterfacesRemoved":
            ifaces = body[1] if len(body) > 1 else []
            return "device" if "org.bluez.Device1" in ifaces else None
        if member != "PropertiesChanged" or not body:
            return None
        iface, changed = body[0], set(body[1])
    except (TypeError, IndexError, KeyError):
        return None
    if iface == "org.bluez.Adapter1":
        return "adapter" if "Powered" in changed else None
    if iface == "org.bluez.Device1":
        return "device" if changed & _DEVICE_PROPS else None
    if iface == "org.bluez.Battery1":
        return "battery" if "Percentage" in changed else None
    return None


class Coalescer:
    """Collect tags for `delay` seconds, then call fire(tags) once (bursts become one refresh)."""

    def __init__(self, fire, delay: float = 0.15):
        self.fire, self.delay = fire, delay
        self._lock = threading.Lock()
        self._pending: set[str] = set()
        self._timer: threading.Timer | None = None

    def add(self, tags):
        with self._lock:
            self._pending.update(tags)
            if self._timer is None and self._pending:
                self._timer = threading.Timer(self.delay, self._go)
                self._timer.daemon = True
                self._timer.start()

    def _go(self):
        with self._lock:
            tags, self._pending, self._timer = self._pending, set(), None
        if tags:
            try:
                self.fire(tags)
            except Exception:
                log.exception("live update callback failed")

    def cancel(self):
        with self._lock:
            if self._timer:
                self._timer.cancel()
            self._timer, self._pending = None, set()


# --------------------------------------------------------------------------- watchers

class _Watcher(threading.Thread):
    def __init__(self, name: str):
        super().__init__(daemon=True, name=name)
        self._halt = threading.Event()
        self._proc: subprocess.Popen | None = None

    def stop(self):
        self._halt.set()
        p = self._proc
        if p is not None:
            try:
                p.terminate()
            except OSError:
                pass

    def _sleep(self, seconds: float) -> bool:
        """Sleep, but wake up early on stop(). True = stopped."""
        return self._halt.wait(seconds)


class AudioWatcher(_Watcher):
    """on_change({"volume", "codec"}) whenever the audio server reports a change."""

    POLL_SECONDS = 3.0

    def __init__(self, on_change, delay: float = 0.15):
        super().__init__("audio-watch")
        self.on_change = on_change
        self._co = Coalescer(on_change, delay)
        self.mode = "starting"      # "pactl" or "poll" once running (visible in the log / tests)

    def run(self):
        backoff = 2.0
        while not self._halt.is_set():
            if shutil.which("pactl"):
                started = time.monotonic()
                if self.mode != "pactl":
                    log.info("live updates: following volume and codec via pactl subscribe")
                self.mode = "pactl"
                try:
                    self._follow()
                except Exception as e:
                    log.debug("audio watch: %s", e)
                if self._halt.is_set():
                    break
                # the audio server went away (restart) or pactl died: wait, then refresh everything
                backoff = 2.0 if time.monotonic() - started > 30 else min(backoff * 2, 30.0)
                log.debug("audio watch: pactl subscribe ended, retrying in %.0f s", backoff)
                if self._sleep(backoff):
                    break
                self._co.add({"volume", "codec"})
            else:
                self.mode = "poll"
                log.info("live updates: pactl not found, polling the volume every %.0f s", self.POLL_SECONDS)
                while not self._halt.is_set() and not shutil.which("pactl"):
                    self._co.add({"volume"})
                    if self._sleep(self.POLL_SECONDS):
                        break
        self._co.cancel()

    def _follow(self):
        env = dict(os.environ, LC_ALL="C", LANG="C", LANGUAGE="C")
        self._proc = subprocess.Popen(["pactl", "subscribe"], stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                                      text=True, errors="replace", env=env, bufsize=1)
        try:
            for line in self._proc.stdout:
                tags = parse_pactl_event(line)
                if tags:
                    self._co.add(tags)
        finally:
            try:
                self._proc.kill()
            except OSError:
                pass
            self._proc = None


class BluezWatcher(_Watcher):
    """on_change({"adapter" | "device" | "battery", ...}) for BlueZ state changes."""

    POLL_SECONDS = 8.0
    RULES = (
        "type='signal',sender='org.bluez',interface='org.freedesktop.DBus.Properties',member='PropertiesChanged'",
        "type='signal',sender='org.bluez',interface='org.freedesktop.DBus.ObjectManager',member='InterfacesRemoved'",
    )

    def __init__(self, on_change, delay: float = 0.4, bus: str = "SYSTEM"):
        super().__init__("bluez-watch")
        self.on_change = on_change
        self.bus = bus
        self._co = Coalescer(on_change, delay)
        self.mode = "starting"      # "dbus" or "poll"

    def run(self):
        retry = 3.0
        while not self._halt.is_set():
            try:
                if self.mode != "dbus":
                    log.info("live updates: following Bluetooth devices and battery via BlueZ D-Bus")
                self.mode = "dbus"
                self._follow_dbus()
            except ImportError:
                self.mode = "poll"
                log.info("live updates: python package 'jeepney' missing, polling Bluetooth state every %.0f s",
                         self.POLL_SECONDS)
                self._poll_forever()
                break
            except Exception as e:
                log.debug("bluez watch: %s", e)
            if self._halt.is_set():
                break
            # no system bus, or BlueZ restarted: poll meanwhile, then try D-Bus again
            self.mode = "poll"
            self._co.add({"adapter", "device"})
            if self._sleep(retry):
                break
            retry = min(retry * 2, 60.0)
        self._co.cancel()

    def _poll_forever(self):
        while not self._halt.is_set():
            self._co.add({"adapter", "device"})
            if self._sleep(self.POLL_SECONDS):
                break

    def _follow_dbus(self):
        from jeepney import DBusAddress, HeaderFields, MessageType, new_method_call
        from jeepney.io.blocking import open_dbus_connection

        conn = open_dbus_connection(bus=self.bus)
        try:
            bus = DBusAddress("/org/freedesktop/DBus", bus_name="org.freedesktop.DBus",
                              interface="org.freedesktop.DBus")
            for rule in self.RULES:
                conn.send_and_get_reply(new_method_call(bus, "AddMatch", "s", (rule,)), timeout=5)
            log.debug("bluez watch: subscribed on the %s bus", self.bus.lower())
            while not self._halt.is_set():
                try:
                    msg = conn.receive(timeout=1.0)
                except TimeoutError:
                    continue
                if msg.header.message_type != MessageType.signal:
                    continue
                f = msg.header.fields
                kind = classify_bluez(f.get(HeaderFields.member), f.get(HeaderFields.path), msg.body)
                if kind:
                    self._co.add({kind})
        finally:
            conn.close()
