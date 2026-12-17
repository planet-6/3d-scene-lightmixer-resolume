"""
Zdruzi vec multi-part EXR (skupine denoisa) v en multi-part EXR, dele v podanem vrstnem redu.
Podatki se prepisejo nespremenjeni (half -> half), atributi dela (ime, kompresija, barvni
prostor) ostanejo. Bere in pise en del naenkrat, zato je pomnilnik majhen.
Zagon: python3.13 -I merge_parts.py OUT.exr ORDER(vejica) IN1.exr [IN2.exr ...]
"""

import os
import sys

import numpy as np
import OpenImageIO as oiio

out_path, order = sys.argv[1], sys.argv[2].split(",")
where = {}
for p in sys.argv[3:]:
    inp = oiio.ImageInput.open(p)
    k = 0
    while inp.seek_subimage(k, 0):
        where[inp.spec().get_string_attribute("name")] = (p, k)
        k += 1
    inp.close()
missing = [n for n in order if n not in where]
if missing:
    sys.exit("manjkajo deli: %s" % missing)

specs = []
for n in order:
    p, k = where[n]
    inp = oiio.ImageInput.open(p)
    inp.seek_subimage(k, 0)
    specs.append(oiio.ImageSpec(inp.spec()))
    inp.close()

# zacasno ime ne ustreza vzorcu lightpasses_*.exr (prekinjen zagon ne sme pustiti "slicice")
tmp = os.path.join(os.path.dirname(out_path), "tmp_" + os.path.basename(out_path))
out = oiio.ImageOutput.create(tmp)
if not out.open(tmp, specs):
    sys.exit("ne morem odpreti izhoda: " + oiio.geterror())
for i, n in enumerate(order):
    p, k = where[n]
    inp = oiio.ImageInput.open(p)
    sp = inp.spec(k, 0)
    px = inp.read_image(k, 0, 0, sp.nchannels, "half")
    inp.close()
    if i > 0 and not out.open(tmp, specs[i], "AppendSubimage"):
        sys.exit("append napaka: " + out.geterror())
    if not out.write_image(np.ascontiguousarray(px)):
        sys.exit("write napaka: " + out.geterror())
out.close()

# kontrola: vsak del enak viru
chk = oiio.ImageInput.open(tmp)
for i, n in enumerate(order):
    p, k = where[n]
    src = oiio.ImageInput.open(p)
    a = src.read_image(k, 0, 0, src.spec(k, 0).nchannels, "half")
    src.close()
    b = chk.read_image(i, 0, 0, chk.spec(i, 0).nchannels, "half")
    if chk.spec(i, 0).get_string_attribute("name") != n or not np.array_equal(a, b):
        sys.exit("kontrola ni uspela za del %s" % n)
chk.close()
os.replace(tmp, out_path)
print("MERGED", len(order), "parts ->", out_path)
