"""
Skupine luci za mesalnik: slika z ostevilcenimi lucmi, predlog skupin in zapis <ime .blend>.groups.json.

Pozene se po renderju (korak 2), pred verify_passes.py (korak 3), na isti .blend. Iz EXR naredi
DIR/<ime>_lights.png: levo vse luci skupaj, z oznako (stevilka) tam, kjer posamezna luc najbolj sveti,
desno vsaka luc posebej s stevilko in imenom. Nato predlaga skupine (po imenih: wall_L1..wall_L4 ->
"Wall L") in vprasa, kako jih zelis. Vrstni red stevilk v skupini je vrstni red chasea (1-4 8-5 = krog).
Na koncu zapise <ime .blend>.groups.json (bereta ga setup_passes.py in verify_passes.py) in
DIR/<ime>_groups.png: luci v barvi skupine, povezane v vrstnem redu chasea.

Vnos skupin: ena skupina na vrstico, "Ime: luci", npr.
    Walls: 1-4 8-5
    Ceiling: 9 10
Luci so stevilke s slike (3), razponi naprej ali nazaj (1-4, 8-5) ali imena light groups.
Najvec 8 skupin, vsaka luc natanko enkrat (enako kot verify_passes.py).

Zagon:
    blender -b scena.blend --python blender/group_lights.py [-- --frame N] [--exr EXR] [--groups DATOTEKA]
                                                           [--set "Walls: 1-4 8-5; Ceiling: 9 10"] [--sheet-only] [--no-open]
--exr: EXR namesto DIR/lightpasses_<frame>.exr (DIR iz vozlisca LPM_EXR).
--groups: pot datoteke s skupinami (privzeto <ime .blend>.groups.json poleg .blend).
--set: zapise te skupine brez vprasanja (podpicje loci skupine).
--sheet-only: samo slika luci in predlog, brez zapisa. --no-open: slike ne odpre v Preview.
Brez --set in --sheet-only v terminalu vprasa. Ce datoteka s skupinami ze obstaja, je predlog ta datoteka.
Skripta ne spremeni .blend.
"""

import argparse
import json
import math
import os
import re
import subprocess
import sys

import bpy
import numpy as np
import OpenImageIO as oiio

EXR_NODE = "LPM_EXR"             # vozlisce iz setup_passes.py
EXR_FILE = "lightpasses_%04d.exr"
MAX_GROUPS = 8                   # plugin pokaze najvec 8 trakov
HEADER_MAX = 4096                # glava paketa (export_pack.py)
BAND_PIXELS = 1 << 20            # plasti beremo v pasovih vrstic (malo pomnilnika tudi pri 8K)
OVERVIEW = 900                   # daljsa stranica pregleda na sliki (px)
SHEET_W = 1800                   # ciljna sirina slike luci
LUMA = np.array([0.2126, 0.7152, 0.0722], dtype=np.float32)
GROUP_COLORS = [(1.0, 0.35, 0.3), (0.3, 0.75, 1.0), (1.0, 0.85, 0.25), (0.45, 1.0, 0.45),
                (1.0, 0.45, 1.0), (1.0, 0.6, 0.2), (0.6, 0.55, 1.0), (0.35, 1.0, 0.9)]

