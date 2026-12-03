# NEX XM Control Center

**Battery, noise canceling and Bluetooth codec for Sony WH-1000XM4 / XM5 / XM6 on Linux.**

One small window that looks like a system utility — plus a full command-line tool for
diagnosing and speaking Sony's control protocol directly. Standard library only;
the release build is a single binary with no dependencies.

![NEX window](docs/nex-control-center.png)

## Tested on

**CachyOS (KDE Plasma) with a Sony WH-1000XM4** (firmware 3.0.1) — real-hardware testing,
and much of the protocol knowledge in here comes from those captures.

Other Linux distros and 1000X models use the same protocol generations, but they have not
all been proven on real hardware yet — **your test report is what makes this tool better**.
Try it on your headphones, and if something misbehaves (or works!), please open an
[issue](https://github.com/w34sel/sony-wh1000xm4/issues) — logs from `nex -vv …` help a lot.
Pull requests are very welcome too; see [CONTRIBUTING.md](CONTRIBUTING.md)
and [docs/PROTOCOL.md](docs/PROTOCOL.md) for how the frames work.

## Features

- **Battery** with charging state — live updates, tray icon, low-battery alerts.
- **Noise canceling / Ambient sound / Off** — synced both ways: the NC button on the headphones updates the window.
- **Bluetooth codec selection** (SBC / AAC / LDAC / LC3 / aptX) via PipeWire/PulseAudio — only codecs the detected model actually has are offered (see model table). Multipoint blocks LDAC.
- **Tray icon** (StatusNotifierItem: KDE, XFCE, Cinnamon, LXQt, waybar; GNOME needs the AppIndicator extension). The menu shows a battery bar and the current mode, plus mode switching and connect/disconnect.
- **Live updates:** the window follows what happens outside of it — system volume and mute, codec/profile switches, headphones connecting or disconnecting, adapter power, battery changes and the speak-to-chat gesture — without pressing Refresh (event-driven via `pactl subscribe` and BlueZ's D-Bus signals; switchable in Settings).
- **CLI & diagnostics:** `doctor` walks every layer (rfkill → adapter → pairing → control channel → handshake) and prints PASS/WARN/FAIL; `listen`, `raw` and `decode` expose every byte for protocol work.
- Works on any BlueZ system, including **SteamOS Desktop Mode**.

## Quick start

**Release binary** (x86_64 Linux, nothing else to install):

```bash
tar xzf nex-linux-x86_64.tar.gz && cd nex
./install.sh     # → ~/.local/bin/nex + "NEX XM Control Center" in the app menu
nex              # opens the window
```

**Try it without headphones:** `nex gui --demo` (or `--demo wh-1000xm5` for the V2 protocol).

**From source:** pair the headphones once (system Bluetooth settings), then
`python3 sonyctl.py doctor` — it tells you exactly what is missing.
Details in [INSTALL.md](INSTALL.md).

> **Tip:** close the Sony Headphones Connect app on your phone while testing — it can hold the control channel.

## Command line

| Command | What it does |
|---|---|
| `nex doctor [--quick]` | Step-by-step diagnosis (first FAIL = where to look) |
| `nex devices` / `models` | Paired devices / known models with protocol + codecs |
| `nex battery [--follow]` | Battery level and charging state (or log to CSV) |
| `nex anc nc\|ambient\|off` | Change mode (`ambient --level 15 --voice`) |
| `nex codec [--set LDAC]` | Show/switch the Bluetooth audio codec |
| `nex status` / `firmware` | Current mode / firmware version |
| `nex listen` / `raw "10 00"` / `decode "…"` | Watch or send raw frames |
| `nex logs [-n 150]` | Show the debug log |
| `nex stc [status\|on\|off]` | Read or toggle speak-to-chat |
| `nex volume [0-130]` | Show/set the headphones output volume (PipeWire/PulseAudio) |
| `nex bluetooth [status\|on\|off\|scan\|pair <MAC>\|unpair\|connect\|disconnect]` | Manage the Bluetooth adapter, pairing and the audio link |
| `nex selftest` | Offline tests of the protocol code |

Global options: `--mac`, `--channel`, `--protocol auto|v1|v2`, `--timeout`, `-v`/`-vv`, `--no-log-file`.

## The window

Ultra Minimal design (anthracite, flat, one accent): battery up top, one segmented sound
control, codec dropdown, everything else behind *Details*. Log tab with raw-byte view,
Raw command tab, settings tab (tray, autostart, auto-reconnect, alerts).

Run `python3 sonyctl_gui.py` from source, or `nex gui`. Tray: left-click toggles the
window, middle-click cycles modes, scroll changes the ambient level. Full description:
[docs/USAGE.md](docs/USAGE.md).

## Supported models

| Model | Protocol | Codecs (this tool offers) | Status |
|---|---|---|---|
| WH-1000XM6 | V2 | SBC AAC LDAC LC3 | V2 layouts partially community-verified |
| WH-1000XM5 | V2 | SBC AAC LDAC | 〃 |
| WH-1000XM4 | V1 | SBC AAC LDAC | battle-tested (the project's origin) |
| WH-1000XM3 | V1 | SBC AAC aptX aptX HD LDAC | community-verified via SonyHeadphonesClient/Gadgetbridge; not yet run through NEX |
| WH-1000XM2 | V1 | SBC AAC aptX aptX HD LDAC | Gadgetbridge-supported; untested here |
| MDR-1000X (first gen) | V1 | SBC AAC aptX LDAC | control service reported flaky on this model — expect probing |
| WF-1000XM6 / WF-1000XM5 | V2 | SBC AAC LDAC LC3 | earbuds: per-bud battery experimental |
| WF-1000XM4 | V2 | SBC AAC LDAC | earbuds: per-bud battery experimental |
| WF-1000XM3 | V1 | SBC AAC | no LDAC on this model (Sony spec sheet) |
| ULT WEAR / WH-CH720N | V2 | SBC AAC | best-effort |

NEX detects the protocol generation from the model name or the advertised service
UUID and falls back to probing; `--protocol v1|v2` forces it. Earbuds report
left/right/case separately — NEX shows a single level for now; if it looks off,
a `-vv` log in an issue helps.

## Development

```bash
./build.sh        # → dist/nex (PyInstaller, Python+Tk bundled)
./install.sh      # → ~/.local/bin/nex (+ symlink 'sonyctl' for upgraders)
python3 sonyctl.py selftest
```

| File | Purpose |
|---|---|
| `sonyctl.py` | Protocol, Bluetooth link, diagnostics, CLI |
| `sonyctl_gui.py` | The Tk window (background-thread link) |
| `sonyctl_tray.py` | Tray icon + notifications over D-Bus |
| `sonyctl_main.py` | Binary entry point (no args / `gui` → window, else CLI) |
| `docs/` | Usage guide, protocol notes, previews |

## Protocol status

Framing and commands follow community reverse-engineering (Gadgetbridge,
SonyHeadphonesClient, sony-ult-ctl). Framing is identical on V1 and V2; command bytes
differ. **V2 (XM5/XM6) layouts are not all confirmed on real hardware yet** — if a
command is ignored, run `nex -vv <command>` and open an issue with the log;
`listen` and `raw` are there to nail the bytes. Details: [docs/PROTOCOL.md](docs/PROTOCOL.md).

## Community

[Contributing](CONTRIBUTING.md) · [Code of Conduct](CODE_OF_CONDUCT.md) · [Security policy](SECURITY.md) ·
Releases are built by GitHub Actions on every `v*` tag.

## License

MIT — see [LICENSE](LICENSE). Not affiliated with Sony; Sony, WH-1000XM4/5/6 are trademarks of Sony Group Corporation.
