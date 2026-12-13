#!/bin/bash
# Naredi testni paket templja za tools/perf_check.sh z uporabniskimi skriptami iz blender/:
# zgradi sceno (build_temple.py), pripravi passe, renderira frame 1, preveri in izvozi.
# Zagon: tools/test_scene/make_test_pack.sh [MAPA] [--res SxV] [--samples N]
#   MAPA privzeto renders/passes (prepise temple.blend, lightpasses_0001.exr, scene.json, temple.lpack).
#   perf_check.sh pricakuje privzeto 1280x720; --res 160x90 --samples 4 je hiter test celotne poti.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
BLENDER=${BLENDER:-/Applications/Blender.app/Contents/MacOS/Blender}
OUT="$ROOT/renders/passes"
if [ $# -gt 0 ] && [ "${1#--}" = "$1" ]; then OUT="$1"; shift; fi
mkdir -p "$OUT"
OUT="$(cd "$OUT" && pwd)"
BLEND="$OUT/temple.blend"
run() { "$BLENDER" -b --python-exit-code 1 "$@"; }

G="$ROOT/tools/test_scene/temple.groups.json"
# Brez uporabniskih nastavitev in dodatkov; samo render rabi Preferences (Metal naprava)
run --factory-startup --python "$ROOT/tools/test_scene/build_temple.py" -- --blend "$BLEND" "$@"
run --factory-startup "$BLEND" --python "$ROOT/blender/setup_passes.py" -- --out // --groups "$G"
run "$BLEND" -f 1
run --factory-startup "$BLEND" --python "$ROOT/blender/verify_passes.py" -- --frame 1 --groups "$G"
run --factory-startup "$BLEND" --python "$ROOT/blender/export_pack.py"
echo "TEST PACK: $OUT/temple.lpack"