# Pisava 5 x 7 (vrstica = 5 bitov, zgornji bit levo); male crke se izpisejo kot velike
FONT = {
    "0": "0E 11 13 15 19 11 0E", "1": "04 0C 04 04 04 04 0E", "2": "0E 11 01 02 04 08 1F",
    "3": "1F 02 04 02 01 11 0E", "4": "02 06 0A 12 1F 02 02", "5": "1F 10 1E 01 01 11 0E",
    "6": "06 08 10 1E 11 11 0E", "7": "1F 01 02 04 08 08 08", "8": "0E 11 11 0E 11 11 0E",
    "9": "0E 11 11 0F 01 02 0C", "A": "0E 11 11 1F 11 11 11", "B": "1E 11 11 1E 11 11 1E",
    "C": "0E 11 10 10 10 11 0E", "D": "1C 12 11 11 11 12 1C", "E": "1F 10 10 1E 10 10 1F",
    "F": "1F 10 10 1E 10 10 10", "G": "0E 11 10 17 11 11 0F", "H": "11 11 11 1F 11 11 11",
    "I": "0E 04 04 04 04 04 0E", "J": "07 02 02 02 02 12 0C", "K": "11 12 14 18 14 12 11",
    "L": "10 10 10 10 10 10 1F", "M": "11 1B 15 15 11 11 11", "N": "11 11 19 15 13 11 11",
    "O": "0E 11 11 11 11 11 0E", "P": "1E 11 11 1E 10 10 10", "Q": "0E 11 11 11 15 12 0D",
    "R": "1E 11 11 1E 14 12 11", "S": "0F 10 10 0E 01 01 1E", "T": "1F 04 04 04 04 04 04",
    "U": "11 11 11 11 11 11 0E", "V": "11 11 11 11 11 0A 04", "W": "11 11 11 15 15 15 0A",
    "X": "11 11 0A 04 0A 11 11", "Y": "11 11 11 0A 04 04 04", "Z": "1F 01 02 04 08 10 1F",
    "_": "00 00 00 00 00 00 1F", "-": "00 00 00 1F 00 00 00", ".": "00 00 00 00 00 0C 0C",
    ":": "00 0C 0C 00 0C 0C 00", " ": "00 00 00 00 00 00 00", "(": "02 04 08 08 08 04 02",
    ")": "08 04 02 02 02 04 08", "/": "01 01 02 04 08 10 10", ">": "08 04 02 01 02 04 08",
    "?": "0E 11 01 02 04 00 04",
}


class LpmStop(RuntimeError):
    """Napaka, ki jo skripta sporoci sama (sporocilo je ze jasno)."""


def stop(msg):
    """Izpise napako in ustavi skripto; v ozadju z izhodno kodo 1."""
    msg = "LPM groups: stopped: " + msg
    if bpy.app.background:
        print(msg)
        sys.exit(1)
    raise LpmStop(msg)


def parse_args():
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    ap = argparse.ArgumentParser(prog="group_lights.py")
    ap.add_argument("--frame", type=int, help="rendered frame (default: the scene's current frame)")
    ap.add_argument("--exr", help="EXR (default: DIR/lightpasses_<frame>.exr)")
    ap.add_argument("--groups", help="groups file (default: <blend name>.groups.json next to the .blend)")
    ap.add_argument("--set", dest="spec", help='groups without asking, e.g. "Walls: 1-4 8-5; Ceiling: 9 10"')
    ap.add_argument("--sheet-only", action="store_true", help="only the lights image and the proposal")
    ap.add_argument("--no-open", action="store_true", help="do not open the lights image in Preview")
    return ap.parse_args(argv)


def pass_dir():
    """Izhodna mapa iz vozlisca LPM_EXR odprte scene."""
    tree = bpy.context.scene.compositing_node_group
    node = tree.nodes.get(EXR_NODE) if tree else None
    if node is None:
        stop("no %s node in the compositor: run setup_passes.py first (or pass --exr)" % EXR_NODE)
    return bpy.path.abspath(node.directory)


def natural_key(s):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


