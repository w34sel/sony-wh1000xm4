#!/usr/bin/env python3
"""
sonyctl - a debug-friendly command-line controller for Sony WH-1000XM4 /
WH-1000XM5 / WH-1000XM6 headphones on Linux / SteamOS, speaking Sony's
Bluetooth RFCOMM protocol.

* Python standard library only (runs on a stock Steam Deck).
* Every byte sent and received is logged, so problems can be diagnosed.
* XM4-era headphones (WH-1000XM2/XM3/XM4) use the legacy "MDR" control
  service (UUID 96cc203e-...). XM5/XM6-era devices (WH-1000XM5/XM6,
  ULT WEAR, WH-CH720N, ...) use the newer "Serial HPC" service
  (UUID 956c7b26-...) with different battery and ambient-sound commands.
  The generation is detected from the advertised service, the device
  name, or by probing, and per-generation payloads are handled here.
* Protocol details come from community reverse-engineering (Gadgetbridge,
  SonyHeadphonesClient, sony-ult-ctl, sony-headphones-bluetooth-documentation).
  They are best-effort: if a command misbehaves, the log shows exactly
  what went over the wire.

Run `python3 sonyctl.py doctor` first.
"""
from __future__ import annotations

import argparse
import ctypes
import errno
import json
import logging
import logging.handlers
import os
import platform
import re
import select
import shutil
import socket
import subprocess
import sys
import time
from dataclasses import dataclass

VERSION = "2.5.4"

# Some Python builds lack the BlueZ headers, so socket.AF_BLUETOOTH is not
# defined at all and every connect() dies with AttributeError. Raw bytes are
# no help either: CPython rejects every address family it has no sockaddr
# converter for ("connect(): bad family"), so for such builds we pack the
# sockaddr_rc in C ourselves and call libc connect() on the file descriptor.
AF_BLUETOOTH = getattr(socket, "AF_BLUETOOTH", 31)
BTPROTO_RFCOMM = getattr(socket, "BTPROTO_RFCOMM", 3)
BT_NATIVE = hasattr(socket, "AF_BLUETOOTH")


def rfcomm_socket() -> socket.socket:
    return socket.socket(AF_BLUETOOTH, socket.SOCK_STREAM, BTPROTO_RFCOMM)


class _SockaddrRC(ctypes.Structure):
    """struct sockaddr_rc: u16 family, 6-byte bdaddr (big-endian MAC reversed),
    u8 channel, 1 pad byte."""
    _fields_ = [("rc_family", ctypes.c_ushort),
                ("rc_bdaddr", ctypes.c_ubyte * 6),
                ("rc_channel", ctypes.c_ubyte),
                ("rc_pad", ctypes.c_ubyte)]


def _sockaddr_rc(mac: str, channel: int) -> _SockaddrRC:
    sa = _SockaddrRC()
    sa.rc_family = AF_BLUETOOTH
    for i, part in enumerate(reversed(mac.split(":"))):
        sa.rc_bdaddr[i] = int(part, 16)
    sa.rc_channel = channel
    return sa


def bt_connect_raw(sock: socket.socket, mac: str, channel: int, timeout: float) -> None:
    """connect() around Python's address translation: non-blocking libc call
    plus select, then SO_ERROR as the real result (ETIMEDOUT on timeout)."""
    libc = ctypes.CDLL(None, use_errno=True)
    sa = _sockaddr_rc(mac, channel)
    fd = sock.fileno()
    sock.setblocking(False)
    try:
        if libc.connect(fd, ctypes.byref(sa), ctypes.sizeof(sa)) != 0:
            err = ctypes.get_errno()
            if err not in (errno.EINPROGRESS, errno.EALREADY):
                raise OSError(err, os.strerror(err))
            if not select.select([], [fd], [], timeout)[1]:
                raise OSError(errno.ETIMEDOUT, os.strerror(errno.ETIMEDOUT))
            so_err = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
            if so_err:
                raise OSError(so_err, os.strerror(so_err))
    finally:
        sock.setblocking(True)


# Vendor services the Headphones Connect app talks to.
# V1 "MDR control": WH-1000XM2/XM3/XM4 generation.
# V2 "Serial HPC":  newer generation, incl. WH-1000XM5 / WH-1000XM6,
#                   ULT WEAR, WH-CH720N (same framing, other commands).
SONY_V1_UUID = "96cc203e-5068-46ad-b32d-e316f5e069ba"
SONY_V2_UUID = "956c7b26-d49a-4ba8-b03f-b17d393cb6e2"
SONY_UUID = SONY_V1_UUID  # legacy alias
SONY_UUIDS = (SONY_V1_UUID, SONY_V2_UUID)

GEN_V1, GEN_V2 = "v1", "v2"

# Auto-detection name hints (matched case-insensitively against device names).
NAME_HINTS = ("WH-1000XM", "LE_WH-1000XM", "ULT WEAR", "WH-ULT900N", "WH-CH720N")


@dataclass(frozen=True)
class Generation:
    key: str
    service_uuid: str
    battery_cmd: int          # GET command byte
    battery_reply: int        # REPLY command byte
    battery_notify: int | None  # unsolicited battery notification (V1 only)
    asm_subtypes: tuple       # AmbientSoundControl inquired types, tried in order
    has_wind_mode: bool       # 'wind' is an ANC *mode* on V1 only

GENERATIONS = {
    # XM4-era bytes are from Gadgetbridge/SonyHeadphonesClient (v1 branch);
    # XM5-era bytes verified on ULT WEAR by sony-ult-ctl and on WH-1000XM5
    # by Noctalia's plugin (subtype 0x17); XM6 is reported to answer the
    # 0x19 subtype (or 0x17 as fallback) - both are probed for V2 devices.
    GEN_V1: Generation(GEN_V1, SONY_V1_UUID, 0x10, 0x11, 0x13, (0x02,), True),
    GEN_V2: Generation(GEN_V2, SONY_V2_UUID, 0x22, 0x23, None, (0x17, 0x19), False),
}

# Known models: protocol generation + official specs (Sony spec pages).
# 'asm_subtype' is the first AmbientSoundControl subtype to try; None = probe.
MODELS = {
    "wh-1000xm6": {
        "names": ("WH-1000XM6", "LE_WH-1000XM6"),
        "generation": GEN_V2, "asm_subtype": 0x19,
        "bluetooth": "5.3", "codecs": "SBC, AAC, LDAC, LC3 (LE Audio / Auracast)",
        "profiles": "A2DP AVRCP HFP HSP + LE Audio (CSIP/VCP/PBP/TMAP/GMAP/MCP)",
        "battery": "30 h NC on / 40 h NC off (Sony claim)",
    },
    "wh-1000xm5": {
        "names": ("WH-1000XM5", "LE_WH-1000XM5"),
        "generation": GEN_V2, "asm_subtype": 0x17,
        "bluetooth": "5.2", "codecs": "SBC, AAC, LDAC",
        "profiles": "A2DP AVRCP HFP HSP",
        "battery": "30 h NC on / 40 h NC off (Sony claim)",
    },
    "wh-1000xm4": {
        "names": ("WH-1000XM4", "LE_WH-1000XM4"),
        "generation": GEN_V1, "asm_subtype": 0x02,
        "bluetooth": "5.0", "codecs": "SBC, AAC, LDAC",
        "profiles": "A2DP AVRCP HFP HSP",
        "battery": "30 h NC on / 38 h NC off (Sony claim)",
    },
    "wh-1000xm3": {
        "names": ("WH-1000XM3",),
        "generation": GEN_V1, "asm_subtype": None,
        "bluetooth": "4.2", "codecs": "SBC, AAC, aptX, aptX HD, LDAC",
        "profiles": "A2DP AVRCP HFP HSP",
        "battery": "32 h NC on / 38 h NC off (Sony claim)",
    },
    "wh-1000xm2": {
        "names": ("WH-1000XM2",),
        "generation": GEN_V1, "asm_subtype": None,
        "bluetooth": "4.1", "codecs": "SBC, AAC, aptX, aptX HD, LDAC",
        "profiles": "A2DP AVRCP HFP HSP",
        "battery": "28 h NC on (Sony claim)",
    },
    "mdr-1000x": {
        # First-generation 1000X (2016). Community reports (sony-device-center #12)
        # that the V1 control service is flaky on this model — expect probing.
        "names": ("MDR-1000X",),
        "generation": GEN_V1, "asm_subtype": None,
        "bluetooth": "4.1", "codecs": "SBC, AAC, aptX, LDAC",
        "profiles": "A2DP AVRCP HFP HSP",
        "battery": "20 h NC/ambient on (Sony claim)",
    },
    "wf-1000xm6": {
        "names": ("WF-1000XM6",),
        "generation": GEN_V2, "asm_subtype": None,
        "bluetooth": "5.3", "codecs": "SBC, AAC, LDAC, LC3 (LE Audio)",
        "profiles": "A2DP AVRCP HFP HSP + LE Audio (TMAP/CSIP/MCP/VCP/CCP)",
        "battery": "per-bud + case reporting",
    },
    "wf-1000xm5": {
        "names": ("WF-1000XM5",),
        "generation": GEN_V2, "asm_subtype": None,
        "bluetooth": "5.3", "codecs": "SBC, AAC, LDAC, LC3 (LE Audio)",
        "profiles": "A2DP AVRCP HFP HSP + LE Audio (TMAP/CSIP/MCP/VCP/CCP)",
        "battery": "8 h NC on + case (Sony claim), per-bud reporting",
    },
    "wf-1000xm4": {
        "names": ("WF-1000XM4",),
        "generation": GEN_V2, "asm_subtype": None,
        "bluetooth": "5.2", "codecs": "SBC, AAC, LDAC",
        "profiles": "A2DP AVRCP HFP HSP",
        "battery": "8 h NC on + case (Sony claim), per-bud reporting",
    },
    "wf-1000xm3": {
        "names": ("WF-1000XM3",),
        "generation": GEN_V1, "asm_subtype": None,
        "bluetooth": "5.0", "codecs": "SBC, AAC",
        "profiles": "A2DP AVRCP HFP HSP",
        "battery": "6 h NC on + case (Sony claim), per-bud reporting",
    },
    "wh-ult900n": {
        "names": ("ULT WEAR", "WH-ULT900N"),
        "generation": GEN_V2, "asm_subtype": 0x17,
        "bluetooth": "5.2", "codecs": "SBC, AAC",
        "profiles": "A2DP AVRCP HFP HSP",
        "battery": "30 h NC on (Sony claim)",
    },
    "wh-ch720n": {
        "names": ("WH-CH720N",),
        "generation": GEN_V2, "asm_subtype": 0x17,
        "bluetooth": "5.2", "codecs": "SBC, AAC",
        "profiles": "A2DP AVRCP HFP HSP",
        "battery": "30 h NC on / 50 h NC off (Sony claim)",
    },
}


def detect_model(name: str) -> str | None:
    """Return the MODELS key whose advertised name matches, or None."""
    if not name:
        return None
    upper = name.upper()
    for key, spec in MODELS.items():
        if any(n.upper() in upper for n in spec["names"]):
            return key
    return None


def generation_for_model(model_key: str | None) -> Generation | None:
    if not model_key:
        return None
    return GENERATIONS[MODELS[model_key]["generation"]]

# Framing: 3e <escaped body> 3c, where body = type, seq, len(4, BE), payload, checksum
START, END, ESC = 0x3E, 0x3C, 0x3D

DT_DATA, DT_ACK, DT_MDR, DT_MDR2 = 0x00, 0x01, 0x0C, 0x0E
DATA_TYPES = {DT_DATA: "DATA", DT_ACK: "ACK", DT_MDR: "MDR", DT_MDR2: "MDR2"}

CMD_NAMES = {
    0x00: "INIT_REQUEST", 0x01: "INIT_REPLY",
    0x04: "FW_REQUEST", 0x05: "FW_REPLY",
    0x10: "BATTERY_REQUEST", 0x11: "BATTERY_REPLY", 0x13: "BATTERY_NOTIFY",
    0x22: "BATTERY2_REQUEST", 0x23: "BATTERY2_REPLY",  # V2 (XM5/XM6 era)
    0x66: "ASM_GET", 0x67: "ASM_REPLY", 0x68: "ASM_SET", 0x69: "ASM_NOTIFY",
    # system parameters, same get/ret/set/notify numbering as ASM above (0x66..0x69): speak-to-chat is
    # parameter 0x05 (seen on WH-1000XM4 fw 3.0.1). 0xF6/0xF7 are inferred from that pattern.
    0xF5: "SYS_NTFY_STATUS", 0xF6: "SYS_GET_PARAM", 0xF7: "SYS_RET_PARAM",
    0xF8: "SYS_SET_PARAM", 0xF9: "SYS_NTFY_PARAM",
    0xA9: "VOLUME_NOTIFY",
}

EXIT_OK, EXIT_ERROR, EXIT_TIMEOUT, EXIT_ENV = 0, 1, 2, 3

# How to number our ACKs: "flip" = 1 - received seq (usual), "same" = echo it. Set by --ack-seq.
ACK_MODE = "flip"

log = logging.getLogger("sonyctl")


# --------------------------------------------------------------------------- paths

