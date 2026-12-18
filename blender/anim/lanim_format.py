"""
Format .lanim v1 (animiran ostanek poleg nespremenjenega .lpack) ter atlas, kodiranje in branje.

Datoteka:
  - besedilna glava (ASCII, vrstice, zakljucena z "end"), dopolnjena z niclami do header_bytes
    (veckratnik 4096, najvec 65536);
  - telo (vse vrednosti little-endian):
      parametri HEVC na params_offset: 3 x (uint32 dolzina, bajti NAL) za VPS, SPS, PPS;
      indeks na index_offset: frames x (uint64 odmik od zacetka datoteke, uint32 velikost, uint32 0);
      slicice na data_offset: vsaka je zaporedje NAL enot s 4-bajtno dolzino (big-endian, kot hvcC),
      samo I-slicice (vsaka slicica se dekodira sama).
  body_sha256 je SHA-256 bajtov [header_bytes, konec datoteke).

Glava (primer):
    LANIM1
    version 1
    header_bytes 8192
    file_bytes 12345678
    lpack_width 1080
    lpack_height 1920
    lpack_layers 13
    lpack_data_bytes 107827200
    lpack_sha256 <64 hex>          SHA-256 podatkov .lpack (od data_offset, vsi sloji): vezava na piksle DC
    frames 30
    fps 30
    profile 75                     75 ali 100: odstotek locljivosti jedra (informativno; v1 do 17. 12. 2026 soft ali sharp)
    codec hevc
    chroma 420                     420 ali 444
    bit_depth 10
    range full
    matrix bt709
    curve gamma2.4
    dead_zone 1                    |koda - 512| <= dead_zone -> 512, na kodah po bilinearnem filtru
    atlas 1280 2144                sirina, visina (luma)
    params_offset 8192
    params_bytes 160
    index_offset 8352
    data_offset 8832
    data_bytes 12000000
    body_sha256 <64 hex>
    header_sha256 <64 hex>         SHA-256 besedila glave do vkljucno "end\n", s to vrednostjo zamenjano z 64 nicel
    entries 21
    entry core 240 384 0.75 64 96 304 432 616 816 0.561 0.394 ambient
    ...
    end
  entry: vrsta (core = ostanek krivulje, ratio = razmerje odboja), izvor ploscice v pikslih paketa (ox oy),
  merilo (piksli ploscice na piksel paketa), pravokotnik v ploscici (rx ry rw rh), polozaj v atlasu (ax ay),
  emax, peak (ratio: vmax, 0), ime sloja (do konca vrstice, kot v .lpack).
  Koordinate so od zgoraj navzdol (vrstica 0 = vrh slike; paket ima vrstice od spodaj, plugin obrne).
  Sloj je animiran, ce ima vsaj en vnos core; ratio sme imeti samo animiran sloj.

Plugin (shader) za animiran sloj, piksel paketa p (sredisce piksla, od zgoraj):
  u = (p - izvor) * merilo; v prvem pravokotniku, ki vsebuje u (razsirjen za 1 teksel), bilinearno
  vzorci ravnine atlasa pri u - r + a (barva pri polovicnih koordinatah za 4:2:0), mrtva cona na kodah,
  YCbCr -> RGB, x emax = E; ce E == 0, izhod = DC, sicer peak * clamp((DC / peak)^(1 / 2,4) + E, 0, 1)^2,4;
  ratio: + DC * vmax * (Y - 512) / 511 (mrtva cona); nato max(0, .).
"""
import hashlib
import json
import os
import struct
import subprocess

import numpy as np

import lanim_core as C

MAGIC = "LANIM1"
VERSION = 1
ALIGN = 4096
MAX_HEADER = 65536
# Meje bralnika v pluginu (LanimFile.h): pisalec jih preveri, da plugin datoteke ne zavrne
MAX_FILE = 512 << 20
MAX_ENTRIES = 128
MAX_RECTS_PER_LAYER = 16
MAX_FRAMES = 3600
MAX_ATLAS = 8192
ZERO_SHA = "0" * 64


