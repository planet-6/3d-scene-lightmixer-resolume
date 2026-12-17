#!/bin/bash
# Render loopa z majhno porabo pomnilnika, vsak korak v svojem procesu Blenderja:
#   1. Cycles samo na GPU (CPU izklopljen samo v tem procesu; Metal brez podvajanja stanj, ploscice 512) -> 32-bit multilayer EXR brez kompozitorja
#   2. kompozitor (denoise) iz tega EXR v skupinah po BATCH izhodov
#   3. zdruzitev skupin v lightpasses_NNNN.exr (isti deli in imena kot pri enem procesu)
#   4. brisanje vmesnih datotek
# Zakaj tako: en proces Blenderja za vec slicic pusca pomnilnik (izmerjeno 24 GB v 8 slicicah na 18 GB Macu),
# CPU kot pomocnik GPU render upocasni, Metal brez GROW_PERCENT=0 podvaja stanja.
# Varovalo: proces, ki preseze LIMIT_MB (top MEM, vkljucno z GPU), se ustavi in skripta konca.
# Zagon: blender/render/render_loop.sh BLEND OUTDIR PRVA ZADNJA [LIMIT_MB]
#   BLENDER (okolje) = pot do Blenderja (privzeto /Applications/Blender.app/Contents/MacOS/Blender),
#   njegov Python se najde sam (LPM_BLENDER_PY ga preglasi).
#   LPM_WORK (okolje) = mapa za vmesne datoteke in dnevnike, privzeto nova zacasna mapa (nikoli poleg skripte).
#   Vrstni red izhodov prebere iz vozlisca LPM_EXR v .blend (setup_passes.py ga mora najprej narediti).
#   EXTRA_PY (okolje, neobvezno) = dodatna Python koda za render in denoise (npr. border, vzorci, seed);
#   .blend se ne shrani, nastavitve veljajo samo v procesu.
#   KEEP_GUIDES (okolje, neobvezno) = mapa, kamor se pred brisanjem shranita vodili za denoise
#   (guides_NNNN_albedo.exr, guides_NNNN_normal.exr, float32), npr. za en denoise povprecja faz.
#   BATCH (okolje, privzeto 7) = najvec izhodov na proces denoisa (vec pri majhnem izrezu).
set -u
BLEND="$1"; OUTDIR="$2"; FIRST="$3"; LAST="$4"; LIMIT_MB="${5:-6144}"
B="${BLENDER:-/Applications/Blender.app/Contents/MacOS/Blender}"
BP="${LPM_BLENDER_PY:-$(ls -d "$(dirname "$B")"/../Resources/*/python/bin/python3* 2>/dev/null | sort -V | tail -1)}"
[ -x "$B" ] || { echo "ni Blenderja $B (nastavi BLENDER)"; exit 1; }
[ -x "$BP" ] || { echo "ni Blenderjevega Pythona (nastavi LPM_BLENDER_PY)"; exit 1; }
HERE="$(cd "$(dirname "$0")" && pwd)"
WORK="${LPM_WORK:-$(mktemp -d "${TMPDIR:-/tmp}/lpm_render.XXXXXX")}"; LOGS="$WORK/logs"
BATCH="${BATCH:-7}"
ORDER=$("$B" -b "$BLEND" --python-expr 'import bpy; print("ORDER", ",".join(i.name for i in bpy.context.scene.compositing_node_group.nodes["LPM_EXR"].file_output_items))' 2>/dev/null | sed -n "s/^ORDER //p")
[ -n "$ORDER" ] || { echo "v $BLEND ni vozlisca LPM_EXR (najprej setup_passes.py)"; exit 1; }
mkdir -p "$WORK" "$LOGS" "$OUTDIR"

to_mb() {
    case "$1" in
        *G) awk -v x="${1%G}" 'BEGIN{printf "%d", x*1024}' ;;
        *M) echo "${1%M}" | tr -d '+-' ;;
        *K) echo 0 ;;
        *) echo 0 ;;
    esac
}

