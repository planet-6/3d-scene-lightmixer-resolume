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
# Najmanjse povprecje izhoda bencha (sRGB 0..1): pod tem je slika prakticno crna in meritev
# ne bi merila mesanja passov
MIN_OUT_MEAN = 0.02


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

    def check(name, value, limit, ok=None, **extra):
        if ok is None:
            ok = value is not None and value <= limit
        row = {"check": name, "value": value, "limit": limit, "ok": ok}
        row.update(extra)
        rows.append(row)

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
    check("scenarios.load_stall_fails (no-progress log: none while loading, once on stall, again on new load)", sc.get("load_stall_fails"), 0)
    check("scenarios.glerror", sc.get("glerror"), 0)
    check("scenarios.process_fails", sc.get("process_fails"), 0)
    # Glavna pot: noben ProcessOpenGL ni padel, plugin ni javil rezervne poti (predpomnilnik,
    # shader, nalaganje, skupine, prosti tek ure) in ura sledi fazi hosta (ne privzetim 120 BPM)
    for lab in ("render_debug", "render_release"):
        d = res.get(lab, {})
        check(lab + ".glerror", d.get("glerror"), 0)
        check(lab + ".process_fails", d.get("process_fails"), 0)
        check(lab + ".fallback_logs", d.get("fallback_logs"), 0)
        check(lab + ".clock_not_live (1 = free-run)", None if not d else 1 - d.get("clock_live", 0), 0)
    for lab in ("twopass", "twopass_debug"):
        tp = res.get(lab, {})
        check(lab + ".fails (threshold, host state, viewport, Scene Fade, shared buffer, freed)", tp.get("twopass_fails"), 0)
        check(lab + ".max_diff (vs one pass; 1 LSB of 8 bits = 0.0039)", tp.get("twopass_max_diff"), budget["accuracy"]["twopass_max_diff"])
        check(lab + ".process_fails", tp.get("process_fails"), 0)
        check(lab + ".fallback_logs", tp.get("fallback_logs"), 0)
        check(lab + ".glerror", tp.get("glerror"), 0)
    lc = res.get("lifecycle", {})
    check("lifecycle.process_fails", lc.get("process_fails"), 0)
    check("lifecycle.fallback_logs", lc.get("fallback_logs"), 0)

    for lab in ("bench_720p_dynamic", "bench_720p_static", "bench_1080p_dynamic", "bench_1080p_2inst"):
        d = res.get(lab, {})
        alt = budget[lab].get("frame_ratio_or_frame_ms")
        for k, lim in budget[lab].items():
            if k == "frame_ratio_or_frame_ms":
                continue
            if k == "frame_ratio" and alt is not None:
                # Majhen floor (720p) pod obremenitvijo niha; razmerje pade samo, ce je tudi
                # absolutni cas frame-a plugina nad mejo (prava upocasnitev dvigne oboje).
                # Ime in meja vrstice ostaneta enaka, frame_ms je zraven v porocilu.
                v, fm = d.get(k), d.get("frame_ms")
                ok = v is not None and ( v <= lim or ( fm is not None and fm <= alt ) )
                check(lab + "." + k, v, lim, ok=ok, frame_ms=fm, frame_ms_limit=alt)
                continue
            check(lab + "." + k, d.get(k), lim)
        check(lab + ".glerror", d.get("glerror"), 0)
        # Je meritev merila pravo pot: brez padlih frame-ov in rezervnih poti, izhod ni crn,
        # dinamicni scenarij se spremeni v vsakem frame-u (ne kopija predpomnilnika), staticni nikoli
        check(lab + ".process_fails", d.get("process_fails"), 0)
        check(lab + ".fallback_logs", d.get("fallback_logs"), 0)
        check(lab + ".black_output (1 = black)", None if not d or "out_mean_min" not in d else (1 if d["out_mean_min"] < MIN_OUT_MEAN else 0), 0)
        if d and "verify_frames" in d:
            if d.get("scenario") == 2:
                check(lab + ".static_frames_changed", d["verify_changed"], 0)
            else:
                check(lab + ".dynamic_frames_unchanged", d["verify_frames"] - d["verify_changed"], 0)
        else:
            check(lab + ".verify (missing)", None, 0)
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

    # Animiran loop: samo, ce je perf_check nasel testne pakete (renders/flag_loop/anim); sicer vidna oznaka
    if "anim_skipped" in res:
        info.append("anim: SKIPPED (no test packs in renders/flag_loop/anim)")
    if "anim_reader" in res:
        an = budget["anim"]
        check("anim_reader.failed (good accepted, damaged rejected)", res["anim_reader"].get("failed"), 0)
        ref_on, lanim_on, ref_off, lanim_off = (res.get(k, {}) for k in ("anim_hash_ref", "anim_hash_off45", "anim_hash_ref0", "anim_hash_loop0"))
        scen = ("base", "master", "colors", "fx", "colfx", "flash", "tonemap", "blackout", "all")
        same = lambda a, b: bool(a.get("all")) and all(a.get(k) == b.get(k) for k in scen)
        clean = lambda d: d.get("process_fails", 1) + d.get("fallback_logs", 1)
        check("anim identity: Loop on, animated groups off (all scenario hashes)", 0 if same(ref_on, lanim_on) else 1, 0)
        check("anim identity: Loop off (all scenario hashes)", 0 if same(ref_off, lanim_off) else 1, 0)
        check("anim identity runs: process_fails + fallback_logs", sum(clean(d) for d in (ref_on, lanim_on, ref_off, lanim_off)), 0)
        check("anim Loop on run had a live player", 0 if lanim_on.get("blackout_loop", {}).get("players", 0) >= 1 else 1, 0)
        il = lanim_on.get("idle_loop", {})
        check("anim idle (3 s without animated pass): players + threads + sessions", il.get("players", 1) + il.get("threads", 1) + il.get("sessions", 1), 0)
        rm = lanim_on.get("resume_ms")
        check("anim resume after idle (ms to first frame)", rm, 500.0, ok=rm is not None and 0 <= rm <= 500.0)
        for lab in ("anim_frames_4k", "anim_frames_4k_debug"):
            d = res.get(lab, {})
            check(lab + ".failed + fallback_logs", d.get("failed", 1) + d.get("fallback_logs", 1), 0)
        d = res.get("anim_accuracy_4k", {})
        check("anim_accuracy_4k.mean_abs_err (two-pass, vs formula upscaled)", d.get("mean_abs_err"), an["mean_abs_err"])
        check("anim_accuracy_4k.max_abs_err", d.get("max_abs_err"), an["max_abs_err"])
        for lab, lim in (("anim_bench_4k", "frame_ratio_4k_soft"), ("anim_bench_4kpack", "frame_ratio_4kpack_soft")):
            b = res.get(lab)
            if b is None and lab == "anim_bench_4kpack":
                continue
            b = b or {}
            check(lab + ".loop running", 0 if b.get("loop_start_frame", -1) >= 0 else 1, 0)
            check(lab + ".frame_ratio (2160x3840)", b.get("frame_ratio"), an[lim])
            check(lab + ".process_fails + fallback_logs + glerror", b.get("process_fails", 1) + b.get("fallback_logs", 1) + b.get("glerror", 1), 0)
            check(lab + ".black_output (1 = black)", None if "out_mean_min" not in b else (1 if b["out_mean_min"] < MIN_OUT_MEAN else 0), 0)
            check(lab + ".dynamic_frames_unchanged", (b["verify_frames"] - b["verify_changed"]) if "verify_frames" in b else None, 0)
            td = b.get("twopass_draws")
            if lab == "anim_bench_4k":
                check(lab + ".two-pass draws (1080p pack in 4K)", td, 1, ok=td is not None and td > 0)
            else:
                check(lab + ".two-pass draws (4K pack in 4K: none)", td, 0, ok=td == 0)
            if b:
                info.append("%s: frame %.3f ms, floor %.3f ms" % (lab, b.get("frame_ms", 0), b.get("floor_frame_ms", 0)))
        bt = res.get("anim_beat", {})
        check("anim_beat.shown_not_wanted + fallback_logs", bt.get("shown_not_wanted", 1) + bt.get("fallback_logs", 1), 0, ok=bt.get("steady_frames", 0) > 0 and bt.get("shown_not_wanted", 1) + bt.get("fallback_logs", 1) == 0)
        check("anim_beat.speed (|requested - expected| frames)", abs(bt.get("want_advanced", 0) - bt.get("want_expected", 1e9)), 3.0)
        check("anim_beat.jump_frames_to_target", bt.get("jump_frames_to_target"), 3, ok=bt.get("jump_frames_to_target") is not None and 0 <= bt["jump_frames_to_target"] <= 3)
        b2 = res.get("anim_bench_2inst", {}).get("loop_running") or {}
        check("anim 2 instances: one shared decoder session", 0 if b2.get("sessions") == 1 and b2.get("players") == 1 else 1, 0)
        lp = lanim_off.get("blackout_loop", {})
        check("anim Loop off: players + threads + sessions", lp.get("players", 1) + lp.get("threads", 1) + lp.get("sessions", 1), 0)
        for lab in ("anim_frames_soft", "anim_frames_sharp", "anim_frames_debug"):
            d = res.get(lab, {})
            check(lab + ".failed + fallback_logs", d.get("failed", 1) + d.get("fallback_logs", 1), 0)
        for p in ("soft", "sharp"):
            d = res.get("anim_accuracy_" + p, {})
            check("anim_accuracy_%s.mean_abs_err (plugin vs tool formula)" % p, d.get("mean_abs_err"), an["mean_abs_err"])
            check("anim_accuracy_%s.max_abs_err" % p, d.get("max_abs_err"), an["max_abs_err"])
        for p in ("soft", "sharp"):
            d = res.get("anim_player_" + p, {})
            check("anim_player_%s.warmup_ok" % p, 0 if d.get("warmup_ok") == 1 else 1, 0)
            check("anim_player_%s.late + shown_wrong + no_frame + decode_errors" % p,
                  d.get("late", 1) + d.get("shown_wrong", 1) + d.get("no_frame", 1) + d.get("decode_errors", 1), 0)
            check("anim_player_%s.gl_vs_ffmpeg_bad_px" % p, d.get("gl_vs_ffmpeg_bad_px") if d.get("gl_vs_ffmpeg_checked_px", 0) > 0 else None, 0)
            check("anim_player_%s.integrity_bad" % p, d.get("integrity_bad") if d.get("integrity_checked", 0) > 0 else None, 0)
            dm = d.get("decoder_footprint_mb")
            check("anim_player_%s.decoder_footprint_mb" % p, dm, an["decoder_mb_" + p], ok=dm is not None and 0 < dm <= an["decoder_mb_" + p])
            check("anim_player_%s.lifecycle_cycles" % p, 12 - d.get("lifecycle_cycles", 0), 0)
            check("anim_player_%s.sessions_after_idle (clip not rendering)" % p, d.get("sessions_after_idle"), 0, ok=d.get("sessions_after_idle") == 0)
            check("anim_player_%s.lifecycle_growth_mb" % p, d.get("lifecycle_growth_mb"), an["lifecycle_growth_mb"])
            b = res.get("anim_bench_" + p, {})
            lab = "anim_bench_" + p
            check(lab + ".loop running", 0 if b.get("loop_start_frame", -1) >= 0 else 1, 0)
            check(lab + ".frame_ratio (1080x1920)", b.get("frame_ratio"), an["frame_ratio_" + p])
            check(lab + ".process_fails + fallback_logs + glerror", b.get("process_fails", 1) + b.get("fallback_logs", 1) + b.get("glerror", 1), 0)
            check(lab + ".black_output (1 = black)", None if "out_mean_min" not in b else (1 if b["out_mean_min"] < MIN_OUT_MEAN else 0), 0)
            check(lab + ".dynamic_frames_unchanged", (b["verify_frames"] - b["verify_changed"]) if "verify_frames" in b else None, 0)
            if b:
                info.append("%s: frame %.3f ms, floor %.3f ms" % (lab, b.get("frame_ms", 0), b.get("floor_frame_ms", 0)))

    ok = all(r["ok"] for r in rows)
    report = {"ok": ok, "pack_vram_mb": round(vram, 1), "checks": rows, "results": res}
    json.dump(report, open(os.path.join(PERF, "report.json"), "w"), indent=2)
    for r in rows:
        alt = "  (or frame_ms %s <= %s)" % (r["frame_ms"], r["frame_ms_limit"]) if "frame_ms_limit" in r else ""
        print("%-4s %-52s %10s  <= %s%s" % ("OK" if r["ok"] else "FAIL", r["check"], r["value"], r["limit"], alt))
    # Katera rezervna pot: perf_check zavrze stderr harnessa, zato prve vrstice pridejo iz porocila
    for lab, d in sorted(res.items()):
        if d.get("fallback_logs"):
            print("FALLBACK %s: %s" % (lab, d.get("fallback_first", "?")))
    for line in info:
        print("INFO", line)
    print("PERF CHECK:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


sys.exit(main())