def state_dir() -> str:
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "sonyctl")


DEFAULT_LOG = os.path.join(state_dir(), "sonyctl.log")
CACHE_FILE = os.path.join(state_dir(), "channels.json")


# --------------------------------------------------------------------------- helpers

def hexs(data: bytes) -> str:
    return " ".join(f"{b:02x}" for b in data)


def parse_hex(text: str) -> bytes:
    cleaned = re.sub(r"0x|[\s,:]", "", text, flags=re.I)
    if len(cleaned) % 2 or not re.fullmatch(r"[0-9a-fA-F]*", cleaned):
        raise ValueError(f"not a valid hex string: {text!r}")
    return bytes.fromhex(cleaned)


class LinkError(Exception):
    pass


class LinkTimeout(LinkError):
    pass


class FrameError(Exception):
    def __init__(self, msg: str, raw: bytes = b""):
        super().__init__(msg)
        self.raw = raw


# --------------------------------------------------------------------------- framing

def escape(data: bytes) -> bytes:
    out = bytearray()
    for b in data:
        if b in (START, END, ESC):
            out += bytes([ESC, b & 0xEF])
        else:
            out.append(b)
    return bytes(out)


def unescape(data: bytes) -> bytes:
    out = bytearray()
    i = 0
    while i < len(data):
        b = data[i]
        if b == ESC:
            i += 1
            if i >= len(data):
                raise FrameError("escape byte at end of frame", data)
            out.append(data[i] | 0x10)
        else:
            out.append(b)
        i += 1
    return bytes(out)


def encode_frame(dtype: int, seq: int, payload: bytes) -> bytes:
    body = bytes([dtype, seq]) + len(payload).to_bytes(4, "big") + payload
    checksum = sum(body) & 0xFF
    return bytes([START]) + escape(body + bytes([checksum])) + bytes([END])


@dataclass
class Frame:
    dtype: int
    seq: int
    payload: bytes
    checksum_ok: bool
    raw: bytes
    expected_checksum: int = 0
    got_checksum: int = 0

    @property
    def type_name(self) -> str:
        return DATA_TYPES.get(self.dtype, f"0x{self.dtype:02x}")


def decode_frame(raw: bytes) -> Frame:
    if len(raw) < 2 or raw[0] != START or raw[-1] != END:
        raise FrameError("missing start/end marker", raw)
    body = unescape(raw[1:-1])
    if len(body) < 7:
        raise FrameError(f"frame too short ({len(body)} bytes after unescaping)", raw)
    size = int.from_bytes(body[2:6], "big")
    payload = body[6:-1]
    if len(payload) != size:
        raise FrameError(f"length field says {size} bytes but payload has {len(payload)}", raw)
    expected = sum(body[:-1]) & 0xFF
    return Frame(body[0], body[1], payload, expected == body[-1], raw, expected, body[-1])


class FrameReader:
    """Reassembles frames from a byte stream that may arrive in pieces."""

    def __init__(self) -> None:
        self.buf = bytearray()

    def feed(self, data: bytes) -> list:
        self.buf += data
        out: list = []
        while True:
            start = self.buf.find(bytes([START]))
            if start == -1:
                if self.buf:
                    log.warning("RX discarding %d stray bytes: %s", len(self.buf), hexs(self.buf))
                    self.buf.clear()
                break
            if start > 0:
                log.warning("RX discarding %d stray bytes before frame: %s", start, hexs(self.buf[:start]))
                del self.buf[:start]
            end = self.buf.find(bytes([END]), 1)
            if end == -1:
                break  # wait for more data
            raw = bytes(self.buf[: end + 1])
            del self.buf[: end + 1]
            try:
                out.append(decode_frame(raw))
            except FrameError as e:
                out.append(e)
        return out


# --------------------------------------------------------------------------- payloads

ASM_MODES = {"nc": 0x02, "wind": 0x01, "ambient": 0x00, "off": 0x00}
ASM_V2_SUBTYPES = (0x17, 0x19)  # 0x17 verified on WH-1000XM5/ULT WEAR, 0x19 reported on WH-1000XM6


def battery_request(generation: str = GEN_V1) -> bytes:
    return bytes([GENERATIONS[generation].battery_cmd, 0x00])


def build_asm(mode: str, level: int, voice: bool,
              generation: str = GEN_V1, subtype: int | None = None) -> bytes:
    """AmbientSoundControl SET payload for the given protocol generation."""
    gen = GENERATIONS[generation]
    sub = gen.asm_subtypes[0] if subtype is None else subtype
    if generation == GEN_V2:
        if mode == "wind":
            raise ValueError("wind noise reduction is not an ANC mode on this generation "
                             "(on the XM5/XM6 it is a separate setting; try `raw` to explore)")
        # layout kept consistent with parse_asm:
        # [0x68, subtype, 0x01, enabled, ambient, voice_focus, level]
        enabled = 0 if mode == "off" else 1
        ambient = 1 if mode == "ambient" else 0
        return bytes([0x68, sub, 0x01, enabled, ambient, 1 if voice else 0, level])
    effect = 0x00 if mode == "off" else 0x11
    return bytes([0x68, sub, effect, 0x02, ASM_MODES[mode], 0x01, 0x01 if voice else 0x00, level])


def parse_battery(p: bytes) -> dict | None:
    """Decode a battery reply/notification of either generation."""
    if len(p) >= 4 and p[0] in (0x11, 0x13):
        kind = {0x00: "headphones", 0x01: "left/right", 0x02: "case"}.get(p[1], f"type 0x{p[1]:02x}")
        if p[1] == 0x01 and len(p) >= 6:
            return {"generation": GEN_V1, "lr": True, "left": p[2], "right": p[4],
                    "charging": p[5] == 0x01, "kind": kind}
        return {"generation": GEN_V1, "lr": False, "level": p[2],
                "charging": p[3] == 0x01, "kind": kind}
    if len(p) >= 4 and p[0] == 0x23:
        # V2: [0x23, 0x00, level_percent, charging_bool]
        return {"generation": GEN_V2, "lr": False, "level": p[2],
                "charging": p[3] == 0x01, "kind": "headphones"}
    return None


def parse_asm(p: bytes) -> dict | None:
    """Decode an ASM reply/SET/notification of either generation."""
    if not p or p[0] not in (0x67, 0x68, 0x69):
        return None
    if p[1] in ASM_V2_SUBTYPES and len(p) >= 7:
        # V2: [cmd, sub, 0x01, enabled, ambient, voice_focus, level]
        enabled, ambient, voice, level = p[3], p[4], p[5], p[6]
        mode = "off" if not enabled else ("ambient" if ambient else "nc")
        return {"generation": GEN_V2, "subtype": p[1], "mode": mode,
                "level": level, "voice": bool(voice)}
    if len(p) >= 8:
        # V1: [cmd, 0x02, effect, 0x02, mode, 0x01, voice, level]
        if p[2] == 0x00:
            mode = "off"
        else:
            mode = {0x02: "nc", 0x01: "wind", 0x00: "ambient"}.get(p[4], f"mode 0x{p[4]:02x}")
        return {"generation": GEN_V1, "subtype": p[1], "mode": mode,
                "level": p[7], "voice": bool(p[6])}
    return None


def describe_frame(f: "Frame") -> str:
    if f.dtype == DT_MDR:
        return describe_payload(f.payload)
    return f"[{f.type_name} frame, not MDR] {hexs(f.payload)}"


def describe_payload(payload: bytes) -> str:
    if not payload:
        return "(empty payload)"
    cmd = payload[0]
    name = CMD_NAMES.get(cmd, f"UNKNOWN_0x{cmd:02x}")
    try:
        if cmd in (0x11, 0x13, 0x23):
            batt = parse_battery(payload)
            if batt:
                if batt["lr"]:
                    return f"{name}: L {batt['left']}%, R {batt['right']}%"
                charging = "charging" if batt["charging"] else "not charging"
                return f"{name}: {batt['kind']} battery {batt['level']}% ({charging})"
        if cmd in (0x67, 0x68, 0x69):
            state = parse_asm(payload)
            if state:
                mode = {"nc": "noise canceling", "wind": "wind noise reduction",
                        "ambient": "ambient sound", "off": "off"}.get(state["mode"], state["mode"])
                voice = "on" if state["voice"] else "off"
                return (f"{name}: {mode}, ambient level {state['level']}, focus on voice {voice}"
                        f" [protocol {state['generation']}, type 0x{state['subtype']:02x}]")
        if cmd in (0xF7, 0xF9):
            st = _parse_stc(payload)
            if st is not None:
                return f"{name}: speak-to-chat {'on' if st else 'off'}"
        if cmd == 0xA9:
            hv = parse_headset_volume(payload)
            if hv is not None:
                return f"{name}: headset volume {hv}/{HEADSET_VOLUME_MAX} ({headset_volume_percent(hv)}%)"
        if cmd == 0x05 and len(payload) >= 3:
            n = payload[2]
            text = payload[3:3 + n].decode("ascii", errors="replace")
            return f"{name}: firmware {text}"
    except IndexError:
        pass
    return f"{name}: {hexs(payload)}"


# --------------------------------------------------------------------------- errors

def explain_oserror(e: OSError) -> str:
    hints = {
        errno.EHOSTDOWN: "headphones not reachable: powered off, out of range, or not paired with this machine",
        errno.ECONNREFUSED: "refused on this channel: wrong RFCOMM channel, or another device holds the Sony "
                            "service (close Headphones Connect on your phone or turn the phone's Bluetooth off)",
        errno.EBUSY: "adapter or device busy: retry in a few seconds",
        errno.ETIMEDOUT: "timed out: wake the headphones and keep them close",
        errno.EACCES: "permission denied: check that your user may use Bluetooth",
        errno.EPERM: "operation not permitted: check that your user may use Bluetooth",
        errno.ENODEV: "no Bluetooth adapter found or it is turned off",
        errno.EADDRNOTAVAIL: "no Bluetooth adapter found or it is turned off",
        errno.ECONNRESET: "the headphones dropped the connection",
        errno.EAFNOSUPPORT: "this kernel/environment has no Bluetooth support (container, VM or WSL?)",
    }
    if isinstance(e, socket.timeout) or e.errno is None:
        return f"{e or 'timed out'}: timed out; wake the headphones and keep them close"
    return f"{e.strerror or e} [errno {e.errno}]: {hints.get(e.errno, 'see log for details')}"


# --------------------------------------------------------------------------- link

