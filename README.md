# sonyctl — Sony WH-1000XM4 / XM5 / XM6 control & debugging for Linux / SteamOS

A single Python file, standard library only. Runs on a stock Steam Deck (Desktop Mode → Konsole) or any Linux PC with BlueZ.

## Supported models

| | WH-1000XM4 | WH-1000XM5 | WH-1000XM6 |
|---|---|---|---|
| Serial control protocol | **V1** (`f000bb12…`, UUID-probed) | **V2** (`f001bb12…`, XM5/XM6-era service) | **V2** (prefers inquiry type `0x19`) |
| Bluetooth | 5.0 | 5.2 | 5.3 |
| Audio codecs | SBC, AAC, LDAC | SBC, AAC, LDAC | SBC, AAC, LDAC, **LC3** |
| LE Audio / Auracast | no | no | **yes** (profiles CSIP/VCP/PBP/TMAP/GMAP/MCP) |
| Battery (Sony claim) | 30 h NC on / 38 h off | 30 h NC on / 40 h off | 30 h NC on / 40 h off (26 h on LDAC) |
| Quick charge | 10 min → 5 h | 3 min → 3 h (USB-PD) | 3 min → 3 h (1 h std adapter; 3 h needs 9 V/2.3 A PD) |
| Multipoint | yes (blocks LDAC) | yes (blocks LDAC) | yes (blocks LDAC) |

What this means for the tool: everything (battery, noise-canceling modes, firmware,
raw frames) works over both protocol generations; sonyctl detects the generation from
the model name or advertised service UUID and falls back by probing if needed
(`--protocol v1|v2` forces it). Battery and ambient-sound control use different command
bytes on V2; the layouts come from community reverse-engineering and the XM6 replies
have not been confirmed against real hardware yet — `listen` and `raw` are there for that.

Wind noise reduction is a V1-only ANC mode (on the XM5/XM6-era generation it is a
separate setting and `anc wind` is refused).

## Setup

1. Pair the headphones normally (Steam Deck: Settings → Bluetooth).
2. Copy `sonyctl.py` to your home folder, e.g. `~/sonyctl/sonyctl.py`.
3. Run the checks:

```bash
python3 ~/sonyctl/sonyctl.py doctor
```

`doctor` walks through every layer and prints PASS / WARN / FAIL for each:
Python Bluetooth support → rfkill → adapter powered → headphones paired/connected →
Sony service advertised → control channel found → live connect → protocol handshake.
The first FAIL is where to look.

