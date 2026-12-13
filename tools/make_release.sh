#!/bin/bash
# Pripravi izdajo za GitHub Releases (samo datoteke, ne objavi nicesar):
#   0. delovno drevo mora biti cisto (vse commitano), razen z --allow-dirty;
#   1. Release build od zacetka (build-release/ se najprej pobrise, da preverimo vsa opozorila
#      prevajalnika) v locenem direktoriju (univerzalni arm64 + x86_64);
#      ffgl/LightPassMixer/build ostane nedotaknjen (njegov bundle uporablja Arena).
#   2. ad-hoc podpis in preverjanje (arhitekture, codesign --verify --deep --strict, razlicica).
#   3. tools/perf_check.sh na tem buildu (LPM_BUILD), razen z --skip-tests.
#   4. dist/<vX.Y.Z>/: zip (bundle, Install.command, blender/*.py, INSTALL.txt, README.md,
#      MANUAL.md), SHA256SUMS in RELEASE_NOTES.md (iz tools/release/<vX.Y.Z>.md).
# Zagon: tools/make_release.sh v4.1.0 [--skip-tests] [--allow-dirty]
# Razlicica mora biti enaka project(... VERSION) v ffgl/LightPassMixer/CMakeLists.txt.
set -Eeuo pipefail
# Vsak nepricakovan neuspeh (tudi v funkcijah, zato -E) izpise isto sporocilo kot die
trap 'echo "MAKE RELEASE: FAIL (line $LINENO: $BASH_COMMAND)" >&2' ERR
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SRC="$ROOT/ffgl/LightPassMixer"
B="$ROOT/build-release"
NAME="Planet6 LightPassMixer"

usage() { echo "usage: tools/make_release.sh <version, e.g. v4.1.0> [--skip-tests] [--allow-dirty]" >&2; exit 2; }
die() { echo "MAKE RELEASE: FAIL ($1)" >&2; exit 1; }

VER_ARG=""
SKIP_TESTS=0
ALLOW_DIRTY=0
for a in "$@"; do
  case "$a" in
    --skip-tests) SKIP_TESTS=1 ;;
    --allow-dirty) ALLOW_DIRTY=1 ;;
    -*) usage ;;
    *) [ -z "$VER_ARG" ] || usage; VER_ARG="$a" ;;
  esac