class SonyLink:
    def __init__(self, mac: str, channel: int, timeout: float = 5.0, retries: int = 3,
                 generation: str | None = None):
        self.mac, self.channel, self.timeout, self.retries = mac, channel, timeout, max(1, retries)
        self.sock: socket.socket | None = None
        self.seq = 0
        self.reader = FrameReader()
        self.inbox: list[Frame] = []
        self.stats = {"tx": 0, "rx": 0, "bad_frames": 0, "acks_sent": 0}
        self.generation = generation or GEN_V1
        self.generation_locked = bool(generation)   # user said --protocol: never auto-switch
        self.quiet = False      # background polling: TX/RX lines go to debug instead of info
        self.asm_subtype: int | None = GENERATIONS[self.generation].asm_subtypes[0]
        self.model: str | None = None               # MODELS key if known

    def set_generation(self, generation: str, reason: str = "") -> None:
        if generation != self.generation:
            log.info("protocol generation %s -> %s%s", self.generation, generation,
                     f" ({reason})" if reason else "")
            self.generation = generation
            self.asm_subtype = GENERATIONS[generation].asm_subtypes[0]

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *exc):
        self.close()

    def connect(self) -> None:
        log.info("connecting to %s, RFCOMM channel %d", self.mac, self.channel)
        t0 = time.monotonic()
        s = rfcomm_socket()
        try:
            if BT_NATIVE:
                s.settimeout(self.timeout)
                s.connect((self.mac, self.channel))
            else:
                bt_connect_raw(s, self.mac, self.channel, self.timeout)
        except OSError as e:
            s.close()
            log.debug("connect failed after %.0f ms: %r", (time.monotonic() - t0) * 1000, e)
            raise LinkError(explain_oserror(e)) from e
        s.settimeout(self.timeout)
        log.info("connected in %.0f ms", (time.monotonic() - t0) * 1000)
        self.sock = s
        self.settle()

    def settle(self, max_wait: float = 1.0, quiet: float = 0.3) -> None:
        """Read and acknowledge anything the headphones send right after connecting,
        before we send our first command."""
        t0 = time.monotonic()
        end = t0 + max_wait
        got = 0
        while time.monotonic() < end:
            frames = self._read_some(min(end, time.monotonic() + quiet))
            if not frames:
                if got:
                    break
                continue
            got += len(frames)
            self.inbox += [f for f in frames if f.dtype != DT_ACK]
        log.debug("settle: %d greeting frame(s) in %.0f ms", got, (time.monotonic() - t0) * 1000)

    def close(self) -> None:
        if self.sock:
            log.debug("closing link; stats %s", self.stats)
            try:
                self.sock.close()
            finally:
                self.sock = None

    def _write(self, data: bytes, what: str) -> None:
        log.debug("TX %s | raw: %s", what, hexs(data))
        try:
            self.sock.sendall(data)
        except OSError as e:
            raise LinkError(explain_oserror(e)) from e
        self.stats["tx"] += 1

    def _ack(self, frame: Frame) -> None:
        seq = 1 - frame.seq if ACK_MODE == "flip" else frame.seq
        self._write(encode_frame(DT_ACK, seq, b""), f"ACK seq={seq}")
        self.stats["acks_sent"] += 1

    def _read_some(self, deadline: float | None) -> list[Frame]:
        wait = None if deadline is None else max(0.0, deadline - time.monotonic())
        ready, _, _ = select.select([self.sock], [], [], wait)
        if not ready:
            return []
        try:
            data = self.sock.recv(4096)
        except OSError as e:
            raise LinkError(explain_oserror(e)) from e
        if not data:
            raise LinkError("the headphones closed the connection")
        log.debug("RX bytes: %s", hexs(data))
        frames = []
        for item in self.reader.feed(data):
            if isinstance(item, FrameError):
                self.stats["bad_frames"] += 1
                log.warning("RX bad frame (%s): %s", item, hexs(item.raw))
                continue
            self.stats["rx"] += 1
            log.debug("RX frame type=%s seq=%d len=%d payload=%s checksum=%s",
                      item.type_name, item.seq, len(item.payload), hexs(item.payload),
                      "ok" if item.checksum_ok else f"BAD (expected {item.expected_checksum:02x}, "
                                                    f"got {item.got_checksum:02x})")
            if not item.checksum_ok:
                log.warning("RX checksum mismatch; frame kept for inspection: %s", hexs(item.raw))
            if item.dtype == DT_ACK:
                log.debug("RX ACK seq=%d", item.seq)
            else:
                (log.debug if self.quiet else log.info)("RX %s", describe_frame(item))
                if item.checksum_ok:
                    self._ack(item)
            frames.append(item)
        return frames

    def send(self, payload: bytes, dtype: int = DT_MDR, wait_ack: bool = True) -> None:
        (log.debug if self.quiet else log.info)("TX %s", describe_payload(payload))
        frame = encode_frame(dtype, self.seq, payload)
        what = f"type={DATA_TYPES.get(dtype, hex(dtype))} seq={self.seq} payload={hexs(payload)}"
        if not wait_ack:
            self._write(frame, what)
            return
        t0 = time.monotonic()
        per_try = max(0.5, self.timeout / self.retries)
        for attempt in range(1, self.retries + 1):
            self._write(frame, what + (f" (retry {attempt - 1})" if attempt > 1 else ""))
            deadline = time.monotonic() + per_try
            while time.monotonic() < deadline:
                acked = False
                for f in self._read_some(deadline):
                    if f.dtype == DT_ACK and not acked:
                        acked = True
                        self.seq = f.seq
                    else:
                        self.inbox.append(f)
                if acked:
                    log.debug("ACK received after %.0f ms (attempt %d); next seq=%d",
                              (time.monotonic() - t0) * 1000, attempt, self.seq)
                    return
            log.debug("no ACK after %.1fs (attempt %d of %d)", per_try, attempt, self.retries)
        raise LinkTimeout(f"no ACK after {self.retries} attempts ({self.timeout:.1f}s) for payload {hexs(payload)}; "
                          "the headphones ignored the frame (wrong channel? try `services`)")

    def request(self, payload: bytes, expect: int, dtype: int = DT_MDR) -> Frame:
        self.send(payload, dtype)
        t0 = time.monotonic()
        deadline = t0 + self.timeout
        while True:
            for i, f in enumerate(self.inbox):
                if f.payload[:1] == bytes([expect]):
                    log.debug("reply 0x%02x after %.0f ms", expect, (time.monotonic() - t0) * 1000)
                    return self.inbox.pop(i)
            if time.monotonic() >= deadline:
                break
            for f in self._read_some(deadline):
                if f.dtype != DT_ACK:
                    self.inbox.append(f)
        raise LinkTimeout(f"no {CMD_NAMES.get(expect, hex(expect))} within {self.timeout:.1f}s "
                          f"(request {hexs(payload)}); the model may use a different command")

    def listen(self, seconds: float | None):
        deadline = None if seconds is None else time.monotonic() + seconds
        while deadline is None or time.monotonic() < deadline:
            for f in self._read_some(deadline):
                if f.dtype != DT_ACK:
                    yield f

    def init(self) -> None:
        try:
            self.request(bytes([0x00, 0x00]), expect=0x01)
            log.info("init handshake ok")
        except LinkTimeout as e:
            log.warning("init handshake got no reply (%s); continuing anyway", e)

    # ---- generation-aware high-level commands -------------------------------------------

    def _probe_window(self):
        """Shorter timeout/retries while probing alternatives, so a failed guess is quick."""
        saved = (self.timeout, self.retries)
        self.timeout, self.retries = min(self.timeout, 3.0), 2
        return saved

    def battery(self) -> Frame:
        """Battery request for our generation; on timeout try the other generation once
        and remember which one answered."""
        order = [self.generation] + [g for g in (GEN_V1, GEN_V2) if g != self.generation]
        saved = self._probe_window()
        try:
            last_err = None
            for gen in order:
                try:
                    f = self.request(battery_request(gen), expect=GENERATIONS[gen].battery_reply)
                except LinkTimeout as e:
                    last_err = e
                    continue
                if gen != self.generation and not self.generation_locked:
                    self.set_generation(gen, reason=f"battery command 0x{GENERATIONS[gen].battery_cmd:02x} answered")
                return f
        finally:
            self.timeout, self.retries = saved
        raise last_err or LinkTimeout("battery request produced no result")

    def asm_status(self) -> Frame:
        """Read the NC/ambient state, probing the subtypes known for this generation."""
        order = [self.generation] + [g for g in (GEN_V1, GEN_V2) if g != self.generation]
        saved = self._probe_window()
        try:
            last_err = None
            for gen in order:
                subtypes = list(GENERATIONS[gen].asm_subtypes)
                if self.asm_subtype in subtypes and self.generation == gen:
                    subtypes.insert(0, subtypes.pop(subtypes.index(self.asm_subtype)))
                for sub in subtypes:
                    try:
                        f = self.request(bytes([0x66, sub]), expect=0x67)
                    except LinkTimeout as e:
                        last_err = e
                        continue
                    if gen != self.generation and not self.generation_locked:
                        self.set_generation(gen, reason=f"ASM GET 0x66 0x{sub:02x} answered")
                    self.asm_subtype = sub
                    (log.debug if self.quiet else log.info)(
                        "ambient-sound control answers on inquired type 0x%02x", sub)
                    return f
        finally:
            self.timeout, self.retries = saved
        raise LinkTimeout(f"no ASM reply on any known type "
                          f"({'/'.join(hex(s) for s in GENERATIONS[self.generation].asm_subtypes)} for {self.generation}); "
                          f"{last_err}")

    def set_asm(self, mode: str, level: int, voice: bool) -> None:
        self.send(build_asm(mode, level, voice, self.generation, self.asm_subtype))


# --------------------------------------------------------------------------- system tools

def run(cmd: list[str], timeout: float = 10.0) -> tuple[int, str]:
    log.debug("exec: %s", " ".join(cmd))
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        log.debug("exec: %s not found", cmd[0])
        return 127, ""
    except subprocess.TimeoutExpired:
        log.debug("exec: %s timed out", cmd[0])
        return 124, ""
    out = (p.stdout or "") + (p.stderr or "")
    log.debug("exec rc=%d output:\n%s", p.returncode, out.strip())
    return p.returncode, out


MAC_RE = re.compile(r"([0-9A-F]{2}(?::[0-9A-F]{2}){5})", re.I)


def paired_devices() -> list[tuple[str, str]]:
    for cmd in (["bluetoothctl", "devices", "Paired"], ["bluetoothctl", "paired-devices"]):
        rc, out = run(cmd)
        devs = []
        for line in out.splitlines():
            m = re.match(r"\s*Device\s+" + MAC_RE.pattern + r"\s+(.*)", line, re.I)
            if m:
                devs.append((m.group(1).upper(), m.group(2).strip()))
        if rc == 0 and devs:
            return devs
    return []


def device_info(mac: str) -> dict:
    rc, out = run(["bluetoothctl", "info", mac])
    info: dict = {"rc": rc, "uuids": []}
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("UUID:"):
            info["uuids"].append(line[5:].strip().lower())
        elif ":" in line:
            k, v = line.split(":", 1)
            info[k.strip()] = v.strip()
    info["sony_generations"] = [gen for gen, uuid in ((GEN_V1, SONY_V1_UUID), (GEN_V2, SONY_V2_UUID))
                                if any(uuid in u for u in info["uuids"])]
    info["sony_service"] = bool(info["sony_generations"])
    return info


def _parse_powered(out: str) -> bool | None:
    m = re.search(r"Powered:\s*(yes|no)", out, re.I)
    return m.group(1) == "yes" if m else None


def adapter_powered() -> bool | None:
    """Is the local Bluetooth adapter on? None when bluetoothctl is missing or silent."""
    return _parse_powered(run(["bluetoothctl", "show"])[1])


_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\r")
_MAC_STR = r"[0-9A-F]{2}(?::[0-9A-F]{2}){5}"
_VALID_MAC = re.compile(_MAC_STR + r"$", re.I)

# bluetoothctl / BlueZ error text -> what it usually means for the user
_BT_HINTS = (
    ("page-timeout", "the headphones didn't answer: switched off, out of range, or busy with another device"),
    ("page timeout", "the headphones didn't answer: switched off, out of range, or busy with another device"),
    ("authenticationfailed", "the pairing keys no longer match: unpair, then pair again in pairing mode"),
    ("authentication failed", "the pairing keys no longer match: unpair, then pair again in pairing mode"),
    ("profile-unavailable", "no audio profile available: is PipeWire/PulseAudio running?"),
    ("inprogress", "another Bluetooth operation is still running: retry in a few seconds"),
    ("in progress", "another Bluetooth operation is still running: retry in a few seconds"),
    ("not ready", "the Bluetooth adapter is off or not ready"),
    ("notready", "the Bluetooth adapter is off or not ready"),
    ("connection-attempt-failed", "connection attempt failed: put the headphones in pairing mode or reconnect them once"),
    ("not available", "the device isn't known yet: scan first, with the headphones in pairing mode"),
)


def check_mac(mac: str) -> str:
    """Normalised MAC or a LinkError with a plain message."""
    mac = (mac or "").strip().upper().replace("-", ":")
    if not _VALID_MAC.match(mac):
        raise LinkError(f"{mac or 'empty'!r} is not a Bluetooth address (expected AA:BB:CC:DD:EE:FF)")
    return mac


def _bt_fail(out: str, fallback: str) -> LinkError:
    out = _ANSI_RE.sub("", out or "")
    low = out.lower()
    for needle, hint in _BT_HINTS:
        if needle in low:
            return LinkError(hint)
    lines = [l.strip() for l in out.splitlines() if "Failed" in l or "Not Available" in l or "Invalid" in l]
    return LinkError(lines[-1] if lines else (out.strip().splitlines()[-1] if out.strip() else fallback))


def is_sony_name(name: str) -> bool:
    return bool(name) and (any(h.lower() in name.lower() for h in NAME_HINTS) or detect_model(name) is not None)


def bt_device_state(mac: str, name: str = "") -> dict:
    """One row for the device list: name plus paired / connected / trusted and a Sony flag."""
    info = device_info(mac)
    name = info.get("Name") or info.get("Alias") or name or ""
    return {"mac": mac, "name": name, "paired": info.get("Paired") == "yes",
            "connected": info.get("Connected") == "yes", "trusted": info.get("Trusted") == "yes",
            "sony": bool(info.get("sony_service")) or is_sony_name(name)}


def _wait_connected(mac: str, want: bool, seconds: float) -> bool:
    end = time.monotonic() + seconds
    while True:
        if (device_info(mac).get("Connected") == "yes") is want:
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(0.4)


def forget_cache(mac: str) -> None:
    """Drop the saved RFCOMM channel / protocol generation of a device (after unpairing)."""
    data = load_cache()
    if data.pop(mac, None) is None and data.pop(mac.upper(), None) is None:
        return
    try:
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except OSError as e:
        log.debug("could not update channel cache: %s", e)


def bt_power(on: bool) -> str:
    rc, out = run(["bluetoothctl", "power", "on" if on else "off"], timeout=15)
    if "Failed" in out or _parse_powered(run(["bluetoothctl", "show"])[1]) is not on:
        raise _bt_fail(out, "adapter stayed " + ("off" if on else "on"))
    return f"Bluetooth adapter turned {'on' if on else 'off'}"


def bt_audio(on: bool, mac: str) -> str:
    """(Dis)connect the device (all its profiles) and verify the result instead of trusting the output."""
    mac = check_mac(mac)
    rc, out = run(["bluetoothctl", "connect" if on else "disconnect", mac], timeout=30)
    if _wait_connected(mac, on, 6.0 if on else 4.0):
        return f"{'connected' if on else 'disconnected'}: {mac}"
    raise _bt_fail(out, f"{mac} did not {'connect' if on else 'disconnect'}")


