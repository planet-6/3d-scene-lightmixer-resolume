#!/bin/bash
# Celoten test plugina Planet6 LightPassMixer: build, staticni pregled, efekti, natancnost slike
# (obe poti izrisa), GL stanje (debug bundle), puscanje pomnilnika in hitrost proti mejam
# iz tools/perf_budget.json. Testi tecejo zaporedno (nikoli dva tezka hkrati).
# Zagon: tools/perf_check.sh        Izhod: .perf/report.json, koda 0 = PASS.
# LPM_BUILD=<mapa> testira drug build direktorij (tools/make_release.sh: build-release), privzeto
# ffgl/LightPassMixer/build.
set -u
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SRC="$ROOT/ffgl/LightPassMixer"
B="${LPM_BUILD:-$SRC/build}"
H="$B/lpm_harness"
REL="$B/Planet6 LightPassMixer.bundle"
DBG="$B/Planet6 LightPassMixer Debug.bundle"
PACK="$ROOT/renders/passes/temple.lpack"
BLENDER=/Applications/Blender.app/Contents/MacOS/Blender
PERF="$ROOT/.perf"
mkdir -p "$PERF"
RES="$PERF/results.jsonl"
: > "$RES"
TMP="$PERF/tmp"
rm -rf "$TMP" && mkdir -p "$TMP"

fail() { echo "PERF CHECK: FAIL ($1)"; exit 1; }
# Doda vrstico JSON z oznako v rezultate. Tece na desni strani pipe-a (v podlupini), zato ne
# klice fail sam: vrne napako, klicatelj pa doda "|| fail", ki ustavi celo skripto.
record() { python3 -c 'import json,sys; d=json.loads(sys.stdin.read().strip().splitlines()[-1]); d["label"]=sys.argv[1]; print(json.dumps(d))' "$1" >> "$RES" 2>/dev/null; }

