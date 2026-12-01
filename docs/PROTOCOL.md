# Protocol notes

Sony headphones expose a serial "control channel" on an RFCOMM channel. NEX speaks the
framing (length-prefixed frames with sequence + checksum, type `0x10` = status,
`0x11` = reply, `0x12` = event, `0x01/0x08` = init/ACK) and the commands known from
community reverse-engineering (Gadgetbridge, SonyHeadphonesClient, sony-ult-ctl).

## Generations

| | V1 | V2 |
|---|---|---|
| Models | WH-1000XM4 | WH-1000XM5, WH-1000XM6 |
| Serial service UUID | `f000bb12…` | `f001bb12…` |
| Framing | identical | identical |
| Battery / ambient commands | e.g. battery via `0x10` query set | battery `22 00` / `23 …`; ambient types `0x17`/`0x19` |
| Wind noise reduction | ANC mode (`anc wind`) | separate setting — `anc wind` is refused |

NEX picks the generation from the model name or advertised service UUID, falls back to
probing, and `--protocol v1|v2` forces it. The XM6 prefers inquiry type `0x19`.

## Confidence

Framing, V1 commands and the init/ACK flow are battle-tested. **V2 command layouts are
not all confirmed against real hardware** — battery on V2 and the ambient-sound types
come from community XM5-era work and are the most likely to need a tweak on the XM6.
`listen` (print everything the headphones send) and `raw` (send any payload) exist for
that: run them with `-vv`, and open an issue with the log if a command is ignored.

## Family coverage

The same protocol family spans the whole 1000X line: V1 on MDR-1000X/XM2/XM3/WF-1000XM3,
V2 on XM5/XM6 and WF-1000XM4/XM5/XM6 (community matrix: Gadgetbridge, mos9527's
SonyHeadphonesClient fork, sony-device-center). Two known rough edges: the original
**MDR-1000X** exposes the V1 service but reports call it flaky (expect probing), and
**earbuds report left/right/case as separate batteries** — NEX currently surfaces a
single level; `-vv` logs of the real replies are welcome to implement per-bud display.

## Codec selection is a different layer

The Bluetooth codec (SBC/AAC/LDAC/LC3) is *not* part of the Sony channel — NEX switches
the PipeWire/PulseAudio A2DP profile (`wpctl`/`pactl`) and gates the options by the
detected model (LC3 only on XM6, aptX never on these). LE-Audio/LC3 reporting differs
across BlueZ/PipeWire versions, hence the second belt.

## Speak-to-chat (verified on WH-1000XM4, firmware 3.0.1)

`F8 05 01 <0|1>` sets it and the headset confirms with `F9 05 01 <state>` (an `F9 05 02 00`
companion frame may arrive first; ignore it). The same `F9 05 01 <state>` is pushed unprompted when
the state changes on the headset itself (two-finger touch-and-hold on the right earcup). The plain
read request `F8 05` is **not answered** on the XM4, so the state can only be learned from
notifications; the GUI shows "state unknown until toggled" until the first one arrives.
`F5 05 00 xx` frames also appear around mode changes and are not decoded yet.
