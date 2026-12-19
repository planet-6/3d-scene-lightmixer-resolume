#!/bin/bash
# Animiran loop (.lpack + .lanim) iz .blend z enim ukazom. Scena mora biti brezsiven loop od frame_start do frame_end
# (sodo stevilo slicic), z lucmi v light groups kot za staticen paket.
#
# Koraki (vsak render po blender/render/render_loop.sh: ena slicica na proces, samo GPU, varovalo pomnilnika):
#   1. priprava passov (setup_passes.py, shrani .blend)
#   2. izvidnik: cela slika v 25 %, vsaka druga slicica, 256 vzorcev; iz njega nacrt (lanim_plan.py): izrez jedra
#      okoli gibanja in passi z odbojem zunaj izreza (slika nacrta <ime>_<profil>_plan.png)
#   3. prva slicica podloge in jedra: izmerjen cas, nato ocena casa in diska za vse; vprasa, ali nadaljuje
#   4. skupine luci (group_lights.py na prvi slicici podloge): vprasa zdaj, da potem lahko gres stran
#   5. podloga (5 enako razmaknjenih slicic, 256 vzorcev, stalen seed) in jedro (izrez, vsaka slicica, 128 vzorcev,
#      animiran seed, 75 ali 100 % po profilu)
#   6. gradnja in kontrola (lanim_tool.py build)
# Ponoven zagon nadaljuje: ze izrisane slicice preskoci. Vsaka mapa renderjev ima zig (.lpm_render: obseg slicic,
# resolucija, nastavitve renderja, pri jedru tudi izrez); ce se ne ujema, se skripta ustavi. Ce spremenis vsebino
# scene (animacijo, luci, material), zazeni z --fresh: zig tega ne vidi.
# Stevilo vzorcev (SCOUT_PY, BASE_PY, CORE_PY spodaj) je konstanta; sprememba zahteva --fresh. Sum po gradnji ureja casovni filter
# v blender/anim/lanim_compose.py (Wiener v obeh profilih, robni pas E30: 75 = [1 2 1]/4, 100 = tocne slicice), razlaga: ffgl/LightPassMixer/README.md.
#
# Zagon: tools/make_loop.sh SCENE.blend [--profile 75|100] [--groups "Name: 1-4 8-5; ..."] [--yes] [--fresh] [--limit-mb MB]
#   --profile 75 (privzeto, ~2 MB na sekundo loopa) ali 100 (ostrejsi robovi, ~6,4 MB/s, ~1,3 x dlje render)
#   --groups  skupine brez vprasanja (brez terminala se uporabi obstojeca <ime>.groups.json)
#   --yes     brez vprasanja za oceno
#   --fresh   pobrise prejsnje renderje tega profila (loop_scout, loop_base, loop_core_<profil>) in nacrt
#   BLENDER, LPM_FFMPEG, LPM_FFPROBE (okolje) = poti do orodij (privzeto Blender.app, ffmpeg najprej iz Homebrew v /opt/homebrew/bin ali /usr/local/bin, nato iz PATH)
# Izhod: <mapa passov>/<ime .blend>_<profil>.lpack in .lanim; renderji v <mapa passov>/loop_{scout,base,core_<profil>}.
set -u
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
B="${BLENDER:-/Applications/Blender.app/Contents/MacOS/Blender}"
die() { echo "make_loop: $*" >&2; exit 1; }
USAGE="usage: tools/make_loop.sh SCENE.blend [--profile 75|100] [--groups \"Name: 1-4; ...\"] [--yes] [--fresh] [--limit-mb MB]"
[ $# -ge 1 ] || die "$USAGE"
[ -f "$1" ] || die "no such file: $1"
BLEND="$(cd "$(dirname "$1")" && pwd)/$(basename "$1")"; shift
[ -x "$B" ] || die "Blender not found: $B (set BLENDER)"
BP="${LPM_BLENDER_PY:-$(ls -d "$(dirname "$B")"/../Resources/*/python/bin/python3* 2>/dev/null | sort -V | tail -1)}"
[ -x "$BP" ] || die "Blender Python not found (set LPM_BLENDER_PY)"
# ffmpeg in ffprobe potrebuje sele gradnja (korak 6): preveri ju zdaj, ne po urah renderiranja
# Poti izbere lanim_core.py (en sam vir: LPM_FFMPEG / LPM_FFPROBE, sicer Homebrew, nato PATH), da skripta
# preveri natanko orodji, ki ju bo orodje uporabilo
TOOLS_PY='import sys; sys.path.insert(0, sys.argv[1]); import lanim_core as C; print("LPMTOOLS", C.FFMPEG, C.FFPROBE, sep="|")'
TOOLS=$("$BP" -I -B -c "$TOOLS_PY" "$ROOT/blender/anim" 2>/dev/null | sed -n 's/^LPMTOOLS|//p')
if [ -z "$TOOLS" ]; then
    "$BP" -I -B -c "$TOOLS_PY" "$ROOT/blender/anim" 2>&1 | tail -5 >&2
    die "Blender Python $BP cannot load blender/anim/lanim_core.py (numpy, OpenImageIO; set LPM_BLENDER_PY)"
fi
LPM_FFMPEG="${TOOLS%%|*}"
LPM_FFPROBE="${TOOLS#*|}"
[ -x "$LPM_FFMPEG" ] || die "ffmpeg not found: $LPM_FFMPEG (set LPM_FFMPEG)"
[ -x "$LPM_FFPROBE" ] || die "ffprobe not found: $LPM_FFPROBE (set LPM_FFPROBE)"
"$LPM_FFMPEG" -hide_banner -encoders 2>/dev/null | grep -q libx265 || die "ffmpeg $LPM_FFMPEG has no libx265 encoder"
# isti Blender, ffmpeg in ffprobe tudi za denoise in kodiranje v lanim_core.py
export LPM_BLENDER="$B" LPM_FFMPEG LPM_FFPROBE
PROFILE=75; GROUP_SPEC=""; HAVE_GROUPS=0; YES=0; FRESH=0; LIMIT=6144
while [ $# -gt 0 ]; do
    case "$1" in
        --profile|--groups|--limit-mb) [ $# -ge 2 ] || die "$1 needs a value; $USAGE" ;;
    esac
    case "$1" in
        --profile) PROFILE="$2"; shift 2 ;;
        --groups) GROUP_SPEC="$2"; HAVE_GROUPS=1; shift 2 ;;
        --yes) YES=1; shift ;;
        --fresh) FRESH=1; shift ;;
        --limit-mb) LIMIT="$2"; shift 2 ;;
        *) die "unknown argument: $1; $USAGE" ;;
    esac
