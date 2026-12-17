"""
Rekonstrukcija slike v vrstnem redu plugina (raziskava T4): bilinearno vzorcenje ravnin atlasa, mrtva cona na
kodah po filtru, YCbCr -> RGB, x Emax, krivulja z DC; razmerje odboja (ratio) + DC * V; max(0, .).
Ista funkcija se uporablja za predogled (ProRes 4444), preverbe po kodeku in teste plugina (formula).
Vse v pikslih paketa, vrstica 0 = vrh slike.
"""
import subprocess

import numpy as np

import lanim_core as C


def _dz(c, dz):
    return np.where(np.abs(c - 512.0) <= dz, 512.0, c)


def layer_frame(dc, ents, planes_t, sub, dz, region=None):
    """Animiran sloj ob eni slicici.
    dc: DC paketa (H, W, 3) float32 (RGB9E5 kot float); ents: vnosi tega sloja; planes_t: (Y, Cb, Cr) atlasa te slicice;
    region: (y0, y1, x0, x1) v pikslih paketa (privzeto cela slika). Vrne max(0, izhod) za region."""
    H, W = dc.shape[:2]
    y0, y1, x0, x1 = region or (0, H, 0, W)
    dcr = dc[y0:y1, x0:x1]
    E = np.zeros(dcr.shape, np.float32)
    V = np.zeros(dcr.shape[:2], np.float32)
    took = np.zeros(dcr.shape[:2], bool)          # plugin vzame prvi pravokotnik, ki vsebuje piksel
    cd = 2.0 if sub else 1.0
    Yp, Cbp, Crp = (np.asarray(p, np.float32) for p in planes_t)
    for kind in ("core", "ratio"):
        took[:] = False
        for e in ents:
            if e["kind"] != kind:
                continue
            ox, oy = e["origin"]
            s = e["scale"]
            rx, ry, rw, rh = e["rect"]
            ax, ay = e["atlas"]
            # piksli paketa, katerih u = (p + 0,5 - izvor) * s lezi v [r - 1, r + w + 1)
            X = np.arange(x0, x1)
            Yv = np.arange(y0, y1)
            u = (X + 0.5 - ox) * s
            v = (Yv + 0.5 - oy) * s
            xs = (u >= rx - 1) & (u < rx + rw + 1)
            ys = (v >= ry - 1) & (v < ry + rh + 1)
            if not xs.any() or not ys.any():
                continue
            ix, iy = np.nonzero(xs)[0], np.nonzero(ys)[0]
            sel = ~took[np.ix_(iy, ix)]
            us, vs = u[ix] - rx + ax, v[iy] - ry + ay
            cy = _dz(C.bil_sample(Yp, vs, us), dz)
            if kind == "core":
                cb = _dz(C.bil_sample(Cbp, vs / cd, us / cd), dz)
                cr = _dz(C.bil_sample(Crp, vs / cd, us / cd), dz)
                rgb = C.ycc_to_rgb((cy - 512) / 511, (cb - 512) / 511, (cr - 512) / 511) * np.float32(e["emax"])
                blk = E[np.ix_(iy, ix)]
                E[np.ix_(iy, ix)] = np.where(sel[..., None], rgb, blk)
            else:
                blk = V[np.ix_(iy, ix)]
                V[np.ix_(iy, ix)] = np.where(sel, (cy - 512) / 511 * np.float32(e["emax"]), blk)
            took[np.ix_(iy, ix)] = True
    core = [e for e in ents if e["kind"] == "core"]
    out = dcr.copy()
    if core:
        peak = np.float32(core[0]["peak"])
        nz = np.abs(E).max(axis=-1) > 0
        if nz.any():
            f2 = C.enc(dcr[nz], peak)
            out[nz] = C.dec(f2 + E[nz], peak)
    out = out + dcr * V[..., None]
    return np.maximum(out, 0).astype(np.float32)


def sum_frame(dcs, ents_by_layer, planes_t, sub, dz, region=None, gains=None):
    """Vsota vseh slojev (animirani po formuli plugina, drugi DC) z ojacanji gains[sloj] (sloj, ki ga ni v gains: 1)."""
    acc = None
    for name, dc in dcs.items():
        g = 1.0 if gains is None else gains.get(name, 1.0)
        if g == 0.0:
            continue
        ents = ents_by_layer.get(name)
        if ents:
            x = layer_frame(dc, ents, planes_t, sub, dz, region)
        else:
            y0, y1, x0, x1 = region or (0, dc.shape[0], 0, dc.shape[1])
            x = dc[y0:y1, x0:x1]
        acc = x * g if acc is None else acc + x * g
    return acc


def prores(path, frames16, fps, loops=3):
    """Video za ogled: ProRes 4444 (nikoli H.264 4:2:0, ta doda vec utripanja kot ves postopek)."""
    h, w = frames16[0].shape[:2]
    p = subprocess.Popen([C.FFMPEG, "-nostdin", "-loglevel", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb48le",
                          "-s", "%dx%d" % (w, h), "-r", str(fps), "-i", "-", "-c:v", "prores_ks", "-profile:v", "4",
                          "-qscale:v", "2", "-pix_fmt", "yuv444p10le", "-vendor", "apl0", path], stdin=subprocess.PIPE)
    try:
        for _ in range(loops):
            for f in frames16:
                p.stdin.write(np.ascontiguousarray(f).tobytes())
        p.stdin.close()
    except (BrokenPipeError, OSError):
        pass                                     # ffmpeg je koncal prezgodaj: koda spodaj
    if p.wait():
        raise SystemExit("ffmpeg ProRes ni uspel (koda %d)" % p.returncode)


def to16(a, g):
    return np.clip(C.srgb8(np.asarray(a, np.float32) * g) / 255.0 * 65535.0 + 0.5, 0, 65535).astype("<u2")