# ---------------------------------------------------------------- slike
def read_small(path, f):
    """Vse luci (denoisane plasti) pomanjsane za faktor f (povprecje f x f). Vrne (imena, {ime: slika})."""
    inp = oiio.ImageInput.open(path)
    if inp is None:
        stop("cannot open %s: %s" % (path, oiio.geterror()))
    index, i = {}, 0
    while inp.seek_subimage(i, 0):
        index[inp.spec().get_string_attribute("name")] = i
        i += 1
    names = sorted((n for n in index if not n.startswith("raw_") and n != "combined"), key=natural_key)
    if not names:
        inp.close()
        stop("%s has no light group layers: run setup_passes.py and render again" % path)
    spec = inp.spec(0, 0)
    w, h, y_org = spec.width, spec.height, spec.y
    hs, ws = h // f, w // f
    rows = max(1, (BAND_PIXELS // w) // f) * f
    out = {}
    for n in names:
        if (inp.spec(index[n], 0).width, inp.spec(index[n], 0).height) != (w, h):
            inp.close()
            stop("layer %s has a different resolution than the others" % n)
        img = np.zeros((hs, ws, 3), np.float32)
        for y0 in range(0, hs * f, rows):
            y1 = min(hs * f, y0 + rows)
            inp.seek_subimage(index[n], 0)
            px = inp.read_scanlines(index[n], 0, y_org + y0, y_org + y1, 0, 0, 3, "float")
            if px is None:
                inp.close()
                stop("reading %s (%s) failed: %s" % (path, n, oiio.geterror()))
            a = np.nan_to_num(np.asarray(px, np.float32).reshape(y1 - y0, w, 3)[:, :ws * f], nan=0.0, posinf=0.0, neginf=0.0)
            img[y0 // f:y1 // f] = a.reshape((y1 - y0) // f, f, ws, f, 3).mean(axis=(1, 3))
        out[n] = np.maximum(img, 0.0)
    inp.close()
    return names, out


def area_weights(n_out, n_in):
    """Matrika (n_out, n_in) za pomanjsanje s povprecjem ploskve."""
    W = np.zeros((n_out, n_in), np.float32)
    s = n_in / float(n_out)
    for o in range(n_out):
        a, b = o * s, (o + 1) * s
        for k in range(int(a), min(n_in, int(math.ceil(b)))):
            W[o, k] = min(b, k + 1) - max(a, k)
        W[o] /= W[o].sum()
    return W


def resize(img, H, W):
    if img.shape[:2] == (H, W):
        return img
    return np.einsum("yk,kxc->yxc", area_weights(H, img.shape[0]), np.einsum("xk,ykc->yxc", area_weights(W, img.shape[1]), img))


def display(img, gain=1.0):
    """Linearna slika -> sRGB [0, 1]; osvetlitev po 99,5 percentilu svetlosti (x / (1 + x))."""
    lum = img @ LUMA
    p = float(np.percentile(lum, 99.5)) if lum.size else 0.0
    k = 4.0 / p if p > 1e-9 else 1.0
    x = img * k
    x = x / (1.0 + x) * gain
    return np.where(x <= 0.0031308, 12.92 * x, 1.055 * np.power(np.maximum(x, 0.0031308), 1 / 2.4) - 0.055).clip(0, 1)


def hotspot(img):
    """Tocka, kjer luc najbolj sveti (maksimum zglajene svetlosti), (x, y); None za temno luc."""
    lum = img @ LUMA
    if not lum.max() > 0.0:
        return None
    r = max(2, min(lum.shape) // 40)
    c = np.pad(lum, r, mode="edge").cumsum(0).cumsum(1)
    c = np.pad(c, ((1, 0), (1, 0)))
    k = 2 * r + 1
    box = c[k:, k:] - c[:-k, k:] - c[k:, :-k] + c[:-k, :-k]
    y, x = np.unravel_index(int(np.argmax(box)), box.shape)
    return int(x), int(y)


def glyph(ch):
    rows = FONT.get(ch.upper(), FONT["?"]).split()
    return np.array([[(int(r, 16) >> (4 - b)) & 1 for b in range(5)] for r in rows], bool)


def text_mask(text, scale):
    if not text:
        return np.zeros((7 * scale, 1), bool)
    m = np.concatenate([np.pad(glyph(ch), ((0, 0), (0, 1))) for ch in text], axis=1)
    return np.kron(m, np.ones((scale, scale), bool))


def stamp(img, mask, x, y, color):
    """Nalepi masko na (x, y) (zgoraj levo), obrezano na sliko."""
    H, W = img.shape[:2]
    h, w = mask.shape
    x0, y0, x1, y1 = max(0, x), max(0, y), min(W, x + w), min(H, y + h)
    if x0 >= x1 or y0 >= y1:
        return
    sub = mask[y0 - y:y1 - y, x0 - x:x1 - x]
    img[y0:y1, x0:x1][sub] = color


def dilate(mask, r):
    out = np.pad(mask, r)
    acc = np.zeros_like(out)
    for dy in range(-r, r + 1):
        for dx in range(-r, r + 1):
            acc |= np.roll(np.roll(out, dy, 0), dx, 1)
    return acc


def draw_text(img, text, x, y, scale, color=(1, 1, 1)):
    """Besedilo z zgornjim levim kotom v (x, y), s crno obrobo (berljivo na vsaki podlagi); ostane v sliki."""
    m = text_mask(text, scale)
    r = max(1, scale // 2)
    H, W = img.shape[:2]
    x = int(min(max(x, r), max(r, W - m.shape[1] - r)))
    y = int(min(max(y, r), max(r, H - m.shape[0] - r)))
    stamp(img, dilate(m, r), x - r, y - r, (0, 0, 0))
    stamp(img, m, x, y, color)


def draw_disc(img, cx, cy, rad, color):
    H, W = img.shape[:2]
    yy, xx = np.ogrid[:H, :W]
    d = (xx - cx) ** 2 + (yy - cy) ** 2
    img[d <= (rad + 2) ** 2] = (0, 0, 0)
    img[d <= rad ** 2] = color


def draw_line(img, p0, p1, color, width=3):
    n = int(max(abs(p1[0] - p0[0]), abs(p1[1] - p0[1]))) + 1
    H, W = img.shape[:2]
    for t in np.linspace(0.0, 1.0, n):
        x, y = int(round(p0[0] + (p1[0] - p0[0]) * t)), int(round(p0[1] + (p1[1] - p0[1]) * t))
        img[max(0, y - width // 2):min(H, y + width // 2 + 1), max(0, x - width // 2):min(W, x + width // 2 + 1)] = color


def spread(points, min_d, W, H):
    """Oznake, ki bi se prekrivale, premakne v prvo prosto mesto okoli tocke (navzdol, gor, desno, levo,
    nato dlje); ostanejo v sliki (W x H je prostor za zgornji levi kot oznake)."""
    placed = []
    for x, y in points:
        cand = [(x, y)] + [(x + dx * min_d * r, y + dy * min_d * r) for r in range(1, 20)
                           for dx, dy in ((0, 1), (0, -1), (1, 0), (-1, 0), (1, 1), (-1, -1), (1, -1), (-1, 1))]
        for cx, cy in cand:
            if 0 <= cx <= W and 0 <= cy <= H and not any(abs(cx - px) < min_d and abs(cy - py) < min_d for px, py in placed):
                x, y = cx, cy
                break
        placed.append((x, y))
    return placed


def write_png(path, img):
    a = (np.clip(img, 0, 1) * 255.0 + 0.5).astype(np.uint8)
    spec = oiio.ImageSpec(a.shape[1], a.shape[0], 3, "uint8")
    out = oiio.ImageOutput.create(path)
    if out is None or not out.open(path, spec) or not out.write_image(a) or not out.close():
        stop("cannot write %s: %s" % (path, oiio.geterror()))


def lights_sheet(names, imgs, path):
    """Slika luci: pregled z oznakami levo, vsaka luc posebej desno. Vrne linearno vsoto luci in tocke luci
    (None za temno luc)."""
    total = sum(imgs.values())
    Hs, Ws = total.shape[:2]
    over = display(total, 0.6)
    spots = [hotspot(imgs[n]) for n in names]
    scale = max(2, round(max(Hs, Ws) / 300))
    lw, lh = 12 * scale, 7 * scale
    lit = [k for k, p in enumerate(spots) if p is not None]
    labels = spread([(min(max(spots[k][0] - 4 * scale, lh), Ws - lw), min(max(spots[k][1] - 4 * scale, lh), Hs - 2 * lh)) for k in lit],
                    9 * scale, Ws - lw, Hs - 2 * lh)
    for k, (x, y) in zip(lit, labels):
        draw_text(over, str(k + 1), x, y, scale)
    n = len(names)
    best = None
    for r in range(1, n + 1):
        c = int(math.ceil(n / float(r)))
        th = Hs // r
        tw = max(1, round(th * Ws / float(Hs)))
        if th < 90 and best is not None:
            break
        score = abs(c * tw - (SHEET_W - Ws))
        if best is None or score < best[0]:
            best = (score, r, c, th, tw)
    _, r, c, th, tw = best
    sheet = np.zeros((max(Hs, r * th), Ws + 8 + c * tw, 3), np.float32)
    sheet[:Hs, :Ws] = over
    ts = max(1, round(th / 140))
    for k, nme in enumerate(names):
        y, x = (k // c) * th, Ws + 8 + (k % c) * tw
        sheet[y:y + th, x:x + tw] = display(resize(imgs[nme], th, tw))
        sheet[y:y + th, x:x + 1] = 0.0
        sheet[y:y + 1, x:x + tw] = 0.0
        draw_text(sheet, "%d %s%s" % (k + 1, nme, "" if spots[k] else " (DARK)"), x + 3 * ts, y + 3 * ts, ts)
    write_png(path, sheet)
    return total, spots


def groups_image(total, spots, names, groups, path):
    """Luci v barvi skupine, povezane v vrstnem redu chasea; levo spodaj legenda."""
    img = display(total, 0.4)
    Hs, Ws = img.shape[:2]
    scale = max(2, round(max(Hs, Ws) / 300))
    pos = dict(zip(names, spots))
    for g, (gname, fx) in enumerate(groups):
        col = GROUP_COLORS[g % len(GROUP_COLORS)]
        lit = [f for f in fx if pos[f] is not None]
        for a, b in zip(lit[:-1], lit[1:]):
            draw_line(img, pos[a], pos[b], col, max(2, scale))
    for g, (gname, fx) in enumerate(groups):
        col = GROUP_COLORS[g % len(GROUP_COLORS)]
        for k, f in enumerate(fx):
            if pos[f] is None:
                continue                     # temna luc nima mesta na sliki
            x, y = pos[f]
            draw_disc(img, x, y, 3 * scale, col)
            draw_text(img, "%d.%d" % (g + 1, k + 1), x + 4 * scale, y - 3 * scale, max(1, scale - 1), col)
        draw_text(img, "G%d %s" % (g + 1, gname), 2 * scale, Hs - (len(groups) - g) * 9 * scale, scale, col)
    write_png(path, img)


# ---------------------------------------------------------------- skupine
def header_bytes(w, h, layers, groups):
    """Velikost glave paketa (enako kot export_pack.py); groups je seznam (ime, [luci])."""
    lines = ["LPK1", "width %d" % w, "height %d" % h, "format rgb9e5", "data_offset %d" % HEADER_MAX,
             "layer_bytes %d" % (w * h * 4), "layers %d" % len(layers)]
    lines += ["layer %s" % n for n in layers]
    lines.append("groups %d" % len(groups))
    first = 0
    for g, fx in groups:
        lines.append("group %d %d %s" % (first, len(fx), g))
        first += len(fx)
    lines.append("end")
    return len(("\n".join(lines) + "\n").encode("utf-8"))


def check_groups(groups, fixtures, size=None):
    """Pravila verify_passes.load_groups in export_pack.py, malo strozja: tudi podvojena imena skupin, znaki
    : ; " v imenu (pokvarili bi vnos) in velikost glave paketa (ce je size = (sirina, visina) dan)."""
    problems = []
    listed = [f for _, fx in groups for f in fx]
    if not groups:
        problems.append("no groups")
    if len(groups) > MAX_GROUPS:
        problems.append("%d groups (at most %d)" % (len(groups), MAX_GROUPS))
    bad = [g for g, _ in groups if not g.strip() or not g.isascii() or any(c in g for c in ":;\n\"")]
    if bad:
        problems.append("group names must be ASCII, non-empty, without : ; and quotes: %s" % bad)
    names = [g for g, _ in groups]
    if len(set(names)) != len(names):
        problems.append("duplicate group names: %s" % sorted({g for g in names if names.count(g) > 1}))
    if any(not fx for _, fx in groups):
        problems.append("empty groups: %s" % [g for g, fx in groups if not fx])
    dup = sorted({f for f in listed if listed.count(f) > 1}, key=natural_key)
    if dup:
        problems.append("in more than one group or listed twice: %s" % dup)
    missing = sorted(set(fixtures) - set(listed), key=natural_key)
    if missing:
        problems.append("lights without a group (they would be missing in Arena): %s" % ", ".join(
            "%d %s" % (fixtures.index(f) + 1, f) for f in missing))
    unknown = sorted(set(listed) - set(fixtures))
    if unknown:
        problems.append("not in the EXR: %s" % unknown)
    if size and not problems:
        hb = header_bytes(size[0], size[1], [f for _, fx in groups for f in fx], groups)
        if hb > HEADER_MAX:
            problems.append("the pack header would be %d B (at most %d): use shorter group names" % (hb, HEADER_MAX))
    return problems


def parse_spec(text, fixtures, size=None):
    """'Ime: 1-4 8-5' po vrsticah (ali s podpicji) -> [(ime, [luci])], napake. Stevilke in razponi imajo
    prednost pred imeni luci (luc z imenom "3" je dosegljiva samo s stevilko)."""
    groups, errs = [], []
    for line in re.split(r"[;\n]", text):
        line = line.strip()
        if not line:
            continue
        if ":" not in line:
            errs.append('missing ":" in "%s" (format: Name: 1-4 8-5)' % line)
            continue
        name, rest = line.split(":", 1)
        items = []
        for tok in re.split(r"[\s,]+", rest.strip()):
            if not tok:
                continue
            m = re.fullmatch(r"([0-9]+)(?:-([0-9]+))?", tok)
            if m:
                a = int(m.group(1))
                b = int(m.group(2)) if m.group(2) else a
                if not (1 <= a <= len(fixtures) and 1 <= b <= len(fixtures)):
                    errs.append("no light %s (lights are 1 to %d)" % (tok, len(fixtures)))
                    continue
                items += [fixtures[k - 1] for k in (range(a, b + 1) if a <= b else range(a, b - 1, -1))]
            elif tok in fixtures:
                items.append(tok)
            else:
                errs.append('unknown "%s" (number, range or light name)' % tok)
        groups.append((name.strip(), items))
    return groups, errs + check_groups(groups, fixtures, size)


def fmt_nums(fx, fixtures):
    """Luci skupine kot stevilke z razponi (1-4 8-5)."""
    nums = [fixtures.index(f) + 1 for f in fx]
    out, i = [], 0
    while i < len(nums):
        j = i
        step = nums[i + 1] - nums[i] if i + 1 < len(nums) and abs(nums[i + 1] - nums[i]) == 1 else 0
        while step and j + 1 < len(nums) and nums[j + 1] - nums[j] == step:
            j += 1
        out.append("%d-%d" % (nums[i], nums[j]) if j - i >= 2 else " ".join(str(v) for v in nums[i:j + 1]))
        i = j + 1
    return " ".join(out)


def suggest(fixtures, size=None):
    """Predlog po imenih: najprej brez koncne stevilke (wall_L1 -> wall_L); ce je skupin vec kot 8, se brez
    strani (wall_L, wall_R -> wall, druga stran v obratnem vrstnem redu, da chase gre v krogu).
    Strani se prepoznajo samo za locilom ali na meji malih in velikih crk (wallL, wall_left). None, ce
    predloga ni ali ne bi bil veljaven."""
    def strip(n, level):
        s = re.sub(r"[_\- ]*[0-9]+$", "", n) or n
        if level == 2:
            s = re.sub(r"(?:[_\- ]+(?i:l|r|left|right|levo|desno)|(?<=[a-z])(?:L|R|Left|Right|Levo|Desno))$", "", s) or s
        return s

    for level in (1, 2):
        d = {}
        for f in fixtures:
            d.setdefault(strip(f, level), {}).setdefault(strip(f, 1), []).append(f)
        if len(d) <= MAX_GROUPS:
            groups, used = [], set()
            for key, subs in d.items():
                fx = []
                for i, part in enumerate(subs.values()):
                    fx += part if i % 2 == 0 else part[::-1]
                name = re.sub(r"[^ -~]|[:;\"]", "", key.replace("_", " ")).strip() or "Group"
                name = name[:1].upper() + name[1:]
                base, k = name, 2
                while name in used:              # Wall1 in wall2 bi dala dve skupini "Wall"
                    name, k = "%s %d" % (base, k), k + 1
                used.add(name)
                groups.append((name, fx))
            return None if check_groups(groups, fixtures, size) else groups
    return None


def load_existing(path, fixtures, size=None):
    """Obstojeca datoteka s skupinami kot predlog; None, ce je ni ali ne ustreza temu renderju."""
    if not os.path.exists(path):
        return None
    try:
        with open(path) as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        print("LPM groups: cannot read %s (%s), proposing by name" % (path, exc))
        return None
    if not isinstance(data, dict) or not all(isinstance(g, str) and isinstance(fx, list) and all(isinstance(f, str) for f in fx)
                                             for g, fx in data.items()):
        print("LPM groups: %s is not of the form {\"group\": [\"light\", ...]}, proposing by name" % path)
        return None
    groups = [(g, list(fx)) for g, fx in data.items()]
    problems = check_groups(groups, fixtures, size)
    if problems:
        print("LPM groups: %s does not match this render (%s), proposing by name" % (path, "; ".join(problems)))
        return None
    return groups


def show_groups(groups, fixtures):
    for g, (name, fx) in enumerate(groups):
        print("  G%d %s: %s" % (g + 1, name, fmt_nums(fx, fixtures)))
        print("      chase: %s" % " > ".join(fx))


def ask(prompt):
    try:
        return input(prompt)
    except EOFError:
        stop('no input (the script is not running in a terminal): pass the groups with --set "Name: 1-4 8-5; ..."')


def main():
    args = parse_args()
    if not bpy.data.filepath:
        stop("open a saved .blend")
    stem = os.path.splitext(os.path.basename(bpy.data.filepath))[0]
    if args.exr and args.frame is not None:
        stop("--frame and --exr cannot be combined: --exr already selects the image")
    if args.exr:
        exr = os.path.abspath(args.exr)
        out_dir = os.path.dirname(exr)
    else:
        out_dir = pass_dir()
        frame = bpy.context.scene.frame_current if args.frame is None else args.frame
        exr = os.path.join(out_dir, EXR_FILE % frame)
    if not os.path.exists(exr):
        stop("%s not found (render the frame or pass --frame N / --exr)" % exr)
    groups_path = os.path.abspath(args.groups) if args.groups else os.path.join(os.path.dirname(bpy.data.filepath), stem + ".groups.json")

    inp = oiio.ImageInput.open(exr)
    if inp is None:
        stop("cannot open %s: %s" % (exr, oiio.geterror()))
    w, h = inp.spec().width, inp.spec().height
    inp.close()
    f = max(1, min(int(math.ceil(max(w, h) / float(OVERVIEW))), w, h))   # pri skrajnem razmerju stranic vsaj 1 px
    fixtures, imgs = read_small(exr, f)
    sheet_path = os.path.join(out_dir, stem + "_lights.png")
    total, spots = lights_sheet(fixtures, imgs, sheet_path)
    print("LPM groups: lights image %s" % sheet_path)
    print("Lights (%d):" % len(fixtures))
    width = max(len(n) for n in fixtures) + 6
    cols = max(1, 96 // width)
    for i in range(0, len(fixtures), cols):
        print("  " + "".join(("%3d %s" % (k + 1, fixtures[k])).ljust(width) for k in range(i, min(len(fixtures), i + cols))))

    existing = load_existing(groups_path, fixtures, (w, h))
    proposal = existing or suggest(fixtures, (w, h))
    dark = [fixtures[k] for k, p in enumerate(spots) if p is None]
    if dark:
        print("LPM groups: warning: dark lights (they do not light up in the render): %s" % ", ".join(dark))
    if proposal:
        print("Proposal (%s):" % ("existing " + os.path.basename(groups_path) if existing else "by name"))
        show_groups(proposal, fixtures)
    else:
        print("No proposal (more than %d distinct names): enter the groups." % MAX_GROUPS)
    if args.sheet_only:
        return

    if args.spec is not None:
        groups, errs = parse_spec(args.spec, fixtures, (w, h))
        if errs:
            stop("; ".join(errs))
    else:
        if not sys.stdin.isatty():
            stop('no terminal for the question: pass the groups with --set "Name: 1-4 8-5; ..." (or --sheet-only)')
        if sys.platform == "darwin" and not args.no_open:
            subprocess.run(["open", sheet_path], check=False)
        while True:
            print('\nEnter the groups, one per line ("Name: 1-4 8-5"; order = chase), empty line = end.')
            if proposal:
                print("Just Enter = accept the proposal.")
            lines = []
            while True:
                line = ask("> " if not lines else "  ")
                if not line.strip():
                    break
                lines.append(line)
            if not lines:
                if not proposal:
                    continue
                groups, errs = proposal, check_groups(proposal, fixtures, (w, h))
            else:
                groups, errs = parse_spec("\n".join(lines), fixtures, (w, h))
            if errs:
                print("Errors:\n  " + "\n  ".join(errs))
                continue
            print("Groups:")
            show_groups(groups, fixtures)
            if ask("Save? [Enter = yes, n = again] ").strip().lower() not in ("n", "ne", "no"):
                break

    gpath = os.path.join(out_dir, stem + "_groups.png")
    groups_image(total, spots, fixtures, groups, gpath)      # najprej slika: ob napaki datoteka ostane stara
    tmp = groups_path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(dict(groups), fh, indent=2)
        fh.write("\n")
    os.replace(tmp, groups_path)
    print("LPM groups: %d groups -> %s" % (len(groups), groups_path))
    print("LPM groups: groups image %s" % gpath)
    if os.path.exists(os.path.join(out_dir, "scene.json")):
        print("LPM groups: %s still has the old groups: run verify_passes.py before exporting the pack"
              % os.path.join(out_dir, "scene.json"))
    print("Next: verify_passes.py (step 3) and export_pack.py (step 4).")


try:
    main()
except LpmStop:
    raise
except SystemExit:
    raise
except Exception as exc:                     # nepricakovana napaka: jasno sporocilo in koda 1
    stop("%s: %s" % (type(exc).__name__, exc))