done
case "$PROFILE" in 75|100) ;; *) die "--profile must be 75 or 100" ;; esac
case "$LIMIT" in ''|*[!0-9]*) die "--limit-mb must be a whole number (MB)" ;; esac
WORK="$(mktemp -d "${TMPDIR:-/tmp}/lpm_loop.XXXXXX")"
STEM="$(basename "$BLEND" .blend)"
RL="$ROOT/blender/render/render_loop.sh"
PY=("$BP" -I -B)                 # Blenderjev Python brez okolja in brez __pycache__ v repozitoriju
t0=$(date +%s)
step() { echo; echo "== $*"; }
blend_py() { "$B" -b --python-exit-code 1 "$BLEND" --python "$@"; }

# Nastavitve renderja (veljajo samo v procesu, .blend se ne shrani); recept iz raziskave animiranih loopov
COMMON="import bpy; s=bpy.context.scene; s.cycles.use_adaptive_sampling=False; r=s.render"
SCOUT_PY="$COMMON; s.cycles.samples=256; s.cycles.use_animated_seed=True; r.resolution_percentage=25; r.use_border=False"
BASE_PY="$COMMON; s.cycles.samples=256; s.cycles.use_animated_seed=False; s.cycles.seed=1000; r.resolution_percentage=100; r.use_border=False"