echo "== lint"
python3 "$ROOT/tools/perf_lint.py" || fail "perf_lint (plugin)"
# host in orodja: zamenljivi znaki (pravilo velja za vse kodne datoteke)
python3 "$ROOT/tools/perf_lint.py" "$ROOT"/ffgl/harness/*.mm "$ROOT"/tools/*.py "$ROOT"/tools/*.sh \
  "$ROOT"/tools/test_scene/*.py "$ROOT"/tools/test_scene/*.sh "$ROOT"/blender/*.py "$ROOT"/blender/anim/*.py "$ROOT"/blender/render/*.py "$ROOT"/blender/render/*.sh "$ROOT"/ffgl/LightPassMixer/CMakeLists.txt "$ROOT"/tools/release/Install.command || fail "perf_lint (tools)"
echo "== build"
[ -f "$B/CMakeCache.txt" ] || cmake -S "$SRC" -B "$B" -DCMAKE_BUILD_TYPE=Release > /dev/null || fail "cmake configure"
BUILD_LOG=$(cmake --build "$B" -j 4 2>&1) || { echo "$BUILD_LOG" | grep -E "error" | head -20; fail "build"; }
if echo "$BUILD_LOG" | grep -q "warning:"; then echo "$BUILD_LOG" | grep "warning:" | head; fail "compiler warnings"; fi
[ -f "$PACK" ] || fail "missing $PACK (run tools/test_scene/make_test_pack.sh)"

echo "== effects";  "$H" effects | record effects || fail "no result for effects"
echo "== params"
"$H" params "$REL" > "$TMP/params.txt" || fail "param table (names)"
# Zamrznjena postavitev (v4): vsaka vrstica iz tools/params_v4.txt mora ostati enaka, nove samo
# na konec. Izjema: rezervno mesto ("Spare") sme zamenjati nov parameter istega bloka (ista skupina).
python3 - "$ROOT/tools/params_v4.txt" "$TMP/params.txt" <<'PY' || fail "frozen parameter layout changed (append only!)"
import sys
ref = open(sys.argv[1]).read().splitlines()
cur = open(sys.argv[2]).read().splitlines()
def spare_ok(r, c):
    rf, cf = r.split("|"), c.split("|")
    return "Spare" in rf[1] and rf[0] == cf[0] and rf[6] == cf[6]
bad = [r for r, c in zip(ref, cur) if r != c and not spare_ok(r, c)] + (["missing params"] if len(cur) < len(ref) else [])
if bad:
    print("\n".join("changed: " + b for b in bad[:10]))
    sys.exit(1)
print("params: %d frozen, %d appended" % (len(ref), len(cur) - len(ref)))
PY
echo "== render";   "$H" render "$DBG" "$PACK" "$TMP/dbg.raw" 2>/dev/null | record render_debug || fail "no result for render_debug"
"$H" render "$REL" "$PACK" "$TMP/rel.raw" 2>/dev/null | record render_release || fail "no result for render_release"
for pair in "rel.raw:compare_release_cached" "rel.raw.direct:compare_release_direct" "dbg.raw:compare_debug_cached"; do
  f="${pair%%:*}"; lab="${pair##*:}"
  "$BLENDER" -b --factory-startup --python "$ROOT/tools/compare_render.py" -- "$TMP/$f" 1280 720 2>/dev/null \
    | grep '^COMPARE' | sed 's/^COMPARE //' | record "$lab" || fail "no result for $lab"
done
# Barve in dimmer: G1 (stebri) rdeca, G4 (letve) dimmer 50 % = 0.25 linearno
"$BLENDER" -b --factory-startup --python "$ROOT/tools/compare_render.py" -- "$TMP/rel.raw.color" 1280 720 \
  '--gains={"col_": [1, 0, 0], "batten_": [0.25, 0.25, 0.25]}' 2>/dev/null \
  | grep '^COMPARE' | sed 's/^COMPARE //' | record compare_release_color || fail "no result for compare_release_color"
echo "== scenarios"
# Pokvarjen paket: skupina Statue prekriva Column LEDs (glava iz pravega paketa, podatki redki)
python3 - "$PACK" "$TMP/bad.lpack" <<'PY' || fail "cannot build bad.lpack"
import os, sys
src, dst = sys.argv[1], sys.argv[2]
head = open(src, "rb").read(4096)
assert b"group 6 1 Statue" in head
open(dst, "wb").write(head.replace(b"group 6 1 Statue", b"group 0 6 Statue"))
os.truncate(dst, os.path.getsize(src))
PY
"$H" scenarios "$REL" "$PACK" "$TMP/bad.lpack" 2>/dev/null | record scenarios || fail "no result for scenarios"
echo "== lifecycle"; "$H" lifecycle "$REL" "$PACK" 6 2>/dev/null | record lifecycle || fail "no result for lifecycle"
# Dvoprehodno mesanje (720p paket v 4K kompoziciji): razlika do enoprehodnega, prag, stanje hosta
# (blend, scissor, maska barv), viewport z zamikom, Scene Fade (isti paket prek trde povezave, brez
# dodatnega prostora na disku), deljenje vmesne teksture med instancami, sprostitev. Se enkrat z debug
# bundlom (FFGL_DEBUG preveri GL stanje po vsakem klicu), brez testov stanja hosta: blend sprozi assert SDK.
ln "$PACK" "$TMP/fadeB.lpack" || fail "cannot link fadeB.lpack"
echo "== twopass"; "$H" twopass "$REL" "$PACK" "$TMP/fadeB.lpack" 2>/dev/null | record twopass || fail "no result for twopass"
"$H" twopass "$DBG" "$PACK" "$TMP/fadeB.lpack" nohoststate 2>/dev/null | record twopass_debug || fail "no result for twopass_debug"
# Animiran loop (.lanim), samo ce so testni paketi na disku (renders/ ni v gitu; naredi jih
# blender/anim/lanim_tool.py build iz renders/flag_loop): bralnik, bit-identiteta brez animacije (Loop izklopljen,
# animirani skupini na 0) proti istemu paketu brez .lanim, tocnost proti formuli orodja, Debug bundle (GL stanje),
# predvajalnik (kadenca, pomnilnik dekoderja) in hitrost pri 1080 x 1920.
ANIM="$ROOT/renders/flag_loop/anim"
# Blenderjev Python (numpy, OpenImageIO); LPM_BLENDER_PY ga preglasi, sicer najnovejsa razlicica v Blender.app
BP="${LPM_BLENDER_PY:-$(ls -d "$(dirname "$BLENDER")"/../Resources/*/python/bin/python3* 2>/dev/null | sort -V | tail -1)}"
if [ -f "$ANIM/flag_75.lanim" ] && [ -f "$ANIM/flag_100.lanim" ] && [ -f "$ANIM/flag_75_sub.lanim" ]; then
  echo "== anim"
  [ -x "$BP" ] || fail "Blender Python not found (set LPM_BLENDER_PY)"
  "$H" lanim "$ANIM/flag_75.lanim" "$ANIM/flag_75.lpack" "$TMP" 2>/dev/null | record anim_reader || fail "no result for anim_reader"
  ln "$ANIM/flag_75_sub.lpack" "$TMP/sub_nolanim.lpack" || fail "cannot link sub_nolanim.lpack"
  "$H" hashlooks "$REL" "$TMP/sub_nolanim.lpack" 540 960 1 4,5 2>/dev/null | record anim_hash_ref || fail "no result for anim_hash_ref"
  "$H" hashlooks "$REL" "$ANIM/flag_75_sub.lpack" 540 960 1 4,5 2>/dev/null | record anim_hash_off45 || fail "no result for anim_hash_off45"
  "$H" hashlooks "$REL" "$TMP/sub_nolanim.lpack" 540 960 0 2>/dev/null | record anim_hash_ref0 || fail "no result for anim_hash_ref0"
  "$H" hashlooks "$REL" "$ANIM/flag_75_sub.lpack" 540 960 0 2>/dev/null | record anim_hash_loop0 || fail "no result for anim_hash_loop0"
  for p in 75 100; do
    "$H" animframes "$REL" "$ANIM/flag_$p.lpack" "$TMP" 0,15 1080 1920 2>/dev/null | record anim_frames_$p || fail "no result for anim_frames_$p"
    "$BP" -I "$ROOT/blender/anim/lanim_tool.py" compare-plugin "$ANIM/flag_$p.lanim" "$ANIM/flag_$p.lpack" "$TMP" --frames 0,15 --work "$TMP" 2>/dev/null \
      | record anim_accuracy_$p || fail "no result for anim_accuracy_$p"
    rm -f "$TMP"/frame_*.f16
  done
  "$H" animframes "$DBG" "$ANIM/flag_100.lpack" "$TMP" 0,15 1080 1920 2>/dev/null | record anim_frames_debug || fail "no result for anim_frames_debug"
  rm -f "$TMP"/frame_*.f16
  for p in 75 100; do
    # referenca (ffmpeg) za primerjavo kod v GL in celovitost povrsin; samo za ta test, nato pobrisana
    "$BP" -I "$ROOT/blender/anim/lanim_tool.py" decode "$ANIM/flag_$p.lanim" "$TMP/ref_$p.yuv" > /dev/null 2>&1 || fail "cannot decode reference for $p"
    "$H" loopplayer "$ANIM/flag_$p.lanim" "$ANIM/flag_$p.lpack" "$TMP/ref_$p.yuv" 150 60 0 2>/dev/null | record anim_player_$p || fail "no result for anim_player_$p"
    rm -f "$TMP/ref_$p.yuv"
    "$H" bench "$REL" "$ANIM/flag_$p.lpack" 1080 1920 600 1 0 0 2>/dev/null | record anim_bench_$p || fail "no result for anim_bench_$p"
  done
  # 4K izhod (P6): animirana vsota v locljivosti paketa, nato ena povecava (dvoprehodno), tocnost in Debug (GL stanje)
  "$H" animframes "$REL" "$ANIM/flag_75.lpack" "$TMP" 15 2160 3840 2>/dev/null | record anim_frames_4k || fail "no result for anim_frames_4k"
  "$BP" -I "$ROOT/blender/anim/lanim_tool.py" compare-plugin "$ANIM/flag_75.lanim" "$ANIM/flag_75.lpack" "$TMP" --frames 15 --work "$TMP" --scale 2 2>/dev/null \
    | record anim_accuracy_4k || fail "no result for anim_accuracy_4k"
  rm -f "$TMP"/frame_*.f16
  "$H" animframes "$DBG" "$ANIM/flag_75.lpack" "$TMP" 15 2160 3840 2>/dev/null | record anim_frames_4k_debug || fail "no result for anim_frames_4k_debug"
  rm -f "$TMP"/frame_*.f16
  "$H" bench "$REL" "$ANIM/flag_75.lpack" 2160 3840 300 1 0 0 2>/dev/null | record anim_bench_4k || fail "no result for anim_bench_4k"
  if [ -f "$ANIM/flag_75_4k.lanim" ]; then
    "$H" bench "$REL" "$ANIM/flag_75_4k.lpack" 2160 3840 300 1 0 0 2>/dev/null | record anim_bench_4kpack || fail "no result for anim_bench_4kpack"
  fi
  # Loop Sync na takt: 1 beat pri 120 BPM (60 slicic loopa na sekundo pri 60 fps izhoda), skok faze takta
  "$H" animbeat "$REL" "$ANIM/flag_75.lpack" 2 120 3 2>/dev/null | record anim_beat || fail "no result for anim_beat"
  # dve instanci iste scene: en deljen predvajalnik (ena seja dekoderja)
  "$H" bench "$REL" "$ANIM/flag_75.lpack" 1080 1920 300 2 0 0 2>/dev/null | record anim_bench_2inst || fail "no result for anim_bench_2inst"
else
  echo "== anim: SKIPPED (no test packs in $ANIM)"
  echo '{"skipped": 1}' | record anim_skipped || fail "cannot record anim_skipped"
fi
echo "== bench"
"$H" bench "$REL" "$PACK" 1280 720 600 1 3 0 2>/dev/null | record bench_720p_dynamic || fail "no result for bench_720p_dynamic"
"$H" bench "$REL" "$PACK" 1280 720 600 1 0 2 2>/dev/null | record bench_720p_static || fail "no result for bench_720p_static"
"$H" bench "$REL" "$PACK" 1920 1080 600 1 0 0 2>/dev/null | record bench_1080p_dynamic || fail "no result for bench_1080p_dynamic"
"$H" bench "$REL" "$PACK" 1920 1080 600 2 0 0 2>/dev/null | record bench_1080p_2inst || fail "no result for bench_1080p_2inst"
rm -rf "$TMP"

python3 "$ROOT/tools/perf_eval.py"
status=$?
[ $status -eq 0 ] && date +%s > "$PERF/last_ok"
exit $status
