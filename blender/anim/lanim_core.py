"""
Skupne funkcije orodja za animirane loope (.lanim): branje EXR, RGB9E5, krivulja, YCbCr ravnine,
spreminjanje velikosti, prostorski filtri, varovalo pomnilnika.

Tece v Blenderjevem Pythonu (numpy, OpenImageIO), brez bpy. Vse konvencije so enake kot v pluginu
(ffgl/LightPassMixer/src) in v raziskavi animiranih loopov (rezultati 7 do 17):
  - slike so (vrstice, stolpci, kanali), vrstica 0 = VRH slike (EXR); paket .lpack ima vrstice od spodaj,
    zato orodje pri pisanju paketa vrstice obrne;
  - ostanek je "razlika krivulje": E = f(A) - f(DC), f(x) = (x / peak)^(1 / 2,4), koda = 512 + 511 * E / Emax;
  - YCbCr po BT.709 (KR 0,2126, KB 0,0722), poln razpon, nicla pri kodi 512.
"""
import hashlib
import math
import os
import resource
import shutil
import subprocess
import sys
import threading
import time

import numpy as np
import OpenImageIO as oiio

KR, KB = 0.2126, 0.0722
KG = 1.0 - KR - KB
GAMMA = 2.4
# Poti do orodij: okolje LPM_* (make_loop.sh jih izvozi, ko jih preveri; lastna imena, da jih splosne
# spremenljivke lupine ne povozijo) ali privzete poti na tem Macu
def _brew_tool(name):
    """Homebrew (Apple Silicon /opt/homebrew, Intel /usr/local), sicer PATH. Edini vir za te poti: make_loop.sh jih vprasa tu."""
    for d in ("/opt/homebrew/bin", "/usr/local/bin"):
        if os.access(os.path.join(d, name), os.X_OK):
            return os.path.join(d, name)
    return shutil.which(name) or os.path.join("/opt/homebrew/bin", name)


FFMPEG = os.environ.get("LPM_FFMPEG") or _brew_tool("ffmpeg")
FFPROBE = os.environ.get("LPM_FFPROBE") or _brew_tool("ffprobe")
BLENDER = os.environ.get("LPM_BLENDER") or "/Applications/Blender.app/Contents/MacOS/Blender"


# ---------------------------------------------------------------- varovalo pomnilnika
def start_guard(limit_mb):
    """Nit, ki proces ustavi (koda 9), ce najvecja poraba (maxrss) preseze limit_mb."""
    limit = int(limit_mb) * 1024 * 1024        # macOS: ru_maxrss je v bajtih

    def run():
        while True:
            if resource.getrusage(resource.RUSAGE_SELF).ru_maxrss > limit:
                sys.stderr.write("VAROVALO: pomnilnik nad %d MB, konec\n" % limit_mb)
                sys.stderr.flush()
                os._exit(9)
            time.sleep(0.25)
    threading.Thread(target=run, daemon=True).start()


def peak_mb():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1048576.0


def run_guarded(cmd, limit_mb, log_path, env=None):
    """Zazene podproces z varovalom: vsakih 0,5 s prebere RSS (ps) in ga ustavi nad limit_mb.
    Vrne (izhodna koda, najvecji izmerjeni RSS v MB). Izpis gre v log_path."""
    with open(log_path, "ab") as log:
        p = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, env=env)
        top = 0.0
        while p.poll() is None:
            try:
                rss = subprocess.run(["ps", "-o", "rss=", "-p", str(p.pid)], capture_output=True, text=True).stdout.strip()
                top = max(top, int(rss or 0) / 1024.0)
            except ValueError:
                pass
            if top > limit_mb:
                p.kill()
                p.wait()
                return 137, top
            time.sleep(0.5)
        return p.returncode, top


# ---------------------------------------------------------------- EXR
_part_cache = {}