step "1/6 pass setup (setup_passes.py, saves the .blend)"
blend_py "$ROOT/blender/setup_passes.py" > "$WORK/setup.log" 2>&1 || { tail -20 "$WORK/setup.log"; die "setup_passes.py failed (log $WORK/setup.log)"; }
INFO=$("$B" -b "$BLEND" --python-expr 'import bpy; s=bpy.context.scene; r=s.render; n=s.compositing_node_group.nodes["LPM_EXR"]; print("INFO", bpy.path.abspath(n.directory), s.frame_start, s.frame_end, round(r.fps / r.fps_base), r.resolution_x, r.resolution_y, r.resolution_percentage, sep="|")' 2>/dev/null | sed -n 's/^INFO|//p')
IFS='|' read -r DIR FS FE FPS RX RY RP <<< "$INFO"
[ -n "${DIR:-}" ] || die "cannot find the pass folder (node LPM_EXR)"
DIR="${DIR%/}"
N=$((FE - FS + 1))
[ $((N % 2)) -eq 0 ] || die "loop has $N frames ($FS to $FE): an even number is required (the scout takes every second frame)"
# TOO_SHORT samo ob zavrnitvi Bands; napaka uvoza (numpy, OpenImageIO, napacen LPM_BLENDER_PY) se izpise posebej
BANDS=$("${PY[@]}" -c '
import sys
sys.path.insert(0, sys.argv[1])
import lanim_compose as LC
try:
    LC.Bands(int(sys.argv[2]), int(sys.argv[3]))
except SystemExit:
    print("TOO_SHORT")
except Exception as e:
    print("BANDS_ERROR %r" % e)
else:
    print("OK")' "$ROOT/blender/anim" "$N" "$FPS" 2>&1)
case "$(printf '%s\n' "$BANDS" | tail -1)" in
    OK) ;;
    TOO_SHORT) die "loop of $N frames at $FPS fps is too short (at least ~1 s)" ;;
    BANDS_ERROR*) die "loop of $N frames at $FPS fps is not valid: $(printf '%s\n' "$BANDS" | tail -1 | cut -d' ' -f2-)" ;;
    *) printf '%s\n' "$BANDS" | tail -5 >&2; die "Blender Python $BP cannot load the tools (blender/anim): see the error above" ;;
esac
[ $((RX % 4)) -eq 0 ] && [ $((RY % 4)) -eq 0 ] || die "resolution ${RX}x${RY} must be divisible by 4 (the scout runs at 1/4 resolution)"
[ "$RP" = 100 ] || echo "warning: scene has resolution % $RP; the pack will be at full resolution ${RX}x${RY}"
SC="$DIR/loop_scout"; BA="$DIR/loop_base"; CO="$DIR/loop_core_$PROFILE"
PLAN="$DIR/${STEM}_${PROFILE}_plan"
OUT="$DIR/${STEM}_$PROFILE.lpack"
if [ $FRESH = 1 ]; then
    echo "--fresh: deleting $SC, $BA, $CO and $PLAN.*"
    rm -rf "$SC" "$BA" "$CO" "$PLAN.json" "$PLAN.png"
fi
mkdir -p "$SC" "$BA" "$CO"
echo "scene ${RX}x${RY}, $N frames ($FS to $FE) at $FPS fps = $(awk -v n=$N -v f=$FPS 'BEGIN{printf "%.1f", n/f}') s, profile $PROFILE"

# check_stamp MAPA "NASTAVITVE" SLICICE... -> mapa mora biti prazna ali iz istih nastavitev in brez tujih slicic
check_stamp() {
    local out="$1" stamp="$2" f have
    shift 2
    have=$(ls "$out" 2>/dev/null | grep -c '^lightpasses_[0-9]*\.exr$')
    if [ "$have" -gt 0 ]; then
        [ -f "$out/.lpm_render" ] && [ "$(cat "$out/.lpm_render")" = "$stamp" ] \
            || die "renders in $out were made with different settings (frame range, resolution, crop or profile): run with --fresh"
        for f in $(ls "$out" | sed -n 's/^lightpasses_\([0-9]*\)\.exr$/\1/p'); do
            case " $* " in *" $((10#$f)) "*) ;; *) die "$out contains frame $f which is not in this loop: run with --fresh" ;; esac
        done
    fi
    printf '%s' "$stamp" > "$out/.lpm_render"
}

