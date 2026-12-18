"""
Sinteticen testni paket .lpack v vecji resoluciji (npr. 4K) iz obstojecega paketa.

Vsak sloj razpakira iz RGB9E5, ga bilinearno poveca (sredisca pikslov kot GPU), doda rahlo
zrnatost (kot sum Cycles rendra, da slika ni umetno gladka) in ga spet zapakira v RGB9E5.
Glava (sloji, skupine) ostane enaka, spremenijo se samo width, height in layer_bytes.
Sloje obdeluje enega po enega, zato porabi malo pomnilnika (4K: ~1 GB).

Samo za meritve hitrosti in pomnilnika plugina pri veliki resoluciji (perf testi), ne za show.

Zagon (numpy je v Blenderjevem Pythonu):
    /Applications/Blender.app/Contents/Resources/5.2/python/bin/python3.13 tools/upscale_pack.py \
        renders/passes/temple.lpack renders/passes/temple_4k.lpack 3840 2160 [--grain 0.01]
"""

import argparse
import os
import sys

import numpy as np

HEADER_MAX = 4096


def read_header(path):
    """Glava paketa: seznam vrstic in slovar kljuc -> vrednost (prva pojavitev)."""
    with open(path, "rb") as fh:
        head = fh.read(HEADER_MAX).split(b"\0")[0].decode("ascii")
    lines = head.splitlines()
    if not lines or lines[0] != "LPK1" or "end" not in lines:
        raise RuntimeError("not a valid LPK1 pack: %s" % path)
    kv = {}
    for l in lines:
        if " " in l:
            k, v = l.split(" ", 1)
            kv.setdefault(k, v)
    if kv.get("format") != "rgb9e5":
        raise RuntimeError("only the rgb9e5 format is supported")
    return lines, kv


def unpack_rgb9e5(p):
    """uint32 RGB9E5 -> float32 (..., 3), kot GPU."""
    scale = np.exp2((p >> 27).astype(np.float32) - 24.0)
    return np.stack([(p & 511) * scale, ((p >> 9) & 511) * scale, ((p >> 18) & 511) * scale], axis=-1).astype(np.float32)


def pack_rgb9e5(rgb):
    """float32 (..., 3) -> uint32 GL_RGB9_E5 (enako kot blender/export_pack.py)."""
    N, B, EMAX = 9, 15, 31
    max_val = (2**N - 1) / 2**N * 2.0 ** (EMAX - B)
    c = np.clip(np.nan_to_num(rgb, nan=0.0, posinf=max_val), 0.0, max_val).astype(np.float64)
    maxc = c.max(axis=-1)
    with np.errstate(divide="ignore"):
        e_p = np.maximum(-B - 1, np.floor(np.log2(maxc))) + 1 + B
    max_s = np.floor(maxc / np.exp2(e_p - B - N) + 0.5)
    e = np.where(max_s == 2**N, e_p + 1, e_p)
    scale = np.exp2(e - B - N)[..., None]
    m = np.minimum(np.floor(c / scale + 0.5).astype(np.uint32), 2**N - 1)
    return (m[..., 0] | (m[..., 1] << 9) | (m[..., 2] << 18) | (e.astype(np.uint32) << 27)).astype("<u4")


def axis_weights(n_src, n_dst):
    """Indeksa sosedov in utez za bilinearno povecavo po eni osi (sredisca pikslov, robovi zaprti)."""
    x = (np.arange(n_dst, dtype=np.float64) + 0.5) * n_src / n_dst - 0.5
    x = np.clip(x, 0.0, n_src - 1.0)
    i0 = np.floor(x).astype(np.int64)
    i1 = np.minimum(i0 + 1, n_src - 1)
    return i0, i1, (x - i0).astype(np.float32)


def main():
    # Opis za --help je angleski (izpis skript je v anglescini), docstring modula pa ostane slovenski
    ap = argparse.ArgumentParser(description="Synthetic test .lpack at a larger resolution (e.g. 4K) made from an existing pack")
    ap.add_argument("src")
    ap.add_argument("dst")
    ap.add_argument("width", type=int)
    ap.add_argument("height", type=int)
    ap.add_argument("--grain", type=float, default=0.01, help="relative grain (standard deviation), 0 = none")
    ap.add_argument("--seed", type=int, default=1)
    a = ap.parse_args()

    lines, kv = read_header(a.src)
    sw, sh = int(kv["width"]), int(kv["height"])
    off, lb = int(kv["data_offset"]), int(kv["layer_bytes"])
    # "layers N" je neobvezna vrstica (plugin jo samo preveri): sicer stejemo vrstice "layer <ime>"
    nl = int(kv["layers"]) if "layers" in kv else sum(1 for l in lines if l.startswith("layer "))
    W, H = a.width, a.height
    new_lb = W * H * 4
    out_lines = []
    for l in lines:
        k = l.split(" ", 1)[0]
        out_lines.append({"width": "width %d" % W, "height": "height %d" % H,
                          "layer_bytes": "layer_bytes %d" % new_lb,
                          "data_offset": "data_offset %d" % HEADER_MAX}.get(k, l))
    header = ("\n".join(out_lines) + "\n").encode("ascii")
    if len(header) > HEADER_MAX:
        raise RuntimeError("header is too long")

    tmp = a.dst + ".tmp"
    try:
        write_layers(a, header, off, lb, nl, sw, sh, W, H, tmp)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)  # nedokoncan izhod ne sme ostati na disku
        raise
    os.replace(tmp, a.dst)
    print("PACK %s %dx%d layers %d size %.1f MB" % (a.dst, W, H, nl, os.path.getsize(a.dst) / 2**20))


def write_layers(a, header, off, lb, nl, sw, sh, W, H, tmp):
    """Zapise glavo in vse povecane sloje v zacasno datoteko tmp."""
    yi0, yi1, yf = axis_weights(sh, H)
    xi0, xi1, xf = axis_weights(sw, W)
    rng = np.random.default_rng(a.seed)
    with open(a.src, "rb") as fin, open(tmp, "wb") as fout:
        fout.write(header + b"\0" * (HEADER_MAX - len(header)))
        for i in range(nl):
            fin.seek(off + i * lb)
            src = unpack_rgb9e5(np.frombuffer(fin.read(lb), dtype="<u4").reshape(sh, sw))
            # najprej po vrsticah (y), nato po stolpcih (x); vrstni red vrstic (od spodaj) ostane
            rows = src[yi0] * (1.0 - yf)[:, None, None] + src[yi1] * yf[:, None, None]
            del src
            img = rows[:, xi0] * (1.0 - xf)[None, :, None] + rows[:, xi1] * xf[None, :, None]
            del rows
            if a.grain > 0.0:
                img *= np.maximum(1.0 + a.grain * rng.standard_normal((H, W, 1), dtype=np.float32), 0.0)
            fout.write(pack_rgb9e5(img).tobytes())
            del img
            print("layer %d/%d" % (i + 1, nl), file=sys.stderr)


main()