def part_index(path):
    """{ime dela: indeks} za multi-part EXR (Blender 5.2 zapise en del na sloj)."""
    if path not in _part_cache:
        inp = oiio.ImageInput.open(path)
        if inp is None:
            raise IOError("ne morem odpreti %s: %s" % (path, oiio.geterror()))
        idx, k = {}, 0
        while inp.seek_subimage(k, 0):
            idx[inp.spec().get_string_attribute("name")] = k
            k += 1
        inp.close()
        _part_cache[path] = idx
    return _part_cache[path]


def image_size(path, layer=None):
    inp = oiio.ImageInput.open(path)
    if inp is None:
        raise IOError("ne morem odpreti %s: %s" % (path, oiio.geterror()))
    k = part_index(path)[layer] if layer else 0
    sp = inp.spec(k, 0)
    inp.close()
    return sp.width, sp.height


def read_rgb(path, layer=None, y0=None, y1=None):
    """RGB (float32) dela `layer` (ali prvega dela), vrstice y0..y1 (privzeto vse). NaN in inf -> 0."""
    inp = oiio.ImageInput.open(path)
    if inp is None:
        raise IOError("ne morem odpreti %s: %s" % (path, oiio.geterror()))
    k = part_index(path)[layer] if layer else 0
    sp = inp.spec(k, 0)
    if layer:
        names = list(sp.channelnames)
        if names[:3] != [layer + ".R", layer + ".G", layer + ".B"]:
            inp.close()
            raise IOError("%s: del %s nima kanalov R, G, B (%s)" % (path, layer, names[:4]))
    if y0 is None:
        px = inp.read_image(k, 0, 0, 3, "float")
        h = sp.height
    else:
        inp.seek_subimage(k, 0)
        px = inp.read_scanlines(k, 0, sp.y + y0, sp.y + y1, 0, 0, 3, "float")
        h = y1 - y0
    inp.close()
    if px is None:
        raise IOError("branje %s (%s) ni uspelo: %s" % (path, layer, oiio.geterror()))
    px = np.asarray(px, np.float32).reshape(h, sp.width, 3)
    return np.nan_to_num(px, nan=0.0, posinf=0.0, neginf=0.0)


def write_rgb(path, px):
    out = oiio.ImageOutput.create(path)
    sp = oiio.ImageSpec(px.shape[1], px.shape[0], 3, "float")
    sp.attribute("compression", "zip")
    if not out.open(path, sp):
        raise IOError(oiio.geterror())
    out.write_image(np.ascontiguousarray(px, np.float32))
    out.close()


# ---------------------------------------------------------------- RGB9E5 (kot blender/export_pack.py)
def pack_rgb9e5(rgb):
    """float (..., 3) -> uint32 GL_RGB9_E5. Mora ostati enako kot pack_rgb9e5 v blender/export_pack.py
    (preverja lanim_tool.py selftest)."""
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
    e = (p >> 27).astype(np.float64)
    scale = np.exp2(e - 15 - 9)
    r = (p & 511) * scale
    g = ((p >> 9) & 511) * scale
    b = ((p >> 18) & 511) * scale
    return np.stack([r, g, b], axis=-1).astype(np.float32)


def q9e5(rgb):
    """Vrednost, ki jo plugin vidi iz paketa: RGB9E5 in nazaj (float32)."""
    return unpack_rgb9e5(pack_rgb9e5(rgb))


# ---------------------------------------------------------------- krivulja in kode
def enc(x, peak):
    return np.power(np.clip(np.asarray(x, np.float32) / np.float32(peak), 0.0, 1.0), np.float32(1.0 / GAMMA))


def dec(e, peak):
    return (np.power(np.clip(e, 0.0, 1.0), np.float32(GAMMA)) * np.float32(peak)).astype(np.float32)


def srgb8(x):
    x = np.clip(x, 0.0, 1.0)
    return np.where(x <= 0.0031308, 12.92 * x, 1.055 * np.power(x, 1 / 2.4) - 0.055) * 255.0