# render_set MAPA "EXTRA_PY" BATCH VODILA(0/1) SLICICE... -> izrise manjkajoce slicice; LAST_S = cas zadnje
render_set() {
    local out="$1" py="$2" batch="$3" guides="$4" f f4 g
    shift 4
    for f in "$@"; do
        f4=$(printf "%04d" "$f")
        if [ -f "$out/lightpasses_$f4.exr" ] && { [ "$guides" = 0 ] || [ -f "$out/guides/guides_${f4}_normal.exr" ]; }; then
            continue
        fi
        g=""; [ "$guides" = 1 ] && g="$out/guides"
        LPM_WORK="$WORK/r" BATCH="$batch" KEEP_GUIDES="$g" EXTRA_PY="$py" "$RL" "$BLEND" "$out" "$f" "$f" "$LIMIT" > "$WORK/last_render.log" 2>&1 \
            || { tail -8 "$WORK/last_render.log"; die "render of frame $f in $out failed (logs $WORK/r/logs)"; }
        LAST_S=$(sed -n 's/^  done \([0-9]*\)s$/\1/p' "$WORK/last_render.log" | tail -1)
        LAST_PEAK=$(grep -o 'peak=[0-9]*' "$WORK/last_render.log" | cut -d= -f2 | sort -n | tail -1)
        echo "  frame $f: ${LAST_S:-?} s, peak ${LAST_PEAK:-?} MB"
    done
}

SCOUT_FRAMES=$(seq "$FS" 2 "$FE" | tr '\n' ' ')
BASE_FRAMES=$(for k in 0 1 2 3 4; do echo $((FS + k * N / 5)); done | tr '\n' ' ')
CORE_FRAMES=$(seq "$FS" 1 "$FE" | tr '\n' ' ')
RANGE="$FS-$FE ${RX}x${RY} $FPS fps"

