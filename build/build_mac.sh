#!/usr/bin/env bash
# Builds "YT Chrono Archive.app" plus a .zip and a .dmg. Must run on macOS (locally on a Mac, or on a GitHub macOS runner).
# Output: dist/YT Chrono Archive.app, dist/YT-Chrono-Archive-macOS-<arch>.zip, dist/YT-Chrono-Archive-macOS-<arch>.dmg
set -euo pipefail
cd "$(dirname "$0")/.."

[ "$(uname -s)" = "Darwin" ] || { echo "This script only works on macOS (PyInstaller cannot cross-compile)."; exit 1; }

ARCH="$(uname -m)"; [ "$ARCH" = "x86_64" ] && ARCH="intel"
APP="dist/YT Chrono Archive.app"
mkdir -p build/work dist

echo "== Installing build dependencies"
python3 -m pip install --upgrade pip
python3 -m pip install -r requirements.txt pyinstaller

echo "== Making the .icns icon"
ICONSET="build/work/app_icon.iconset"
rm -rf "$ICONSET" && mkdir -p "$ICONSET"
for s in 16 32 128 256 512; do
  sips -z $s $s assets/app_icon_master_1024.png --out "$ICONSET/icon_${s}x${s}.png" >/dev/null
  sips -z $((s*2)) $((s*2)) assets/app_icon_master_1024.png --out "$ICONSET/icon_${s}x${s}@2x.png" >/dev/null
done
iconutil -c icns "$ICONSET" -o build/work/app_icon.icns

echo "== Building the app"
rm -rf "$APP"
python3 -m PyInstaller build/yt_chrono_archive_mac.spec --noconfirm --distpath dist --workpath build/work/pyi

echo "== Ad-hoc signing (not notarised: see docs/build-mac.md for the first-launch step)"
codesign --force --deep --sign - "$APP"
codesign --verify --deep --strict "$APP"

echo "== Self-test of the packaged app (offline)"
REPORT="$PWD/build/work/selftest-report.txt"
QT_QPA_PLATFORM=offscreen "$APP/Contents/MacOS/YT Chrono Archive" --selftest "$REPORT"
cat "$REPORT"

echo "== Packaging"
ZIP="dist/YT-Chrono-Archive-macOS-$ARCH.zip"
DMG="dist/YT-Chrono-Archive-macOS-$ARCH.dmg"
rm -f "$ZIP" "$DMG"
ditto -c -k --sequesterRsrc --keepParent "$APP" "$ZIP"
hdiutil create -volname "YT Chrono Archive" -srcfolder "$APP" -ov -format UDZO "$DMG"
echo "Done:"; ls -lh dist
