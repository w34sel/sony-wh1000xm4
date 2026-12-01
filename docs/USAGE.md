# Using the window and the tray

## Design

The window follows an **Ultra Minimal** design (dark anthracite `#171717`, flat surfaces,
white text, one near-white accent): big battery number, one segmented mode control,
everything advanced behind **Details**. It should look like a system utility, not a
third-party app. Color mockup: [nex-control-center.png](nex-control-center.png)
(source: [nex-preview.html](nex-preview.html)).

## Cards

- **Battery** — bar (green/amber/red) with charging state; updates by itself when the
  headphones report a change.
- **Sound** — Noise canceling / Ambient sound / Off. The ambient level slider and
  "Focus on voice" are active in Ambient mode. Pressing the NC button on the headphones
  updates the window too.
- **Bluetooth audio** — the codec the system negotiated (SBC / AAC / LDAC / LC3), switch
  it from the dropdown (same lever as `nex codec --set LDAC`). Only codecs the detected
  model has are offered; multipoint blocks LDAC.
- **Details** — MAC, control channel, protocol generation, model, firmware. Click to copy.
- **Log tab** — live log; *Detail* toggles normal vs. raw-byte view; Clear / Copy / Open log.
- **Raw command tab** — send any payload, see the decoded reply.
- MAC and channel fields: leave blank to auto-detect.

## Settings tab

Saved in `~/.config/sonyctl/settings.json`: tray icon, close-to-tray, start minimized,
start on login, connect on start, auto-reconnect, low-battery / fully-charged /
connection alerts, battery check interval.

## Tray icon

Headphones icon with a small battery bar (green → amber → red); hover shows battery and mode.

- **Left-click:** show/hide the window
- **Middle-click:** cycle mode (NC → ambient → off)
- **Scroll:** ambient sound level
- **Right-click:** status, mode, connect/disconnect, show/hide, quit

Uses StatusNotifierItem/DBusMenu, so it works on KDE Plasma (incl. SteamOS Desktop Mode),
XFCE, Cinnamon, LXQt and waybar. On GNOME install the *AppIndicator and KStatusNotifierItem
Support* extension. Without a tray the window simply works as before.

## Autostart & auto-reconnect

"Start on login" writes `~/.config/autostart/nex.desktop` (starts minimized to the tray).
With "Connect on start" + "Auto-reconnect" the app waits until the headphones connect to
this computer, attaches, and re-attaches after drops. It never opens the control link
while the headphones aren't connected here, so it won't pull them off your phone.

## Logging & debugging

- Console is quiet by default; `-v` shows decoded protocol steps, `-vv` every raw byte.
- Full-detail log file: `~/.local/state/sonyctl/sonyctl.log` (rotates at 1 MB, keeps 3).
  Every command against `bluetoothctl`/`rfkill`, connect timing, every frame (hex +
  decoded), ACKs, checksum errors, reply latency, link statistics.
- Errors carry plain-language hints ("wrong channel, or the phone app holds the connection").
- Exit codes: 0 ok, 1 error, 2 timeout, 3 environment problem.
- Detected channel is cached in `~/.local/state/sonyctl/channels.json` — delete to force re-detection.

When something doesn't work:

```bash
nex -vv battery     # watch the bytes live
nex logs -n 150     # or read the log afterwards
```

Attach that output to an issue — it shows exactly what was sent and received.

## Bluetooth tab

*Scan* lists nearby devices live (unnamed BLE beacons are hidden and counted). Click a row to make it
the target; *Pair* pairs, trusts and connects it in one go, *Connect audio* / *Disconnect audio*
(re)connects the device and checks the result, and *Unpair* asks first, ends the NEX control link,
removes the pairing keys and forgets the saved channel. Slow jobs run in their own thread, so battery
reports and button events keep flowing while a scan or pairing is running.
