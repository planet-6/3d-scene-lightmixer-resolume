"""
Kontrola light passov in priprava za mesalnik.

1. Prebere multilayer EXR in preveri aditivnost:
   vsota surovih passov == surovi Combined (mora biti skoraj tocno),
   vsota denoisanih passov ~= denoisan Combined (manjsa razlika zaradi denoisa).
2. Za vsak pass izpise povprecje, maksimum in delez pikslov nad 1.0
   (ti se v PNG odrezejo, v EXR ne).
3. Preimenuje PNG passe (col_L10001.png -> col_L1.png).
4. Zapise renders/passes/scene.json (skupine, fiksture, datoteke).
5. Naredi pregledno mrezo vseh passov (contact_sheet.png) in testni relight
   (relight_test.png): passi pomnozeni z barvami, sesteti linearno, tonemap.

Zagon (Blender ima OpenImageIO in numpy):
    blender -b --python blender/verify_passes.py
"""

import json
import os
import re

import numpy as np
import OpenImageIO as oiio

PROJECT_DIR = "/Users/gregor/Documents/world_lights_resolume"
PASS_DIR = os.path.join(PROJECT_DIR, "renders", "passes")
EXR_PATH = os.path.join(PASS_DIR, "exr", "lightpasses0001.exr")
PNG_DIR = os.path.join(PASS_DIR, "png")

# Skupine za mesalnik: ime skupine -> fiksture (light groups) po vrstnem redu chasea
GROUPS = {
    "Column LEDs": ["col_L1", "col_L2", "col_L3", "col_R3", "col_R2", "col_R1"],
    "Statue": ["statue"],
    "Back Windows": ["win_L", "win_R"],
    "Ceiling Battens": ["batten_1", "batten_2", "batten_3", "batten_4"],
    "Ambient": ["ambient"],
}


def read_layers(path):
    """Vrne dict ime_plasti -> float32 RGB (H, W, 3)."""
    inp = oiio.ImageInput.open(path)
    if inp is None:
        raise RuntimeError(oiio.geterror())
    layers = {}
    i = 0
    while inp.seek_subimage(i, 0):
        spec = inp.spec()
        name = spec.get_string_attribute("name")
        px = inp.read_image(i, 0, 0, 3, "float")   # prvi argument je subimage
        layers[name] = np.asarray(px, dtype=np.float32).reshape(spec.height, spec.width, 3)
        i += 1
    inp.close()
    return layers


def srgb_encode(lin):
    lin = np.clip(lin, 0.0, 1.0)
    return np.where(lin <= 0.0031308, 12.92 * lin, 1.055 * np.power(lin, 1 / 2.4) - 0.055)


def write_png(path, rgb_display):
    h, w, _ = rgb_display.shape
    out = oiio.ImageOutput.create(path)
    out.open(path, oiio.ImageSpec(w, h, 3, "uint16"))
    out.write_image(np.ascontiguousarray(rgb_display, dtype=np.float32))
    out.close()


def rel_err(a, b):
    return float(np.mean(np.abs(a - b)) / max(float(np.mean(b)), 1e-9))