# ---------------------------------------------------------------- tesni pravokotniki
def rects_for(nz, al=16, maxr=4):
    """Pravokotniki (x, y, w, h) v pikslih ploscice, poravnani na al, okoli vseh True v nz (h, w).
    Pravokotniki se ne prekrivajo in se ne dotikajo (razmik vsaj en blok al), da plugin pri bilinearnem
    vzorcenju ob robu ne vzame robu atlasa namesto vsebine sosednjega pravokotnika."""
    h, w = nz.shape
    hb, wb = -(-h // al), -(-w // al)
    pad = np.zeros((hb * al, wb * al), bool)
    pad[:h, :w] = nz
    blk = pad.reshape(hb, al, wb, al).any(axis=(1, 3))
    lab = np.zeros(blk.shape, np.int32)
    n = 0
    for sy, sx in zip(*np.nonzero(blk)):
        if lab[sy, sx]:
            continue
        n += 1
        st = [(sy, sx)]
        lab[sy, sx] = n
        while st:
            y, x = st.pop()
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    yy, xx = y + dy, x + dx
                    if 0 <= yy < hb and 0 <= xx < wb and blk[yy, xx] and not lab[yy, xx]:
                        lab[yy, xx] = n
                        st.append((yy, xx))
    boxes = []
    for i in range(1, n + 1):
        ys, xs = np.nonzero(lab == i)
        boxes.append([int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1])
    area = lambda b: (b[2] - b[0]) * (b[3] - b[1])
    uni = lambda a, b: [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]
    touch = lambda a, b: not (a[2] < b[0] or b[2] < a[0] or a[3] < b[1] or b[3] < a[1])
    changed = True
    while changed and len(boxes) > 1:
        changed = False
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                if touch(boxes[i], boxes[j]):
                    u = uni(boxes[i], boxes[j])
                    boxes = [b for k, b in enumerate(boxes) if k not in (i, j)] + [u]
                    changed = True
                    break
            if changed:
                break
        if changed or len(boxes) < 2:
            continue
        best = None
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                waste = area(uni(boxes[i], boxes[j])) - area(boxes[i]) - area(boxes[j])
                if best is None or waste < best[0]:
                    best = (waste, i, j)
        # zdruzi, ce je odvec majhen (pod 4 bloki + 15 %) ali ce je pravokotnikov prevec
        if len(boxes) > maxr or best[0] <= 4 + 0.15 * (area(boxes[best[1]]) + area(boxes[best[2]])):
            u = uni(boxes[best[1]], boxes[best[2]])
            boxes = [b for k, b in enumerate(boxes) if k not in (best[1], best[2])] + [u]
            changed = True
    boxes.sort(key=lambda b: (b[1], b[0]))
    return [(b[0] * al, b[1] * al, (b[2] - b[0]) * al, (b[3] - b[1]) * al) for b in boxes]


def nonzero_codes(Y, Cb, Cr, sub):
    """True, kjer je katera koli koda katere koli slicice razlicna od 512 (v pikslih luma)."""
    nz = np.zeros(Y.shape[1:], bool)
    cz = np.zeros(Cb.shape[1:], bool)
    for t in range(Y.shape[0]):
        nz |= np.asarray(Y[t]) != 512
        cz |= (np.asarray(Cb[t]) != 512) | (np.asarray(Cr[t]) != 512)
    if sub:
        cz = np.repeat(np.repeat(cz, 2, 0), 2, 1)
    return nz | cz[:nz.shape[0], :nz.shape[1]]


def pack(items, gut=8, al=16, wmax_atlas=8192):
    """items: [(id, w, h)] -> ({id: (ax, ay)}, sirina, visina). Police, rob gut px okoli vsake ploscice
    (koda 512), atlas poravnan na al."""
    best = None
    wmax = max(i[1] for i in items)
    order = sorted(items, key=lambda i: (-i[2], -i[1]))
    for Wa in range(-(-(wmax + 2 * gut) // al) * al, wmax_atlas + 1, al):
        pos, x, y, rowh = {}, gut, gut, 0
        for iid, w, h in order:
            if x + w + gut > Wa:
                x, y, rowh = gut, y + rowh + gut, 0
            pos[iid] = (x, y)
            x += w + gut
            rowh = max(rowh, h)
        Ha = -(-(y + rowh + gut) // al) * al
        if Ha > wmax_atlas:
            continue
        # cilj: najmanjsa ploskev, rahla kazen za zelo podolgovat atlas
        score = Wa * Ha * (1 + 0.02 * max(Wa / Ha, Ha / Wa))
        if best is None or score < best[0]:
            best = (score, pos, Wa, Ha)
    if best is None:
        raise SystemExit("tiles do not fit in the %d x %d atlas: too little motion in the crop or use a smaller core crop" % (wmax_atlas, wmax_atlas))
    return best[1], best[2], best[3]


# ---------------------------------------------------------------- atlas (slicica) in kodiranje
class TileSource:
    """Ravnine ene ploscice (Y, Cb, Cr) kot (nf, h, w) / (nf, h/d, w/d), memmap ali array."""

    def __init__(self, Y, Cb, Cr):
        self.Y, self.Cb, self.Cr = Y, Cb, Cr


def atlas_frame(t, entries, sources, Wa, Ha, sub):
    d = 2 if sub else 1
    aY = np.full((Ha, Wa), 512, "<u2")
    aCb = np.full((Ha // d, Wa // d), 512, "<u2")
    aCr = np.full((Ha // d, Wa // d), 512, "<u2")
    for e in entries:
        src = sources[(e["layer"], e["kind"])]
        x, y, w, h = e["rect"]
        ax, ay = e["atlas"]
        Y = src.Y
        hh, ww = max(0, min(h, Y.shape[1] - y)), max(0, min(w, Y.shape[2] - x))
        aY[ay:ay + hh, ax:ax + ww] = Y[t, y:y + hh, x:x + ww]
        ch, cw = max(0, min(h // d, src.Cb.shape[1] - y // d)), max(0, min(w // d, src.Cb.shape[2] - x // d))
        aCb[ay // d:ay // d + ch, ax // d:ax // d + cw] = src.Cb[t, y // d:y // d + ch, x // d:x // d + cw]
        aCr[ay // d:ay // d + ch, ax // d:ax // d + cw] = src.Cr[t, y // d:y // d + ch, x // d:x // d + cw]
    return aY, aCb, aCr


def x265_params(qp):
    return ("keyint=1:min-keyint=1:bframes=0:no-open-gop=1:scenecut=0:range=full:colormatrix=bt709:log-level=error:"
            "qp=%d:ipratio=1:pbratio=1:cutree=0:psy-rd=0:psy-rdoq=0:aq-mode=0") % qp


def encode_atlas(nf, frame_fn, Wa, Ha, sub, qp, out_hevc, fps):
    """Slicice atlasa (frame_fn(t) -> (Y, Cb, Cr)) skozi x265 (samo I, stalen QP) v surov tok Annex B.
    Brez izhodne moznosti -colorspace (ffmpeg bi vstavil pretvorbo barv, raziskava rezultat 8)."""
    pix = "yuv420p10le" if sub else "yuv444p10le"
    cmd = [C.FFMPEG, "-nostdin", "-loglevel", "error", "-y", "-f", "rawvideo", "-pix_fmt", pix, "-color_range", "pc",
           "-s", "%dx%d" % (Wa, Ha), "-r", str(fps), "-i", "-", "-c:v", "libx265", "-preset", "medium", "-pix_fmt", pix,
           "-color_range", "pc", "-x265-params", x265_params(qp), "-f", "hevc", out_hevc]
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    try:
        for t in range(nf):
            for pl in frame_fn(t):
                p.stdin.write(np.ascontiguousarray(pl).tobytes())
        p.stdin.close()
    except (BrokenPipeError, OSError):
        pass                                     # ffmpeg je koncal prezgodaj: koda spodaj
    if p.wait():
        raise SystemExit("ffmpeg/x265 encoding failed (code %d)" % p.returncode)


def split_annexb(data):
    """Surov tok Annex B -> seznam NAL enot (brez zacetnih kod, brez koncnih nicel)."""
    out = []
    i, n = 0, len(data)
    starts = []
    while True:
        j = data.find(b"\x00\x00\x01", i)
        if j < 0:
            break
        starts.append(j + 3)
        i = j + 3
    for k, s in enumerate(starts):
        e = starts[k + 1] - 3 if k + 1 < len(starts) else n
        nal = data[s:e].rstrip(b"\x00")
        if nal:
            out.append(nal)
    return out


def nal_type(nal):
    return (nal[0] >> 1) & 0x3F


def hevc_to_frames(data):
    """Tok Annex B -> (params [VPS, SPS, PPS], [slicica = bajti NAL z dolzino]). Samo VCL NAL v slicicah;
    vsaka slicica se zacne z NAL, ki ima first_slice_segment_in_pic_flag = 1."""
    params = {}
    frames = []
    cur = None
    for nal in split_annexb(data):
        t = nal_type(nal)
        if t in (32, 33, 34):
            if t in params and params[t] != nal:
                raise SystemExit("stream has several different parameter sets (NAL %d)" % t)
            params[t] = nal
        elif t < 32:
            if t not in (19, 20, 21):
                raise SystemExit("frame is not I (IDR/CRA), NAL type %d: encoder is not set to intra-only" % t)
            first = (nal[2] >> 7) & 1
            if first:
                if cur is not None:
                    frames.append(b"".join(cur))
                cur = []
            if cur is None:
                raise SystemExit("stream does not start with the first slice of a frame")
            cur.append(struct.pack(">I", len(nal)) + nal)
    if cur:
        frames.append(b"".join(cur))
    if set(params) != {32, 33, 34}:
        raise SystemExit("VPS/SPS/PPS missing in the stream")
    return [params[32], params[33], params[34]], frames


# ---------------------------------------------------------------- pisanje in branje
def _fmt(v):
    return "%.9g" % v


def check_limits(head, entries, nf):
    """Meje bralnika v pluginu; napaka je jasno sporocilo namesto datoteke, ki jo plugin zavrne."""
    W, H = head["atlas"]
    if not (16 <= W <= MAX_ATLAS and 16 <= H <= MAX_ATLAS) or W % 2 or H % 2:
        raise SystemExit("atlas %dx%d is outside the plugin limits (16 to %d, even)" % (W, H, MAX_ATLAS))
    if not 3 <= nf <= MAX_FRAMES:
        raise SystemExit("%d frames (minimum 3, maximum %d)" % (nf, MAX_FRAMES))
    if not 1 <= len(entries) <= MAX_ENTRIES:
        raise SystemExit("%d rectangles (maximum %d): fewer animated passes or a smaller crop" % (len(entries), MAX_ENTRIES))
    per = {}
    for e in entries:
        k = (e["layer"], e["kind"])
        per[k] = per.get(k, 0) + 1
        if per[k] > MAX_RECTS_PER_LAYER:
            raise SystemExit("pass %s has more than %d rectangles" % (e["layer"], MAX_RECTS_PER_LAYER))
        if not e["layer"].isascii() or "\n" in e["layer"]:
            raise SystemExit("layer name %r is not ASCII" % e["layer"])
    if not 1 <= head["lpack_layers"] <= 64:
        raise SystemExit("pack has %d layers (maximum 64)" % head["lpack_layers"])


def write_lanim(path, head, entries, params, frames):
    """head: dict s kljuci glave (brez odmikov in hashev telesa); entries: seznam vnosov; params: [VPS, SPS, PPS];
    frames: seznam bajtov slicic. Pise atomarno (.tmp, nato preimenovanje)."""
    pbytes = b"".join(struct.pack("<I", len(p)) + p for p in params)
    nf = len(frames)
    if nf != head["frames"]:
        raise SystemExit("frame count %d is not %d" % (nf, head["frames"]))
    check_limits(head, entries, nf)
    for hb in range(ALIGN, MAX_HEADER + 1, ALIGN):
        po = hb
        io = po + ((len(pbytes) + 7) // 8) * 8
        do = io + 16 * nf
        index = b""
        off = do
        for f in frames:
            index += struct.pack("<QII", off, len(f), 0)
            off += len(f)
        body = pbytes + b"\0" * (io - po - len(pbytes)) + index + b"".join(frames)
        total = hb + len(body)
        lines = [MAGIC, "version %d" % VERSION, "header_bytes %d" % hb, "file_bytes %d" % total]
        for k in ("lpack_width", "lpack_height", "lpack_layers", "lpack_data_bytes", "lpack_sha256", "frames", "fps",
                  "profile", "codec", "chroma", "bit_depth", "range", "matrix", "curve", "dead_zone"):
            lines.append("%s %s" % (k, head[k]))
        lines.append("atlas %d %d" % tuple(head["atlas"]))
        lines += ["params_offset %d" % po, "params_bytes %d" % len(pbytes), "index_offset %d" % io,
                  "data_offset %d" % do, "data_bytes %d" % (off - do), "body_sha256 %s" % hashlib.sha256(body).hexdigest(),
                  "header_sha256 %s" % ZERO_SHA, "entries %d" % len(entries)]
        for e in entries:
            o, r, a = e["origin"], e["rect"], e["atlas"]
            lines.append("entry %s %d %d %s %d %d %d %d %d %d %s %s %s" % (e["kind"], o[0], o[1], _fmt(e["scale"]), r[0], r[1], r[2], r[3],
                                                                         a[0], a[1], _fmt(e["emax"]), _fmt(e["peak"]), e["layer"]))
        lines.append("end")
        text = ("\n".join(lines) + "\n").encode("ascii")
        if len(text) <= hb:
            break
    else:
        raise SystemExit(".lanim header is too long")
    if total > MAX_FILE:
        raise SystemExit(".lanim would be %.0f MB (maximum %d): use a shorter loop or fewer animated passes" % (total / 1e6, MAX_FILE >> 20))
    text = text.replace(b"header_sha256 " + ZERO_SHA.encode(), b"header_sha256 " + hashlib.sha256(text).hexdigest().encode())
    with open(path + ".tmp", "wb") as f:
        f.write(text + b"\0" * (hb - len(text)))
        f.write(body)
    os.replace(path + ".tmp", path)
    return total


def read_lanim(path):
    """Prebere in preveri .lanim (glavo, odmike, hash telesa). Vrne dict z glavo, vnosi, params, frames."""
    raw = open(path, "rb").read()
    end = raw.find(b"\nend\n")
    if not raw.startswith(MAGIC.encode() + b"\n") or end < 0:
        raise ValueError("not LANIM1 or header without end")
    text = raw[:end + 5]
    i = text.find(b"\nheader_sha256 ")
    if i < 0:
        raise ValueError("header without header_sha256")
    want = text[i + 15:i + 79].decode("ascii")
    if hashlib.sha256(text[:i + 15] + ZERO_SHA.encode() + text[i + 79:]).hexdigest() != want:
        raise ValueError("header_sha256 does not match (header is corrupt)")
    hd = {}
    entries = []
    for line in raw[:end].decode("ascii").split("\n")[1:]:
        k, _, v = line.partition(" ")
        if k == "entry":
            f = v.split(" ", 12)
            entries.append({"kind": f[0], "origin": [int(f[1]), int(f[2])], "scale": float(f[3]),
                            "rect": [int(x) for x in f[4:8]], "atlas": [int(f[8]), int(f[9])], "emax": float(f[10]),
                            "peak": float(f[11]), "layer": f[12]})
        else:
            hd[k] = v
    ints = ("version", "header_bytes", "file_bytes", "lpack_width", "lpack_height", "lpack_layers", "lpack_data_bytes", "frames",
            "fps", "bit_depth", "params_offset", "params_bytes", "index_offset", "data_offset", "data_bytes", "entries", "chroma")
    for k in ints:
        hd[k] = int(hd[k])
    hd["dead_zone"] = float(hd["dead_zone"])
    hd["atlas"] = [int(x) for x in hd["atlas"].split()]
    if hd["version"] != VERSION or hd["file_bytes"] != len(raw) or hd["entries"] != len(entries):
        raise ValueError("version, size or entry count does not match")
    body = raw[hd["header_bytes"]:]
    if hashlib.sha256(body).hexdigest() != hd["body_sha256"]:
        raise ValueError("body_sha256 does not match")
    params, o = [], hd["params_offset"]
    for _ in range(3):
        n = struct.unpack_from("<I", raw, o)[0]
        params.append(raw[o + 4:o + 4 + n])
        o += 4 + n
    frames = []
    for t in range(hd["frames"]):
        off, size, _ = struct.unpack_from("<QII", raw, hd["index_offset"] + 16 * t)
        frames.append(raw[off:off + size])
    return {"head": hd, "entries": entries, "params": params, "frames": frames}


def to_annexb(params, frames):
    sc = b"\x00\x00\x00\x01"
    out = [sc + p for p in params]
    for f in frames:
        o = 0
        while o < len(f):
            n = struct.unpack_from(">I", f, o)[0]
            out.append(sc + f[o + 4:o + 4 + n])
            o += 4 + n
    return b"".join(out)


def decode_frames(lan, out_path):
    """Dekodira vse slicice .lanim z ffmpeg v surove ravnine (uint16, 10 bit spodaj) v out_path.
    Vrne memmap pogleda (Y, Cb, Cr) s (nf, ...)."""
    hd = lan["head"]
    sub = hd["chroma"] == 420
    pix = "yuv420p10le" if sub else "yuv444p10le"
    stream = to_annexb(lan["params"], lan["frames"])
    with open(out_path, "wb") as f:
        p = subprocess.run([C.FFMPEG, "-nostdin", "-loglevel", "error", "-f", "hevc", "-i", "-", "-f", "rawvideo", "-pix_fmt", pix, "-"],
                           input=stream, stdout=f)
    if p.returncode:
        raise SystemExit("ffmpeg decoding of .lanim failed")
    return atlas_view(out_path, hd["atlas"][0], hd["atlas"][1], sub, hd["frames"])


def atlas_view(path, W, H, sub, n):
    cw, ch = (W // 2, H // 2) if sub else (W, H)
    per = W * H + 2 * cw * ch
    mm = np.memmap(path, "<u2", "r")
    if mm.size != n * per:
        raise SystemExit("decoded %d values, expected %d (%d frames)" % (mm.size, n * per, n))
    mm = mm.reshape(n, per)
    return (mm[:, :W * H].reshape(n, H, W), mm[:, W * H:W * H + cw * ch].reshape(n, ch, cw),
            mm[:, W * H + cw * ch:].reshape(n, ch, cw))


def hevc_profile_level(hevc_path):
    r = subprocess.run([C.FFPROBE, "-v", "error", "-show_entries", "stream=profile,level", "-of", "csv=p=0", hevc_path],
                       capture_output=True, text=True)
    return r.stdout.strip()


def dump_json(path, obj):
    with open(path, "w") as f:
        json.dump(obj, f, indent=1)