**Tip:** close the Sony Headphones Connect app on your phone (or turn the phone's Bluetooth off) while testing. It can hold the control channel.

## Standalone binary

`sonyctl` is a single executable for x86_64 Linux. Python and Tk are bundled inside it, so nothing else needs to be installed. It works on CachyOS/Arch, Ubuntu 24.04+, and SteamOS in Desktop Mode.

```bash
tar xzf sonyctl-linux-x86_64.tar.gz && cd sonyctl
./install.sh            # copies it to ~/.local/bin and adds "Sony XM4 Control" to the app menu
```

```bash
sonyctl                 # opens the window
sonyctl gui --demo      # window with simulated headphones
sonyctl battery         # any command-line command works the same as python3 sonyctl.py ...
```

The first start takes a second or two while the bundled files unpack.

### Building it yourself

```bash
./build.sh        # creates dist/sonyctl (needs Python with Tk; installs PyInstaller into a local venv)
./install.sh      # installs dist/sonyctl
```

## Repository layout

| File | Purpose |
|---|---|
| `sonyctl.py` | Protocol, Bluetooth link, diagnostics and the command-line tool |
| `sonyctl_gui.py` | The Tk window, settings, autostart, auto-reconnect (link runs on a background thread) |
| `sonyctl_tray.py` | Tray icon + menu (StatusNotifierItem/DBusMenu) and desktop notifications over D-Bus |
| `sonyctl_main.py` | Entry point for the binary: no args / `gui` → window, otherwise CLI |
| `build.sh` | Builds the single-file binary with PyInstaller |
| `install.sh` | Installs the binary to `~/.local/bin` and adds an app-menu entry |

Run `python3 sonyctl.py selftest` after changing protocol code.

## The window (GUI)

The window follows an **Ultra Minimal** design (dark anthracite `#171717`, flat surfaces,
white text, one near-white accent): big battery number, one segmented mode control, everything
advanced hidden behind **Details**. It is meant to look like a system utility, not a third-party app.
Color preview: [docs/nex-preview.png](docs/nex-preview.png).

Keep `sonyctl_gui.py` in the same folder as `sonyctl.py`, then:

```bash
python3 sonyctl_gui.py              # real headphones (press Connect)
python3 sonyctl_gui.py --demo       # simulated WH-1000XM4, to try the window first
python3 sonyctl_gui.py --demo wh-1000xm5   # simulate the V2 protocol instead
python3 sonyctl_gui.py --connect    # connect automatically on start
```

- **Battery** bar (green/amber/red) with charging state. It updates by itself when the headphones report a change.
- **Sound control:** Noise canceling / Ambient sound / Off. The ambient level slider and "Focus on voice" are active in Ambient mode. Pressing the NC button on the headphones updates the window too.
- **Bluetooth audio codec:** a dropdown shows the codec the system negotiated (SBC / AAC / LDAC / LC3 / aptX) and switching it picks the matching PipeWire/PulseAudio A2DP profile — the same lever as `sonyctl codec --set LDAC`. Only codecs the *detected model* actually has are offered (XM6-only LC3 stays hidden on an XM5). Note: multipoint blocks LDAC.
- **Log tab:** live log, with *Detail* switching between normal and raw-byte view, plus Clear / Copy (to paste to me) / Open log (opens the log folder).
- **Raw command tab:** send any payload and see the decoded reply.
- MAC and channel fields: leave blank to auto-detect.
- **Settings tab** (saved in `~/.config/sonyctl/settings.json`): tray icon, close to tray, start minimized, start on login, connect on start, auto-reconnect, low-battery / fully-charged / connection alerts, battery check interval.

### Tray icon

A headphones icon with a small battery bar (green → amber → red) appears in your panel. Hover it for battery and mode.

- **Left-click:** show or hide the window
- **Middle-click:** switch mode (noise canceling → ambient → off)
- **Scroll:** change the ambient sound level
- **Right-click menu:** status, mode, connect/disconnect, show/hide, quit

It uses the standard Linux tray protocol (StatusNotifierItem), so it works on KDE Plasma (and SteamOS Desktop Mode), XFCE, Cinnamon, LXQt and waybar. On GNOME, install the *AppIndicator and KStatusNotifierItem Support* extension. The binary includes everything it needs. When running from source, install `jeepney` (`sudo pacman -S python-jeepney` or `pip install --user jeepney`). Without a tray, the window simply works as before.

### Start on login and auto-reconnect

"Start on login" adds `~/.config/autostart/sonyctl.desktop`, which starts the app minimized to the tray. With "Connect on start" and "Auto-reconnect" turned on, the app waits until your headphones connect to the computer, then attaches to them, and does the same again after they disconnect. It never opens the control link while the headphones aren't connected to this PC, so it won't pull them away from your phone.

The window needs Tk. If it says Tk is missing: on Debian/Ubuntu run `sudo apt install python3-tk`. On Arch run `sudo pacman -S tk`. On SteamOS the system folder is read-only by default, so if Tk isn't already there, use the command-line tool or ask me for a browser-based version.

**On Steam Deck in Game Mode:** in Desktop Mode, right-click the file → *Add to Steam*. Then in its Steam properties set the target to `python3` and the launch options to the full path of `sonyctl_gui.py`. Or use the MagicPods-style Decky route later.

## Commands

| Command | What it does |
|---|---|
| `doctor [--quick]` | Step-by-step diagnosis (`--quick` skips the live connection) |
| `devices` | List paired devices, flag those with the Sony service |
| `models` | Known models with protocol generation, Bluetooth version and codecs |
| `codec` | Show the active Bluetooth audio codec (SBC/AAC/LDAC/LC3/aptX) and switch it with `--set` |
| `find-channel` | Locate and cache the Sony RFCOMM control channel |
| `battery` | Battery level and charging state |
| `status` | Current noise canceling / ambient mode |
| `anc nc` / `anc ambient --level 15 --voice` / `anc off` | Change mode |
| `firmware` | Firmware version |
| `listen [--seconds N]` | Print everything the headphones send (press buttons, change modes, watch) |
| `raw "10 00" --expect 0x11` | Send any payload, for experiments |
| `decode "<hex>"` | Decode hex copied from a log, offline |
| `logs [-n 100]` | Show the end of the debug log |
| `selftest` | Offline tests of the protocol code |

Global options: `--mac AA:BB:..`, `--channel N`, `--protocol auto|v1|v2`, `--timeout S`, `--no-init`, `-v`, `-vv`, `--log-file PATH`, `--no-log-file`.

## Logging and debugging

- **Console:** quiet by default. `-v` shows protocol steps (TX/RX decoded), `-vv` shows every raw byte.
- **Log file:** always written at full detail to `~/.local/state/sonyctl/sonyctl.log` (rotates at 1 MB, keeps 3 old files). Each run starts with a header line (version, Python, OS, arguments).
- **What gets logged:** every command run against `bluetoothctl`/`sdptool` and its output, connect timing, every frame sent and received (raw hex + type, sequence, checksum, decoded meaning), ACKs, stray bytes, checksum errors, reply latency, and link statistics on close.
- **Errors** come with a plain-language hint (e.g. "refused on this channel: wrong channel, or the phone app holds the connection").
- **Exit codes:** 0 ok, 1 error, 2 timeout (headphones didn't answer), 3 environment problem.
- The detected control channel is cached in `~/.local/state/sonyctl/channels.json`. Delete it to force re-detection.

### When something doesn't work

```bash
python3 sonyctl.py -vv battery        # watch the bytes live
python3 sonyctl.py logs -n 150        # or read the log afterwards
```

Send me the log output. It shows exactly what was sent and what came back, which is what I need to fix the protocol bytes.

## Status of the protocol

Framing and the init/battery/mode commands follow community reverse-engineering of Sony's protocol (Gadgetbridge, SonyHeadphonesClient, sony-ult-ctl). Framing is identical on both protocol generations; the command bytes differ (see the model table above). The code is tested offline (`selftest`), but **V2 (XM5/XM6) command layouts have not all been confirmed against real hardware yet** — battery `22 00`/`23 …` and the ambient-sound types `0x17`/`0x19` come from community work on the XM5-era service and are the most likely to need a fix on the XM6. `listen` and `raw` exist for exactly that; please open an issue with the `-vv` log if a command is ignored. `anc wind` is V1-only and may not be supported on the XM4.

## Getting a release binary

Releases are published by GitHub Actions — push a version tag (`git tag v0.1.0 && git push origin v0.1.0`) and a
standalone `sonyctl-linux-x86_64.tar.gz` is built on a clean Ubuntu runner and attached to the release.
Grab the latest from [Releases](../../releases).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for setup, how to run the self-test, and what a good PR looks like.
Short version: run `python3 sonyctl.py selftest` before opening anything.

## Reporting a security issue

See [SECURITY.md](SECURITY.md). Prefer a private Security Advisory over a public issue for unpatched findings.

## Community

- [Code of Conduct](CODE_OF_CONDUCT.md)
- [Security policy](SECURITY.md)
- [Contributing guide](CONTRIBUTING.md)

## License

MIT — see [LICENSE](LICENSE).
