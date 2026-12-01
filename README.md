# NEX

**Battery, noise canceling and Bluetooth codec for Sony WH-1000XM4 / XM5 / XM6 on Linux.**

One small window that looks like a system utility — plus a full command-line tool for
diagnosing and speaking Sony's control protocol directly. Standard library only;
the release build is a single binary with no dependencies.

![NEX window](docs/nex-control-center.png)

## Features

- **Battery** with charging state — live updates, tray icon, low-battery alerts.
- **Noise canceling / Ambient sound / Off** — synced both ways: the NC button on the headphones updates the window.
- **Bluetooth codec selection** (SBC / AAC / LDAC / LC3) via PipeWire/PulseAudio — only codecs the detected model actually has are offered. Multipoint blocks LDAC on all three models.
- **Tray icon** (StatusNotifierItem: KDE, XFCE, Cinnamon, LXQt, waybar; GNOME needs the AppIndicator extension).
- **CLI & diagnostics:** `doctor` walks every layer (rfkill → adapter → pairing → control channel → handshake) and prints PASS/WARN/FAIL; `listen`, `raw` and `decode` expose every byte for protocol work.
- Works on any BlueZ system, including **SteamOS Desktop Mode**.

## Quick start

**Release binary** (x86_64 Linux, nothing else to install):

```bash
tar xzf nex-linux-x86_64.tar.gz && cd nex
./install.sh     # → ~/.local/bin/nex + "NEX — Sony headphones" in the app menu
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

| | WH-1000XM4 | WH-1000XM5 | WH-1000XM6 |
|---|---|---|---|
| Control protocol | **V1** | **V2** | **V2** |
| Codecs (this tool) | SBC, AAC, LDAC | SBC, AAC, LDAC | SBC, AAC, LDAC, **LC3** |
| LE Audio / Auracast | — | — | **yes** |
| Battery (Sony claim) | 30 h NC / 38 h | 30 h NC / 40 h | 30 h NC / 40 h |

NEX detects the protocol generation from the model name or the advertised service
UUID and falls back to probing; `--protocol v1|v2` forces it.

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
