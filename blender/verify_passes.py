"""
Kontrola renderja light passov in zapis scene.json (skupine za mesalnik).

Pozene se z isto .blend, na kateri je tekel setup_passes.py, po renderju. EXR najde prek
vozlisca LPM_EXR v kompozitorju (izhodna mapa iz setup_passes.py) in:
  1. preveri, da je EXR v linearnem Rec.709 (to pricakuje plugin);
  2. preveri aditivnost: vsota surovih passov mora biti enaka surovemu Combined
     (mesalnik passe sesteva); nad 1 % se ustavi in scene.json ne zapise;
  3. za vsak pass izpise povprecje, maksimum in delez pikslov nad 1.0;
  4. zapise MAPA/scene.json: skupine (trakovi v Areni) s fiksturami (light groups) po vrsti.

Skupine: JSON datoteka {"ime skupine": ["light group", ...], ...}, najvec 8 skupin, vsaka
light group natanko enkrat, vrstni red fikstur = vrstni red chasea. Privzeto <ime .blend>.groups.json
poleg .blend; najlazje jo napise group_lights.py (slika ostevilcenih luci in vprasanje).
Ce datoteke ni in je light groups najvec 8, je vsaka svoja skupina.

Zagon:
    blender -b scena.blend --python blender/verify_passes.py [-- --frame N] [--groups DATOTEKA]
--frame: renderirani frame (privzeto trenutni frame scene, kot pri F12).
"""

import argparse
import json
import os
import sys

import bpy
import numpy as np
import OpenImageIO as oiio

EXR_NODE = "LPM_EXR"             # vozlisce iz setup_passes.py
EXR_FILE = "lightpasses_%04d.exr"
MAX_GROUPS = 8                   # plugin pokaze najvec 8 trakov
MAX_ADDITIVITY_ERR = 0.01
BAND_PIXELS = 1 << 20            # plasti beremo v pasovih vrstic (~12 MB float32 na plast)
LUMA = np.array([0.2126, 0.7152, 0.0722], dtype=np.float32)


class LpmStop(RuntimeError):
    """Napaka, ki jo skripta sporoci sama (sporocilo je ze jasno)."""


def stop(msg):
    """Izpise napako in ustavi skripto; v ozadju z izhodno kodo 1."""
    msg = "LPM verify: stopped: " + msg
    if bpy.app.background:
        print(msg)
        sys.exit(1)
    raise LpmStop(msg)


def parse_args():
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    ap = argparse.ArgumentParser(prog="verify_passes.py")
    ap.add_argument("--frame", type=int, help="rendered frame (default: the scene's current frame)")
    ap.add_argument("--groups", help="JSON with the groups (default: <blend name>.groups.json next to the .blend)")
    return ap.parse_args(argv)


def pass_dir():
    """Izhodna mapa iz vozlisca LPM_EXR odprte scene."""
    if not bpy.data.filepath:
        stop("open the .blend that setup_passes.py ran on")
    tree = bpy.context.scene.compositing_node_group
    node = tree.nodes.get(EXR_NODE) if tree else None
    if node is None:
        stop("no %s node in the compositor: run setup_passes.py first" % EXR_NODE)
    return bpy.path.abspath(node.directory)


def load_groups(path, fixtures):
    """Skupine iz JSON (ali ena skupina na light group). Vrne seznam (ime, [fiksture])."""
    if not os.path.exists(path):
        if len(fixtures) > MAX_GROUPS:
            template = json.dumps({"Group 1": fixtures}, indent=2)
            stop("%d light groups, but the plugin shows at most %d groups. Run group_lights.py (lights image and question) "
                 "or write %s, e.g.:\n%s" % (len(fixtures), MAX_GROUPS, path, template))
        print("LPM verify: no groups file, each light group is its own group")
        return [(f, [f]) for f in fixtures]
    try:
        with open(path) as fh:
            data = json.load(fh)             # dict ohrani vrstni red iz datoteke
    except ValueError as exc:
        stop("%s is not valid JSON: %s" % (path, exc))
    if not isinstance(data, dict) or not all(isinstance(v, list) for v in data.values()):
        stop("%s: expected {\"group\": [\"light group\", ...], ...}" % path)
    groups = list(data.items())
    listed = [f for _, fx in groups for f in fx]
    problems = []
    if len(groups) > MAX_GROUPS:
        problems.append("%d groups (at most %d)" % (len(groups), MAX_GROUPS))
    bad_names = [g for g, _ in groups if not g.strip() or not g.isascii() or "\n" in g]
    if bad_names:
        problems.append("group names must be ASCII and non-empty: %s" % bad_names)
    if any(not fx for _, fx in groups):
        problems.append("empty groups: %s" % [g for g, fx in groups if not fx])
    dup = sorted({f for f in listed if listed.count(f) > 1})
    if dup:
        problems.append("in more than one group or listed twice: %s" % dup)
    ungrouped = sorted(set(fixtures) - set(listed))
    if ungrouped:
        problems.append("light groups without a group (they would be missing in Arena): %s" % ungrouped)
    unknown = sorted(set(listed) - set(fixtures))
    if unknown:
        problems.append("not in the EXR: %s" % unknown)
    if problems:
        stop("%s: %s" % (path, "; ".join(problems)))
    return groups


