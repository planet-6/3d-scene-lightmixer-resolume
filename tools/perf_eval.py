#!/usr/bin/env python3
"""
Oceni rezultate tools/perf_check.sh glede na tools/perf_budget.json.
Vhod: .perf/results.jsonl (vrstice {"label": ..., ...}). Izhod: .perf/report.json in tabela na stdout.
Izhodna koda 0 = vse meje izpolnjene, 1 = vsaj ena krsitev.
"""

import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PERF = os.path.join(ROOT, ".perf")
PACK = os.path.join(ROOT, "renders", "passes", "temple.lpack")


def pack_vram_mb():
    """VRAM passov iz glave paketa (layers * layer_bytes)."""
    with open(PACK, "rb") as fh:
        head = fh.read(4096).split(b"\0")[0].decode("ascii")
    kv = dict(l.split(" ", 1) for l in head.splitlines() if " " in l)
    return int(kv["layers"]) * int(kv["layer_bytes"]) / 2**20


def main():
    budget = json.load(open(os.path.join(ROOT, "tools", "perf_budget.json")))
    res = {}
    for line in open(os.path.join(PERF, "results.jsonl")):
        d = json.loads(line)
        res[d.pop("label")] = d

    rows = []
    info = []

    def check(name, value, limit):
        ok = value is not None and value <= limit
        rows.append({"check": name, "value": value, "limit": limit, "ok": ok})

    for lab in ("compare_release_cached", "compare_release_direct", "compare_debug_cached", "compare_release_color"):
        d = res.get(lab, {})
        check(lab + ".mean_abs_err", d.get("mean_abs_err"), budget["accuracy"]["mean_abs_err"])
        check(lab + ".max_abs_err", d.get("max_abs_err"), budget["accuracy"]["max_abs_err"])
    check("effects_tests_failed", res.get("effects", {}).get("effects_tests_failed"), budget["effects_tests_failed"])
    check("fx_cpu_us_64_fixtures (plugin logic, no GL)", res.get("effects", {}).get("fx_cpu_us_64_fixtures"), budget["fx_cpu_us_64_fixtures"])
    sc = res.get("scenarios", {})
    check("scenarios.overlapping_groups_rejected (1 = yes)", None if not sc else 1 - sc.get("overlap_rejected", 0), 0)
    check("scenarios.stall_jump", sc.get("stall_jump"), 0.01)
    check("scenarios.restart_diff_own_look", sc.get("restart_diff_own"), 0.01)
    check("scenarios.return_diff", sc.get("return_diff"), 0.01)
    check("scenarios.fade_residual", sc.get("fade_residual"), 1e-6)
    check("scenarios.low_fps_no_progress (1 = frozen)", None if not sc else (1 if sc.get("low_fps_progress", 0) < 0.02 else 0), 0)
    check("scenarios.ui_fails (Arena names, visibility, value text)", sc.get("ui_fails"), 0)
    check("scenarios.all_color_100_equals_group_colours", sc.get("all_color_diff"), 0.01)
    check("scenarios.all_color_50_no_effect (1 = same as white)", None if not sc else (1 if sc.get("all_half_from_white", 0) < 0.05 else 0), 0)
    check("scenarios.chase_color_a_exact", sc.get("chase_a_diff"), 0.01)
    check("scenarios.chase_color_b_no_effect (1 = phase ignored)", None if not sc else (1 if sc.get("chase_b_moved", 0) < 0.05 else 0), 0)
    check("scenarios.ab_palette_ignores_group_bri (1 = yes)", None if not sc else (1 if sc.get("ab_bri_dims", 0) < 0.005 else 0), 0)
    check("scenarios.scene_switch_fails (no black, reload, keep on error, size limit)", sc.get("scene_switch_fails"), 0)
    check("scenarios.scene_fade_fails (crossfade mixes, ends, 0 = cut)", sc.get("scene_fade_fails"), 0)
    check("scenarios.glerror", sc.get("glerror"), 0)
    for lab in ("render_debug", "render_release"):
        check(lab + ".glerror", res.get(lab, {}).get("glerror"), 0)

    for lab in ("bench_720p_dynamic", "bench_720p_static", "bench_1080p_dynamic", "bench_1080p_2inst"):
        d = res.get(lab, {})
        for k, lim in budget[lab].items():
            check(lab + "." + k, d.get(k), lim)
        check(lab + ".glerror", d.get("glerror"), 0)
        if d:
            info.append("%s: frame %.3f ms, floor %.3f ms, gpu(query) %.3f ms, cpu wall p95 %.3f ms" % (lab, d.get("frame_ms", 0), d.get("floor_frame_ms", 0), d.get("gpu_ms_mean", 0), d.get("cpu_ms_p95", 0)))

    mem = budget["memory"]
    vram = pack_vram_mb()
    for lab in ("bench_720p_dynamic", "bench_1080p_dynamic"):
        d = res.get(lab, {})
        if d:
            cache = d["width"] * d["height"] * 4 / 2**20
            check(lab + ".scene_footprint_mb", round(d["footprint_loaded_mb"] - d["footprint_warm_mb"], 1),
                  round(vram + cache + mem["scene_overhead_mb"], 1))
    d1, d2 = res.get("bench_1080p_dynamic"), res.get("bench_1080p_2inst")
    if d1 and d2:
        extra = (d2["footprint_loaded_mb"] - d2["footprint_warm_mb"]) - (d1["footprint_loaded_mb"] - d1["footprint_warm_mb"])
        check("second_instance_extra_mb (scene shared)", round(extra, 1), mem["second_instance_extra_mb"])
    d = res.get("bench_720p_dynamic", {})
    if d:
        check("reload_growth_mb", round(d["footprint_reloaded_mb"] - d["footprint_loaded_mb"], 1), mem["reload_growth_mb"])
    check("lifecycle_growth_mb", res.get("lifecycle", {}).get("growth_mb"), mem["lifecycle_growth_mb"])

    ok = all(r["ok"] for r in rows)
    report = {"ok": ok, "pack_vram_mb": round(vram, 1), "checks": rows, "results": res}
    json.dump(report, open(os.path.join(PERF, "report.json"), "w"), indent=2)
    for r in rows:
        print("%-4s %-52s %10s  <= %s" % ("OK" if r["ok"] else "FAIL", r["check"], r["value"], r["limit"]))
    for line in info:
        print("INFO", line)
    print("PERF CHECK:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


sys.exit(main())