def bt_pair(mac: str, seconds: int = 30) -> str:
    mac = check_mac(mac)
    if bt_device_state(mac)["paired"]:
        run(["bluetoothctl", "trust", mac])
        return f"already paired with {mac}"
    rc, out = run(["bluetoothctl", "--timeout", str(seconds), "pair", mac], timeout=seconds + 15)
    if "Successfully paired" not in out and not bt_device_state(mac)["paired"]:
        raise _bt_fail(out, f"pairing with {mac} failed (is the device in pairing mode?)")
    run(["bluetoothctl", "trust", mac])
    return f"paired with {mac}"


def bt_unpair(mac: str) -> str:
    mac = check_mac(mac)
    run(["bluetoothctl", "disconnect", mac], timeout=10)   # a clean disconnect before the keys go away
    rc, out = run(["bluetoothctl", "remove", mac], timeout=15)
    if any(m == mac for m, _ in paired_devices()):
        raise _bt_fail(out, f"could not remove {mac}")
    forget_cache(mac)
    return f"removed {mac} (unpaired)"


def _parse_scan(out: str) -> dict[str, str]:
    """mac -> name from bluetoothctl scan output.

    Only [NEW] lines and Name:/Alias: changes carry names; [CHG] RSSI / ManufacturerData lines are
    ignored. Devices without a name come back with an empty string."""
    seen: dict[str, str] = {}
    for line in _ANSI_RE.sub("", out or "").splitlines():
        m = re.search(r"\[(NEW|CHG|DEL)\]\s+Device\s+(" + _MAC_STR + r")\s*(.*)$", line, re.I)
        if not m:
            continue
        kind, mac, rest = m.group(1).upper(), m.group(2).upper(), m.group(3).strip()
        if kind == "DEL":
            continue
        if kind == "NEW":
            name = rest
        else:
            nm = re.match(r"(?:Name|Alias):\s*(.+)$", rest)
            name = nm.group(1).strip() if nm else None
        if name is None:
            seen.setdefault(mac, "")
            continue
        if name.replace("-", ":").upper() == mac:   # unnamed: bluetoothctl prints the address instead
            name = ""
        seen[mac] = name or seen.get(mac, "")
    return seen


def bt_scan(seconds: int = 12, *, on_device=None, proc_box: list | None = None) -> list[tuple[str, str]]:
    """Bluetooth discovery for `seconds`; returns (mac, name) of everything seen.

    `on_device(mac, name)` is called as devices show up or get a name; `proc_box` receives the
    bluetoothctl process so another thread can stop the scan early with proc.terminate()."""
    try:
        p = subprocess.Popen(["bluetoothctl", "--timeout", str(seconds), "scan", "on"],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             text=True, errors="replace")
    except FileNotFoundError:
        raise LinkError("bluetoothctl not found: install BlueZ (bluez-utils)") from None
    if proc_box is not None:
        proc_box.append(p)
    seen: dict[str, str] = {}
    t0 = time.monotonic()
    try:
        for line in p.stdout:
            for mac, name in _parse_scan(line).items():
                if mac not in seen or (name and seen[mac] != name):
                    seen[mac] = name or seen.get(mac, "")
                    if on_device:
                        on_device(mac, seen[mac])
            if time.monotonic() - t0 > seconds + 5:
                p.kill()
                break
    finally:
        try:
            p.wait(timeout=3)
        except subprocess.TimeoutExpired:
            p.kill()
        if proc_box is not None and p in proc_box:
            proc_box.remove(p)
    return sorted(seen.items())


def auto_mac() -> str | None:
    devs = paired_devices()
    log.debug("paired devices: %s", devs)
    for mac, name in devs:
        if any(h.lower() in name.lower() for h in NAME_HINTS):
            log.info("auto-selected %s (%s)", mac, name)
            return mac
    for mac, name in devs:
        if device_info(mac)["sony_service"]:
            log.info("auto-selected %s (%s), advertises a Sony service", mac, name)
            return mac
    return None


# --------------------------------------------------------------------------- A2DP codec selection
#
# The codec (SBC / AAC / LDAC / LC3 / aptX) is negotiated between the computer's
# Bluetooth stack (BlueZ) and the headphones, and the active choice is steered by
# the audio server: PipeWire or PulseAudio expose one "profile" per codec. sonyctl
# reads and switches those profiles with pactl (preferred) or wpctl.

CODEC_NAMES = (("aptx_hd", "aptX HD"), ("aptx_adp", "aptX Adaptive"), ("aptx_ll", "aptX Low Latency"),
               ("aptx", "aptX"), ("lc3plus", "LC3plus"), ("lc3", "LC3"), ("ldac", "LDAC"),
               ("aac", "AAC"), ("sbc_xq", "SBC XQ"), ("sbc", "SBC"), ("off", "Off"))


def codec_from_profile(profile: str, desc: str = "") -> str:
    """Human codec name for an audio-server profile id or description."""
    haystack = (profile + " " + desc).replace("-", "_").lower()
    for needle, name in CODEC_NAMES:
        if needle in haystack:
            return name
    return desc or profile


AUDIO_CODECS = {"SBC", "SBC XQ", "AAC", "LDAC", "LC3", "LC3plus",
                "aptX", "aptX HD", "aptX Adaptive", "aptX Low Latency"}


def codec_supported_by(model_key: str | None, codec: str) -> bool:
    """Gate a codec on the detected model's spec table (e.g. LC3 exists on the XM6 only).
    Unknown models, unknown names and non-codec profiles (Off, Hands-Free) always pass."""
    if not model_key or model_key not in MODELS or codec not in AUDIO_CODECS:
        return True
    return codec in MODELS[model_key].get("codecs", "")


def demo_codecs_for_model(model_key: str) -> list[tuple[str, str]]:
    """Plausible codec profiles for the demo headphones, straight from the model table."""
    out = []
    for codec in MODELS[model_key].get("codecs", "").split(","):
        codec = codec.strip().split(" ")[0]
        if codec:
            out.append((codec.lower(), f"High Fidelity Playback (A2DP Sink, codec {codec})"))
    return out


def parse_pactl_cards(text: str) -> list[tuple[str, str, list[tuple[str, str]]]]:
    """Parse `pactl list cards`: (card_name, active_profile, [(profile, description)])
    for Bluetooth audio cards that offer an A2DP profile."""
    cards, card, active, avail, in_profiles = [], None, "", [], False

    def flush():
        if card and any("a2dp" in p for p, _ in avail):
            cards.append((card, active, avail))

    for line in text.splitlines():
        s = line.strip()
        if line.startswith("Card #"):
            flush()
            card, active, avail, in_profiles = None, "", [], False
        elif card is None and s.startswith("Name:"):
            card = s[6:].strip()
        elif s == "Profiles:":
            in_profiles = True
        elif s.startswith("Active Profile:"):
            active, in_profiles = s[15:].strip(), False
        elif in_profiles:
            m = re.match(r"\t\t(\S+):\s+(.*)", line)
            if m:
                avail.append((m.group(1), m.group(2).strip()))
    flush()
    return cards


def parse_wpctl_devices(text: str) -> list[tuple[str, str, list[tuple[str, str]]]]:
    """Parse `wpctl status -j`: (device_id, selected_profile_index, [(index, description)])."""
    out = []
    for dev in (json.loads(text).get("devices") or {}).values():
        if "bluez" not in str(dev.get("api", "")).lower():
            continue
        profs = dev.get("profiles") or []
        if not profs:
            continue
        sel = next((i for i, p in enumerate(profs) if p.get("selected") or p.get("saved")), "")
        out.append((str(dev.get("id", "")), str(sel),
                    [(str(i), str(p.get("description", ""))) for i, p in enumerate(profs)]))
    return out


def audio_profiles() -> tuple[str, str, str, list[tuple[str, str]]]:
    """(tool, target, current_profile, [(profile, description)]) for the Bluetooth audio output."""
    if shutil.which("pactl"):
        rc, out = run(["pactl", "list", "cards"])
        if rc == 0:
            cards = parse_pactl_cards(out)
            if cards:
                card, active, avail = cards[0]
                return "pactl", card, active, avail
    if shutil.which("wpctl"):
        rc, out = run(["wpctl", "status", "-j"])
        if rc == 0:
            try:
                devs = parse_wpctl_devices(out)
            except ValueError:
                devs = []
            if devs:
                dev, sel, avail = devs[0]
                return "wpctl", dev, sel, avail
    return "", "", "", []


def set_audio_codec(tool: str, target: str, profile: str) -> tuple[bool, str]:
    cmd = (["pactl", "set-card-profile", target, profile] if tool == "pactl"
           else ["wpctl", "set-profile", target, str(profile)])
    rc, out = run(cmd)
    detail = (out or "").strip().splitlines()
    return rc == 0, (detail[0] if detail else f"exit code {rc}")


def detect_audio_model(tool: str, target: str) -> str | None:
    """Model key for the Bluetooth device behind an audio-server card name (pactl only)."""
    if tool == "pactl" and target.startswith("bluez_card."):
        mac = target[len("bluez_card."):].replace("_", ":")
        try:
            return detect_model(device_info(mac).get("Name", ""))
        except Exception:
            return None
    return None


# --------------------------------------------------------------------------- Speak-to-chat
# Reverse-engineered by the community and confirmed by packet captures
# (Gadgetbridge #3075, sony-headphones-control #10): the phone sends
#   F8 05 01 <0|1>                set enabled/disabled
# the headset answers with
#   F9 05 01 <state>   (the new state; also pushed unprompted when the state is changed on the
#                       headset itself, e.g. the two-finger touch-and-hold gesture)
#   F9 05 02 <x>       unrelated companion notification, ignored
# Verified on a WH-1000XM4 (firmware 3.0.1, protocol v1): set + notify work as above. `F8 05` (what
# versions up to 2.5.3 sent as a "read") is NOT answered: F8 is SET_PARAM. The read follows the same
# numbering as ASM (0x66 get / 0x67 ret / 0x68 set / 0x69 notify): GET_PARAM is `F6 05`, answered by
# `F7 05 00 <state>` on the WH-1000XM4 (the answer was `f7 05 00 01` right after a session that left
# it switched on; the 01 is read as "on"). If a headset doesn't answer, the state is only learned from
# F9 05 01 notifications and the window says "state unknown".

SPEAK_TO_CHAT_MODELS = frozenset(
    m for m in MODELS if m in ("wh-1000xm4", "wh-1000xm5", "wh-1000xm6",
                               "wf-1000xm4", "wf-1000xm5"))


# Models that predate speak-to-chat (introduced with the XM4 generation): never send F8 to these.
SPEAK_TO_CHAT_UNSUPPORTED = frozenset({"wh-1000xm3", "wh-1000xm2", "mdr-1000x", "wf-1000xm3"})


def stc_support(model: str | None) -> str:
    """'yes' = known to have it (automatic features allowed), 'no' = known not to,
    'maybe' = unknown model: only on an explicit user toggle, and trusted once it confirms."""
    if model in SPEAK_TO_CHAT_MODELS:
        return "yes"
    if model in SPEAK_TO_CHAT_UNSUPPORTED:
        return "no"
    return "maybe"


HEADSET_VOLUME_MAX = 30      # the XM4 has 31 volume steps (0-30)


def parse_headset_volume(item) -> int | None:
    """Raw headset volume (0-30) from the unprompted `A9 01 20 <vv>` notification, else None.

    Seen on a WH-1000XM4: changing the output volume to 0/17/22/47 % produced 00/05/07/0E, which is
    percent * 30 / 100. It fires for every volume change, including the touch-panel swipe."""
    payload = getattr(item, "payload", item)
    if len(payload) >= 4 and payload[0] == 0xA9 and payload[1] == 0x01 and payload[2] == 0x20:
        return payload[3]
    return None


def headset_volume_percent(raw: int) -> int:
    return round(min(raw, HEADSET_VOLUME_MAX) * 100 / HEADSET_VOLUME_MAX)


def _parse_stc(item):
    """Pick the enabled flag out of an F9 05 01 <state> notification (bytes or Frame)."""
    payload = getattr(item, "payload", item)
    if len(payload) >= 4 and payload[1] == 0x05:
        # notification F9 05 01 <state>; the answer to F6 05 on the XM4 reads F7 05 00 <state>
        if (payload[0] == 0xF9 and payload[2] == 0x01) or (payload[0] == 0xF7 and payload[2] in (0x00, 0x01)):
            return payload[3] == 1
    return None


def _stc_wait(link: "SonyLink", timeout: float):
    """Wait for an F9 05 01 notification without sending anything; other frames stay queued."""
    deadline = time.monotonic() + timeout
    while True:
        for i, f in enumerate(link.inbox):
            state = _parse_stc(f)
            if state is not None:
                link.inbox.pop(i)
                return state
        if time.monotonic() >= deadline:
            return None
        for f in link._read_some(deadline):
            if f.dtype != DT_ACK:
                link.inbox.append(f)