def main():
    args = parse_args()
    scene = bpy.context.scene
    out_dir = pass_dir()
    frame = scene.frame_current if args.frame is None else args.frame
    exr_path = os.path.join(out_dir, EXR_FILE % frame)
    if not os.path.exists(exr_path):
        found = sorted(f for f in os.listdir(out_dir) if f.startswith("lightpasses_")) if os.path.isdir(out_dir) else []
        stop("%s not found (render frame %d or pass --frame N); in the folder: %s" % (exr_path, frame, found or "nothing"))
    # Star scene.json bi po neuspeli kontroli export_pack.py tiho uporabil s stalimi skupinami
    scene_path = os.path.join(out_dir, "scene.json")
    if os.path.exists(scene_path):
        os.remove(scene_path)
    stem = os.path.splitext(os.path.basename(bpy.data.filepath))[0]
    groups_path = args.groups or os.path.join(os.path.dirname(bpy.data.filepath), stem + ".groups.json")
    if args.groups and not os.path.exists(args.groups):
        stop("groups file not found: %s" % args.groups)

    inp = oiio.ImageInput.open(exr_path)
    if inp is None:
        stop(oiio.geterror())
    index = {}
    i = 0
    while inp.seek_subimage(i, 0):
        index[inp.spec().get_string_attribute("name")] = i
        i += 1
    spec = inp.spec(0, 0)
    cs = spec.get_string_attribute("oiio:ColorSpace") or spec.get_string_attribute("colorInteropID")
    if not cs.startswith("lin_rec709"):
        stop("EXR is in color space '%s', the plugin expects linear Rec.709 (lin_rec709): "
             "run setup_passes.py again and render" % (cs or "untagged"))
    fixtures = [n for n in index if not n.startswith("raw_") and n != "combined"]
    missing = [n for n in ["raw_combined"] + ["raw_" + f for f in fixtures] if n not in index]
    if not fixtures or missing:
        stop("EXR does not have the expected layers (light groups %s, missing %s): run setup_passes.py and render again"
             % (fixtures, missing))
    groups = load_groups(groups_path, fixtures)

    w, h, y_org = spec.width, spec.height, spec.y
    for n, idx in index.items():
        inp.seek_subimage(idx, 0)
        if (inp.spec().width, inp.spec().height) != (w, h):
            stop("layer %s has a different resolution than the others" % n)

    def band(name, y0, y1):
        idx = index[name]
        inp.seek_subimage(idx, 0)
        px = inp.read_scanlines(idx, 0, y_org + y0, y_org + y1, 0, 0, 3, "float")
        return np.asarray(px, dtype=np.float32).reshape(y1 - y0, w, 3)

    # Po pasovih vrstic: pomnilnik ostane majhen tudi pri 8K (nekaj pasov hkrati, ne celih plasti)
    rows = max(1, BAND_PIXELS // w)
    lum_sum = dict.fromkeys(fixtures, 0.0)
    lum_max = dict.fromkeys(fixtures, 0.0)
    over_1 = dict.fromkeys(fixtures, 0)
    raw_diff = raw_ref = den_diff = den_ref = 0.0
    comb_max = 0.0
    for y0 in range(0, h, rows):
        y1 = min(h, y0 + rows)
        raw_sum = den_sum = 0.0
        for f in fixtures:
            raw_sum = raw_sum + band("raw_" + f, y0, y1)
            den = band(f, y0, y1)
            den_sum = den_sum + den
            lum = den @ LUMA
            lum_sum[f] += float(lum.sum(dtype=np.float64))
            lum_max[f] = max(lum_max[f], float(lum.max()))
            over_1[f] += int((lum > 1.0).sum())
        comb = band("raw_combined", y0, y1)
        raw_diff += float(np.abs(raw_sum - comb).sum(dtype=np.float64))
        raw_ref += float(comb.sum(dtype=np.float64))
        comb_max = max(comb_max, float(comb.max()))
        if "combined" in index:
            comb = band("combined", y0, y1)
            den_diff += float(np.abs(den_sum - comb).sum(dtype=np.float64))
            den_ref += float(comb.sum(dtype=np.float64))
    inp.close()

    npx = w * h
    stats = {f: {"mean": round(lum_sum[f] / npx, 5), "max": round(lum_max[f], 3),
                 "pct_over_1": round(100.0 * over_1[f] / npx, 3)} for f in fixtures}
    report = {
        "fixtures": len(fixtures),
        "raw_sum_vs_raw_combined_rel_err": round(raw_diff / max(raw_ref, 1e-9), 6),
        "den_sum_vs_den_combined_rel_err": round(den_diff / max(den_ref, 1e-9), 6) if "combined" in index else None,
    }

    print("VERIFY", json.dumps(report))
    for f in fixtures:
        print("PASS", f, stats[f])
    if comb_max <= 0.0:
        stop("raw Combined is black: if you changed Render > Denoise, run setup_passes.py again")
    if report["raw_sum_vs_raw_combined_rel_err"] > MAX_ADDITIVITY_ERR:
        stop("the pass sum differs from Combined by %.2f %% (limit %d %%): some light is in no light group "
             "(emissive object, world) or Clamping is on"
             % (100 * report["raw_sum_vs_raw_combined_rel_err"], 100 * MAX_ADDITIVITY_ERR))

    scene_json = {
        "name": stem,
        "resolution": [w, h],
        "color": "EXR: scene-linear Rec.709, half float",
        "exr": os.path.basename(exr_path),
        "groups": [{"name": g, "fixtures": [{"id": f} for f in fx]} for g, fx in groups],
    }
    with open(scene_path, "w") as fh:
        json.dump(scene_json, fh, indent=2)
    print("LPM verify: %d groups, %d light groups, %dx%d -> %s" % (len(groups), len(fixtures), w, h, scene_path))


try:
    main()
except LpmStop:
    raise
except Exception as exc:                     # nepricakovana napaka: jasno sporocilo in koda 1
    stop("%s: %s" % (type(exc).__name__, exc))
