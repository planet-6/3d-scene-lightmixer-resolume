"""
Sestava animiranega loopa iz renderjev (izvidnik, podloga, jedro) v kode ostanka po passih.

Postopek (raziskava, rezultati 7, 12, 13, 17; NACRT.md):
  1. DC (casovno povprecje) na pass: povprecje surovih slik podlage (profil 100: se jedro, zlito s kosinusnim
     prehodom 32 px od roba izreza), en denoise (OIDN v kompozitorju scene) na pass.
  2. Maska gibanja na blokih 8 px (pri merilu jedra s: round(8 s)): harmoniki 1..3 Hz proti 12..15 Hz,
     vidno nad 0,5 kode, osamljeni bloki ven (v oknu 3 x 3 vsaj 3), razsiritev za 2 bloka.
  3. Robni pas E30: pomembni harmoniki 4..12 Hz po pikslu, razsirjeno, znotraj razsirjene maske.
  4. Model: vsi harmoniki z Wienerjevim krcenjem (1..3 Hz moc zglajena 5 x 5, visji 3 x 3), samo v obmocju
     gibanja; v E30 profil 75 casovni filter [1 2 1] / 4, profil 100 tocne slicice.
  5. Ostanek: A(t) = max(0, DC2h + m (AC(t) + povprecje - DC2h)), DC2 = RGB9E5(DC), profil 75 v robnem pasu iz
     povecanega povprecja jedra; razlika krivulje E = f(A) - f(DC2h), koda = 512 + 511 E / Emax.
Vse prostorske operacije tecejo v pasovih vrstic z robom (pomnilnik ne raste s stevilom slicic toliko,
kot bi pri celi sliki). Harmoniki so podani v Hz (1 s loop pri 30 fps = indeksi iz raziskave).
"""
import glob
import json
import math
import os

import numpy as np

import lanim_core as C


def frames_in(d):
    f = sorted(glob.glob(os.path.join(d, "lightpasses_*.exr")))
    if not f:
        raise SystemExit("no lightpasses_*.exr frames in %s" % d)
    return f


def passes_in(path):
    idx = C.part_index(path)
    return sorted(n for n in idx if not n.startswith("raw_") and "raw_" + n in idx and n != "combined")


def frame_no(path):
    return int(os.path.basename(path)[len("lightpasses_"):-4])


# ---------------------------------------------------------------- DC: povprecja surovih slik in vodil
def _ramp(h, w, margin):
    """Utez 0 na robu izreza, 1 po margin px navznoter (kosinusno)."""
    def r1(n):
        i = np.arange(n, dtype=np.float32) + 0.5
        d = np.minimum(i, n - i) / margin
        return np.where(d >= 1, 1.0, 0.5 - 0.5 * np.cos(np.pi * np.clip(d, 0, 1))).astype(np.float32)
    return (r1(h)[:, None] * r1(w)[None, :])[..., None]


def _mean(paths, layer=None):
    acc = None
    for p in paths:
        x = C.read_rgb(p, layer).astype(np.float64)
        acc = x if acc is None else acc + x
    return (acc / len(paths)).astype(np.float32)