def main():
    L = read_layers(EXR_PATH)
    fixtures = [n for n in L if not n.startswith("raw_") and n != "combined"]
    # Fiksture brez skupine bi tiho izpadle iz scene.json in paketa (luc v Areni ne bi obstajala)
    grouped = [f for fx in GROUPS.values() for f in fx]
    ungrouped = sorted(set(fixtures) - set(grouped))
    missing = sorted(set(grouped) - set(fixtures))
    if ungrouped or missing:
        raise RuntimeError("GROUPS se ne ujema z EXR: brez skupine %s, manjka v EXR %s" % (ungrouped, missing))

    raw_sum = sum(L["raw_" + f] for f in fixtures)
    den_sum = sum(L[f] for f in fixtures)
    report = {
        "fixtures": len(fixtures),
        "raw_sum_vs_raw_combined_rel_err": rel_err(raw_sum, L["raw_combined"]),
        "raw_sum_vs_raw_combined_max_abs": float(np.max(np.abs(raw_sum - L["raw_combined"]))),
        "den_sum_vs_den_combined_rel_err": rel_err(den_sum, L["combined"]),
        "passes": {},
    }
    for f in fixtures:
        p = L[f]
        lum = p @ np.array([0.2126, 0.7152, 0.0722], dtype=np.float32)
        report["passes"][f] = {
            "mean": round(float(lum.mean()), 5),
            "max": round(float(lum.max()), 3),
            "pct_over_1": round(100.0 * float((lum > 1.0).mean()), 3),
        }

    # Preimenovanje PNG (Blender doda stevilko frame-a brez locila)
    renamed = []
    for fn in sorted(os.listdir(PNG_DIR)):
        m = re.fullmatch(r"(.+?)(\d{4})\.png", fn)
        if m:
            dst = m.group(1) + ".png"
            os.replace(os.path.join(PNG_DIR, fn), os.path.join(PNG_DIR, dst))
            renamed.append(dst)

    h, w, _ = L["combined"].shape
    scene = {
        "name": "temple_test",
        "resolution": [w, h],
        "color": "PNG: sRGB (Blender Standard view), 16-bit. EXR: scene-linear Rec.709, half float.",
        "exr": os.path.relpath(EXR_PATH, PASS_DIR),
        "groups": [
            {"name": g, "fixtures": [{"id": f, "png": "png/%s.png" % f, "gain": 1.0} for f in fx]}
            for g, fx in GROUPS.items()
        ],
    }
    with open(os.path.join(PASS_DIR, "scene.json"), "w") as fh:
        json.dump(scene, fh, indent=2)

    # Pregledna mreza vseh passov (4 x 4, vsak pass v pomanjsavi)
    order = [f for fx in GROUPS.values() for f in fx] + ["combined"]
    tw, th, cols = w // 4, h // 4, 4
    rows = (len(order) + cols - 1) // cols
    sheet = np.zeros((rows * th, cols * tw, 3), dtype=np.float32)
    for k, f in enumerate(order):
        small = L[f][::4, ::4][:th, :tw]
        r, c = divmod(k, cols)
        sheet[r * th:(r + 1) * th, c * tw:(c + 1) * tw] = srgb_encode(small)
    write_png(os.path.join(PASS_DIR, "contact_sheet.png"), sheet)

    # Testni relight: rdeci stebri, modra okna, kip jantarno, letve izklopljene, malo ambienta
    look = {
        "col_L1": (1.0, 0.05, 0.02), "col_L2": (1.0, 0.05, 0.02), "col_L3": (1.0, 0.05, 0.02),
        "col_R1": (1.0, 0.05, 0.02), "col_R2": (1.0, 0.05, 0.02), "col_R3": (1.0, 0.05, 0.02),
        "statue": (1.0, 0.45, 0.1), "win_L": (0.1, 0.3, 1.0), "win_R": (0.1, 0.3, 1.0),
        "batten_1": (0, 0, 0), "batten_2": (0, 0, 0), "batten_3": (0, 0, 0), "batten_4": (0, 0, 0),
        "ambient": (0.3, 0.3, 0.4),
    }
    lin = sum(L[f] * np.array(c, dtype=np.float32) for f, c in look.items())
    mapped = lin / (1.0 + lin)                 # Reinhard, da se svetli deli ne odrezejo trdo
    write_png(os.path.join(PASS_DIR, "relight_test.png"), srgb_encode(mapped))

    with open(os.path.join(PASS_DIR, "verify_report.json"), "w") as fh:
        json.dump(report, fh, indent=2)
    # Surovi passi morajo biti aditivni (mesalnik sesteva passe); sicer opozorilo, ne tiha stevilka
    if report["raw_sum_vs_raw_combined_rel_err"] > 0.01:
        print("WARN additivity: vsota surovih passov se razlikuje od Combined za %.2f %%"
              % (100 * report["raw_sum_vs_raw_combined_rel_err"]))
    print("VERIFY", json.dumps({k: v for k, v in report.items() if k != "passes"}))
    for f, s in report["passes"].items():
        print("PASS", f, s)
    print("RENAMED", len(renamed))


main()
