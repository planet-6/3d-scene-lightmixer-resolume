#!/bin/bash
# Staticni paket .lpack iz .blend z enim ukazom: priprava passov, render ene slicice (po blender/render/render_loop.sh:
# ena slicica na proces, samo GPU, varovalo pomnilnika), skupine luci (slika ostevilcenih luci in vprasanje),
# kontrola in izvoz. Vmes vprasa samo za skupine luci (ali jih vzame iz --groups).
#
# Zagon: tools/make_pack.sh SCENE.blend [--frame N] [--groups "Walls: 1-4 8-5; Ceiling: 9 10"] [--limit-mb MB]
#   --frame   slicica za render (privzeto trenutna slicica scene)
#   --groups  skupine brez vprasanja (stevilke s slike luci, vrstni red = chase); brez tega vprasa v terminalu
#   BLENDER (okolje) = pot do Blenderja (privzeto /Applications/Blender.app/Contents/MacOS/Blender)
# Izhod: <mapa passov>/<ime .blend>.lpack (mapa iz setup_passes.py, privzeto //lightpass/ ob .blend).
# setup_passes.py shrani .blend (doda light groups v view layer in vozlisca LPM_* v kompozitor).
# Vmesne datoteke in dnevniki: nova zacasna mapa (izpise jo na koncu).
set -u
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
B="${BLENDER:-/Applications/Blender.app/Contents/MacOS/Blender}"
die() { echo "make_pack: $*" >&2; exit 1; }
[ $# -ge 1 ] || die "usage: tools/make_pack.sh SCENE.blend [--frame N] [--groups \"Name: 1-4; ...\"] [--limit-mb MB]"
[ -f "$1" ] || die "no such file: $1"
BLEND="$(cd "$(dirname "$1")" && pwd)/$(basename "$1")"; shift
[ -x "$B" ] || die "Blender not found: $B (set BLENDER)"
FRAME=""; GROUP_SPEC=""; HAVE_GROUPS=0; LIMIT=6144
while [ $# -gt 0 ]; do
    case "$1" in
        --frame|--groups|--limit-mb) [ $# -ge 2 ] || die "$1 needs a value" ;;
    esac
    case "$1" in
        --frame) FRAME="$2"; shift 2 ;;
        --groups) GROUP_SPEC="$2"; HAVE_GROUPS=1; shift 2 ;;
        --limit-mb) LIMIT="$2"; shift 2 ;;
        *) die "unknown argument: $1" ;;
    esac
done
case "$FRAME$LIMIT" in *[!0-9]*) die "--frame and --limit-mb must be whole numbers" ;; esac
WORK="$(mktemp -d "${TMPDIR:-/tmp}/lpm_pack.XXXXXX")"
STEM="$(basename "$BLEND" .blend)"
t0=$(date +%s)

step() { echo; echo "== $*"; }
blend_py() { "$B" -b --python-exit-code 1 "$BLEND" --python "$@"; }

step "1/5 pass setup (setup_passes.py, saves the .blend)"
blend_py "$ROOT/blender/setup_passes.py" > "$WORK/setup.log" 2>&1 || { tail -20 "$WORK/setup.log"; die "setup_passes.py failed (log $WORK/setup.log)"; }
grep -E '^LPM' "$WORK/setup.log" | tail -5
INFO=$("$B" -b "$BLEND" --python-expr 'import bpy; s=bpy.context.scene; n=s.compositing_node_group.nodes["LPM_EXR"]; print("INFO", bpy.path.abspath(n.directory), s.frame_current, sep="|")' 2>/dev/null | sed -n 's/^INFO|//p')
DIR="${INFO%%|*}"; DIR="${DIR%/}"; CUR="${INFO##*|}"
[ -n "$DIR" ] || die "cannot find the pass folder (node LPM_EXR)"
FRAME="${FRAME:-$CUR}"
mkdir -p "$DIR"
FREE_MB=$(df -m "$DIR" | awk 'NR==2 {print $4}')
[ "$FREE_MB" -gt 2048 ] || die "only $FREE_MB MB free on the disk (need at least 2 GB)"

step "2/5 render frame $FRAME (GPU only, memory guard $LIMIT MB)"
LPM_WORK="$WORK/render" "$ROOT/blender/render/render_loop.sh" "$BLEND" "$DIR" "$FRAME" "$FRAME" "$LIMIT" || die "render failed (logs $WORK/render/logs)"

step "3/5 light groups (group_lights.py)"
if [ $HAVE_GROUPS = 1 ]; then
    blend_py "$ROOT/blender/group_lights.py" -- --frame "$FRAME" --set "$GROUP_SPEC" || die "light groups are not valid"
else
    blend_py "$ROOT/blender/group_lights.py" -- --frame "$FRAME" || die "light groups were not saved"
fi

step "4/5 verification (verify_passes.py)"
blend_py "$ROOT/blender/verify_passes.py" -- --frame "$FRAME" > "$WORK/verify.log" 2>&1 || { grep -E '^LPM|^VERIFY' "$WORK/verify.log"; die "verification failed (log $WORK/verify.log)"; }
grep -E '^LPM|^VERIFY' "$WORK/verify.log"

step "5/5 export (export_pack.py)"
blend_py "$ROOT/blender/export_pack.py" > "$WORK/export.log" 2>&1 || { grep -E '^LPM|^PACK' "$WORK/export.log"; die "export failed (log $WORK/export.log)"; }
grep -E '^PACK' "$WORK/export.log"

echo
echo "DONE in $(( $(date +%s) - t0 )) s: $DIR/$STEM.lpack"
echo "  light image: $DIR/${STEM}_lights.png, groups: $DIR/${STEM}_groups.png"
echo "  in Arena: LightPass Mixer > Scene > $STEM.lpack"
echo "  logs: $WORK"