# guarded TAG LOG ukaz...  -> pozene ukaz, spremlja pomnilnik, izpise vrh; 0 = ok
guarded() {
    local tag="$1" log="$2"; shift 2
    "$@" > "$log" 2>&1 &
    local pid=$! peak=0 m mb
    # ob prekinitvi skripte (Ctrl-C, kill) ustavi tudi Blender: brez tega bi tekel naprej brez varovala
    trap "kill $pid 2>/dev/null; exit 130" INT TERM HUP
    while kill -0 "$pid" 2>/dev/null; do
        m=$(top -l 1 -pid "$pid" -stats mem 2>/dev/null | tail -1 | tr -d ' ')
        mb=$(to_mb "$m")
        [ "$mb" -gt "$peak" ] 2>/dev/null && peak=$mb
        if [ "$mb" -gt "$LIMIT_MB" ] 2>/dev/null; then
            kill "$pid"; wait "$pid" 2>/dev/null
            echo "  $tag USTAVLJENO pri ${mb} MB (meja $LIMIT_MB)"; return 3
        fi
        sleep 1
    done
    wait "$pid"; local rc=$?
    trap - INT TERM HUP
    echo "  $tag rc=$rc peak=${peak}MB"
    return $rc
}

IFS=',' read -r -a NAMES <<< "$ORDER"
for f in $(seq "$FIRST" "$LAST"); do
    t0=$(date +%s)
    F4=$(printf "%04d" "$f")
    rr="$WORK/rr_$F4.exr"
    echo "FRAME $f"
    CYCLES_METAL_GROW_PERCENT=0 guarded render "$LOGS/r_$F4.log" "$B" -b --python-exit-code 1 "$BLEND" \
        --python-expr "import bpy; cp=bpy.context.preferences.addons['cycles'].preferences; cp.get_devices(); [setattr(d, 'use', d.type != 'CPU') for d in cp.devices]; s=bpy.context.scene; s.cycles.device='GPU'; s.cycles.use_auto_tile=True; s.cycles.tile_size=512; s.render.use_compositing=False; fm=s.render.image_settings; fm.media_type='MULTI_LAYER_IMAGE'; fm.file_format='OPEN_EXR_MULTILAYER'; fm.color_depth='32'; fm.exr_codec='ZIP'; s.render.filepath='$WORK/rr_'" \
        --python-expr "${EXTRA_PY:-pass}" -f "$f" || exit 1
    [ -f "$rr" ] || { echo "  ni $rr"; exit 1; }
    parts=()
    for ((i = 0; i < ${#NAMES[@]}; i += BATCH)); do
        k=$((i / BATCH))
        keep=$(IFS=','; echo "${NAMES[*]:i:BATCH}")
        bdir="$WORK/b${k}_$F4"; mkdir -p "$bdir"
        KEEP="$keep" MAINOUT="$bdir/main_" guarded "denoise$k" "$LOGS/c${k}_$F4.log" "$B" -b --python-exit-code 1 "$BLEND" \
            --python-expr "${EXTRA_PY:-pass}" --python "$HERE/composite_from_exr.py" --python "$HERE/keep_outputs.py" -f "$f" -- "$rr" "$bdir/" || exit 1
        parts+=("$bdir/lightpasses_$F4.exr")
    done
    guarded merge "$LOGS/m_$F4.log" "$BP" -I "$HERE/merge_parts.py" "$OUTDIR/lightpasses_$F4.exr" "$ORDER" "${parts[@]}" || exit 1
    if [ -n "${KEEP_GUIDES:-}" ]; then
        mkdir -p "$KEEP_GUIDES"
        guarded guides "$LOGS/g_$F4.log" "$BP" -I "$HERE/extract_guides.py" "$rr" "$KEEP_GUIDES/guides_$F4" || exit 1
    fi
    rm -rf "$rr" "$WORK"/b*_"$F4"
    echo "  done $(( $(date +%s) - t0 ))s"
done
echo "DONE (vmesne datoteke in dnevniki: $WORK)"
