"""
Izvoz light passov v paket .lpack za FFGL plugin LightPass Mixer.

Prebere scene.json (iz verify_passes.py) in denoisane passe iz multilayer EXR v isti mapi
ter zapise paket atomarno (<ime>.lpack.tmp, nato preimenovanje).

Format (verzija 1):
  - besedilna glava (ASCII, vrstice), zakljucena z vrstico "end",
    dopolnjena z nicelnimi bajti do odmika DATA_ALIGN (4096, poravnano na stran);
  - nato surovi podatki: za vsak sloj width*height uint32 v formatu GL_RGB9_E5
    (deljeni eksponent, 4 bajti na piksel, HDR, linearno), vrstice od spodaj navzgor
    (OpenGL konvencija), sloji po vrsti kot v glavi.

Glava:
    LPK1
    width 1280
    height 720
    format rgb9e5
    data_offset 4096
    layer_bytes 3686400
    layers 14
    layer col_L1
    ...
    groups 5
    group 0 6 Column LEDs        (prvi sloj, stevilo slojev, ime; fiksture skupine so zaporedne)
    ...
    end

Zakaj RGB9E5: pol manj VRAM kot RGBA16F (4 namesto 8 bajtov), ohrani vrednosti nad 1.0,
GPU ga filtrira nativno in ga nalozimo brez pretvorbe na CPU (GL_UNSIGNED_INT_5_9_9_9_REV).

Zagon:
    blender -b scena.blend --python blender/export_pack.py [-- --out PAKET.lpack]
    blender -b --factory-startup --python blender/export_pack.py -- --dir MAPA [--out PAKET.lpack]
Mapa je privzeto izhodna mapa iz setup_passes.py (vozlisce LPM_EXR odprte scene), paket
privzeto MAPA/<ime .blend>.lpack.
"""

import argparse
import json
import os
import sys

import bpy
import numpy as np
import OpenImageIO as oiio

EXR_NODE = "LPM_EXR"             # vozlisce iz setup_passes.py
DATA_ALIGN = 4096
# Meje plugina (LpackFile.cpp, LightPassMixer)
MAX_SIZE = 8192
MAX_LAYERS = 64
MAX_GROUPS = 8
MAX_BYTES = 3 << 30
# Pas vrstic na korak: pakiranje porabi ~270 B na piksel (float64 vmesni rezultati),
# 2**20 pikslov je torej ~300 MB ne glede na resolucijo (cela 8K plast bi bila ~18 GB)
BAND_PIXELS = 1 << 20


class LpmStop(RuntimeError):
    """Napaka, ki jo skripta sporoci sama (sporocilo je ze jasno)."""


def stop(msg):
    """Izpise napako in ustavi skripto; v ozadju z izhodno kodo 1."""
    msg = "LPM export: stopped: " + msg
    if bpy.app.background:
        print(msg)
        sys.exit(1)
    raise LpmStop(msg)


def parse_args():
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    ap = argparse.ArgumentParser(prog="export_pack.py")
    ap.add_argument("--dir", help="folder with scene.json and the EXR (default: the output folder of the open .blend)")
    ap.add_argument("--out", help="pack path (default: <folder>/<name>.lpack)")
    return ap.parse_args(argv)


def pass_dir():
    """Izhodna mapa iz vozlisca LPM_EXR odprte scene."""
    if not bpy.data.filepath:
        stop("open the .blend that setup_passes.py ran on, or pass --dir FOLDER")
    tree = bpy.context.scene.compositing_node_group
    node = tree.nodes.get(EXR_NODE) if tree else None
    if node is None:
        stop("no %s node in the compositor: run setup_passes.py first" % EXR_NODE)
    return bpy.path.abspath(node.directory)


def pack_rgb9e5(rgb):
    """float32 (..., 3) -> uint32 GL_RGB9_E5 po specifikaciji OpenGL (EXT_texture_shared_exponent)."""
    N, B, EMAX = 9, 15, 31
    max_val = (2**N - 1) / 2**N * 2.0 ** (EMAX - B)
    c = np.clip(np.nan_to_num(rgb, nan=0.0, posinf=max_val), 0.0, max_val).astype(np.float64)
    maxc = c.max(axis=-1)
    with np.errstate(divide="ignore"):
        e_p = np.maximum(-B - 1, np.floor(np.log2(maxc))) + 1 + B
    max_s = np.floor(maxc / np.exp2(e_p - B - N) + 0.5)
    e = np.where(max_s == 2**N, e_p + 1, e_p)
    scale = np.exp2(e - B - N)[..., None]
    m = np.floor(c / scale + 0.5).astype(np.uint32)
    m = np.minimum(m, 2**N - 1)
    return (m[..., 0] | (m[..., 1] << 9) | (m[..., 2] << 18) | (e.astype(np.uint32) << 27)).astype("<u4")


def unpack_rgb9e5(p):
    """Obratna pretvorba (za kontrolo napake)."""
    e = (p >> 27).astype(np.float64)
    scale = np.exp2(e - 15 - 9)
    r = (p & 511) * scale
    g = ((p >> 9) & 511) * scale
    b = ((p >> 18) & 511) * scale
    return np.stack([r, g, b], axis=-1)


