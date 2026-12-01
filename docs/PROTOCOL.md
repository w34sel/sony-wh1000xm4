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

## Codec selection is a different layer

The Bluetooth codec (SBC/AAC/LDAC/LC3) is *not* part of the Sony channel — NEX switches
the PipeWire/PulseAudio A2DP profile (`wpctl`/`pactl`) and gates the options by the
detected model (LC3 only on XM6, aptX never on these). LE-Audio/LC3 reporting differs
across BlueZ/PipeWire versions, hence the second belt.
