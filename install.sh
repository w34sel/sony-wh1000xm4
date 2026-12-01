#!/bin/sh
# Installs the nex binary for the current user and adds it to the app menu.
set -e
here="$(cd "$(dirname "$0")" && pwd)"
bin_dir="$HOME/.local/bin"
app_dir="$HOME/.local/share/applications"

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
