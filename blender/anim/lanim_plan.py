"""
Nacrt animiranega loopa iz izvidnika: izrez jedra (kjer je gibanje vidno) in passi z odbojem zunaj izreza
(--ratio-passes za lanim_tool.py build). Tako izreza ni treba dolociti na roke.

Izvidnik: cela slika v 1/4 locljivosti, vsaka druga slicica loopa (lightpasses_0001, 0003, ...), denoise sloji.
Po passu in blokih 2 x 2 px izvidnika (8 x 8 px paketa):
  - gibanje: moc harmonikov 1 do 3 Hz vsaj 20-krat nad sumom (4 do 7 Hz), osamljeni bloki ven (kot block_mask);
  - vidnost: polovica razpona svetlosti v 8-bitnih kodah sRGB pri x1 (amplituda nad sumom);
  - mocno gibanje: vidnost nad max(1, min(4, 1/4 najvecje vidnosti scene)) kod. Izrez = okvir mocnega gibanja
    vseh passov + 48 px, sirina in visina deljivi s 16 (jedro pri 75 % ima tako celo stevilo pikslov, deljivo
    z blokom 6); ob robu slike se izrez premakne navznoter;
  - odboj zunaj izreza: pass z vsaj 4 bloki gibanja nad 0,5 kode zunaj izreza.
Preverjeno na testni sceni z zastavo (1 s in 5 s): izrez blizu rocnega 240,384,624,1104, odboj flag_up in flag_down.

Zagon (Blenderjev Python):
  python3.13 -I blender/anim/lanim_plan.py SCOUT_DIR --fps 30 [--json NACRT.json] [--image NACRT.png]
Izpise PLAN {...}: crop "x,y,w,h" v pikslih paketa (4 x izvidnik), ratio_passes, statistika po passih.
"""
import argparse
import json
import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lanim_compose as LC  # noqa: E402
import lanim_core as C  # noqa: E402

SCOUT_SCALE = 4          # izvidnik je v 1/4 locljivosti paketa
BLOCK = 2                # blok v pikslih izvidnika
MARGIN = 48              # rob izreza v pikslih paketa (doseg filtrov sestave ~32 px + maska)
ALIGN = 16
WEAK = 0.5               # kode: gibanje, ki se se vidi (odboj zunaj izreza)