def write_dc_inputs(base_dir, core_dir, crop, use_core, passes, out_dir, log):
    """Povprecja surovih slik (mean_<pass>.exr) in vodil (guide_albedo.exr, guide_normal.exr), cela slika.
    use_core: jedro (iste locljivosti kot paket) se zlije v izrez s kosinusnim prehodom 32 px."""
    os.makedirs(out_dir, exist_ok=True)
    bf = frames_in(base_dir)
    x0, y0, wf, hf = crop
    ys, xs = slice(y0, y0 + hf), slice(x0, x0 + wf)
    mc = _ramp(hf, wf, 32) if use_core else None
    cf = frames_in(core_dir) if use_core else []
    info = {"base_frames": [frame_no(p) for p in bf], "core_frames": len(cf)}
    for kind in ("albedo", "normal"):
        bg = sorted(glob.glob(os.path.join(base_dir, "guides", "guides_*_%s.exr" % kind)))
        if len(bg) != len(bf):
            raise SystemExit("%s/guides: %d %s guides for %d base frames (render with KEEP_GUIDES)" % (base_dir, len(bg), kind, len(bf)))
        full = _mean(bg)
        if use_core:
            cg = sorted(glob.glob(os.path.join(core_dir, "guides", "guides_*_%s.exr" % kind)))
            if len(cg) != len(cf):
                raise SystemExit("%s/guides: %d %s guides for %d core frames" % (core_dir, len(cg), kind, len(cf)))
            core = _mean(cg)
            if core.shape[:2] != (hf, wf):
                raise SystemExit("core guides %s do not match the crop size %dx%d" % (core.shape[:2], wf, hf))
            full[ys, xs] += mc * (core - full[ys, xs])
        C.write_rgb(os.path.join(out_dir, "guide_%s.exr" % kind), full)
    for name in passes:
        full = _mean(bf, "raw_" + name)
        if use_core:
            core = _mean(cf, "raw_" + name)
            full[ys, xs] += mc * (core - full[ys, xs])
        C.write_rgb(os.path.join(out_dir, "mean_%s.exr" % name), full)
        log("DC vhod %s" % name)
    json.dump(info, open(os.path.join(out_dir, "dc_inputs.json"), "w"), indent=1)