def stc_state(link: "SonyLink"):
    """Ask the headphones whether speak-to-chat is currently enabled.

    Returns None when the headset doesn't answer the read request (the WH-1000XM4 never does);
    that is remembered per connection so the refresh doesn't stall on it every time.
    """
    pending = _stc_wait(link, 0.0)          # a notification we already received
    if pending is not None:
        return pending
    if getattr(link, "stc_read_unsupported", False):
        return None
    link.send(bytes([0xF6, 0x05]))          # SYS_GET_PARAM, parameter 0x05 = speak-to-chat
    state = _stc_wait(link, min(link.timeout, 2.0))
    if state is None:
        link.stc_read_unsupported = True
        log.info("speak-to-chat state: no answer to F6 05; it will be learned from notifications")
    return state


def stc_set(link: "SonyLink", on: bool):
    """Enable or disable speak-to-chat and confirm via the F9 05 01 notification (sent once)."""
    link.send(bytes([0xF8, 0x05, 0x01, 1 if on else 0]))
    return _stc_wait(link, min(link.timeout, 3.0))


# --------------------------------------------------------------------------- Output volume
# The headphones' absolute volume is a system knob, not a Sony-proprietary one:
# PipeWire (wpctl) — with PulseAudio (pactl) as fallback — drives the A2DP sink.

def _mac_underscores(mac: str | None) -> str:
    return (mac or "").lower().replace(":", "_").replace("-", "_")


def _sh(cmd: list[str], timeout: int = 25):
    """Run a helper tool (wpctl/pactl) and return (stdout, stderr)."""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.stdout, p.stderr
    except FileNotFoundError:
        return "", cmd[0] + ": not installed"
    except Exception as e:
        return "", str(e)


def _pick_bluez_sink(devices: list, mac: str | None):
    """From wpctl status -j device list, pick the headphones' A2DP sink."""
    want = _mac_underscores(mac)
    for d in devices:
        name = str(d.get("name", "")).lower()
        if name.startswith("bluez_output") and (not want or want in name):
            return d
    return None


def _vol_pct(dev):
    """Average channel volume of a wpctl device object as an integer percent."""
    if not dev:
        return None
    channels = ((dev.get("volume") or {}).get("channels")) or {}
    vals = [v for v in channels.values() if isinstance(v, (int, float))]
    if not vals:
        return None
    return round(sum(vals) / len(vals) * 100)


def _vol_muted(dev):
    if not dev:
        return None
    m = dev.get("mute")
    if isinstance(m, dict):
        m = m.get("value")
    return bool(m) if m is not None else None


def _pa(cmd: list[str], timeout: int = 10) -> tuple[str, str]:
    """pactl/wpctl in the C locale: their output is translated otherwise ("Lautstärke: ...")."""
    env = dict(os.environ, LC_ALL="C", LANG="C", LANGUAGE="C")
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        return p.stdout, p.stderr
    except FileNotFoundError:
        return "", cmd[0] + ": not installed"
    except Exception as e:
        return "", str(e)


def parse_pa_sinks(out: str) -> list[str]:
    """Sink names from `pactl list short sinks` (tab-separated: id, name, driver, format, state)."""
    names = []
    for line in (out or "").splitlines():
        cols = line.split("\t") if "\t" in line else line.split()
        if len(cols) > 1:
            names.append(cols[1])
    return names


def parse_pa_volume(out: str) -> int | None:
    """Percent from `pactl get-sink-volume`: 'Volume: front-left: 16384 /  25% / -36.12 dB, ...'."""
    m = re.search(r"/\s*(\d+)%\s*/", out or "") or re.search(r"(\d+)%", out or "")
    return int(m.group(1)) if m else None


def parse_wpctl_volume(out: str) -> tuple[int, bool] | None:
    """'Volume: 0.25 [MUTED]' from `wpctl get-volume` -> (25, True)."""
    m = re.search(r"Volume:\s*([0-9.]+)", out or "")
    return (round(float(m.group(1)) * 100), "[MUTED]" in out) if m else None


def pick_pa_sink(names: list[str], default: str, mac: str | None) -> str | None:
    """The headphones' sink: by MAC, else the default sink if it is Bluetooth, else any Bluetooth
    sink, else the default sink (so the slider still does something without Bluetooth audio)."""
    bluez = [n for n in names if n.lower().startswith(("bluez_output", "bluez_sink"))]
    if mac:
        want = mac.upper().replace(":", "_")
        for n in bluez:
            if want in n.upper():
                return n
    if default in bluez:
        return default
    return bluez[0] if bluez else (default or None)


def _pa_sink(mac: str | None) -> str | None:
    out, _ = _pa(["pactl", "list", "short", "sinks"])
    names = parse_pa_sinks(out)
    default = _pa(["pactl", "get-default-sink"])[0].strip()
    return pick_pa_sink(names, default, mac)


def audio_volume(mac: str | None = None):
    """Current output volume of the headphones' sink as (percent, muted) or None."""
    sink = _pa_sink(mac)
    if sink:
        pct = parse_pa_volume(_pa(["pactl", "get-sink-volume", sink])[0])
        if pct is not None:
            mute = _pa(["pactl", "get-sink-mute", sink])[0]
            return pct, "yes" in mute.lower()
    return parse_wpctl_volume(_pa(["wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"])[0])


def audio_volume_set(percent: int, mac: str | None = None) -> str:
    """Set the output volume of the headphones' sink (0-130, >100 = boost)."""
    percent = max(0, min(130, int(percent)))
    sink = _pa_sink(mac)
    err = "pactl: no sink found"
    if sink:
        _, err = _pa(["pactl", "set-sink-volume", sink, f"{percent}%"])
        if not err:
            return f"output volume set to {percent}%"
    _, err2 = _pa(["wpctl", "set-volume", "-l", "1.3", "@DEFAULT_AUDIO_SINK@", f"{percent}%"])
    if err2:
        detail = (err or err2).strip().splitlines()
        raise LinkError(f"could not set volume: {detail[0] if detail else 'no PipeWire/PulseAudio found'}")
    return f"output volume set to {percent}% (default sink)"


def cmd_codec(args) -> int:
    tool, target, current, opts = audio_profiles()
    if not tool:
        print("No Bluetooth audio output found. Connect the headphones as an audio device first,")
        print("and make sure PipeWire (wpctl) or PulseAudio (pactl) is running.")
        return EXIT_ENV
    model = detect_audio_model(tool, target)
    opts = [(p, d) for p, d in opts if codec_supported_by(model, codec_from_profile(p, d))]
    if args.set:
        want = args.set.strip().lower()
        match = next(((p, d) for p, d in opts if want in p.lower() or want in codec_from_profile(p, d).lower()), None)
        if not match:
            print(f"Unknown codec {args.set!r}. Available:")
            for p, d in opts:
                print(f"  {codec_from_profile(p, d):<14} {d}")
            return EXIT_ERROR
        ok, msg = set_audio_codec(tool, target, match[0])
        print(f"{'Switched to' if ok else 'Could not switch to'} {codec_from_profile(*match)}: {msg}")
        return EXIT_OK if ok else EXIT_ERROR
    print(f"Bluetooth audio card: {target}")
    for p, d in opts:
        if p == current:
            print(f"  ▶ {codec_from_profile(p, d):<14} {d}   (active)")
        else:
            print(f"    {codec_from_profile(p, d):<14} {d}")
    print("\nSwitch with: sonyctl codec --set LDAC   (multipoint blocks LDAC)")
    return EXIT_OK