def pass_motion(files, name, bands):
    """Vidnost gibanja na blokih (kode sRGB x1) in maska gibanja (F-vrata, brez osamljenih blokov)."""
    # vsaka slicica takoj v bloke (pomnilnik: bloki vseh slicic, ne cele slike; 4K 30 s pri 60 fps ~0,3 GB)
    blocks = []
    for p in files:
        x = C.read_rgb(p, name).mean(axis=2)
        h, w = x.shape
        blocks.append(x[:h // BLOCK * BLOCK, :w // BLOCK * BLOCK].reshape(h // BLOCK, BLOCK, w // BLOCK, BLOCK).mean(axis=(1, 3)))
    xb = np.stack(blocks).astype(np.float64)
    n = xb.shape[0]
    P = np.abs(np.fft.rfft(xb, axis=0)) ** 2
    k3 = bands.k3
    kn = bands.scout_noise                        # sum 4..7 Hz izvidnika, isti pas kot gradnja (Bands)
    s_lo = P[1:k3 + 1].sum(0) / k3
    s_n = P[kn[0]:kn[1] + 1].sum(0) / (kn[1] - kn[0] + 1)
    amp = np.sqrt(np.maximum(P[1:].sum(0) - (P.shape[0] - 1) * s_n, 0) * 2) / n
    mn = xb.mean(0)
    cd = (C.srgb8(mn + amp) - C.srgb8(np.maximum(mn - amp, 0))) * 0.5
    m0 = s_lo > 20 * s_n
    pb = np.pad(m0.astype(np.int32), 1)
    cnt = sum(pb[dy:dy + m0.shape[0], dx:dx + m0.shape[1]] for dy in range(3) for dx in range(3))
    return cd, m0 & (cnt >= 3), xb.mean(0)


def span(lo, hi, size):
    """[a, b) okoli [lo, hi) z robom MARGIN, sirina deljiva z ALIGN. Ob robu slike se okno premakne navznoter;
    size je deljiv s 4, zato je a deljiv s 4 (jedro pri 75 % ima celo stevilo pikslov). Ce cela stranica ni
    deljiva z ALIGN in jo izrez pokrije, odpade ostanek na levi oziroma zgoraj."""
    a = max(0, (lo - MARGIN) // ALIGN * ALIGN)
    b = -(-(hi + MARGIN) // ALIGN) * ALIGN
    if b > size:
        b = size
        a = max(size % ALIGN, b - -(-(b - a) // ALIGN) * ALIGN)
    return a, b


def plan(scout_dir, fps):
    files = LC.frames_in(scout_dir)
    n = len(files)
    nf = 2 * n
    bands = LC.Bands(nf, fps)
    passes = LC.passes_in(files[0])
    ws, hs = C.image_size(files[0], passes[0])
    W, H = ws * SCOUT_SCALE, hs * SCOUT_SCALE
    f = BLOCK * SCOUT_SCALE                       # piksli paketa na blok
    per = {}
    for name in passes:
        cd, m, mean = pass_motion(files, name, bands)
        per[name] = (cd, m, mean)
    cd_max = max(float((cd * m).max()) for cd, m, _ in per.values())
    if cd_max < WEAK:
        return {"frames": nf, "pack": [W, H], "crop": None, "ratio_passes": [], "cd_max": round(cd_max, 2),
                "reason": "ni vidnega gibanja (najvec %.2f kode): animacija ni potrebna" % cd_max}, per
    strong_thr = max(1.0, min(4.0, 0.25 * cd_max))
    strong = np.zeros_like(next(iter(per.values()))[1])
    for cd, m, _ in per.values():
        strong |= m & (cd > strong_thr)
    if not strong.any():
        return {"frames": nf, "pack": [W, H], "crop": None, "ratio_passes": [], "cd_max": round(cd_max, 2),
                "reason": "gibanje je pod %.1f kode (najvec %.2f): animacija ni potrebna" % (strong_thr, cd_max)}, per
    ys, xs = np.nonzero(strong)
    x0, x1 = span(xs.min() * f, (xs.max() + 1) * f, W)
    y0, y1 = span(ys.min() * f, (ys.max() + 1) * f, H)
    inside = np.zeros_like(strong)
    inside[y0 // f:-(-y1 // f), x0 // f:-(-x1 // f)] = True
    ratio, stats = [], {}
    for name, (cd, m, _) in per.items():
        out_blocks = int((m & (cd > WEAK) & ~inside).sum())
        stats[name] = {"cd_max": round(float((cd * m).max()), 2), "strong_blocks": int((m & (cd > strong_thr)).sum()),
                       "outside_blocks": out_blocks}
        if out_blocks >= 4:
            ratio.append(name)
    return {"frames": nf, "pack": [W, H], "crop": "%d,%d,%d,%d" % (x0, y0, x1 - x0, y1 - y0), "ratio_passes": ratio,
            "strong_codes": round(strong_thr, 2), "cd_max": round(cd_max, 2), "passes": stats}, per


def preview(path, result, per):
    """Slika nacrta: vsota passov (izvidnik), mocno gibanje rdece, odboj zunaj izreza rumeno, izrez zeleno."""
    import OpenImageIO as oiio
    total = sum(mean for _, _, mean in per.values())
    p = float(np.percentile(total, 99.5)) or 1.0
    x = total * (4.0 / p)
    g = (x / (1.0 + x)) ** (1 / 2.2) * 0.7
    img = np.repeat(g[..., None], 3, axis=2)
    if result["crop"]:
        thr = result["strong_codes"]
        for name, (cd, m, _) in per.items():
            img[m & (cd > thr)] = (0.9, 0.2, 0.15)
        x0, y0, w, h = [int(v) for v in result["crop"].split(",")]
        f = BLOCK * SCOUT_SCALE
        bx0, by0, bx1, by1 = x0 // f, y0 // f, -(-(x0 + w) // f), -(-(y0 + h) // f)
        for name in result["ratio_passes"]:
            cd, m, _ = per[name]
            out = m & (cd > WEAK)
            out[by0:by1, bx0:bx1] = False
            img[out & ~(img[..., 0] > 0.85)] = (0.95, 0.8, 0.1)
        img = np.repeat(np.repeat(img, 4, 0), 4, 1)          # bloki -> vecja slika (4 px na blok)
        s = 4.0 / f
        X0, Y0, X1, Y1 = int(x0 * s), int(y0 * s), int((x0 + w) * s) - 1, int((y0 + h) * s) - 1
        for t in range(2):
            img[Y0 + t, X0:X1 + 1] = img[Y1 - t, X0:X1 + 1] = (0.2, 1.0, 0.3)
            img[Y0:Y1 + 1, X0 + t] = img[Y0:Y1 + 1, X1 - t] = (0.2, 1.0, 0.3)
    else:
        img = np.repeat(np.repeat(img, 4, 0), 4, 1)
    a = (np.clip(img, 0, 1) * 255 + 0.5).astype(np.uint8)
    out = oiio.ImageOutput.create(path)
    if out is None or not out.open(path, oiio.ImageSpec(a.shape[1], a.shape[0], 3, "uint8")) or not out.write_image(a) or not out.close():
        raise SystemExit("ne morem zapisati %s: %s" % (path, oiio.geterror()))


def main():
    ap = argparse.ArgumentParser(prog="lanim_plan.py")
    ap.add_argument("scout")
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--json", help="zapise nacrt v JSON")
    ap.add_argument("--image", help="slika nacrta (PNG)")
    a = ap.parse_args()
    result, per = plan(a.scout, a.fps)
    if a.image:
        preview(a.image, result, per)
    if a.json:
        with open(a.json, "w") as fh:
            json.dump(result, fh, indent=1)
    print("PLAN " + json.dumps(result))


if __name__ == "__main__":
    main()
