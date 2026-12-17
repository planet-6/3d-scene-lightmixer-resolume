"""
Iz vmesnega 32-bit multilayer EXR renderja (rr_NNNN.exr) shrani samo vodila za denoise
(Denoising Albedo, Denoising Normal) v dva navadna RGB EXR (float32): PREFIX_albedo.exr, PREFIX_normal.exr.
Dele isce po koncnici imena (pred njo je lahko ime view layerja).
Zagon: python3.13 -I extract_guides.py RR.exr PREFIX
"""
import os
import sys

import numpy as np
import OpenImageIO as oiio

src, dst = sys.argv[1], sys.argv[2]
inp = oiio.ImageInput.open(src)
found = {}
k = 0
while inp.seek_subimage(k, 0):
    sp = inp.spec()
    for key in ("Denoising Albedo", "Denoising Normal"):
        chans = [i for i, c in enumerate(sp.channelnames) if c.rsplit(".", 1)[0].endswith(key)]
        if len(chans) >= 3 and key not in found:
            px = np.asarray(inp.read_image(k, 0, chans[0], chans[0] + 3, "float"), np.float32)
            found[key] = (np.nan_to_num(px), sp)
    k += 1
inp.close()
if len(found) != 2:
    sys.exit("v %s ni vodil, najdeno: %s" % (src, list(found)))
for key, name in (("Denoising Albedo", "albedo"), ("Denoising Normal", "normal")):
    px, sp = found[key]
    path = "%s_%s.exr" % (dst, name)
    tmp = os.path.join(os.path.dirname(path), "tmp_" + os.path.basename(path))   # atomicno: nikoli pol datoteke
    out = oiio.ImageOutput.create(tmp)
    spec = oiio.ImageSpec(px.shape[1], px.shape[0], 3, "float")
    spec.attribute("compression", "zip")
    if not out.open(tmp, spec) or not out.write_image(px) or not out.close():
        sys.exit("ne morem zapisati %s: %s" % (path, oiio.geterror()))
    os.replace(tmp, path)
print("GUIDES", dst, px.shape)
