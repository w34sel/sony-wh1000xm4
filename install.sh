#!/bin/sh
# Installs the nex binary for the current user and adds it to the app menu.
#   ./install.sh                  install
#   ./install.sh --uninstall      remove program, menu entry and autostart (settings kept)
#   ./install.sh --uninstall --purge   ... and also delete settings, saved channels and logs
set -e
here="$(cd "$(dirname "$0")" && pwd)"
bin_dir="$HOME/.local/bin"
app_dir="$HOME/.local/share/applications"
xdg_config="${XDG_CONFIG_HOME:-$HOME/.config}"
xdg_state="${XDG_STATE_HOME:-$HOME/.local/state}"

uninstall=0 purge=0
for a in "$@"; do
  case "$a" in
    --uninstall) uninstall=1 ;;
    --purge) purge=1 ;;
    -h|--help) echo "Usage: install.sh [--uninstall] [--purge]"; exit 0 ;;
    *) echo "Unknown option: $a" >&2; echo "Usage: install.sh [--uninstall] [--purge]" >&2; exit 2 ;;
  esac
done

if [ "$uninstall" = 1 ]; then
  command -v pkill >/dev/null 2>&1 && pkill -x nex 2>/dev/null || true   # stop running window/tray first
  rm -f "$bin_dir/nex" "$bin_dir/sonyctl" "$app_dir/nex.desktop" \
        "$xdg_config/autostart/sonyctl.desktop" "$xdg_config/autostart/nex.desktop"
  command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$app_dir" 2>/dev/null || true
  echo "Uninstalled: nex, the 'sonyctl' symlink, the app menu entry and autostart."
  if [ "$purge" = 1 ]; then
    rm -rf "$xdg_config/sonyctl" "$xdg_state/sonyctl"
    echo "Purged: settings, saved channels and logs."
  else
    echo "Kept (remove with --purge): $xdg_config/sonyctl  $xdg_state/sonyctl"
  fi
  exit 0
fi

mkdir -p "$bin_dir" "$app_dir"
# Works from the release archive (binary next to this script) or a repo checkout (dist/nex).
if [ -x "$here/nex" ] && [ ! -d "$here/nex" ]; then src="$here/nex"
elif [ -x "$here/dist/nex" ]; then src="$here/dist/nex"
else echo "No nex binary found. Build it first with ./build.sh" >&2; exit 1; fi
install -m 755 "$src" "$bin_dir/nex"
ln -sf nex "$bin_dir/sonyctl"   # old name keeps working for upgraders

cat > "$app_dir/nex.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=NEX XM Control Center
Comment=Battery, noise canceling and codec for Sony WH-1000XM4/XM5/XM6
Exec=$bin_dir/nex gui --connect
Icon=audio-headphones
Terminal=false
Categories=AudioVideo;Audio;Settings;
EOF

command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$app_dir" 2>/dev/null || true

echo "Installed: $bin_dir/nex"
echo "App menu:  NEX XM Control Center"
case ":$PATH:" in
  *":$bin_dir:"*) echo "Run 'nex' for the window or 'nex battery' etc. in a terminal." ;;
  *) echo "Note: $bin_dir is not on your PATH; run it as $bin_dir/nex or add that folder to PATH." ;;
esac
echo "Uninstall later with: ./install.sh --uninstall"
