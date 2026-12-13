"""
Primerja izhod plugina (lpm_harness render) z referenco iz EXR.

Referenca: sRGB(clip(vsota denoisanih passov)), torej tocno to, kar mora plugin
narediti pri privzetih nastavitvah (vse luci bele, polna moc, Clip tonemap, brez ditherja).
Za informacijo izracuna se razliko do Blenderjevega combined.png (ta je denoisan kot celota,
zato tam pricakujemo ~1 % razlike) in shrani PNG izhoda plugina za vizualni pregled.

Z --gains='{"col_": [1,0,0], "batten_": [0.25,0.25,0.25]}' se passi, katerih ime se zacne s
kljucem, pred sestevanjem pomnozijo z linearnim RGB (test barv in dimmerjev v pluginu).

Zagon:
    blender -b --factory-startup --python tools/compare_render.py -- <out.raw> <W> <H> [out.png] [--gains=JSON]
Izpise eno vrstico JSON in vrne kodo 1, ce je razlika nad mejo.
"""

import json
import os
import sys

import numpy as np
import OpenImageIO as oiio

PROJECT_DIR = "/Users/gregor/Documents/world_lights_resolume"
PASS_DIR = os.path.join(PROJECT_DIR, "renders", "passes")
EXR_PATH = os.path.join(PASS_DIR, "exr", "lightpasses0001.exr")
MAX_MEAN_ERR = 0.001
MAX_ABS_ERR = 0.01


def srgb_encode(lin):
    lin = np.clip(lin, 0.0, 1.0)
    return np.where(lin <= 0.0031308, 12.92 * lin, 1.055 * np.power(lin, 1 / 2.4) - 0.055)


def main():
    args = sys.argv[sys.argv.index("--") + 1:]
    gains = {}
    for a in [a for a in args if a.startswith("--gains=")]:
        gains = json.loads(a[len("--gains="):])
    args = [a for a in args if not a.startswith("--gains=")]
    raw, w, h = args[0], int(args[1]), int(args[2])
    png_out = args[3] if len(args) > 3 else None

    out = np.fromfile(raw, dtype=np.float32).reshape(h, w, 3)[::-1]   # vrstice od zgoraj

    inp = oiio.ImageInput.open(EXR_PATH)
    acc = None
    matched = set()
    i = 0
    while inp.seek_subimage(i, 0):
        name = inp.spec().get_string_attribute("name")
        if not name.startswith("raw_") and name != "combined":
            px = np.asarray(inp.read_image(i, 0, 0, 3, "float"), dtype=np.float32).reshape(-1, 3)
            for prefix, g in gains.items():
                if name.startswith(prefix):
                    px = px * np.array(g, dtype=np.float32)
                    matched.add(prefix)
            acc = px if acc is None else acc + px
        i += 1
    inp.close()
    # Predpona, ki ne zadane nobenega passa, bi tiho primerjala brez barve/dimmerja
    if set(gains) - matched:
        raise SystemExit("gains prefix matches no pass: %s" % sorted(set(gains) - matched))
    if acc.shape[0] != out.shape[0] * out.shape[1]:
        raise SystemExit("resolution mismatch: compare at pack resolution")
    acc = acc.reshape(out.shape[0], out.shape[1], 3)
    ref = srgb_encode(acc)
    diff = np.abs(out - ref)

    comb = oiio.ImageBuf(os.path.join(PASS_DIR, "png", "combined.png"))
    comb_px = np.asarray(comb.get_pixels(oiio.FLOAT))[..., :3]

    res = {
        "mean_abs_err": round(float(diff.mean()), 6),
        "max_abs_err": round(float(diff.max()), 5),
        "p999_abs_err": round(float(np.quantile(diff, 0.999)), 5),
        "psnr_db": round(float(10 * np.log10(1.0 / max(float((diff ** 2).mean()), 1e-12))), 2),
        "vs_blender_combined_mean": round(float(np.abs(out - comb_px).mean()), 5),
    }
    res["pass"] = res["mean_abs_err"] <= MAX_MEAN_ERR and res["max_abs_err"] <= MAX_ABS_ERR
    if png_out:
        buf = oiio.ImageBuf(oiio.ImageSpec(w, h, 3, "uint8"))
        buf.set_pixels(oiio.ROI(0, w, 0, h, 0, 1, 0, 3), np.clip(out, 0, 1).astype(np.float32))
        buf.write(png_out)
    print("COMPARE", json.dumps(res))
    sys.exit(0 if res["pass"] else 1)


main()
