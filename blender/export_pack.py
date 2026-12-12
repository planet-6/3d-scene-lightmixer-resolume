"""
Izvoz light passov v paket .lpack za FFGL plugin LightPass Mixer.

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
    blender -b --factory-startup --python blender/export_pack.py
"""

import json
import os

import numpy as np
import OpenImageIO as oiio

PROJECT_DIR = "/Users/gregor/Documents/world_lights_resolume"
PASS_DIR = os.path.join(PROJECT_DIR, "renders", "passes")
EXR_PATH = os.path.join(PASS_DIR, "exr", "lightpasses0001.exr")
SCENE_JSON = os.path.join(PASS_DIR, "scene.json")
OUT_PATH = os.path.join(PASS_DIR, "temple.lpack")
DATA_ALIGN = 4096


def read_layers(path, wanted):
    """Prebere samo zahtevane plasti iz multilayer EXR (float32 RGB, vrstice od zgoraj)."""
    inp = oiio.ImageInput.open(path)
    if inp is None:
        raise RuntimeError(oiio.geterror())
    out = {}
    i = 0
    while inp.seek_subimage(i, 0):
        spec = inp.spec()
        name = spec.get_string_attribute("name")
        if name in wanted:
            px = inp.read_image(i, 0, 0, 3, "float")
            out[name] = np.asarray(px, dtype=np.float32).reshape(spec.height, spec.width, 3)
        i += 1
    inp.close()
    missing = [n for n in wanted if n not in out]
    if missing:
        raise RuntimeError("V EXR manjkajo plasti: %s" % missing)
    return out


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
    with open(SCENE_JSON) as fh:
        scene = json.load(fh)
    # Sloji po vrsti skupin, da so fiksture skupine zaporedne
    layer_ids = [fx["id"] for g in scene["groups"] for fx in g["fixtures"]]
    L = read_layers(EXR_PATH, set(layer_ids))
    h, w, _ = L[layer_ids[0]].shape
    layer_bytes = w * h * 4

    lines = ["LPK1", "width %d" % w, "height %d" % h, "format rgb9e5",
             "data_offset %d" % DATA_ALIGN, "layer_bytes %d" % layer_bytes,
             "layers %d" % len(layer_ids)]
    lines += ["layer %s" % n for n in layer_ids]
    lines.append("groups %d" % len(scene["groups"]))
    first = 0
    for g in scene["groups"]:
        n = len(g["fixtures"])
        lines.append("group %d %d %s" % (first, n, g["name"]))
        first += n
    lines.append("end")
    header = ("\n".join(lines) + "\n").encode("ascii")
    if len(header) > DATA_ALIGN:
        raise RuntimeError("Glava je predolga")

    max_rel = 0.0
    with open(OUT_PATH + ".tmp", "wb") as fh:
        fh.write(header + b"\0" * (DATA_ALIGN - len(header)))
        for n in layer_ids:
            img = L[n][::-1]                       # vrstice od spodaj navzgor (OpenGL)
            packed = pack_rgb9e5(img)
            # Kontrola kvantizacije: relativna napaka glede na najsvetlejsi kanal piksla
            back = unpack_rgb9e5(packed)
            ref = np.clip(img, 0, None).astype(np.float64)
            denom = np.maximum(ref.max(axis=-1, keepdims=True), 1e-6)
            mask = ref.max(axis=-1) > 1e-4
            if mask.any():
                max_rel = max(max_rel, float((np.abs(back - ref) / denom)[mask].max()))
            fh.write(packed.tobytes())
    os.replace(OUT_PATH + ".tmp", OUT_PATH)

    size = os.path.getsize(OUT_PATH)
    print("PACK", json.dumps({
        "path": OUT_PATH, "size_mb": round(size / 2**20, 2), "width": w, "height": h,
        "layers": len(layer_ids), "vram_mb": round(len(layer_ids) * layer_bytes / 2**20, 2),
        "rgb9e5_max_rel_err": round(max_rel, 5),
    }))


main()