def load_cache() -> dict:
    """mac -> {"channel": int, "generation": str|None, "asm_subtype": int|None}.
    Older entries that stored just an int are upgraded on read."""
    try:
        with open(CACHE_FILE, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return {}
    out = {}
    for mac, entry in raw.items():
        if isinstance(entry, int):
            out[mac] = {"channel": entry, "generation": None, "asm_subtype": None}
        else:
            out[mac] = {"channel": entry.get("channel"), "generation": entry.get("generation"),
                        "asm_subtype": entry.get("asm_subtype")}
    return out


def save_cache(mac: str, channel: int, generation: str | None = None,
               asm_subtype: int | None = None) -> None:
    data = load_cache()
    entry = data.get(mac) or {"channel": None, "generation": None, "asm_subtype": None}
    entry.update({"channel": channel,
                  "generation": generation if generation is not None else entry.get("generation"),
                  "asm_subtype": asm_subtype if asm_subtype is not None else entry.get("asm_subtype")})
    data[mac] = entry
    try:
        os.makedirs(state_dir(), exist_ok=True)
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        log.debug("cached %s for %s", entry, mac)
    except OSError as e:
        log.debug("could not write channel cache: %s", e)


def _gen_from_uuid(text: str) -> str | None:
    text = text.lower()
    if SONY_V2_UUID in text:
        return GEN_V2
    if SONY_V1_UUID in text:
        return GEN_V1
    return None


def channel_from_sdptool(mac: str) -> tuple[int | None, str | None]:
    if not shutil.which("sdptool"):
        log.debug("sdptool not installed; skipping SDP lookup")
        return None, None
    rc, out = run(["sdptool", "records", mac], timeout=20)
    for block in re.split(r"\n\s*\n", out):
        gen = _gen_from_uuid(block)
        if gen:
            m = re.search(r"Channel:\s*(\d+)", block)
            if m:
                log.info("SDP: Sony %s service on channel %s", gen, m.group(1))
                return int(m.group(1)), gen
    log.debug("SDP lookup did not find a Sony service (rc=%d)", rc)
    return None, None


def channel_from_bluez_cache(mac: str) -> tuple[int | None, str | None]:
    """Read the channel from BlueZ's on-disk copy of the device's SDP records.

    BlueZ stores them in /var/lib/bluetooth/<adapter>/cache/<device> as hex.
    That folder is often readable only by root, so this can fail quietly.
    """
    import glob
    gen_hexes = {GEN_V1: SONY_V1_UUID.replace("-", ""), GEN_V2: SONY_V2_UUID.replace("-", "")}
    paths = glob.glob(f"/var/lib/bluetooth/*/cache/{mac.upper()}")
    if not paths:
        log.debug("BlueZ cache: no file for %s (or folder not readable)", mac)
        return None, None
    for path in paths:
        try:
            with open(path, encoding="ascii", errors="replace") as f:
                text = f.read()
        except OSError as e:
            log.debug("BlueZ cache: cannot read %s: %s", path, e)
            continue
        for line in text.splitlines():
            if "=" not in line:
                continue
            record = line.split("=", 1)[1].strip().lower()
            gen = next((g for g, h in gen_hexes.items() if h in record), None)
            if not gen:
                continue
            # SDP encoding of "RFCOMM (UUID16 0x0003), channel uint8": 19 00 03 08 <ch>
            m = re.search(r"19000308([0-9a-f]{2})", record)
            if m:
                ch = int(m.group(1), 16)
                log.info("BlueZ cache: Sony %s service on channel %d (%s)", gen, ch, path)
                return ch, gen
    log.debug("BlueZ cache: Sony service record not found in %s", paths)
    return None, None


KNOWN_UUIDS = {
    SONY_V1_UUID: "Sony MDR control V1 (XM4 and older)",
    SONY_V2_UUID: "Sony Serial HPC / MDR control V2 (XM5/XM6 era)",
    "df21fe2c-2515-4fdb-8886-f12c4d67927c": "Google Fast Pair message stream",
    "1101": "Serial Port", "111e": "Hands-Free", "111f": "Hands-Free Gateway",
    "1108": "Headset", "110b": "Audio Sink", "110e": "AV Remote Control",
}


def _fmt_uuid128(h: str) -> str:
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"


def bluez_services(mac: str) -> tuple[list[dict], str]:
    """List every SDP record BlueZ cached for the device: UUIDs and RFCOMM channel."""
    import glob
    paths = glob.glob(f"/var/lib/bluetooth/*/cache/{mac.upper()}")
    if not paths:
        exists = os.path.isdir("/var/lib/bluetooth")
        return [], ("no cache file found" if exists and os.access("/var/lib/bluetooth", os.R_OK)
                    else "BlueZ cache not readable; run with sudo")
    out = []
    for path in paths:
        try:
            with open(path, encoding="ascii", errors="replace") as f:
                lines = f.read().splitlines()
        except OSError as e:
            return [], f"cannot read {path}: {e}"
        for line in lines:
            if not line.startswith("0x") or "=" not in line:
                continue
            handle, rec = line.split("=", 1)
            rec = rec.strip().lower()
            uuids = [_fmt_uuid128(m) for m in re.findall(r"1c([0-9a-f]{32})", rec)]
            uuids += re.findall(r"19([0-9a-f]{4})", rec)
            m = re.search(r"19000308([0-9a-f]{2})", rec)
            out.append({"handle": handle, "channel": int(m.group(1), 16) if m else None,
                        "uuids": [u for u in dict.fromkeys(uuids) if u not in ("0003", "0100", "1002")]})
    return out, paths[0]


def cmd_services(args) -> int:
    mac = (args.mac or "").upper() or auto_mac()
    if not mac:
        print("No headphones found; pass --mac")
        return EXIT_ENV
    recs, where = bluez_services(mac)
    if not recs:
        print(f"No service list: {where}")
        print(f"Try: sudo python3 {sys.argv[0]} --mac {mac} services")
        return EXIT_ENV
    print(f"Services of {mac} (from {where}):")
    for r in recs:
        if r["channel"] is None and not any(len(u) > 4 for u in r["uuids"]):
            continue
        names = [f"{u} ({KNOWN_UUIDS[u]})" if u in KNOWN_UUIDS else u for u in r["uuids"]]
        ch = f"RFCOMM {r['channel']:>2}" if r["channel"] is not None else "no RFCOMM"
        print(f"  {ch}  {', '.join(names) or '?'}")
    return EXIT_OK


def lookup_channel(mac: str) -> tuple[int | None, str | None]:
    """Fast lookups first (BlueZ cache, sdptool); no probing. Returns (channel, generation)."""
    ch, gen = channel_from_bluez_cache(mac)
    if ch is None:
        ch, gen = channel_from_sdptool(mac)
    return ch, gen


def generation_from_services(mac: str, channel: int | None) -> str | None:
    """Which Sony service generation is advertised, preferably on the control channel."""
    recs, _ = bluez_services(mac)
    fallback = None
    for r in recs:
        for u in r["uuids"]:
            gen = _gen_from_uuid(u)
            if not gen:
                continue
            if channel is not None and r["channel"] == channel:
                return gen
            fallback = fallback or gen
    return fallback


def probe_channels(mac: str, channels=range(1, 31)) -> int | None:
    """Try each RFCOMM channel; keep the first that answers the init handshake with
    INIT_REPLY. Other Sony services use the same framing but don't reply to init,
    so only the real control channel passes."""
    for ch in channels:
        link = SonyLink(mac, ch, timeout=2.0, retries=1)
        try:
            link.connect()
        except LinkError as e:
            log.debug("probe ch %2d: %s", ch, e)
            continue
        try:
            link.request(bytes([0x00, 0x00]), expect=0x01)
            log.info("probe: channel %d answers the init handshake", ch)
            return ch
        except LinkError as e:
            log.info("probe ch %2d: connects but is not the control service (%s)", ch, str(e).split(";")[0])
        finally:
            link.close()
    return None


def resolve_target(args) -> tuple[str, int, str | None]:
    """Find MAC, RFCOMM channel and (if determinable) protocol generation."""
    mac = (args.mac or "").upper() or auto_mac()
    if not mac:
        raise LinkError("no headphones found; pair them first or pass --mac XX:XX:XX:XX:XX:XX")
    if not MAC_RE.fullmatch(mac):
        raise LinkError(f"not a valid MAC address: {mac}")
    cached = load_cache().get(mac) or {}
    ch = args.channel or cached.get("channel")
    gen = getattr(args, "protocol", None)
    if gen and gen != "auto":
        pass  # explicit choice wins
    else:
        gen = cached.get("generation")
        if not gen:
            name = device_info(mac).get("Name", "")
            model = detect_model(name)
            if model:
                gen = MODELS[model]["generation"]
                log.info("device name %r looks like %s -> protocol %s", name, model, gen)
        if not gen and ch:
            gen = generation_from_services(mac, ch)
        if not gen:
            _, gen = lookup_channel(mac)
    if args.channel:
        return mac, args.channel, gen
    if not ch:
        ch, sg = lookup_channel(mac)
        gen = gen or sg
    if ch is None:
        log.warning("looking for the Sony channel by probing 1-30; this can take a minute")
        ch = probe_channels(mac)
    if ch is None:
        raise LinkError("could not find the Sony control channel; run `doctor`, then retry with --channel N")
    save_cache(mac, ch, gen)
    return mac, ch, gen


def open_link(args) -> SonyLink:
    mac, ch, gen = resolve_target(args)
    link = SonyLink(mac, ch, args.timeout, args.retries, generation=gen)
    model = detect_model(device_info(mac).get("Name", ""))
    link.model = model
    if model:
        log.info("model: %s (Bluetooth %s, codecs: %s)", MODELS[model].get("names", model)[0],
                 MODELS[model]["bluetooth"], MODELS[model]["codecs"])
        if MODELS[model].get("asm_subtype") and gen == MODELS[model]["generation"]:
            link.asm_subtype = MODELS[model]["asm_subtype"]
    elif not gen:
        log.info("unknown model: starting with protocol %s and falling back to %s on timeout",
                 link.generation, GEN_V2 if link.generation == GEN_V1 else GEN_V1)
    link.connect()
    if not args.no_init:
        link.init()
    return link


# --------------------------------------------------------------------------- commands

def cmd_doctor(args) -> int:
    results: list[tuple[str, str, str]] = []

    def add(status, name, detail=""):
        results.append((status, name, detail))
        log.debug("doctor: %s %s %s", status, name, detail)

    osr = {}
    try:
        with open("/etc/os-release", encoding="utf-8") as f:
            for line in f:
                if "=" in line:
                    k, v = line.rstrip().split("=", 1)
                    osr[k] = v.strip('"')
    except OSError:
        pass
    add("INFO", "System", f"{osr.get('PRETTY_NAME', platform.platform())}, Python {platform.python_version()}")

    if platform.system() != "Linux":
        add("FAIL", "Linux required", "this tool uses Linux Bluetooth sockets")
    try:
        rfcomm_socket().close()
        add("PASS", "Bluetooth sockets", "RFCOMM sockets available"
            + ("" if BT_NATIVE else " (raw sockaddr fallback, this Python lacks AF_BLUETOOTH)"))
    except OSError as e:
        add("FAIL", "Bluetooth sockets", explain_oserror(e))

    if shutil.which("rfkill"):
        rc, out = run(["rfkill", "list", "bluetooth"])
        if re.search(r"(Soft|Hard) blocked:\s*yes", out):
            add("FAIL", "rfkill", "Bluetooth is blocked; run `rfkill unblock bluetooth`")
        else:
            add("PASS", "rfkill", "Bluetooth not blocked")

    if not shutil.which("bluetoothctl"):
        add("FAIL", "bluetoothctl", "not installed; cannot inspect adapter or devices")
    else:
        rc, out = run(["bluetoothctl", "show"])
        if "Powered: yes" in out:
            add("PASS", "Adapter", "present and powered on")
        elif "Powered: no" in out:
            add("FAIL", "Adapter", "powered off; run `bluetoothctl power on`")
        else:
            add("FAIL", "Adapter", "no controller found")

        mac = (args.mac or "").upper() or auto_mac()
        if not mac:
            add("FAIL", "Headphones", "no paired Sony WH-1000XM* found; pair it first or pass --mac")
        else:
            info = device_info(mac)
            name = info.get("Name", "unknown")
            add("PASS" if info.get("Paired") == "yes" else "FAIL", "Paired", f"{name} ({mac})")
            add("PASS" if info.get("Connected") == "yes" else "WARN", "Connected",
                info.get("Connected", "unknown") + ("" if info.get("Connected") == "yes"
                                                    else "; connecting may still work"))
            gens = info["sony_generations"]
            add("PASS" if gens else "WARN", "Sony service advertised",
                "+".join(gens) if gens else f"not in UUID list ({len(info['uuids'])} UUIDs seen)")
            model = detect_model(name)
            if model:
                spec = MODELS[model]
                add("INFO", "Model", f"{spec['names'][0]} | Bluetooth {spec['bluetooth']} | "
                                     f"codecs: {spec['codecs']}")

            ch, sg = args.channel or load_cache().get(mac, {}).get("channel"), None
            if not ch:
                ch, sg = lookup_channel(mac)
            gen = (sg or (gens[0] if gens else None)
                   or (MODELS[model]["generation"] if model else None))
            if ch:
                add("PASS", "Control channel", f"RFCOMM channel {ch}"
                          + (f" (protocol {gen})" if gen else ""))
            else:
                add("WARN", "Control channel",
                    "not found yet (normal on SteamOS: no sdptool, BlueZ cache root-only). "
                    "Run `find-channel` once to probe and remember it")

            if ch and not args.quick:
                link = SonyLink(mac, int(ch), args.timeout, args.retries)
                try:
                    link.connect()
                    add("PASS", "RFCOMM connect", f"channel {ch}")
                    try:
                        link.request(bytes([0x00, 0x00]), expect=0x01)
                        add("PASS", "Protocol handshake", "headphones answered init")
                    except LinkError as e:
                        add("FAIL", "Protocol handshake", str(e))
                except LinkError as e:
                    add("FAIL", "RFCOMM connect", str(e))
                finally:
                    link.close()

    width = max(len(r[1]) for r in results)
    for status, name, detail in results:
        print(f"[{status:4}] {name:<{width}}  {detail}")
    print(f"\nFull log: {args.log_file or '(file logging disabled)'}")
    return EXIT_ENV if any(r[0] == "FAIL" for r in results) else EXIT_OK


def cmd_devices(args) -> int:
    devs = paired_devices()
    if not devs:
        print("No paired devices found (is bluetoothctl installed and the adapter on?)")
        return EXIT_ENV
    for mac, name in devs:
        info = device_info(mac)
        flag = "  <- Sony service" if info["sony_service"] else ""
        print(f"{mac}  {name}  connected={info.get('Connected', '?')}{flag}")
    return EXIT_OK


def cmd_find_channel(args) -> int:
    mac = (args.mac or "").upper() or auto_mac()
    if not mac:
        print("No headphones found; pass --mac")
        return EXIT_ENV
    ch, gen = lookup_channel(mac)
    if ch is None:
        print("Probing RFCOMM channels 1-30, this can take up to a minute...", flush=True)
        ch = probe_channels(mac)
    if ch is None:
        print("Sony control channel not found")
        return EXIT_ERROR
    save_cache(mac, ch, gen)
    print(f"{mac}: Sony control channel {ch}" + (f" (protocol {gen})" if gen else ""))
    return EXIT_OK


def with_link(fn):
    def wrapper(args) -> int:
        link = open_link(args)
        try:
            return fn(args, link)
        finally:
            link.close()
    return wrapper


@with_link
def cmd_init(args, link) -> int:
    print("Connected and initialised")
    return EXIT_OK


@with_link
def cmd_battery(args, link) -> int:
    f = link.battery()
    print(describe_payload(f.payload).split(": ", 1)[1])
    return EXIT_OK


@with_link
def cmd_firmware(args, link) -> int:
    f = link.request(bytes([0x04, 0x02]), expect=0x05)
    print(describe_payload(f.payload).split(": ", 1)[1])
    return EXIT_OK


@with_link
def cmd_status(args, link) -> int:
    f = link.asm_status()
    print(describe_payload(f.payload).split(": ", 1)[1])
    log.info("protocol generation in use: %s", link.generation)
    return EXIT_OK


@with_link
def cmd_anc(args, link) -> int:
    gen = GENERATIONS[link.generation]
    if args.mode == "wind" and not gen.has_wind_mode:
        raise LinkError(f"wind noise reduction is not an ANC mode on protocol {link.generation} "
                        "(XM5/XM6-era); it is a separate setting. Use `raw` to experiment.")
    if args.mode == "wind":
        log.warning("wind noise reduction may not exist on this model; watch the reply")
    link.set_asm(args.mode, max(0, min(20, args.level)), args.voice)
    for f in link.listen(1.5):
        state = parse_asm(f.payload) if f.payload else None
        if state and f.payload[0] == 0x69:
            print(describe_payload(f.payload).split(": ", 1)[1])
            return EXIT_OK
    print(f"Sent {args.mode} (no confirmation notification received)")
    return EXIT_OK


def cmd_bluetooth(args) -> int:
    action = args.action
    if action == "status":
        pw = adapter_powered()
        print(f"adapter: {'on' if pw else 'off' if pw is False else 'unknown (bluetoothctl not answering)'}")
        for mac, name in paired_devices():
            info = device_info(mac)
            mark = " [Sony]" if info.get("sony_service") else ""
            conn = "connected" if info.get("Connected") == "yes" else "paired"
            print(f"  {mac}  {name}  ({conn}){mark}")
        return 0
    if action == "on":
        print(bt_power(True))
    elif action == "off":
        print(bt_power(False))
    elif action == "scan":
        found = bt_scan()
        named = [(m, n) for m, n in found if n]
        if not found:
            print("no devices found")
        for mac, name in named:
            print(f"  {mac}  {name}")
        if len(found) > len(named):
            print(f"  (+{len(found) - len(named)} devices without a name hidden)")
    elif action in ("connect", "disconnect"):
        mac = (args.mac or "").upper() or auto_mac()
        if not mac:
            raise LinkError("no target: pass a MAC or pair headphones first")
        print(bt_audio(action == "connect", mac))
    elif action == "pair":
        if not args.mac:
            raise LinkError("pair needs a MAC: run `bluetooth scan` first")
        print(bt_pair(args.mac.upper()))
    elif action == "unpair":
        mac = (args.mac or "").upper() or auto_mac()
        if not mac:
            raise LinkError("no target: pass a MAC")
        print(bt_unpair(mac))
    return 0


@with_link
def cmd_stc(args, link) -> int:
    """Read or toggle speak-to-chat."""
    if args.action == "status":
        on = stc_state(link)
    else:
        on = stc_set(link, args.action == "on")
    if on is None:
        print("no answer — does this model support speak-to-chat? (XM4/XM5/XM6, WF-1000XM4/XM5)")
        return EXIT_ERROR
    print("speak-to-chat: " + ("on" if on else "off"))
    return EXIT_OK


def cmd_volume(args) -> int:
    """Show or set the system output volume of the headphones."""
    mac = args.mac or auto_mac()
    if args.percent is None:
        cur = audio_volume(mac)
        if cur is None:
            print("no PipeWire/PulseAudio output sink found for the headphones")
            return EXIT_ERROR
        pct, muted = cur
        print(f"output volume: {pct}%" + (" (muted)" if muted else ""))
        return EXIT_OK
    print(audio_volume_set(args.percent, mac))
    return EXIT_OK


def cmd_models(args) -> int:
    print(f"{'model':<12} {'protocol':<9} {'BT':<5} codecs / profiles")
    for key, spec in MODELS.items():
        print(f"{key:<12} {spec['generation']:<9} {spec['bluetooth']:<5} {spec['codecs']}")
        print(f"{'':<12} {'':<9} {'':<5} {spec['battery']}; profiles: {spec['profiles']}")
    return EXIT_OK


@with_link
def cmd_raw(args, link) -> int:
    payload = parse_hex(args.payload)
    if args.expect is not None:
        f = link.request(payload, expect=int(args.expect, 0), dtype=int(args.type, 0))
        print(f"reply: {hexs(f.payload)}\n       {describe_payload(f.payload)}")
    else:
        link.send(payload, dtype=int(args.type, 0), wait_ack=not args.no_ack)
        print("sent; listening 2 s for anything the headphones say back")
        for f in link.listen(2.0):
            print(f"  {f.type_name} seq={f.seq}: {hexs(f.payload)}  ({describe_payload(f.payload)})")
    return EXIT_OK


@with_link
def cmd_listen(args, link) -> int:
    print("Listening (Ctrl+C to stop). Press buttons or change modes on the headphones.")
    try:
        for f in link.listen(args.seconds):
            stamp = time.strftime("%H:%M:%S")
            print(f"{stamp}  {describe_payload(f.payload)}    [{hexs(f.payload)}]", flush=True)
    except KeyboardInterrupt:
        pass
    print(f"\nlink stats: {link.stats}")
    return EXIT_OK


def cmd_decode(args) -> int:
    data = parse_hex(args.hex)
    if START not in data:
        print(f"payload: {describe_payload(data)}")
        return EXIT_OK
    for item in FrameReader().feed(data):
        if isinstance(item, FrameError):
            print(f"BAD FRAME: {item}  [{hexs(item.raw)}]")
        else:
            chk = "ok" if item.checksum_ok else f"BAD (expected {item.expected_checksum:02x})"
            print(f"type={item.type_name} seq={item.seq} len={len(item.payload)} checksum={chk}")
            print(f"  payload: {hexs(item.payload)}")
            print(f"  meaning: {describe_payload(item.payload)}")
    return EXIT_OK


def cmd_logs(args) -> int:
    path = args.log_file or DEFAULT_LOG
    print(f"Log file: {path}")
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except OSError as e:
        print(f"(cannot read: {e})")
        return EXIT_ERROR
    print("".join(lines[-args.lines:]), end="")
    return EXIT_OK


def _raises_linkerror(fn, *a) -> bool:
    try:
        fn(*a)
    except LinkError:
        return True
    return False


def cmd_selftest(args) -> int:
    failures = 0

    def check(name, cond):
        nonlocal failures
        print(f"[{'PASS' if cond else 'FAIL'}] {name}")
        failures += 0 if cond else 1

    sa = _sockaddr_rc("80:E2:69:AA:BB:CC", 22)
    check("rfcomm raw sockaddr", ctypes.sizeof(sa) == 10
          and bytes(memoryview(sa)) == b"\x1f\x00\xcc\xbb\xaa\x69\xe2\x80\x16\x00")
    check("bluetoothctl parsers", _parse_powered("Controller AA\nPowered: yes") is True
          and _parse_powered("Powered: no") is False and _parse_powered("nothing") is None
          and bt_scan.__defaults__ == (12,))
    check("speak-to-chat parsing", _parse_stc(b"\xf9\x05\x01\x01") is True
          and _parse_stc(b"\xf9\x05\x01\x00") is False
          and _parse_stc(b"\xf9\x05\x02\x00") is None
          and _parse_stc(b"\xf9\x05") is None
          and _parse_stc(Frame(DT_MDR, 0, b"\xf9\x05\x01\x01", True, b"")) is True
          and SPEAK_TO_CHAT_MODELS >= {"wh-1000xm4", "wh-1000xm5", "wh-1000xm6"}
          and not any("xm3" in m for m in SPEAK_TO_CHAT_MODELS)
          and [stc_support(m) for m in ("wh-1000xm4", "wh-1000xm3", "wh-ch720n", None)]
          == ["yes", "no", "maybe", "maybe"]
          and SPEAK_TO_CHAT_UNSUPPORTED.isdisjoint(SPEAK_TO_CHAT_MODELS))
    _scan = ("\x1b[0;92m[NEW]\x1b[0m Device 14:3F:A6:F8:B5:FE WH-1000XM4\n"
             "[CHG] Device 14:3F:A6:F8:B5:FE RSSI: 0xffffffc5 (-59)\n"
             "[NEW] Device 5C:AA:11:22:33:44 5C-AA-11-22-33-44\n"
             "[CHG] Device 5C:AA:11:22:33:44 ManufacturerData.Key: 0x004c (76)\n"
             "[CHG] Device 5C:AA:11:22:33:44 Name: Living Room TV\n"
             "[DEL] Device 99:99:99:99:99:99 gone\n")
    check("scan parser keeps names, ignores RSSI noise",
          _parse_scan(_scan) == {"14:3F:A6:F8:B5:FE": "WH-1000XM4", "5C:AA:11:22:33:44": "Living Room TV"})
    check("headset volume notification A9 01 20 vv",
          [parse_headset_volume(bytes.fromhex(h)) for h in ("a9012005", "a901200e", "a9012000", "a90100", "a9")]
          == [5, 14, 0, None, None]
          and headset_volume_percent(5) == 17 and headset_volume_percent(14) == 47 and headset_volume_percent(30) == 100
          and "headset volume 5/30 (17%)" in describe_payload(bytes.fromhex("a9012005")))
    check("speak-to-chat RET_PARAM (F7 05 00|01 <state>) is understood",
          _parse_stc(bytes.fromhex("f7050001")) is True and _parse_stc(bytes.fromhex("f7050000")) is False
          and _parse_stc(bytes.fromhex("f7050101")) is True and _parse_stc(bytes.fromhex("f7050100")) is False
          and _parse_stc(bytes.fromhex("f7050200")) is None and _parse_stc(bytes.fromhex("f5050001")) is None
          and _parse_stc(bytes.fromhex("f9050001")) is None)
    check("volume parsing (real pactl/wpctl output)",
          parse_pa_volume("Volume: front-left: 16384 /  25% / -36.12 dB,   front-right: 16384 /  25% / -36.12 dB\n"
                          "        balance 0.00\n") == 25
          and parse_pa_volume("Lautstärke: front-left: 65536 / 100% / 0.00 dB") == 100
          and parse_pa_volume("") is None
          and parse_wpctl_volume("Volume: 0.25 [MUTED]") == (25, True)
          and parse_wpctl_volume("Volume: 1.00") == (100, False))
    _names = parse_pa_sinks("45\talsa_output.pci.analog\tPipeWire\ts32le 2ch 48000Hz\tSUSPENDED\n"
                            "47\tbluez_output.14_3F_A6_F8_B5_FE.1\tPipeWire\ts16le 2ch 48000Hz\tRUNNING\n")
    check("headphone sink picked by MAC, else Bluetooth, else default",
          pick_pa_sink(_names, "alsa_output.pci.analog", "14:3F:A6:F8:B5:FE") == "bluez_output.14_3F_A6_F8_B5_FE.1"
          and pick_pa_sink(_names, "alsa_output.pci.analog", None) == "bluez_output.14_3F_A6_F8_B5_FE.1"
          and pick_pa_sink(_names[:1], "alsa_output.pci.analog", None) == "alsa_output.pci.analog")
    import sonyctl_live as _live
    check("live: pactl events -> what to refresh",
          _live.parse_pactl_event("Event 'change' on sink #53") == {"volume"}
          and _live.parse_pactl_event("Event 'change' on card #7") == {"codec", "volume"}
          and _live.parse_pactl_event("Event 'new' on sink-input #9") == set())
    check("live: BlueZ signals reduced to adapter/device/battery",
          _live.classify_bluez("PropertiesChanged", "/p", ("org.bluez.Device1", {"Connected": ("b", True)}, [])) == "device"
          and _live.classify_bluez("PropertiesChanged", "/p", ("org.bluez.Device1", {"RSSI": ("n", -60)}, [])) is None
          and _live.classify_bluez("PropertiesChanged", "/p", ("org.bluez.Battery1", {"Percentage": ("y", 80)}, [])) == "battery"
          and _live.classify_bluez("PropertiesChanged", "/p", ("org.bluez.Adapter1", {"Powered": ("b", False)}, [])) == "adapter")
    _seen: list = []
    _co = _live.Coalescer(_seen.append, 0.05)
    for _ in range(4):
        _co.add({"volume"})
    time.sleep(0.2)
    check("live: bursts are coalesced into one refresh", len(_seen) == 1)
    check("MAC validation", check_mac("14-3f-a6-f8-b5-fe") == "14:3F:A6:F8:B5:FE"
          and all(_raises_linkerror(check_mac, bad) for bad in ("", "xyz", "14:3F:A6:F8:B5")))
    check("bluez error hints", str(_bt_fail("Failed to connect: org.bluez.Error.Failed br-connection-page-timeout", ""))
          .startswith("the headphones didn't answer"))
    class _FakeLink:  # replays what a WH-1000XM4 sent: F9 05 02 first, the 05 01 state a bit later
        def __init__(self, frames):
            self.inbox, self.sent, self.timeout, self._frames = [], [], 0.3, list(frames)

        def send(self, payload, dtype=DT_MDR, wait_ack=True):
            self.sent.append(payload)

        def _read_some(self, deadline):
            return [self._frames.pop(0)] if self._frames else []

    _fr = lambda b: Frame(DT_MDR, 0, bytes(b), True, b"")
    _fl = _FakeLink([_fr(b"\xf9\x05\x02\x00"), _fr(b"\xf9\x05\x01\x00")])
    _r1 = stc_set(_fl, False)
    _fl2 = _FakeLink([_fr(b"\xf5\x05\x00\x00")])
    _r2 = stc_state(_fl2)
    check("speak-to-chat set sends once and skips F9 05 02",
          _r1 is False and _fl.sent == [b"\xf8\x05\x01\x00"]
          and _r2 is None and getattr(_fl2, "stc_read_unsupported", False)
          and [f.payload for f in _fl2.inbox] == [b"\xf5\x05\x00\x00"])
    _devs = [{"name": "bluez_output.44_23_25_C5_BB_8B.1", "id": 54,
              "volume": {"channels": {"*": 0.65}}, "mute": {"value": False}},
             {"name": "bluez_output.AA_BB_CC_DD_EE_FF.1", "id": 7,
              "volume": {"channels": {"*": 0.2, "front-left": 0.4}}, "mute": True}]
    check("volume helpers", _pick_bluez_sink(_devs, "44:23:25:C5:BB:8B")["id"] == 54
          and _pick_bluez_sink(_devs, None)["id"] == 54
          and _vol_pct(_devs[1]) == 30 and _vol_muted(_devs[0]) is False and _vol_muted(_devs[1]) is True
          and _vol_pct(None) is None)
    check("codec names", codec_from_profile("a2dp_sink_ldac") == "LDAC"
          and codec_from_profile("bluez_output.aptx_hd") == "aptX HD"
          and codec_from_profile("x", "Hands-Free (codec LC3)") == "LC3"
          and codec_from_profile("headset_audio_pro", "Pro Audio") == "Pro Audio")
    check("codec model gating", not codec_supported_by("wh-1000xm5", "LC3")
          and codec_supported_by("wh-1000xm6", "LC3")
          and codec_supported_by("wh-1000xm4", "LDAC")
          and not codec_supported_by("wh-1000xm6", "aptX")
          and codec_supported_by("wh-1000xm3", "aptX")
          and not codec_supported_by("wh-1000xm4", "aptX")
          and not codec_supported_by("wf-1000xm3", "LDAC")
          and codec_supported_by("wf-1000xm5", "LC3")
          and not codec_supported_by("wf-1000xm4", "LC3")
          and codec_supported_by("wh-1000xm5", "Off") and codec_supported_by(None, "LC3"))
    check("demo codecs follow the model table",
          [c for c, _ in demo_codecs_for_model("wh-1000xm5")] == ["sbc", "aac", "ldac"]
          and demo_codecs_for_model("wh-1000xm6")[-1][0] == "lc3")
    pactl_sample = (
        "Card #34\n\tName: bluez_card.AA_BB_CC_DD_EE_FF\n\tDriver: module-bluez5-device.c\n"
        "\tProfiles:\n\t\toff: Off\n\t\t\tinput:pro-audio=false\n"
        "\t\ta2dp_sink_ldac: High Fidelity Playback (A2DP Sink, codec LDAC)\n"
        "\t\ta2dp_sink: High Fidelity Playback (A2DP Sink, codec SBC)\n"
        "\tActive Profile: a2dp_sink_ldac\n"
        "Card #2\n\tName: alsa_card.pci-0000_00_1f_3\n\tProfiles:\n\t\taudio-stereo: Stereo\n"
        "\tActive Profile: audio-stereo\n")
    cards = parse_pactl_cards(pactl_sample)
    check("pactl card parse", len(cards) == 1 and cards[0][0] == "bluez_card.AA_BB_CC_DD_EE_FF"
          and cards[0][1] == "a2dp_sink_ldac" and len(cards[0][2]) == 3)
    wpctl_sample = json.dumps({"devices": {"17": {"id": 17, "api": "Bluez5Device", "name": "WH-1000XM5",
        "profiles": [{"description": "Off"}, {"description": "High Fidelity Playback (A2DP Sink, codec LDAC)",
                      "selected": True}]},
        "9": {"id": 9, "api": "alsa-card", "profiles": [{"description": "x"}]}}})
    devs = parse_wpctl_devices(wpctl_sample)
    check("wpctl device parse", len(devs) == 1 and devs[0] == ("17", "1",
          [("0", "Off"), ("1", "High Fidelity Playback (A2DP Sink, codec LDAC)")]))

    def _raises(fn):
        try:
            fn()
            return False
        except ValueError:
            return True

    check("escape/unescape round-trips all byte values",
          unescape(escape(bytes(range(256)))) == bytes(range(256)))
    check("escaped data contains no frame markers",
          not any(b in (START, END) for b in escape(bytes(range(256)))))
    init = encode_frame(DT_MDR, 0, b"\x00\x00")
    check("init frame encodes as 3e 0c 00 00 00 00 02 00 00 0e 3c",
          hexs(init) == "3e 0c 00 00 00 00 02 00 00 0e 3c")
    for payload in (b"", b"\x3c\x3d\x3e", bytes(range(64)), build_asm("nc", 20, True)):
        f = decode_frame(encode_frame(DT_MDR, 1, payload))
        check(f"encode/decode round-trip ({len(payload)}-byte payload)",
              f.payload == payload and f.seq == 1 and f.checksum_ok)
    bad = bytearray(init)
    bad[-2] ^= 0xFF
    check("corrupted checksum is detected", not decode_frame(bytes(bad)).checksum_ok)
    stream = b"\x99\x98" + init + encode_frame(DT_ACK, 1, b"")
    r = FrameReader()
    got = r.feed(stream[:5]) + r.feed(stream[5:])
    check("reader reassembles split frames and skips garbage",
          len(got) == 2 and all(isinstance(g, Frame) for g in got) and got[1].dtype == DT_ACK)
    check("battery reply is described",
          describe_payload(bytes([0x11, 0x00, 70, 0x01])) == "BATTERY_REPLY: headphones battery 70% (charging)")
    check("noise-cancel setting is described",
          describe_payload(build_asm("nc", 0, False)).startswith("ASM_SET: noise canceling"))
    check("model detection: XM5 -> v2, XM4 -> v1, XM6 -> v2",
          generation_for_model(detect_model("WH-1000XM5")).key == GEN_V2
          and generation_for_model(detect_model("WH-1000XM4")).key == GEN_V1
          and generation_for_model(detect_model("LE_WH-1000XM6")).key == GEN_V2
          and generation_for_model(detect_model("WF-1000XM5")).key == GEN_V2
          and generation_for_model(detect_model("WF-1000XM6")).key == GEN_V2
          and generation_for_model(detect_model("WF-1000XM4")).key == GEN_V2
          and generation_for_model(detect_model("WH-1000XM2")).key == GEN_V1
          and generation_for_model(detect_model("MDR-1000X")).key == GEN_V1
          and not codec_supported_by("mdr-1000x", "aptX HD"))
    v2_batt = parse_battery(bytes([0x23, 0x00, 60, 0x01]))
    check("V2 battery reply is decoded",
          v2_batt is not None and v2_batt["level"] == 60 and v2_batt["charging"]
          and describe_payload(bytes([0x23, 0x00, 60, 0x01])) == "BATTERY2_REPLY: headphones battery 60% (charging)")
    check("V2 battery request is 22 00", battery_request(GEN_V2) == b"\x22\x00")
    v2_amb = build_asm("ambient", 15, True, GEN_V2, 0x17)
    check("V2 ambient SET layout",
          v2_amb == bytes([0x68, 0x17, 0x01, 0x01, 0x01, 0x01, 15]))
    check("V2 SET round-trips through parse_asm",
          parse_asm(v2_amb) == {"generation": GEN_V2, "subtype": 0x17, "mode": "ambient",
                                "level": 15, "voice": True})
    check("V2 NC SET round-trips level and voice",
          parse_asm(build_asm("nc", 5, False, GEN_V2, 0x19))
          == {"generation": GEN_V2, "subtype": 0x19, "mode": "nc", "level": 5, "voice": False})
    check("V2 off SET decodes as off",
          parse_asm(build_asm("off", 0, False, GEN_V2, 0x17))["mode"] == "off")
    check("V1 payloads still decode as v1",
          parse_asm(build_asm("nc", 20, True)) == {"generation": GEN_V1, "subtype": 0x02,
                                                   "mode": "nc", "level": 20, "voice": True})
    check("wind mode rejected on v2", _raises(lambda: build_asm("wind", 0, False, GEN_V2)))
    check("XM6 prefers ASM type 0x19", MODELS["wh-1000xm6"]["asm_subtype"] == 0x19
          and MODELS["wh-1000xm5"]["asm_subtype"] == 0x17)
    print(f"\n{'All tests passed' if not failures else f'{failures} test(s) failed'}")
    return EXIT_OK if not failures else EXIT_ERROR


# --------------------------------------------------------------------------- CLI

def setup_logging(verbosity: int, log_file: str | None) -> None:
    log.setLevel(logging.DEBUG)
    log.handlers.clear()
    console = logging.StreamHandler(sys.stderr)
    console.setLevel([logging.WARNING, logging.INFO, logging.DEBUG][min(verbosity, 2)])
    console.setFormatter(logging.Formatter("%(levelname)-7s %(message)s"))
    log.addHandler(console)
    if log_file:
        try:
            os.makedirs(os.path.dirname(log_file) or ".", exist_ok=True)
            fh = logging.handlers.RotatingFileHandler(log_file, maxBytes=1_000_000, backupCount=3,
                                                      encoding="utf-8")
            fh.setLevel(logging.DEBUG)
            fh.setFormatter(logging.Formatter("%(asctime)s.%(msecs)03d %(levelname)-7s %(message)s",
                                              "%Y-%m-%d %H:%M:%S"))
            log.addHandler(fh)
        except OSError as e:
            log.warning("file logging disabled: %s", e)
    log.debug("=== sonyctl %s | Python %s | %s | argv=%s", VERSION, platform.python_version(),
              platform.platform(), sys.argv[1:])


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="nex", description="Control and debug Sony WH-1000XM4/XM5/XM6 headphones on Linux. (Standalone binary: run with no arguments or `gui` for the window.)")
    p.add_argument("--version", action="version", version=f"nex {VERSION}")
    p.add_argument("--mac", help="headphone address (auto-detected from paired devices if omitted)")
    p.add_argument("--channel", type=int, help="RFCOMM channel (auto-detected and cached if omitted)")
    p.add_argument("--protocol", choices=["auto", GEN_V1, GEN_V2], default="auto",
                   help="protocol generation: v1 = XM2/XM3/XM4 service, v2 = XM5/XM6-era service "
                        "(default auto: detect from name/service, fall back by probing)")
    p.add_argument("--timeout", type=float, default=5.0, help="seconds to wait for replies (default 5)")
    p.add_argument("--no-init", action="store_true", help="skip the init handshake after connecting")
    p.add_argument("--retries", type=int, default=3, help="send attempts per command (default 3)")
    p.add_argument("--ack-seq", choices=["flip", "same"], default="flip",
                   help="sequence number in our ACKs (debugging; default flip)")
    p.add_argument("-v", "--verbose", action="count", default=0, help="-v shows protocol steps, -vv shows raw bytes")
    p.add_argument("--log-file", default=DEFAULT_LOG, help=f"debug log path (default {DEFAULT_LOG})")
    p.add_argument("--no-log-file", action="store_true", help="do not write a log file")
    sub = p.add_subparsers(dest="command", required=True, metavar="COMMAND")

    d = sub.add_parser("doctor", help="check Bluetooth setup and connectivity step by step")
    d.add_argument("--quick", action="store_true", help="skip the live connection test")
    d.set_defaults(func=cmd_doctor)
    btp = sub.add_parser("bluetooth", help="control the adapter: status|on|off|scan|pair|unpair|connect|disconnect")
    btp.add_argument("action", choices=["status", "on", "off", "scan", "pair", "unpair", "connect", "disconnect"],
                   nargs="?", default="status")
    btp.add_argument("mac", nargs="?", default=None, help="target device (default: the paired headphones)")
    btp.set_defaults(func=cmd_bluetooth)

    st = sub.add_parser("stc", help="speak-to-chat: status|on|off")
    st.add_argument("action", choices=["status", "on", "off"], nargs="?", default="status")
    st.set_defaults(func=cmd_stc)

    vo = sub.add_parser("volume", help="show or set output volume (0-130)")
    vo.add_argument("percent", nargs="?", type=int, default=None)
    vo.set_defaults(func=cmd_volume)
    sub.add_parser("devices", help="list paired devices and flag Sony ones").set_defaults(func=cmd_devices)
    sub.add_parser("models", help="known models, protocol generations, Bluetooth versions and codecs"
                   ).set_defaults(func=cmd_models)
    c = sub.add_parser("codec", help="show or switch the Bluetooth audio codec (SBC/AAC/LDAC/LC3/aptX)")
    c.add_argument("--set", metavar="CODEC", help="switch to this codec, e.g. LDAC")
    c.set_defaults(func=cmd_codec)
    sub.add_parser("services", help="list the headphones' services and channels (may need sudo)"
                   ).set_defaults(func=cmd_services)
    sub.add_parser("find-channel", help="locate and cache the Sony control channel").set_defaults(func=cmd_find_channel)
    sub.add_parser("init", help="connect and run the handshake only").set_defaults(func=cmd_init)
    sub.add_parser("battery", help="show battery level").set_defaults(func=cmd_battery)
    sub.add_parser("firmware", help="show firmware version").set_defaults(func=cmd_firmware)
    sub.add_parser("status", help="show current noise canceling / ambient mode").set_defaults(func=cmd_status)

    a = sub.add_parser("anc", help="set noise canceling mode")
    a.add_argument("mode", choices=["nc", "ambient", "off", "wind"])
    a.add_argument("--level", type=int, default=20, help="ambient sound level 0-20 (default 20)")
    a.add_argument("--voice", action="store_true", help="enable focus on voice (ambient mode)")
    a.set_defaults(func=cmd_anc)

    l = sub.add_parser("listen", help="print everything the headphones send")
    l.add_argument("--seconds", type=float, help="stop after N seconds (default: until Ctrl+C)")
    l.set_defaults(func=cmd_listen)

    r = sub.add_parser("raw", help="send an arbitrary payload (for experiments)")
    r.add_argument("payload", help='payload hex, e.g. "10 00"')
    r.add_argument("--type", default="0x0c", help="frame data type (default 0x0c)")
    r.add_argument("--expect", help="wait for a reply whose first byte is this, e.g. 0x11")
    r.add_argument("--no-ack", action="store_true", help="do not wait for an ACK")
    r.set_defaults(func=cmd_raw)

    dc = sub.add_parser("decode", help="decode hex copied from a log (offline)")
    dc.add_argument("hex")
    dc.set_defaults(func=cmd_decode)

    lg = sub.add_parser("logs", help="show the end of the debug log")
    lg.add_argument("-n", "--lines", type=int, default=60)
    lg.set_defaults(func=cmd_logs)

    sub.add_parser("selftest", help="offline tests of the protocol code").set_defaults(func=cmd_selftest)
    return p


def main(argv=None) -> int:
    p = build_parser()
    args = p.parse_args(argv)
    if getattr(args, "func", None) is None:
        p.print_help()
        return 0
    if args.no_log_file:
        args.log_file = None
    setup_logging(args.verbose, args.log_file)
    try:
        global ACK_MODE
        ACK_MODE = args.ack_seq
        rc = args.func(args)
    except LinkTimeout as e:
        log.error("%s", e)
        rc = EXIT_TIMEOUT
    except LinkError as e:
        log.error("%s", e)
        rc = EXIT_ERROR
    except ValueError as e:
        log.error("%s", e)
        rc = EXIT_ERROR
    except KeyboardInterrupt:
        rc = EXIT_ERROR
    except Exception:
        log.exception("unexpected error")
        rc = EXIT_ERROR
    if rc and args.log_file:
        print(f"(details in {args.log_file}; rerun with -vv to see raw bytes)", file=sys.stderr)
    log.debug("exit code %d", rc)
    return rc


if __name__ == "__main__":
    sys.exit(main())
