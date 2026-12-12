#!/bin/bash
# Hook PostToolUse (Edit/Write): hiter pregled urejene datoteke s tools/perf_lint.py.
# Ob krsitvi izpise probleme na stderr in vrne 2 (Claude dobi povratno informacijo in popravi).
# Ce je bila spremenjena koda plugina ali testov, oznaci .perf/dirty, da Stop hook pozene
# celoten perf_check.
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
f=$(jq -r '.tool_input.file_path // .tool_response.filePath // empty')
[ -z "$f" ] && exit 0
case "$f" in
  "$ROOT"/ffgl/LightPassMixer/src/*|"$ROOT"/ffgl/harness/*|"$ROOT"/ffgl/LightPassMixer/CMakeLists.txt|"$ROOT"/tools/*|"$ROOT"/blender/*.py) ;;
  *) exit 0 ;;
esac
case "$f" in *.cpp|*.h|*.mm|*.py|*.sh|*.txt|*.json) ;; *) exit 0 ;; esac
if ! out=$(python3 "$ROOT/tools/perf_lint.py" "$f" 2>&1); then
  echo "$out" >&2
  echo "Popravi zgornje probleme (pravila hitrosti v tools/perf_lint.py)." >&2
  exit 2
fi
case "$f" in
  "$ROOT"/ffgl/*|"$ROOT"/tools/perf_*|"$ROOT"/tools/compare_render.py|"$ROOT"/blender/export_pack.py)
    mkdir -p "$ROOT/.perf" && touch "$ROOT/.perf/dirty" ;;
esac
exit 0