def main():
    args = parse_args()
    src_dir = os.path.abspath(args.dir) if args.dir else pass_dir()
    scene_path = os.path.join(src_dir, "scene.json")
    if not os.path.exists(scene_path):
        stop("%s not found: run verify_passes.py first" % scene_path)
    with open(scene_path) as fh:
        scene = json.load(fh)
    exr_path = os.path.join(src_dir, scene["exr"])
    out_path = os.path.abspath(args.out) if args.out else os.path.join(src_dir, scene["name"] + ".lpack")

    # Sloji po vrsti skupin, da so fiksture skupine zaporedne
    groups = scene["groups"]
    layer_ids = [fx["id"] for g in groups for fx in g["fixtures"]]
    inp = oiio.ImageInput.open(exr_path)
    if inp is None:
        stop(oiio.geterror())
    index = {}
    i = 0
    while inp.seek_subimage(i, 0):
        index[inp.spec().get_string_attribute("name")] = i
        i += 1
    missing = [n for n in layer_ids if n not in index]
    if missing:
        stop("layers missing in the EXR: %s" % missing)
    inp.seek_subimage(index[layer_ids[0]], 0)
    w, h, y_org = inp.spec().width, inp.spec().height, inp.spec().y
    layer_bytes = w * h * 4

    problems = []
    if w > MAX_SIZE or h > MAX_SIZE:
        problems.append("resolution %dx%d (at most %d)" % (w, h, MAX_SIZE))
    if len(layer_ids) > MAX_LAYERS:
        problems.append("%d passes (at most %d)" % (len(layer_ids), MAX_LAYERS))
    if len(set(layer_ids)) != len(layer_ids):
        problems.append("a pass is in more than one group")
    if len(groups) > MAX_GROUPS:
        problems.append("%d groups (at most %d)" % (len(groups), MAX_GROUPS))
    if len(layer_ids) * layer_bytes > MAX_BYTES:
        problems.append("%.1f GiB of passes (at most 3 GiB)" % (len(layer_ids) * layer_bytes / 2**30))

    lines = ["LPK1", "width %d" % w, "height %d" % h, "format rgb9e5",
             "data_offset %d" % DATA_ALIGN, "layer_bytes %d" % layer_bytes,
             "layers %d" % len(layer_ids)]
    lines += ["layer %s" % n for n in layer_ids]
    lines.append("groups %d" % len(groups))
    first = 0
    for g in groups:
        n = len(g["fixtures"])
        lines.append("group %d %d %s" % (first, n, g["name"]))
        first += n
    lines.append("end")
    text = "\n".join(lines) + "\n"
    if not text.isascii():
        problems.append("group and light group names must be ASCII")
    elif len(text) > DATA_ALIGN:
        problems.append("header too long (%d B, at most %d): fewer or shorter names" % (len(text), DATA_ALIGN))
    if problems:
        stop("; ".join(problems))
    header = text.encode("ascii")

    # Sloje pakiramo po enega in v pasovih vrstic. Paket ima vrstice od spodaj navzgor (OpenGL),
    # zato beremo pasove od dna slike proti vrhu in vsak pas obrnemo.
    rows = max(1, BAND_PIXELS // w)
    max_rel = 0.0
    with open(out_path + ".tmp", "wb") as fh:
        fh.write(header + b"\0" * (DATA_ALIGN - len(header)))
        for n in layer_ids:
            idx = index[n]
            inp.seek_subimage(idx, 0)
            if (inp.spec().width, inp.spec().height) != (w, h):
                stop("layer %s has a different resolution" % n)
            for y1 in range(h, 0, -rows):
                y0 = max(0, y1 - rows)
                inp.seek_subimage(idx, 0)
                px = inp.read_scanlines(idx, 0, y_org + y0, y_org + y1, 0, 0, 3, "float")
                img = np.asarray(px, dtype=np.float32).reshape(y1 - y0, w, 3)[::-1]
                packed = pack_rgb9e5(img)
                # Kontrola kvantizacije: relativna napaka glede na najsvetlejsi kanal piksla
                back = unpack_rgb9e5(packed)
                ref = np.clip(img, 0, None).astype(np.float64)
                denom = np.maximum(ref.max(axis=-1, keepdims=True), 1e-6)
                mask = ref.max(axis=-1) > 1e-4
                if mask.any():
                    max_rel = max(max_rel, float((np.abs(back - ref) / denom)[mask].max()))
                fh.write(packed.tobytes())
    inp.close()
    os.replace(out_path + ".tmp", out_path)

    size = os.path.getsize(out_path)
    print("PACK", json.dumps({
        "path": out_path, "size_mb": round(size / 2**20, 2), "width": w, "height": h,
        "layers": len(layer_ids), "groups": len(groups),
        "vram_mb": round(len(layer_ids) * layer_bytes / 2**20, 2),
        "rgb9e5_max_rel_err": round(max_rel, 5),
    }))


try:
    main()
except LpmStop:
    raise
except Exception as exc:                     # nepricakovana napaka: jasno sporocilo in koda 1
    stop("%s: %s" % (type(exc).__name__, exc))
