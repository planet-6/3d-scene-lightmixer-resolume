#!/bin/bash
# Staticni paket .lpack iz .blend z enim ukazom: priprava passov, render ene slicice (po blender/render/render_loop.sh:
# ena slicica na proces, samo GPU, varovalo pomnilnika), skupine luci (slika ostevilcenih luci in vprasanje),
# kontrola in izvoz. Vmes vprasa samo za skupine luci (ali jih vzame iz --groups).
#
# Zagon: tools/make_pack.sh SCENA.blend [--frame N] [--groups "Walls: 1-4 8-5; Ceiling: 9 10"] [--limit-mb MB]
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
[ $# -ge 1 ] || die "uporaba: tools/make_pack.sh SCENA.blend [--frame N] [--groups \"Ime: 1-4; ...\"] [--limit-mb MB]"
[ -f "$1" ] || die "ni datoteke $1"
BLEND="$(cd "$(dirname "$1")" && pwd)/$(basename "$1")"; shift
[ -x "$B" ] || die "ni Blenderja $B (nastavi BLENDER)"
FRAME=""; GROUP_SPEC=""; HAVE_GROUPS=0; LIMIT=6144
while [ $# -gt 0 ]; do
    case "$1" in
        --frame|--groups|--limit-mb) [ $# -ge 2 ] || die "$1 potrebuje vrednost" ;;
    esac
    case "$1" in
        --frame) FRAME="$2"; shift 2 ;;
        --groups) GROUP_SPEC="$2"; HAVE_GROUPS=1; shift 2 ;;
        --limit-mb) LIMIT="$2"; shift 2 ;;
        *) die "neznan argument $1" ;;
    esac
done
case "$FRAME$LIMIT" in *[!0-9]*) die "--frame in --limit-mb morata biti celi stevili" ;; esac
WORK="$(mktemp -d "${TMPDIR:-/tmp}/lpm_pack.XXXXXX")"
STEM="$(basename "$BLEND" .blend)"
t0=$(date +%s)

step() { echo; echo "== $*"; }
blend_py() { "$B" -b --python-exit-code 1 "$BLEND" --python "$@"; }

step "1/5 priprava passov (setup_passes.py, shrani .blend)"
blend_py "$ROOT/blender/setup_passes.py" > "$WORK/setup.log" 2>&1 || { tail -20 "$WORK/setup.log"; die "setup_passes.py se je ustavil (dnevnik $WORK/setup.log)"; }
grep -E '^LPM' "$WORK/setup.log" | tail -5
INFO=$("$B" -b "$BLEND" --python-expr 'import bpy; s=bpy.context.scene; n=s.compositing_node_group.nodes["LPM_EXR"]; print("INFO", bpy.path.abspath(n.directory), s.frame_current, sep="|")' 2>/dev/null | sed -n 's/^INFO|//p')
DIR="${INFO%%|*}"; DIR="${DIR%/}"; CUR="${INFO##*|}"
[ -n "$DIR" ] || die "ne najdem mape passov (vozlisce LPM_EXR)"
FRAME="${FRAME:-$CUR}"
mkdir -p "$DIR"
FREE_MB=$(df -m "$DIR" | awk 'NR==2 {print $4}')
[ "$FREE_MB" -gt 2048 ] || die "na disku je samo $FREE_MB MB prostora (vsaj 2 GB)"

step "2/5 render slicice $FRAME (samo GPU, varovalo $LIMIT MB)"
LPM_WORK="$WORK/render" "$ROOT/blender/render/render_loop.sh" "$BLEND" "$DIR" "$FRAME" "$FRAME" "$LIMIT" || die "render se je ustavil (dnevniki $WORK/render/logs)"

step "3/5 skupine luci (group_lights.py)"
if [ $HAVE_GROUPS = 1 ]; then
    blend_py "$ROOT/blender/group_lights.py" -- --frame "$FRAME" --set "$GROUP_SPEC" || die "skupine niso veljavne"
else
    blend_py "$ROOT/blender/group_lights.py" -- --frame "$FRAME" || die "skupine niso zapisane"
fi

step "4/5 kontrola (verify_passes.py)"
blend_py "$ROOT/blender/verify_passes.py" -- --frame "$FRAME" > "$WORK/verify.log" 2>&1 || { grep -E '^LPM|^VERIFY' "$WORK/verify.log"; die "kontrola se je ustavila (dnevnik $WORK/verify.log)"; }
grep -E '^LPM|^VERIFY' "$WORK/verify.log"

step "5/5 izvoz (export_pack.py)"
blend_py "$ROOT/blender/export_pack.py" > "$WORK/export.log" 2>&1 || { grep -E '^LPM|^PACK' "$WORK/export.log"; die "izvoz se je ustavil (dnevnik $WORK/export.log)"; }
grep -E '^PACK' "$WORK/export.log"

echo
echo "GOTOVO v $(( $(date +%s) - t0 )) s: $DIR/$STEM.lpack"
echo "  slika luci: $DIR/${STEM}_lights.png, skupine: $DIR/${STEM}_groups.png"
echo "  v Areni: LightPass Mixer > Scene > $STEM.lpack"
echo "  dnevniki: $WORK"