step "2/6 scout ($((N / 2)) frames at 25 %) and crop plan"
check_stamp "$SC" "$RANGE | $SCOUT_PY" $SCOUT_FRAMES
LAST_S=""
render_set "$SC" "$SCOUT_PY" 28 0 $SCOUT_FRAMES
"${PY[@]}" "$ROOT/blender/anim/lanim_plan.py" "$SC" --fps "$FPS" --json "$PLAN.json" --image "$PLAN.png" > "$WORK/plan.log" 2>&1 || { cat "$WORK/plan.log"; die "plan failed"; }
CROP=$("${PY[@]}" -c 'import json,sys; d=json.load(open(sys.argv[1])); print(d["crop"] or "")' "$PLAN.json")
RATIO=$("${PY[@]}" -c 'import json,sys; d=json.load(open(sys.argv[1])); print(",".join(d["ratio_passes"]))' "$PLAN.json")
[ -n "$CROP" ] || die "$("${PY[@]}" -c 'import json,sys; print(json.load(open(sys.argv[1]))["reason"])' "$PLAN.json") (use tools/make_pack.sh)"
echo "  core crop $CROP (pack pixels), reflection outside the crop: ${RATIO:-none}; image: $PLAN.png"
IFS=',' read -r CX CY CW CH <<< "$CROP"
# Meje border na sredini piksla pomanjsane slike: Blender pomnozi float mejo z ostevilcenjem in odreze (int),
# zato bi tocen kvocient (npr. 224/1080 pri 100 %) lahko dal en piksel prevec. Rob slike je tocno 0 ali 1.
BORDER=$("${PY[@]}" -c '
import sys
cx, cy, cw, ch, rx, ry, p = map(int, sys.argv[1:])
def edge(v, full):
    w = full * p // 100
    return 0.0 if v <= 0 else 1.0 if v >= full else (v * p // 100 + 0.5) / w
print("r.border_min_x=%r; r.border_max_x=%r; r.border_min_y=%r; r.border_max_y=%r"
      % (edge(cx, rx), edge(cx + cw, rx), edge(ry - cy - ch, ry), edge(ry - cy, ry)))' "$CX" "$CY" "$CW" "$CH" "$RX" "$RY" "$PROFILE")
CORE_PY="$COMMON; s.cycles.samples=128; s.cycles.use_animated_seed=True; r.resolution_percentage=$PROFILE; r.use_border=True; r.use_crop_to_border=True; $BORDER"
CORE_W=$((CW * PROFILE / 100)); CORE_H=$((CH * PROFILE / 100))

step "3/6 first base and core frame, estimate"
check_stamp "$BA" "$RANGE | $BASE_PY" $BASE_FRAMES
check_stamp "$CO" "$RANGE | crop $CROP | $CORE_PY" $CORE_FRAMES
LAST_S=""; render_set "$BA" "$BASE_PY" 7 1 $FS; TB="${LAST_S:-}"
LAST_S=""; render_set "$CO" "$CORE_PY" 28 1 $FS; TC="${LAST_S:-}"
F1=$(printf %04d "$FS")
SIZE=$("${PY[@]}" -c 'import sys, OpenImageIO as o; i=o.ImageInput.open(sys.argv[1]); s=i.spec(); print("%dx%d" % (s.width, s.height))' "$CO/lightpasses_$F1.exr")
[ "$SIZE" = "${CORE_W}x${CORE_H}" ] || die "core is ${SIZE}, expected ${CORE_W}x${CORE_H} (crop $CROP at $PROFILE %): delete $CO"
missing_b=0; for f in $BASE_FRAMES; do [ -f "$BA/lightpasses_$(printf %04d $f).exr" ] || missing_b=$((missing_b + 1)); done
missing_c=0; for f in $CORE_FRAMES; do [ -f "$CO/lightpasses_$(printf %04d $f).exr" ] || missing_c=$((missing_c + 1)); done
mb() { ls -l "$1" 2>/dev/null | awk '{printf "%d", $5 / 1048576}'; }
MB_B=$(mb "$BA/lightpasses_$F1.exr"); MB_C=$(mb "$CO/lightpasses_$F1.exr")
GB_C=$(du -sm "$CO/guides/guides_${F1}_albedo.exr" "$CO/guides/guides_${F1}_normal.exr" 2>/dev/null | awk '{s+=$1} END {print s+0}')
EST_S=$(( missing_b * ${TB:-120} + missing_c * ${TC:-60} ))
EST_MB=$(( missing_b * (${MB_B:-0} + 40) + missing_c * (${MB_C:-0} + GB_C) ))
# Gradnja (korak 6) v $WORK/build: ravnine Y/Cb/Cr vseh passov ostanejo do kodiranja (uint16, 4:2:0 = 3 B,
# 4:4:4 = 6 B na piksel jedra na slicico), dekodiran atlas za kontrolo najvec toliko kot ravnine,
# poleg tega en prehoden float32 diff (12 B na piksel). Stejem vse passe (zgornja meja; staticni ne pisejo ravnin).
NP=$("${PY[@]}" -c 'import sys; sys.path.insert(0, sys.argv[1]); import lanim_compose as LC; print(len(LC.passes_in(sys.argv[2])))' \
    "$ROOT/blender/anim" "$CO/lightpasses_$F1.exr") || die "cannot read passes from $CO/lightpasses_$F1.exr"
PLANE_B=3; [ "$PROFILE" = 100 ] && PLANE_B=6
BUILD_MB=$(( N * CORE_W * CORE_H * (NP * PLANE_B * 2 + 12) / 1048576 + 1024 ))
FREE_MB=$(df -m "$DIR" | awk 'NR==2 {print $4}')
FREE_W=$(df -m "$WORK" | awk 'NR==2 {print $4}')
echo "  base: $missing_b frames left at ~${TB:-?} s each; core: $missing_c frames left at ~${TC:-?} s each"
echo "  estimate: ~$((EST_S / 60)) min GPU, ~$((EST_MB / 1024)) GB of renders in $DIR ($((FREE_MB / 1024)) GB free),"
echo "         build ~$((N * 4 / 60 + 3)) min, up to ~$((BUILD_MB / 1024)) GB temporary in $WORK ($NP passes), up to ~3 GB memory"
if [ "$(stat -f %d "$DIR")" = "$(stat -f %d "$WORK")" ]; then
    [ $((EST_MB + BUILD_MB + 4096)) -lt "$FREE_MB" ] \
        || die "not enough disk space: renders ~$((EST_MB / 1024)) GB + build ~$((BUILD_MB / 1024)) GB, free $((FREE_MB / 1024)) GB"
else
    [ $((EST_MB + 4096)) -lt "$FREE_MB" ] || die "not enough space in $DIR for renders ~$((EST_MB / 1024)) GB"
    [ $((BUILD_MB + 4096)) -lt "$FREE_W" ] || die "not enough space in $WORK for the build ~$((BUILD_MB / 1024)) GB (set TMPDIR)"
fi
if [ $YES = 0 ] && [ $((missing_b + missing_c)) -gt 0 ]; then
    [ -t 0 ] || die "no terminal for the question: add --yes"
    read -r -p "Continue? [Enter = yes, n = no] " ans
    case "$ans" in n|N|ne|no) echo "stopped; running again resumes"; exit 0 ;; esac
fi

step "4/6 light groups (group_lights.py on the first base frame)"
GROUPS_FILE="$(dirname "$BLEND")/$STEM.groups.json"
if [ $HAVE_GROUPS = 1 ]; then
    blend_py "$ROOT/blender/group_lights.py" -- --exr "$BA/lightpasses_$F1.exr" --set "$GROUP_SPEC" || die "light groups are not valid"
elif [ ! -t 0 ] && [ -f "$GROUPS_FILE" ]; then
    echo "  no terminal: using the existing $GROUPS_FILE (the build checks it)"
else
    blend_py "$ROOT/blender/group_lights.py" -- --exr "$BA/lightpasses_$F1.exr" || die "light groups were not saved"
fi
[ -f "$GROUPS_FILE" ] || die "missing $GROUPS_FILE"

step "5/6 base and core (~$((EST_S / 60)) min)"
render_set "$BA" "$BASE_PY" 7 1 $BASE_FRAMES
render_set "$CO" "$CORE_PY" 28 1 $CORE_FRAMES

step "6/6 build (lanim_tool.py build)"
mkdir -p "$WORK/build"
"${PY[@]}" "$ROOT/blender/anim/lanim_tool.py" build --profile "$PROFILE" --base "$BA" --core "$CO" --scout "$SC" --crop "$CROP" \
    --blend "$BLEND" --groups "$GROUPS_FILE" --ratio-passes "$RATIO" --fps "$FPS" --out "$OUT" --work "$WORK/build" > "$WORK/build.log" 2>&1 \
    || { tail -15 "$WORK/build.log"; die "build failed (log $WORK/build.log)"; }
grep -E 'MB/s|^\[[0-9:]+\] (check: |done: |--only: done|WARNING )' "$WORK/build.log" | sed 's/^/  /'
# izpusceni odboji zunaj izreza, z namigom po razlogu (lanim_tool.py: report.json ratio_skipped)
SKIPPED=$("${PY[@]}" -c '
import json, sys
hint = {"static_core": "pass has no motion in the core crop; see the plan image (the crop comes from lanim_plan.py)",
        "zero_ratio": "the scout F-test did not confirm reflection motion"}
for name, why in sorted(json.load(open(sys.argv[1]))["ratio_skipped"].items()):
    print("         %s: %s" % (name, hint.get(why, why)))' "$WORK/build/report.json" 2>> "$WORK/build.log")
REPORT_OK=$?
rm -rf "$WORK/build/comp" "$WORK/build/dc_in" "$WORK/build/dc_den"

echo
echo "DONE in $(( ($(date +%s) - t0) / 60 )) min: $OUT and ${OUT%.lpack}.lanim"
echo "  plan: $PLAN.png, groups: $BA/${STEM}_groups.png"
echo "  in Arena: LightPass Mixer > Scene > $(basename "$OUT") (Loop is on by default)"
echo "  renders (you can delete them once the pack is good): $SC $BA $CO"
echo "  logs: $WORK"
if [ "$REPORT_OK" != 0 ]; then
    echo
    echo "  WARNING: cannot read $WORK/build/report.json ($(tail -1 "$WORK/build.log")):"
    echo "         cannot list the skipped reflections, check the warning lines above"
elif [ -n "$SKIPPED" ]; then
    echo
    echo "  WARNING: reflection outside the crop is STATIC in the pack for these passes (check in Arena):"
    echo "$SKIPPED"
fi
exit 0
