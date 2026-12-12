#!/bin/bash
# Hook Stop: ce se je koda plugina spremenila (.perf/dirty), pozene celoten tools/perf_check.sh
# (build, natancnost, GL stanje, puscanje, hitrost proti tools/perf_budget.json, ~10 s).
# PASS: pobrise oznako. FAIL: vrne 2, da Claude ne konca, dokler ne popravi.
# Ce je Claude ze nadaljeval zaradi tega hooka (stop_hook_active), ne blokira se enkrat,
# samo opozori (brez neskoncne zanke).
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
input=$(cat)
active=$(printf '%s' "$input" | jq -r '.stop_hook_active // false' 2>/dev/null)
[ -f "$ROOT/.perf/dirty" ] || exit 0
log="$ROOT/.perf/last_check.log"
if "$ROOT/tools/perf_check.sh" > "$log" 2>&1; then
  rm -f "$ROOT/.perf/dirty"
  n=$(grep -c '^OK ' "$log")
  printf '{"systemMessage": "perf_check: PASS (%s checks, log .perf/last_check.log)"}\n' "$n"
  exit 0
fi
summary=$(grep -E '^FAIL|PERF CHECK' "$log" | head -30)
if [ "$active" = "true" ]; then
  printf '{"systemMessage": "perf_check: FAIL again, see .perf/last_check.log"}\n'
  exit 0
fi
{ echo "perf_check FAIL (log: .perf/last_check.log):"; echo "$summary"; echo "Popravi, preden zakljucis."; } >&2
exit 2
