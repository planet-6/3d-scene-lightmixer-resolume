#!/bin/bash
# Zgradi Release bundle "Planet6 LightPassMixer", ga ad-hoc podpise in namesti v Resolume Extra Effects.
# Arena mora biti po namestitvi ponovno zagnana (plugine bere ob zagonu).
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
B="$ROOT/ffgl/LightPassMixer/build"
NAME="Planet6 LightPassMixer"
DEST="$HOME/Documents/Resolume/Extra Effects"
cmake --build "$B" -j 4 --target LightPassMixer
codesign --force --sign - "$B/$NAME.bundle"
mkdir -p "$DEST"
rm -rf "$DEST/LightPassMixer.bundle"   # stara razlicica pred preimenovanjem
rm -rf "$DEST/$NAME.bundle"
cp -R "$B/$NAME.bundle" "$DEST/"
lipo -info "$DEST/$NAME.bundle/Contents/MacOS/$NAME"
echo "Installed to $DEST/$NAME.bundle"
