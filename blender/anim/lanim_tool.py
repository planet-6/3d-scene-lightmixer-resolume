"""
Orodje za animirane loope LightPassMixer: iz renderjev scene naredi .lpack (casovno povprecje, DC) in .lanim
(animiran ostanek) za profil 75 ali 100 (odstotek locljivosti jedra). Staticni postopek (blender/export_pack.py) ostane nespremenjen.

Renderji (vsak z blender/render/render_loop.sh, EXTRA_PY, KEEP_GUIDES; vse skupaj naredi tools/make_loop.sh):
  --base   podloga: nekaj polnih slicic (npr. 5 enako razmaknjenih), z vodili v base/guides
  --core   jedro: izrez okoli gibanja, VSAKA slicica loopa, animiran seed (profil 100: 100 %, profil 75: 75 %), z vodili
  --scout  izvidnik: cela slika v 1/4 locljivosti, vsaka druga slicica (datoteke 0001, 0003, ... ob jedru 0001, 0002, ...)

Zagon (Blenderjev Python):
  python3.13 -I blender/anim/lanim_tool.py build --profile 75 --base B --core C --scout S --crop 240,384,624,1104 \
      --blend scena.blend --groups groups.json --ratio-passes flag_up,flag_down --out scena.lpack --work ZACASNA_MAPA
  python3.13 -I blender/anim/lanim_tool.py check scena.lanim scena.lpack
  python3.13 -I blender/anim/lanim_tool.py selftest
Vmesne datoteke gredo samo v --work (nikoli v ~/Documents). Izhod: scena.lpack in scena.lanim (ista osnova imena),
porocilo report.json v --work.
"""
import argparse
import ast
import glob
import hashlib
import json
import os
import sys
import time

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lanim_compose as LC  # noqa: E402
import lanim_core as C  # noqa: E402
import lanim_format as LF  # noqa: E402
import lanim_preview as LP  # noqa: E402

# Profil = odstotek locljivosti jedra proti izrezu paketa: 75 (4:2:0, QP 4, ~2 MB/s) in 100 (4:4:4, QP 0, ~6,4 MB/s)
PROFILES = {"75": {"chroma": 420, "qp": 4, "scale": 0.75}, "100": {"chroma": 444, "qp": 0, "scale": 1.0}}
DATA_ALIGN = 4096