def run_denoise(blend, in_dir, passes, out_dir, limit_mb, log_path, log, group=7):
    """En denoise na pass (kompozitor scene, nastavitve vozlisca Denoise iz .blend), najvec `group` slik
    na proces Blenderja (pomnilnik). .blend se ne shrani."""
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "denoise_images.py")
    alb, nrm = os.path.join(in_dir, "guide_albedo.exr"), os.path.join(in_dir, "guide_normal.exr")
    os.makedirs(out_dir, exist_ok=True)
    for gi in range(0, len(passes), group):
        names = passes[gi:gi + group]
        od = os.path.join(out_dir, "g%02d" % (gi // group))
        if os.path.exists(os.path.join(od, "done.json")):
            continue
        ins = [os.path.join(in_dir, "mean_%s.exr" % n) for n in names]
        cmd = [C.BLENDER, "-b", blend, "--python-exit-code", "1", "--python", script, "-f", "1", "--", alb, nrm, od] + ins
        code, top = C.run_guarded(cmd, limit_mb, log_path)
        if code != 0:
            raise SystemExit("denoise failed (code %d, peak %.0f MB), log %s" % (code, top, log_path))
        json.dump({"passes": names, "peak_mb": round(top)}, open(os.path.join(od, "done.json"), "w"))
        log("denoise %s: vrh %.0f MB" % (",".join(names), top))


def load_denoised(out_dir, name):
    for d in sorted(glob.glob(os.path.join(out_dir, "g*"))):
        for p in sorted(glob.glob(os.path.join(d, "denoised_*.exr"))):
            if "mean_" + name in C.part_index(p):
                inp_layer = "mean_" + name
                return _read_any_part(p, inp_layer)
    raise SystemExit("no denoise DC for %s in %s" % (name, out_dir))


def _read_any_part(path, part):
    import OpenImageIO as oiio
    inp = oiio.ImageInput.open(path)
    if inp is None:
        raise IOError("cannot open %s: %s" % (path, oiio.geterror()))
    k = C.part_index(path)[part]
    sp = inp.spec(k, 0)
    px = np.asarray(inp.read_image(k, 0, 0, 3, "float"), np.float32).reshape(sp.height, sp.width, 3)
    inp.close()
    return np.nan_to_num(px, nan=0.0, posinf=0.0, neginf=0.0)


# ---------------------------------------------------------------- harmoniki v Hz
class Bands:
    """Indeksi harmonikov za loop z nf slicicami pri fps: f Hz -> k = round(f * nf / fps)."""

    def __init__(self, nf, fps):
        self.nf = nf
        hz = lambda f: int(round(f * nf / float(fps)))
        self.k3 = max(1, hz(3))                     # signal 1..3 Hz
        self.hi = (hz(4), hz(12))                    # [od, do) pomembni visji harmoniki (robni pas)
        self.noise = (hz(12), nf // 2)               # [od, do] sum
        self.nyq = nf % 2 == 0
        nb = self.noise[1] - self.noise[0] + 1
        self.n_noise = nb
        self.dof_noise = 2 * nb - (1 if self.nyq and self.noise[1] == nf // 2 else 0)
        self.n_hi = self.hi[1] - self.hi[0]
        # izvidnik (nf // 2 faz, vsaka druga slicica): sum 4..7 Hz, omejen na njegov spekter (n // 2 + 1 binov);
        # pri 24 in 25 fps 7 Hz ni dosegljivih. Nyquistov bin (sodo n) ima 1 prostostno stopnjo, ostali 2.
        n = nf // 2
        self.scout_noise = (int(round(4 * self.k3 / 3.0)), min(n // 2, int(round(7 * self.k3 / 3.0))))
        sn = self.scout_noise[1] - self.scout_noise[0] + 1
        self.dof_scout_noise = 2 * sn - (1 if n % 2 == 0 and self.scout_noise[1] == n // 2 else 0)
        if not (1 <= self.k3 < self.hi[0] < self.hi[1] <= self.noise[0] <= self.noise[1]) or \
                not (self.k3 < self.scout_noise[0] <= self.scout_noise[1]):
            raise SystemExit("loop of %d frames at %d fps is too short for the harmonic model" % (nf, fps))


def _noise_s2(P, bands, k_med):
    """Varianca suma ene slicice po pikslu in kanalu iz visokih harmonikov, mediana k x k."""
    nf = bands.nf
    s = P[bands.noise[0]:bands.noise[1] + 1].sum(0) / float(bands.n_noise * nf)
    return C.median_k(s.astype(np.float32), k_med) / C.chi_median_ratio(bands.dof_noise)


# ---------------------------------------------------------------- 1. prehod: maska gibanja na blokih
def block_mask(core_files, name, B, bands, log=None):
    """Maska gibanja (h, w) iz povprecij blokov B x B svetlosti (vsaka slicica prebrana enkrat).
    Vrne (M, statistika)."""
    xb = None
    for t, p in enumerate(core_files):
        d = C.read_rgb(p, name).mean(axis=2)
        h, w = d.shape
        if h % B or w % B:
            raise SystemExit("core %dx%d is not divisible by block %d" % (w, h, B))
        b = d.reshape(h // B, B, w // B, B).mean(axis=(1, 3))
        if xb is None:
            xb = np.zeros((len(core_files),) + b.shape, np.float64)
        xb[t] = b
    nf = bands.nf
    Pb = np.abs(np.fft.rfft(xb, axis=0)) ** 2
    s_lo = Pb[1:bands.k3 + 1].sum(0) / bands.k3
    s_hi = Pb[bands.noise[0]:bands.noise[1] + 1].sum(0) / bands.n_noise
    amp = np.sqrt(np.maximum(Pb[1:bands.k3 + 1].sum(0) - bands.k3 * s_hi, 0) * 2) / nf
    mn = xb.mean(0)
    cd = np.zeros_like(mn)
    for g in (1.0, 4.0, 16.0):
        cd = np.maximum(cd, (C.srgb8(g * (mn + amp)) - C.srgb8(g * np.maximum(mn - amp, 0))) * 0.5)
    mb0 = (s_lo > 20 * s_hi) & (cd > 0.5)
    # osamljeni bloki ven: blok ostane, ce so v oknu 3 x 3 vsaj 3 bloki z gibanjem (z njim vred)
    pb = np.pad(mb0.astype(np.int32), 1)
    cnt = sum(pb[dy:dy + mb0.shape[0], dx:dx + mb0.shape[1]] for dy in range(3) for dx in range(3))
    mb = C.dilate(mb0 & (cnt >= 3), 2)
    M = np.repeat(np.repeat(mb, B, 0), B, 1)
    st = {"blocks_motion": int(mb0.sum()), "blocks_removed": int((mb0 & (cnt < 3)).sum()), "M_frac": round(float(M.mean()), 4)}
    return M, st


# ---------------------------------------------------------------- 2. prehod: ostanek v pasovih
def compose_pass(name, core_files, dc_crop, profile, bands, work, band_rows=256, log=print):
    """Sestava enega passa.
    dc_crop: DC (denoise) izreza v locljivosti paketa (HF, WF, 3), float32.
    Vrne dict: DC2 (HF, WF, 3, RGB9E5 kot float), meta (peak, emax, sc, ...), poti do ravnin kod,
    m (maska v locljivosti jedra) ali None, ce pass nima gibanja."""
    nf = bands.nf
    w, h = C.image_size(core_files[0], name)
    HF, WF = dc_crop.shape[:2]
    sc = h / float(HF)
    if abs(w / float(WF) - sc) > 1e-6:
        raise SystemExit("core %dx%d does not have the same scale in both directions as crop %dx%d" % (w, h, WF, HF))
    B = int(round(8 * sc))
    dil = lambda x: max(1, int(round(x * sc)))
    meta = {"name": name, "sc": sc, "h": h, "w": w, "B": B, "profile": profile}
    M, st = block_mask(core_files, name, B, bands)
    meta.update(st)
    DC2 = C.q9e5(dc_crop)
    if not M.any():
        meta["static"] = True
        return {"DC2": DC2, "meta": meta, "m": None}
    sub = profile == "75"                                 # profil 75: kroma 4:2:0, profil 100: 4:4:4
    g = C.gcd(h, HF)
    uc, uf = h // g, HF // g                               # pas vrstic: uc vrstic jedra = uf vrstic paketa
    rows = max(uc, (band_rows // uc) * uc)
    mc = int(math.ceil(48 * max(sc, 1.0) / uc)) * uc       # rob pasu (najvecji doseg filtrov ~32 px pri s = 1)
    os.makedirs(work, exist_ok=True)
    diff = np.lib.format.open_memmap(os.path.join(work, "%s_diff.npy" % name), "w+", np.float32, (nf, h, w, 3))
    m_full = np.zeros((h, w), np.float32)
    e30_full = np.zeros((h, w), bool)
    peak = float(DC2.max())
    maxdiff = 0.0
    neg = 0
    t121 = [0.5 * (1 + math.cos(2 * math.pi * k / nf)) for k in range(nf // 2 + 1)]
    for c0 in range(0, h, rows):
        c1 = min(h, c0 + rows)
        e0, e1 = max(0, c0 - mc), min(h, c1 + mc)
        D = np.stack([C.read_rgb(p, name, e0, e1) for p in core_files])      # (nf, hb, w, 3)
        hb = e1 - e0
        f0, f1 = e0 * uf // uc, e1 * uf // uc
        mean = D.mean(0)
        Y = np.fft.rfft(D, axis=0).astype(np.complex64, copy=False)
        del D
        P = (Y.real ** 2 + Y.imag ** 2).astype(np.float32)
        s2 = _noise_s2(P, bands, C.odd(9 * sc))
        Mb = M[e0:e1]
        hi = P[bands.hi[0]:bands.hi[1]].sum(0)
        nhi = bands.n_hi * nf
        Fh = hi / np.maximum(nhi * s2, 1e-30)
        T = np.sqrt(np.maximum(2.0 / (nf * nf) * (hi - nhi * s2), 0))
        region = C.dilate(Mb, dil(4))
        E30 = C.dilate(((Fh > 2.5) & (C.codes(mean, T, 1)[..., None] > 0.5)).any(axis=2), dil(2)) & region
        del hi, Fh, T
        nl = (nf * s2).sum(-1)
        # utezi harmonikov (ista utez za vse tri kanale, sicer barvni rob)
        Y[0] = 0
        for k in range(1, nf // 2 + 1):
            pk = P[k].sum(-1)
            pl = C.boxk(pk, 5) if k <= bands.k3 else C.boxk(pk, 3)
            gk = np.clip(1 - nl / np.maximum(pl, 1e-30), 0, 1) * region
            gk = np.where(E30, t121[k] if sub else 1.0, gk).astype(np.float32)
            Y[k] *= gk[..., None]
        del P
        # mehka maska: razsirjena 16 px, mehak prehod 33 px, na robu izreza 0
        i = np.arange(e0, e1, dtype=np.float32) + 0.5
        j = np.arange(w, dtype=np.float32) + 0.5
        dy = np.clip(np.minimum(i, h - i) / (32.0 * sc), 0, 1)
        dx = np.clip(np.minimum(j, w - j) / (32.0 * sc), 0, 1)
        ramp = ((0.5 - 0.5 * np.cos(np.pi * dy))[:, None] * (0.5 - 0.5 * np.cos(np.pi * dx))[None, :]).astype(np.float32)
        m = np.clip(C.boxk(C.dilate(Mb, dil(16)).astype(np.float32), C.odd(33 * sc)), 0, 1) * ramp
        # DC2: profil 75 v robnem pasu (E30 razsirjen 6 px, mehko 9 px) iz povecanega povprecja jedra
        dcb = dc_crop[f0:f1]
        if sub:
            me = C.resize(np.clip(C.boxk(C.dilate(E30, dil(6)).astype(np.float32), C.odd(9 * sc)), 0, 1), f1 - f0, WF, "bil")[..., None]
            dc2 = C.q9e5(np.maximum(dcb * (1 - me) + C.resize(mean, f1 - f0, WF, "bil") * me, 0))
        else:
            dc2 = C.q9e5(dcb)
        dc2h = C.resize(dc2, hb, w, "area")
        ac = np.fft.irfft(Y, n=nf, axis=0).astype(np.float32)               # (nf, hb, w, 3)
        del Y
        A = dc2h[None] + m[None, ..., None] * (ac + (mean - dc2h)[None])
        del ac
        ci = slice(c0 - e0, c1 - e0)
        fi = slice((c0 - e0) * uf // uc, (c1 - e0) * uf // uc)
        Ai = A[:, ci]
        neg += int((Ai < 0).any(axis=-1).sum())
        Ai = np.maximum(Ai, 0)
        peak = max(peak, float(Ai.max()))
        d = np.power(Ai, np.float32(1 / C.GAMMA)) - np.power(dc2h[ci], np.float32(1 / C.GAMMA))[None]
        maxdiff = max(maxdiff, float(np.abs(d).max()))
        diff[:, c0:c1] = d
        del A, Ai, d
        DC2[(c0 * uf // uc):(c1 * uf // uc)] = dc2[fi]
        m_full[c0:c1] = m[ci]
        e30_full[c0:c1] = E30[ci]
    diff.flush()
    peak = max(peak, float(DC2.max()), 1e-9)
    meta.update({"peak": peak, "maxdiff": maxdiff, "E30_frac": round(float(e30_full.mean()), 4),
                 "neg_clamped_frac": round(neg / float(nf * h * w), 7)})
    if maxdiff <= 0:
        os.remove(os.path.join(work, "%s_diff.npy" % name))
        meta["static"] = True
        return {"DC2": DC2, "meta": meta, "m": None}
    meta["emax"] = maxdiff / peak ** (1 / C.GAMMA)
    # 3. kode: E / Emax = razlika / najvecja razlika (neodvisno od peak)
    cs = (nf, h // 2, w // 2) if sub else (nf, h, w)
    Yp = np.lib.format.open_memmap(os.path.join(work, "%s_Y.npy" % name), "w+", "<u2", (nf, h, w))
    Cb = np.lib.format.open_memmap(os.path.join(work, "%s_Cb.npy" % name), "w+", "<u2", cs)
    Cr = np.lib.format.open_memmap(os.path.join(work, "%s_Cr.npy" % name), "w+", "<u2", cs)
    for t in range(nf):
        Yp[t], Cb[t], Cr[t] = C.planes_signed(np.clip(diff[t] / np.float32(maxdiff), -1, 1), sub)
    Yp.flush(); Cb.flush(); Cr.flush()
    del diff, Yp, Cb, Cr
    os.remove(os.path.join(work, "%s_diff.npy" % name))
    meta["static"] = False
    np.save(os.path.join(work, "%s_msoft.npy" % name), m_full)
    np.save(os.path.join(work, "%s_e30.npy" % name), e30_full)
    return {"DC2": DC2, "meta": meta, "m": m_full}


def load_planes(work, name):
    return tuple(np.load(os.path.join(work, "%s_%s.npy" % (name, p)), mmap_mode="r") for p in ("Y", "Cb", "Cr"))


# ---------------------------------------------------------------- razmerje odboja zunaj jedra
def scout_ratio(scout_files, name, nf, bands):
    """rho(t) (nf, hs, ws) iz faz izvidnika (denoise sloj): faza j = slicica 2j loopa, steto od 0 (datoteke
    lightpasses_0001, 0003, ... pri jedru 0001, 0002, ...). Harmoniki 1..3 Hz,
    zglajeni (Gauss 2 px izvidnika), vrata F-testa na blokih 8 px. Iz proto_compose.scout_ratio."""
    x = np.stack([C.read_rgb(p, name) for p in scout_files]).mean(axis=3)
    n = x.shape[0]
    if 2 * n != nf:
        raise SystemExit("scout has %d phases, core has %d frames (half expected)" % (n, nf))
    X = np.fft.rfft(x, axis=0)
    k3 = bands.k3
    kn = bands.scout_noise                                            # sum 4..7 Hz (glej Bands)
    Lm = C.blur_sep(x.mean(0)[..., None], sigma=2.0)[..., 0]
    coef = [C.blur_sep(np.stack([X[k].real, X[k].imag], -1), sigma=2.0) for k in range(1, k3 + 1)]
    h, w = x.shape[1:]
    xb = x[:, :h // 8 * 8, :w // 8 * 8].reshape(n, h // 8, 8, w // 8, 8).mean(axis=(2, 4))
    Pb = np.abs(np.fft.rfft(xb, axis=0)) ** 2
    nn = kn[1] - kn[0] + 1
    f = (Pb[1:k3 + 1].sum(0) / (2 * k3)) / np.maximum(Pb[kn[0]:kn[1] + 1].sum(0) / (2 * nn), 1e-30)
    gb = C.dilate(f > C.f_quantile(2 * k3, bands.dof_scout_noise), 1).astype(np.float32)
    gg = np.repeat(np.repeat(gb, 8, 0), 8, 1)
    gg = np.pad(gg, ((0, h - gg.shape[0]), (0, w - gg.shape[1])), mode="edge")
    gg = np.clip(C.blur_sep(gg[..., None], box=9)[..., 0], 0, 1)
    eps = 0.01 * float(np.percentile(Lm, 99))
    den = np.maximum(Lm, eps)
    rho = np.empty((nf, h, w), np.float32)
    for t in range(nf):
        tt = 2 * np.pi * t / nf
        ac = np.zeros((h, w), np.float32)
        for i, k in enumerate(range(1, k3 + 1)):
            c = coef[i]
            ac += (2.0 / n) * (c[..., 0] * np.cos(k * tt) - c[..., 1] * np.sin(k * tt))
        rho[t] = np.clip(1 + gg * ac / den, 0.5, 2.0)
    return rho


def ratio_tile(scout_files, name, nf, bands, m_core, crop, pack_hw):
    """V(t) = (rho(t) - 1) (1 - m) v locljivosti izvidnika (cela slika); plugin: + DC * bilinearno(V)."""
    x0, y0, wf, hf = crop
    H, W = pack_hw
    rho = scout_ratio(scout_files, name, nf, bands)
    hs, ws = rho.shape[1:]
    f = W // ws
    if ws * f != W or hs * f != H:
        raise SystemExit("scout %dx%d is not an integer scale of pack %dx%d" % (ws, hs, W, H))
    mf = np.zeros((H, W), np.float32)
    if m_core is not None:
        mf[y0:y0 + hf, x0:x0 + wf] = C.resize(m_core, hf, wf, "bil")
    mq = mf.reshape(hs, f, ws, f).mean(axis=(1, 3))
    return ((rho - 1) * (1 - mq)[None]).astype(np.float32), 1.0 / f
