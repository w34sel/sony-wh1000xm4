# Installation guide

## Requirements

- Linux with BlueZ (any recent distro: Ubuntu 24.04+, Fedora, Arch/CachyOS, SteamOS Desktop Mode).
- The headphones **paired** in your system Bluetooth settings.
- For the window: Tk ships with most distros (`sudo apt install python3-tk` on Debian/Ubuntu,
  `sudo pacman -S tk` on Arch). The release binary bundles Python and Tk, so it runs without them.
- Optional, from source only: `pip install --user jeepney` for the tray icon
  (`python-jeepney` on Arch). Everything else is standard library.

## Release binary

```bash
tar xzf nex-linux-x86_64.tar.gz && cd nex
./install.sh
```

This copies the binary to `~/.local/bin/nex`, keeps a `sonyctl` symlink for scripts from
older versions, and adds **NEX — Sony headphones** to the app menu. The first start takes
a second or two while the bundled files unpack.

## From source

```bash
python3 sonyctl.py doctor      # walks every layer: PASS / WARN / FAIL
python3 sonyctl_gui.py         # the window (real headphones, press Connect)
python3 sonyctl_gui.py --demo  # simulated headphones, no hardware needed
```

Keep `sonyctl.py` and `sonyctl_gui.py` in the same folder.

## Building the binary

```bash
./build.sh    # creates dist/nex (installs PyInstaller into a local .venv)
./install.sh
```

## After install

```bash
nex                # opens the window
nex gui --connect  # window that connects automatically
nex battery        # CLI commands work the same either way
```

`~/.local/bin` must be on your PATH (it is on most desktops; check with
`echo $PATH`). Otherwise call `~/.local/bin/nex` directly.

## Steam Deck

Desktop Mode → install as above; the tray works on the built-in KDE panel.
To launch from Game Mode, add the app to Steam as a non-Steam game pointing at
`~/.local/bin/nex gui --connect`.