def log(msg):
    print("[%s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def load_groups(path, available):
    """groups.json: {"Skupina": ["sloj", ...], ...} ali scene.json iz verify_passes.py. Vrne [(ime, [sloji])]."""
    g = json.load(open(path))
    if isinstance(g, dict) and "groups" in g:
        groups = [(x["name"], [f["id"] for f in x["fixtures"]]) for x in g["groups"]]
    else:
        groups = [(k, list(v)) for k, v in g.items()]
    layers = [n for _, ls in groups for n in ls]
    missing = [n for n in layers if n not in available]
    if missing:
        raise SystemExit("layers from %s are missing in the renders: %s" % (path, missing))
    if len(set(layers)) != len(layers):
        raise SystemExit("layer in more than one group")
    return groups


# ---------------------------------------------------------------- paket .lpack (format LPK1, kot export_pack.py)
def write_lpack(path, groups, dcs, W, H):
    """Zapise .lpack iz slik DC (q9e5) po vrsti skupin. Vrne (sha256 podatkov, bajti podatkov)."""
    layers = [n for _, ls in groups for n in ls]
    lb = W * H * 4
    lines = ["LPK1", "width %d" % W, "height %d" % H, "format rgb9e5", "data_offset %d" % DATA_ALIGN, "layer_bytes %d" % lb,
             "layers %d" % len(layers)] + ["layer %s" % n for n in layers] + ["groups %d" % len(groups)]
    first = 0
    for name, ls in groups:
        lines.append("group %d %d %s" % (first, len(ls), name))
        first += len(ls)
    lines.append("end")
    text = "\n".join(lines) + "\n"
    if len(layers) > 64 or len(groups) > 8 or len(layers) * lb > 3 << 30 or W > 8192 or H > 8192:
        raise SystemExit("pack: at most 64 layers, 8 groups, 3 GiB of data, 8192 px (as in export_pack.py)")
    if not text.isascii() or len(text) > DATA_ALIGN:
        raise SystemExit("pack header: group and layer names must be ASCII, header at most %d B" % DATA_ALIGN)
    text = text.encode("ascii")
    h = hashlib.sha256()
    with open(path + ".tmp", "wb") as f:
        f.write(text + b"\0" * (DATA_ALIGN - len(text)))
        for n in layers:
            b = C.pack_rgb9e5(dcs[n][::-1]).tobytes()      # paket ima vrstice od spodaj navzgor
            h.update(b)
            f.write(b)
    os.replace(path + ".tmp", path)
    return h.hexdigest(), lb * len(layers)


def read_lpack_info(path):
    raw = open(path, "rb").read(DATA_ALIGN)
    info = {"layers": []}
    for line in raw.split(b"\0")[0].decode("ascii").split("\n"):
        k, _, v = line.partition(" ")
        if k in ("width", "height", "data_offset", "layer_bytes"):
            info[k] = int(v)
        elif k == "layer":
            info["layers"].append(v)
    info["data_bytes"] = info["layer_bytes"] * len(info["layers"])
    return info


def lpack_dc(path, info):
    """DC slojev iz paketa (vrstica 0 = vrh), kot jih vidi plugin."""
    W, H = info["width"], info["height"]
    out = {}
    with open(path, "rb") as f:
        for i, n in enumerate(info["layers"]):
            f.seek(info["data_offset"] + i * info["layer_bytes"])
            p = np.frombuffer(f.read(info["layer_bytes"]), "<u4").reshape(H, W)
            out[n] = C.unpack_rgb9e5(p)[::-1].copy()
    return out


# ---------------------------------------------------------------- build
def auto_band_rows(nf, w, budget_mb=3000):
    """Visina pasu (vrstice jedra) za sestavo, da vrh procesa ostane pod budget_mb. Meritev (profil 75, 150 slicic,
    jedro sirine 468 px): ~0,9 GB osnova in ~140 B na piksel slicice v pasu z robom 2 x 48 vrstic (tu z rezervo 180 B).
    Izhod je bit-identicen za vsako visino pasu (preverjeno 256, 128, 64), vpliva samo na pomnilnik in cas.
    Kratki loopi (30 slicic) ostanejo pri 256."""
    rows = int((budget_mb - 900) * 1e6 / (180.0 * nf * w)) - 96
    return max(16, min(256, rows // 16 * 16))


def check_work(work, a, files):
    """Delovna mapa hrani vmesne rezultate ene gradnje (nadaljevanje po prekinitvi). Ce je bila narejena z drugimi
    argumenti ali vhodi, je ne uporabimo (sicer bi tiho vzeli stare rezultate)."""
    fp = {"profile": a.profile, "crop": a.crop, "fps": a.fps, "band_rows": a.band_rows, "ratio": a.ratio_passes, "anim": a.anim_passes,
          "files": [[os.path.abspath(p), os.path.getsize(p), int(os.path.getmtime(p))] for p in files]}
    path = os.path.join(work, "fingerprint.json")
    if os.path.exists(path):
        if json.load(open(path)) != json.loads(json.dumps(fp)):
            raise SystemExit("--work %s contains intermediate results of another build (different arguments or renders): "
                             "use a new empty folder" % work)
    elif os.listdir(work):
        raise SystemExit("--work %s is not empty and not from this build: use a new empty folder" % work)
    else:
        json.dump(fp, open(path, "w"), indent=1)


def cmd_build(a):
    C.start_guard(a.limit_mb)
    t_start = time.time()
    prof = PROFILES[a.profile]
    work = os.path.abspath(a.work)
    os.makedirs(work, exist_ok=True)
    out_lpack = os.path.abspath(a.out)
    if not out_lpack.endswith(".lpack"):
        raise SystemExit("--out must be a .lpack path")
    out_lanim = out_lpack[:-len(".lpack")] + ".lanim"
    x0, y0, wf, hf = [int(v) for v in a.crop.split(",")]
    crop = (x0, y0, wf, hf)
    bf, cf, sf = LC.frames_in(a.base), LC.frames_in(a.core), LC.frames_in(a.scout)
    nf = len(cf)
    if [LC.frame_no(p) for p in sf] != [LC.frame_no(p) for p in cf[::2]]:
        raise SystemExit("scout must have every second core frame (0001, 0003, ...)")
    if a.band_rows <= 0:
        a.band_rows = auto_band_rows(nf, C.image_size(cf[0], LC.passes_in(cf[0])[0])[0])
    check_work(work, a, bf + cf + sf + sorted(glob.glob(os.path.join(a.base, "guides", "*.exr"))) +
               sorted(glob.glob(os.path.join(a.core, "guides", "*.exr"))) + [a.blend, a.groups])
    passes = LC.passes_in(cf[0])
    groups = load_groups(a.groups, set(passes))
    layers = [n for _, ls in groups for n in ls]
    W, H = C.image_size(bf[0], layers[0])
    if not (wf > 0 and hf > 0 and 0 <= x0 and 0 <= y0 and x0 + wf <= W and y0 + hf <= H):
        raise SystemExit("--crop %s is not inside pack %dx%d" % (a.crop, W, H))
    cw, ch = C.image_size(cf[0], layers[0])
    if abs(cw / float(wf) - ch / float(hf)) > 1e-6 or cw > wf:
        raise SystemExit("core %dx%d does not match crop %dx%d (same scale in both directions, at most 100 %%)" % (cw, ch, wf, hf))
    if abs(cw / float(wf) - prof["scale"]) > 0.01:
        raise SystemExit("--profile %s expects the core at %s %% of the crop, core is at %.0f %% (%dx%d for crop %dx%d)"
                         % (a.profile, a.profile, 100.0 * cw / wf, cw, ch, wf, hf))
    bands = LC.Bands(nf, a.fps)
    rep = {"profile": a.profile, "band_rows": a.band_rows, "frames": nf, "fps": a.fps, "crop": crop, "pack": [W, H], "layers": layers,
           "bands": {"k3": bands.k3, "hi": bands.hi, "noise": bands.noise}}
    log("%s: %d frames, %d passes, pack %dx%d, crop %s, band %d rows" % (a.profile, nf, len(layers), W, H, crop, a.band_rows))
    only = [n for n in a.only.split(",") if n]
    anim_only = [n for n in a.anim_passes.split(",") if n]
    if [n for n in anim_only if n not in layers]:
        raise SystemExit("--anim-passes: %s is not a scene pass" % [n for n in anim_only if n not in layers])

    # 1. DC: povprecja surovih slik in en denoise na pass
    dcin = os.path.join(work, "dc_in")
    if not os.path.exists(os.path.join(dcin, "dc_inputs.json")):
        LC.write_dc_inputs(a.base, a.core, crop, a.profile == "100", layers, dcin, log)
    den = os.path.join(work, "dc_den")
    LC.run_denoise(a.blend, dcin, layers, den, a.limit_mb, os.path.join(work, "denoise.log"), log)
    log("DC ready, peak %.0f MB" % C.peak_mb())

    # 2. sestava po passih (pasovi vrstic)
    comp = os.path.join(work, "comp")
    os.makedirs(comp, exist_ok=True)
    metas, dcs = {}, {}
    for name in (only or layers):
        mp = os.path.join(comp, name + "_meta.json")
        full = LC.load_denoised(den, name)
        if full.shape[:2] != (H, W):
            raise SystemExit("DC %s has size %s" % (name, full.shape))
        if anim_only and name not in anim_only:
            # pass brez animacije (--anim-passes): DC brez mehkega robnega pasu, brez ostanka
            meta = {"name": name, "static": True, "excluded": True}
            dc2 = C.q9e5(full[y0:y0 + hf, x0:x0 + wf])
        elif os.path.exists(mp):
            meta = json.load(open(mp))
            dc2 = np.load(os.path.join(comp, name + "_dc2.npy"))
        else:
            t0 = time.time()
            r = LC.compose_pass(name, cf, full[y0:y0 + hf, x0:x0 + wf], a.profile, bands, comp, a.band_rows, log)
            meta, dc2 = r["meta"], r["DC2"]
            meta["seconds"] = round(time.time() - t0, 1)
            np.save(os.path.join(comp, name + "_dc2.npy"), dc2)
            json.dump(meta, open(mp, "w"), indent=1)
        full[y0:y0 + hf, x0:x0 + wf] = dc2
        dcs[name] = C.q9e5(full)
        metas[name] = meta
        log("%s: %s, peak %.0f MB" % (name, "excluded (--anim-passes)" if meta.get("excluded") else "static" if meta["static"] else
                                     "M %.3f E30 %.3f emax %.4g peak %.4g (%.0f s)" % (meta["M_frac"], meta["E30_frac"], meta["emax"], meta["peak"],
                                                                                    meta.get("seconds", 0)), C.peak_mb()))
    rep["passes"] = metas
    if only:
        log("--only: done after compose, peak %.0f MB" % C.peak_mb())
        return

    # 3. tesni pravokotniki in ploscice razmerja
    sub = prof["chroma"] == 420
    entries, sources = [], {}
    for name in layers:
        if metas[name]["static"]:
            continue
        Yp, Cb, Cr = LC.load_planes(comp, name)
        sources[(name, "core")] = LF.TileSource(Yp, Cb, Cr)
        sc = metas[name]["sc"]
        for r in LF.rects_for(LF.nonzero_codes(Yp, Cb, Cr, sub)):
            entries.append({"layer": name, "kind": "core", "origin": [x0, y0], "scale": sc, "rect": list(r),
                            "emax": metas[name]["emax"], "peak": metas[name]["peak"]})
    ratio_names = [n for n in a.ratio_passes.split(",") if n]
    rep["ratio_skipped"] = {}                      # ime passa -> razlog: static_core ali zero_ratio
    for name in ratio_names:
        if name not in layers:
            raise SystemExit("--ratio-passes: %s is not a scene pass" % name)
        if metas[name]["static"]:
            # format .lanim dovoli razmerje samo ob vnosu jedra istega passa (LanimFile.cpp): odboj tega passa
            # zunaj izreza v paketu ne bo animiran
            rep["ratio_skipped"][name] = "static_core"
            log("WARNING %s: reflection outside the crop but no animation in the core: skipping the ratio, "
                "the reflection will be static in the pack (larger crop or --anim-passes)" % name)
            continue
        m = np.load(os.path.join(comp, name + "_msoft.npy"))
        V, s = LC.ratio_tile(sf, name, nf, bands, m, crop, (H, W))
        vmax = float(np.abs(V).max())
        if vmax <= 0:
            rep["ratio_skipped"][name] = "zero_ratio"
            log("WARNING %s: reflection ratio is zero (F-test gate closed), skipping" % name)
            continue
        Yc = np.clip(np.round(512 + 511 * V / vmax), 0, 1023).astype("<u2")
        cs = (nf, Yc.shape[1] // 2, Yc.shape[2] // 2) if sub else Yc.shape
        neutral = np.full(cs, 512, "<u2")
        sources[(name, "ratio")] = LF.TileSource(Yc, neutral, neutral)
        for r in LF.rects_for((Yc != 512).any(axis=0)):
            entries.append({"layer": name, "kind": "ratio", "origin": [0, 0], "scale": s, "rect": list(r), "emax": vmax, "peak": 0.0})
        log("%s: ratio vmax %.4g" % (name, vmax))
    if not entries:
        raise SystemExit("no pass has motion: animation not needed (use the static procedure)")
    pos, Wa, Ha = LF.pack([(i, e["rect"][2], e["rect"][3]) for i, e in enumerate(entries)])
    for i, e in enumerate(entries):
        e["atlas"] = [int(pos[i][0]), int(pos[i][1])]
    rep["atlas"] = [Wa, Ha]
    rep["atlas_Mpix"] = round(Wa * Ha / 1e6, 3)
    rep["rects"] = len(entries)
    log("atlas %dx%d (%.2f Mpix), %d rectangles" % (Wa, Ha, Wa * Ha / 1e6, len(entries)))

    # 4. kodiranje (samo I, stalen QP)
    hevc = os.path.join(work, "atlas.hevc")
    t0 = time.time()
    LF.encode_atlas(nf, lambda t: LF.atlas_frame(t, entries, sources, Wa, Ha, sub), Wa, Ha, sub, prof["qp"], hevc, a.fps)
    rep["encode_s"] = round(time.time() - t0, 1)
    rep["hevc_profile_level"] = LF.hevc_profile_level(hevc)
    params, frames = LF.hevc_to_frames(open(hevc, "rb").read())
    if len(frames) != nf:
        raise SystemExit("encoder produced %d frames instead of %d" % (len(frames), nf))

    # 5. paket in .lanim
    if a.pack_scale < 1:
        raise SystemExit("--pack-scale must be 1 or more")
    if a.pack_scale != 1:
        # testno vozilo za 4K (P6): paket N-krat vecji (DC bilinearno povecan, kot ga plugin pokaze na vecjem izhodu),
        # ostanek ostane v locljivosti renderja (merilo ploscic / N, izvor x N); pravi 4K paket pride iz 4K podloge
        N = a.pack_scale
        for n in dcs:
            dcs[n] = C.q9e5(C.resize(dcs[n], H * N, W * N, "bil"))
        for e in entries:
            e["origin"] = [e["origin"][0] * N, e["origin"][1] * N]
            e["scale"] = e["scale"] / N
        W, H = W * N, H * N
        rep["pack_scale"] = N
    sha, nbytes = write_lpack(out_lpack, groups, dcs, W, H)
    head = {"lpack_width": W, "lpack_height": H, "lpack_layers": len(layers), "lpack_data_bytes": nbytes, "lpack_sha256": sha,
            "frames": nf, "fps": a.fps, "profile": a.profile, "codec": "hevc", "chroma": prof["chroma"], "bit_depth": 10,
            "range": "full", "matrix": "bt709", "curve": "gamma2.4", "dead_zone": 1, "atlas": [Wa, Ha]}
    size = LF.write_lanim(out_lanim, head, entries, params, frames)
    rep["lanim_bytes"] = size
    rep["MB_per_s"] = round(size / 1e6 / (nf / float(a.fps)), 3)
    log("%s: %.2f MB (%.2f MB/s), %s" % (out_lanim, size / 1e6, rep["MB_per_s"], rep["hevc_profile_level"]))

    # 6. preverba: branje, dekodiranje, napaka kodeka v vrstnem redu plugina
    rep["check"] = verify(out_lanim, out_lpack, work, sources=sources, comp=comp, metas=metas) if a.pack_scale == 1 else \
        verify(out_lanim, out_lpack, work)
    rep["seconds"] = round(time.time() - t_start, 1)
    rep["peak_mb"] = round(C.peak_mb())
    LF.dump_json(os.path.join(work, "report.json"), rep)
    log("done: %.0f s, peak %.0f MB, report %s" % (rep["seconds"], rep["peak_mb"], os.path.join(work, "report.json")))


# ---------------------------------------------------------------- preverba
def verify(lanim_path, lpack_path, work, sources=None, comp=None, metas=None):
    """Prebere .lanim, preveri vezavo na .lpack, dekodira in (ce so dane ravnine pred kodekom) izmeri napako
    kodeka v vrstnem redu plugina na izrezu jedra. Dekodirana datoteka v work se vedno pobrise."""
    lan = LF.read_lanim(lanim_path)
    hd = lan["head"]
    info = read_lpack_info(lpack_path)
    sha = C.sha256_range(lpack_path, info["data_offset"], info["data_bytes"])
    rep = {"lpack_binding_ok": sha == hd["lpack_sha256"] and info["width"] == hd["lpack_width"] and info["height"] == hd["lpack_height"]}
    if not rep["lpack_binding_ok"]:
        raise SystemExit(".lanim does not belong to this .lpack")
    dec_path = os.path.join(work, "atlas_dec.yuv")
    try:
        D = LF.decode_frames(lan, dec_path)
        return _verify_decoded(lan, D, lpack_path, info, rep, sources, comp, metas)
    finally:
        if os.path.exists(dec_path):
            os.remove(dec_path)


def _verify_decoded(lan, D, lpack_path, info, rep, sources, comp, metas):
    hd = lan["head"]
    sub = hd["chroma"] == 420
    nf = hd["frames"]
    dcs = lpack_dc(lpack_path, info)
    ebl = {}
    for e in lan["entries"]:
        ebl.setdefault(e["layer"], []).append(e)
    if sources is None:
        rep["decoded_frames"] = nf
        return rep
    core = [e for e in lan["entries"] if e["kind"] == "core"]
    x0, y0 = core[0]["origin"]
    sc0 = core[0]["scale"]
    hf = int(round(np.asarray(sources[(core[0]["layer"], "core")].Y).shape[1] / sc0))
    wf = int(round(np.asarray(sources[(core[0]["layer"], "core")].Y).shape[2] / sc0))
    region = (y0, y0 + hf, x0, x0 + wf)
    Wa, Ha = hd["atlas"]
    # obmocja za utripanje: robni pas (unija E30) in gladko gibanje (m > 0,5 brez robnega pasu)
    edge = np.zeros((hf, wf), bool)
    zone = np.zeros((hf, wf), bool)
    covered = np.zeros((hf, wf), bool)
    for name, meta in metas.items():
        if meta["static"]:
            continue
        e30 = np.load(os.path.join(comp, name + "_e30.npy")).astype(np.float32)
        m = np.load(os.path.join(comp, name + "_msoft.npy"))
        edge |= C.resize(e30, hf, wf, "bil") > 0.5
        zone |= C.resize(m, hf, wf, "bil") > 0.5
    for e in lan["entries"]:
        # piksli paketa, ki jih pravokotnik (razsirjen za 1 teksel) lahko doseze, v koordinatah izreza
        s = e["scale"]
        ox, oy = e["origin"]
        rx, ry, rw, rh = e["rect"]
        ya = max(0, int(np.floor(oy + (ry - 1) / s)) - 1 - y0)
        yb = max(0, int(np.ceil(oy + (ry + rh + 1) / s)) + 1 - y0)
        xa = max(0, int(np.floor(ox + (rx - 1) / s)) - 1 - x0)
        xb = max(0, int(np.ceil(ox + (rx + rw + 1) / s)) + 1 - x0)
        covered[ya:yb, xa:xb] = True
    smooth = zone & ~C.dilate(edge, 4)
    acc = {g: [np.zeros((hf, wf, 3)), np.zeros((hf, wf, 3))] for g in (1, 4)}
    errs = {1: [], 4: []}
    static_max = 0.0
    dc_sum = sum(d[region[0]:region[1], region[2]:region[3]] for d in dcs.values())
    for t in range(nf):
        pre = LF.atlas_frame(t, lan["entries"], sources, Wa, Ha, sub)
        post = (D[0][t], D[1][t], D[2][t])
        sp = LP.sum_frame(dcs, ebl, pre, sub, hd["dead_zone"], region)
        so = LP.sum_frame(dcs, ebl, post, sub, hd["dead_zone"], region)
        static_max = max(static_max, float(np.abs(so - dc_sum)[~covered].max()) if (~covered).any() else 0.0)
        for g in (1, 4):
            d = C.srgb8(so * g) - C.srgb8(sp * g)
            acc[g][0] += d
            acc[g][1] += d * d
            if t % 3 == 0:
                errs[g].append(np.abs(d).max(axis=-1).ravel())
    for g in (1, 4):
        rep["codec_err_sum_x%d" % g] = C.pct(np.concatenate(errs[g]))
        std = np.sqrt(np.maximum(acc[g][1] / nf - (acc[g][0] / nf) ** 2, 0)).max(axis=-1)
        rep["codec_flicker_x%d" % g] = {"smooth_p99": round(float(np.percentile(std[smooth], 99)), 3) if smooth.any() else None,
                                        "edge_p99": round(float(np.percentile(std[edge], 99)), 3) if edge.any() else None,
                                        "core_p99": round(float(np.percentile(std, 99)), 3)}
    rep["static_outside_rects_max_abs"] = static_max
    rep["smooth_frac"] = round(float(smooth.mean()), 4)
    rep["edge_frac"] = round(float(edge.mean()), 4)
    log("check: %s" % json.dumps(rep))
    return rep


def cmd_check(a):
    C.start_guard(a.limit_mb)
    work = os.path.abspath(a.work)
    os.makedirs(work, exist_ok=True)
    print(json.dumps(verify(a.lanim, a.lpack, work)))


def cmd_decode(a):
    """Vse slicice .lanim, dekodirane z ffmpeg, v surove ravnine (uint16, 10 bit spodaj): referenca za teste plugina."""
    lan = LF.read_lanim(a.lanim)
    LF.decode_frames(lan, a.out)
    hd = lan["head"]
    print(json.dumps({"frames": hd["frames"], "atlas": hd["atlas"], "chroma": hd["chroma"], "path": a.out}))


def srgb_encode(c):
    """Kot srgbEncode v shaderju plugina (izhod 0..1)."""
    c = np.clip(c, 0.0, 1.0)
    return np.where(c < 0.0031308, c * 12.92, 1.055 * np.power(c, 1 / 2.4) - 0.055)


def cmd_compare_plugin(a):
    """Slicice, ki jih je izrisal plugin (lpm_harness animframes, lokalno orodje za razvoj, ni v gitu: RGBA16F, vrstice od spodaj), proti formuli orodja
    na slicicah, dekodiranih z ffmpeg (vse luci bele, Clip, brez ditherja). Meje kot test plugina (perf_budget.json)."""
    C.start_guard(a.limit_mb)
    lan = LF.read_lanim(a.lanim)
    hd = lan["head"]
    info = read_lpack_info(a.lpack)
    dcs = lpack_dc(a.lpack, info)
    ebl = {}
    for e in lan["entries"]:
        ebl.setdefault(e["layer"], []).append(e)
    work = os.path.abspath(a.work)
    os.makedirs(work, exist_ok=True)
    dec_path = os.path.join(work, "cmp_dec.yuv")
    rep = {"frames": {}}
    H, W = info["height"], info["width"]
    try:
        D = LF.decode_frames(lan, dec_path)
        sub = hd["chroma"] == 420
        for k in [int(x) for x in a.frames.split(",")]:
            Ho, Wo = H * a.scale, W * a.scale
            raw = np.fromfile(os.path.join(a.rawdir, "frame_%d.f16" % k), "<f2").reshape(Ho, Wo, 4)[::-1, :, :3].astype(np.float32)
            # izhod vecji od paketa: plugin animirano vsoto izracuna v locljivosti paketa in jo enkrat poveca (bilinearno)
            up = (lambda x: C.resize(x, Ho, Wo, "bil")) if a.scale != 1 else (lambda x: x)
            exp = srgb_encode(up(LP.sum_frame(dcs, ebl, (D[0][k], D[1][k], D[2][k]), sub, hd["dead_zone"])))
            stat = srgb_encode(up(sum(dcs.values())))
            d = np.abs(raw - exp)
            moving = np.abs(exp - stat).max(axis=-1) > 0
            rep["frames"][k] = {"mean_abs_err": round(float(d.mean()), 6), "max_abs_err": round(float(d.max()), 5),
                                "p99_99_abs_err": round(float(np.percentile(d.max(axis=-1), 99.99)), 5),
                                "moving_frac": round(float(moving.mean()), 4),
                                "max_err_moving": round(float(d[moving].max()), 5) if moving.any() else None,
                                "max_err_static": round(float(d[~moving].max()), 5)}
    finally:
        if os.path.exists(dec_path):
            os.remove(dec_path)
    rep["mean_abs_err"] = max(v["mean_abs_err"] for v in rep["frames"].values())
    rep["max_abs_err"] = max(v["max_abs_err"] for v in rep["frames"].values())
    rep["pass"] = rep["mean_abs_err"] <= a.max_mean and rep["max_abs_err"] <= a.max_abs
    print(json.dumps(rep))
    if not rep["pass"]:
        sys.exit(1)


# ---------------------------------------------------------------- selftest
def cmd_selftest(a):
    """RGB9E5 enako kot export_pack.py, pravokotniki se ne dotikajo, pisanje in branje .lanim."""
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    src = open(os.path.join(root, "blender", "export_pack.py")).read()
    fn = next(n for n in ast.parse(src).body if isinstance(n, ast.FunctionDef) and n.name == "pack_rgb9e5")
    ns = {"np": np}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "export_pack", "exec"), ns)
    rng = np.random.default_rng(1)
    x = (rng.random((4096, 3)) ** 4 * 70.0).astype(np.float32)
    x[::7] = 0
    x[1::11] *= 1e-6
    assert np.array_equal(ns["pack_rgb9e5"](x), C.pack_rgb9e5(x)), "pack_rgb9e5 differs from export_pack.py"
    nz = np.zeros((200, 300), bool)
    nz[10:40, 10:40] = True
    nz[40:60, 40:100] = True          # se dotika prvega: mora se zdruziti
    nz[150:190, 250:290] = True
    rs = LF.rects_for(nz)
    for i in range(len(rs)):
        for j in range(i + 1, len(rs)):
            a_, b_ = rs[i], rs[j]
            gapx = max(b_[0] - (a_[0] + a_[2]), a_[0] - (b_[0] + b_[2]))
            gapy = max(b_[1] - (a_[1] + a_[3]), a_[1] - (b_[1] + b_[3]))
            assert max(gapx, gapy) >= 16, ("rectangles touch", rs)
    cover = np.zeros_like(nz)
    for (x_, y_, w_, h_) in rs:
        cover[y_:y_ + h_, x_:x_ + w_] = True
    assert (cover | ~nz).all(), "rectangles do not cover the content"
    print("SELFTEST OK", rs)


def main():
    ap = argparse.ArgumentParser(prog="lanim_tool.py")
    sp = ap.add_subparsers(dest="cmd", required=True)
    b = sp.add_parser("build")
    b.add_argument("--profile", choices=sorted(PROFILES), required=True)
    b.add_argument("--base", required=True)
    b.add_argument("--core", required=True)
    b.add_argument("--scout", required=True)
    b.add_argument("--crop", required=True, help="x0,y0,width,height of the core crop in pack pixels")
    b.add_argument("--blend", required=True, help="scene (Denoise node settings), not saved")
    b.add_argument("--groups", required=True, help="groups.json or scene.json (verify_passes.py)")
    b.add_argument("--ratio-passes", default="", help="passes with a reflection outside the core (e.g. flag_up,flag_down)")
    b.add_argument("--anim-passes", default="", help="only these passes are animated (default: all with motion)")
    b.add_argument("--pack-scale", type=int, default=1, help="4K test: pack N times larger than the render (DC upscaled)")
    b.add_argument("--out", required=True)
    b.add_argument("--work", required=True)
    b.add_argument("--fps", type=int, default=30)
    b.add_argument("--band-rows", type=int, default=0, help="composition band height in core rows; 0 = automatic by memory")
    b.add_argument("--limit-mb", type=int, default=5500)
    b.add_argument("--only", default="", help="compose only these passes (memory test), no pack")
    c = sp.add_parser("check")
    c.add_argument("lanim")
    c.add_argument("lpack")
    c.add_argument("--work", required=True)
    c.add_argument("--limit-mb", type=int, default=5500)
    cp = sp.add_parser("compare-plugin")
    cp.add_argument("lanim")
    cp.add_argument("lpack")
    cp.add_argument("rawdir")
    cp.add_argument("--frames", required=True)
    cp.add_argument("--work", required=True)
    cp.add_argument("--max-mean", type=float, default=0.001)
    cp.add_argument("--max-abs", type=float, default=0.01)
    cp.add_argument("--scale", type=int, default=1, help="output = pack x scale (two-pass animation)")
    cp.add_argument("--limit-mb", type=int, default=5500)
    d = sp.add_parser("decode")
    d.add_argument("lanim")
    d.add_argument("out")
    sp.add_parser("selftest")
    a = ap.parse_args()
    {"build": cmd_build, "check": cmd_check, "decode": cmd_decode, "compare-plugin": cmd_compare_plugin, "selftest": cmd_selftest}[a.cmd](a)


if __name__ == "__main__":
    main()