done
[ -n "$VER_ARG" ] || usage
VER="${VER_ARG#v}"                     # 4.1.0 (ime zipa, Info.plist)
TAG="v$VER"                            # v4.1.0 (oznaka, mapa v dist/)
[[ "$VER" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "version must look like v4.1.0, got '$VER_ARG'"

# Razlicica v CMake in v PluginInfo (major, minor) se mora ujemati z argumentom
CMAKE_VER=$(sed -nE 's/^project\(LightPassMixer VERSION ([0-9.]+) .*/\1/p' "$SRC/CMakeLists.txt")
[ "$CMAKE_VER" = "$VER" ] || die "CMakeLists.txt has VERSION '$CMAKE_VER', not $VER"
PI_MAJOR=$(sed -nE 's/^[[:space:]]*([0-9]+),.*verzija plugina major.*/\1/p' "$SRC/src/LightPassMixer.cpp")
PI_MINOR=$(sed -nE 's/^[[:space:]]*([0-9]+),.*verzija plugina minor.*/\1/p' "$SRC/src/LightPassMixer.cpp")
[ "$PI_MAJOR.$PI_MINOR" = "${VER%.*}" ] || die "PluginInfo version is $PI_MAJOR.$PI_MINOR, not ${VER%.*}"

NOTES="$ROOT/tools/release/$TAG.md"
[ -f "$NOTES" ] || die "missing release notes $NOTES"
[ -f "$ROOT/tools/release/INSTALL.txt" ] || die "missing tools/release/INSTALL.txt"
[ -x "$ROOT/tools/release/Install.command" ] || die "missing or not executable: tools/release/Install.command"
[ -f "$ROOT/ffgl/sdk/source/lib/FFGLSDK.cpp" ] || die "FFGL SDK missing: git submodule update --init ffgl/sdk"
# Izdaja mora ustrezati commitu: tudi nesledene datoteke (ignorirane ne) pomenijo umazano drevo
DIRTY=$(git -C "$ROOT" status --porcelain) || die "git status"
if [ -n "$DIRTY" ]; then
  sed -n 1,20p <<< "$DIRTY" >&2
  [ "$ALLOW_DIRTY" -eq 1 ] || die "working tree is not clean; commit first or pass --allow-dirty"
  echo "warning: --allow-dirty, the release is built from uncommitted changes" >&2
fi

echo "== clean configure + build ($B)"
rm -rf "$B"
cmake -S "$SRC" -B "$B" -DCMAKE_BUILD_TYPE=Release -DCMAKE_OSX_ARCHITECTURES="arm64;x86_64" > /dev/null \
  || die "cmake configure"
# Izhod gradnje beremo prek here-stringa, ne pipe-a: z pipefail bi SIGPIPE (grep -q, head) skril opozorila
BUILD_LOG=$(cmake --build "$B" -j 4 2>&1) || { grep -m 20 -E "error" <<< "$BUILD_LOG" || true; die "build"; }
if grep -q "warning:" <<< "$BUILD_LOG"; then grep -m 10 "warning:" <<< "$BUILD_LOG"; die "compiler warnings"; fi

BUNDLE="$B/$NAME.bundle"
BIN="$BUNDLE/Contents/MacOS/$NAME"
PLIST="$BUNDLE/Contents/Info.plist"

# Preveri podpis, obe arhitekturi in razlicico v Info.plist danega bundla
verify_bundle() {
  local bundle="$1" bin="$1/Contents/MacOS/$NAME" plist="$1/Contents/Info.plist" archs short long
  archs=$(lipo -archs "$bin" 2>&1) || die "lipo $bin: $archs"
  [[ " $archs " == *" arm64 "* && " $archs " == *" x86_64 "* ]] || die "architectures are '$archs', need arm64 and x86_64"
  codesign --verify --deep --strict "$bundle" || die "codesign verify $bundle"
  short=$(/usr/libexec/PlistBuddy -c "Print :CFBundleShortVersionString" "$plist" 2>&1) || die "Info.plist: $short"
  long=$(/usr/libexec/PlistBuddy -c "Print :CFBundleVersion" "$plist" 2>&1) || die "Info.plist: $long"
  [ "$short" = "$VER" ] && [ "$long" = "$VER" ] || die "Info.plist version is $short ($long), not $VER"
  echo "ok: $archs, signature valid, version $short"
}

echo "== sign + verify"
xattr -cr "$BUNDLE" || die "xattr -cr"   # codesign ne dovoli razsirjenih atributov (Finder info, provenance)
codesign --force --sign - "$BUNDLE" || die "codesign"
verify_bundle "$BUNDLE"
# V binarki ne sme biti lokalnih poti (npr. /Users/<ime>/...); najprej v datoteko, ker bi grep -q
# s pipefail lahko ujel SIGPIPE od strings
STR="$B/strings.txt"
strings -a "$BIN" > "$STR" || die "strings"
if grep -n "/Users/" "$STR" > /dev/null; then grep -m 5 -n "/Users/" "$STR" >&2; die "local paths in the binary"; fi

if [ "$SKIP_TESTS" -eq 0 ]; then
  echo "== perf_check on $B"
  LPM_BUILD="$B" "$ROOT/tools/perf_check.sh" || die "perf_check"
  verify_bundle "$BUNDLE"   # testi bundla ne smejo spremeniti (podpis se vedno velja)
else
  echo "== tests skipped (--skip-tests)"
fi

echo "== package"
DIST="$ROOT/dist/$TAG"
PKG="Planet6-LightPassMixer-$VER-macOS"
ZIP="$PKG.zip"
rm -rf "$DIST"
mkdir -p "$DIST"
STAGE=$(mktemp -d "${TMPDIR:-/tmp}/lpm_release.XXXXXX")
trap 'rm -rf "$STAGE"' EXIT
P="$STAGE/$PKG"
mkdir -p "$P/blender"
ditto "$BUNDLE" "$P/$NAME.bundle" || die "copy bundle"
ditto "$ROOT/tools/release/Install.command" "$P/Install.command" || die "copy Install.command"
chmod 755 "$P/Install.command"
cp "$ROOT"/blender/setup_passes.py "$ROOT"/blender/verify_passes.py "$ROOT"/blender/export_pack.py "$P/blender/" \
  || die "copy blender scripts"
cp "$ROOT/tools/release/INSTALL.txt" "$P/INSTALL.txt" || die "copy INSTALL.txt"
# README iz repozitorija; povezava na podroben prirocnik kaze na MANUAL.md v zipu
sed 's#ffgl/LightPassMixer/README.md#MANUAL.md#g' "$ROOT/README.md" > "$P/README.md" || die "copy README.md"
cp "$SRC/README.md" "$P/MANUAL.md" || die "copy MANUAL.md"
xattr -cr "$P" || die "xattr -cr stage"
verify_bundle "$P/$NAME.bundle"
# Brez razsirjenih atributov in resource forkov: zip vsebuje samo datoteke (podpis je v bundlu)
(cd "$STAGE" && ditto -c -k --keepParent --norsrc --noextattr --noacl "$PKG" "$DIST/$ZIP") || die "ditto zip"
# Zip ne sme vsebovati AppleDouble (._*) ali __MACOSX: navaden unzip bi jih pustil v bundlu in
# codesign --verify bi padel. Seznam najprej v datoteko (brez SIGPIPE pri grep).
LIST="$STAGE/zip_list.txt"
unzip -l "$DIST/$ZIP" > "$LIST" || die "unzip -l"
if grep -E '(^|/)\._|__MACOSX' "$LIST" > /dev/null; then grep -m 10 -E '(^|/)\._|__MACOSX' "$LIST" >&2; die "AppleDouble entries in the zip"; fi
grep -q "$PKG/Install.command" "$LIST" || die "Install.command missing in the zip"
cp "$NOTES" "$DIST/RELEASE_NOTES.md" || die "copy release notes"
(cd "$DIST" && shasum -a 256 "$ZIP" > SHA256SUMS) || die "shasum"

echo "== done: $DIST"
ls -l "$DIST"
cat "$DIST/SHA256SUMS"