def codes(mean, rms, g):
    """Vidnost odklona rms okoli mean pri osvetlitvi g, v 8-bit kodah sRGB (najvecji kanal)."""
    c = (srgb8(g * (mean + rms)) - srgb8(g * np.maximum(mean - rms, 0.0))) * 0.5
    return c.max(axis=-1)


def planes_signed(e, sub):
    """e: predznacene vrednosti [-1, 1] (h, w, 3) -> ravnine Y, Cb, Cr (uint16, nicla 512).
    sub: 4:2:0 (barvni ravnini sta povprecje 2 x 2)."""
    y = KR * e[..., 0] + KG * e[..., 1] + KB * e[..., 2]
    cb = (e[..., 2] - y) / (2 * (1 - KB))
    cr = (e[..., 0] - y) / (2 * (1 - KR))
    if sub:
        h, w = y.shape
        cb = cb.reshape(h // 2, 2, w // 2, 2).mean(axis=(1, 3))
        cr = cr.reshape(h // 2, 2, w // 2, 2).mean(axis=(1, 3))
    q = lambda p: np.clip(np.round(512 + 511 * p), 0, 1023).astype("<u2")
    return q(y), q(cb), q(cr)


def ycc_to_rgb(y, cb, cr):
    """Predznacene YCbCr ((koda - 512) / 511) -> RGB, kot matrika v shaderju."""
    r = y + 2 * (1 - KR) * cr
    b = y + 2 * (1 - KB) * cb
    return np.stack([r, (y - KR * r - KB * b) / KG, b], axis=-1)


# ---------------------------------------------------------------- spreminjanje velikosti in filtri
def _area_w(n_out, n_in):
    s = n_in / n_out
    W = np.zeros((n_out, n_in), np.float32)
    for i in range(n_out):
        a, b = i * s, (i + 1) * s
        for j in range(int(np.floor(a)), min(int(np.ceil(b)), n_in)):
            W[i, j] = (min(b, j + 1) - max(a, j)) / s
    return W


def _bil_w(n_out, n_in):
    s = n_in / n_out
    W = np.zeros((n_out, n_in), np.float32)
    for i in range(n_out):
        p = min(max((i + 0.5) * s - 0.5, 0), n_in - 1)
        j = min(int(np.floor(p)), max(n_in - 2, 0))
        f = p - j
        W[i, j] += 1 - f
        if n_in > 1:
            W[i, j + 1] += f
    return W


_rs_cache = {}


def resize(a, H, W, kind):
    """kind 'area' (pomanjsanje s povprecjem ploskve) ali 'bil' (bilinearno, sredinska lega, kot GL_LINEAR)."""
    f = _area_w if kind == "area" else _bil_w
    out = np.asarray(a, np.float32)
    for ax, n in ((0, H), (1, W)):
        if out.shape[ax] == n:
            continue
        key = (kind, n, out.shape[ax])
        if key not in _rs_cache:
            _rs_cache[key] = f(n, out.shape[ax])
        out = np.moveaxis(np.tensordot(_rs_cache[key], out, axes=([1], [ax])), 0, ax)
    return out


def boxk(a, k):
    """Skatlast filter k x k (liho) po prvih dveh oseh, rob ponovljen."""
    r = k // 2
    p = np.pad(a, ((r, r), (r, r)) + ((0, 0),) * (a.ndim - 2), mode="edge")
    acc = np.zeros(a.shape, np.float32)
    for dy in range(k):
        for dx in range(k):
            acc += p[dy:dy + a.shape[0], dx:dx + a.shape[1]]
    return acc / (k * k)


def dilate(m, r):
    """Razsiritev maske z oknom 3 x 3, r-krat (zunaj slike False)."""
    for _ in range(r):
        p = np.pad(m, 1)
        acc = np.zeros_like(m)
        for dy in range(3):
            for dx in range(3):
                acc |= p[dy:dy + m.shape[0], dx:dx + m.shape[1]]
        m = acc
    return m


def median_k(a, k):
    """Prostorska mediana k x k po kanalih (rob ponovljen)."""
    r = k // 2
    out = np.empty_like(a)
    for c in range(a.shape[2]):
        p = np.pad(a[..., c], r, mode="edge")
        v = np.lib.stride_tricks.sliding_window_view(p, (k, k))
        out[..., c] = np.median(v, axis=(-2, -1))
    return out


def blur_sep(a, sigma=None, box=None):
    """Lociv Gaussov (sigma) ali skatlast (box, liho) filter po prvih dveh oseh, rob ponovljen."""
    if sigma is not None:
        r = int(3 * sigma + 0.5)
        k = np.exp(-0.5 * (np.arange(-r, r + 1) / sigma) ** 2)
    else:
        r = box // 2
        k = np.ones(box)
    k = (k / k.sum()).astype(np.float32)
    out = np.asarray(a, np.float32)
    for ax in (0, 1):
        p = np.pad(out, [(r, r) if i == ax else (0, 0) for i in range(out.ndim)], mode="edge")
        acc = np.zeros_like(out)
        for i, kv in enumerate(k):
            sl = [slice(None)] * out.ndim
            sl[ax] = slice(i, i + out.shape[ax])
            acc += kv * p[tuple(sl)]
        out = acc
    return out


def odd(x):
    x = int(round(x))
    return x if x % 2 else x + 1


def chi_median_ratio(dof):
    """Mediana / povprecje porazdelitve chi2 z dof prostostnimi stopnjami (Wilson-Hilferty;
    za 7 tocno vrednost iz raziskave)."""
    if dof == 7:
        return 0.9079
    return (1.0 - 2.0 / (9.0 * dof)) ** 3


def f_quantile(d1, d2, q=0.999):
    """Kvantil porazdelitve F(d1, d2). Za (6, 8) vrednost iz raziskave, sicer Monte Carlo s fiksnim semenom."""
    if (d1, d2) == (6, 8) and q == 0.999:
        return 12.9
    rng = np.random.default_rng(12345)
    x = (rng.chisquare(d1, 400000) / d1) / (rng.chisquare(d2, 400000) / d2)
    return float(np.quantile(x, q))


def bil_sample(plane, ys, xs):
    """Bilinearno vzorcenje ravnine na locivi mrezi ys x xs, kot GL_LINEAR na GL_TEXTURE_RECTANGLE
    (sredisce teksla pri +0,5, rob clamp)."""
    p = np.asarray(plane, np.float32)

    def ax(c, n):
        c = np.clip(np.asarray(c, np.float64) - 0.5, 0, n - 1)
        i0 = np.minimum(np.floor(c).astype(int), max(n - 2, 0))
        return i0, (c - i0).astype(np.float32), np.minimum(i0 + 1, n - 1)
    iy, fy, iy1 = ax(ys, p.shape[0])
    ix, fx, ix1 = ax(xs, p.shape[1])
    a = p[iy][:, ix] * (1 - fx) + p[iy][:, ix1] * fx
    b = p[iy1][:, ix] * (1 - fx) + p[iy1][:, ix1] * fx
    return a * (1 - fy)[:, None] + b * fy[:, None]


def sha256_range(path, start, length, chunk=1 << 22):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        f.seek(start)
        left = length
        while left > 0:
            b = f.read(min(chunk, left))
            if not b:
                raise IOError("%s: datoteka je krajsa od pricakovane" % path)
            h.update(b)
            left -= len(b)
    return h.hexdigest()


def pct(v, qs=(50, 99, 99.9)):
    v = np.asarray(v, np.float64).ravel()
    if v.size == 0:
        return None
    r = {("p%g" % q).replace(".", "_"): round(float(np.percentile(v, q)), 3) for q in qs}
    r["max"] = round(float(v.max()), 3)
    return r


def gcd(a, b):
    return math.gcd(int(a), int(b))
