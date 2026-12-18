"""
Denoise poljubnih slik (povprecja surovih slik za DC) z danimi vodili, v kompozitorju scene, z enakimi
nastavitvami kot vozlisca Denoise iz setup_passes.py (HDR, Prefilter, Quality). .blend se ne shrani.
Vsaka vhodna slika je EXR z RGB (prvi del). Izhod: en multilayer EXR OUTDIR/denoised_0001.exr (32-bit),
en del na vhod, ime dela = ime vhodne datoteke brez koncnice.

Zagon (klice lanim_tool.py, en proces na skupino najvec 7 slik zaradi pomnilnika):
  blender -b scena.blend --python-exit-code 1 --python denoise_images.py -f 1 -- ALBEDO.exr NORMAL.exr OUTDIR IN1.exr [IN2.exr ...]
Drevo kompozitorja nima vozlisca Render Layers, zato Blender pri -f 1 ne renderira, samo kompozitira.
"""
import os
import sys

import bpy

args = sys.argv[sys.argv.index("--") + 1:]
alb_p, nrm_p, outdir = args[0], args[1], args[2]
ins = args[3:]
if not ins or len(ins) > 7:
    raise SystemExit("denoise_images.py: expected 1 to 7 input images, got %d" % len(ins))
s = bpy.context.scene
old = s.compositing_node_group
ref = next((n for n in old.nodes if n.bl_idname == "CompositorNodeDenoise"), None) if old else None
if ref is None:
    raise SystemExit("denoise_images.py: the scene compositor has no Denoise node (run setup_passes.py first)")
settings = {i.name: i.default_value for i in ref.inputs if not i.is_linked and hasattr(i, "default_value")}
t = bpy.data.node_groups.new("LPM_DenoiseImages", "CompositorNodeTree")
s.compositing_node_group = t


def image_node(path):
    img = bpy.data.images.load(path, check_existing=False)
    img.colorspace_settings.name = "Non-Color"      # podatki so ze linearni, brez pretvorbe
    n = t.nodes.new("CompositorNodeImage")
    n.image = img
    return n, img.size[:]


alb, size = image_node(alb_p)
nrm, _ = image_node(nrm_p)
r = s.render
r.resolution_x, r.resolution_y, r.resolution_percentage = size[0], size[1], 100
r.use_border = False
r.use_compositing = True
r.filepath = os.path.join(outdir, "_main_")
os.makedirs(outdir, exist_ok=True)
fo = t.nodes.new("CompositorNodeOutputFile")
fo.directory = outdir
fo.file_name = "denoised_####"
fo.format.media_type = "MULTI_LAYER_IMAGE"
fo.format.file_format = "OPEN_EXR_MULTILAYER"
fo.format.color_depth = "32"
fo.format.exr_codec = "ZIP"
fo.file_output_items.clear()
for p in ins:
    src, sz = image_node(p)
    if tuple(sz) != tuple(size):
        raise SystemExit("denoise_images.py: %s has size %s, guides have %s" % (p, tuple(sz), tuple(size)))
    d = t.nodes.new("CompositorNodeDenoise")
    for k, v in settings.items():
        d.inputs[k].default_value = v
    t.links.new(src.outputs["Image"], d.inputs["Image"])
    t.links.new(alb.outputs["Image"], d.inputs["Albedo"])
    t.links.new(nrm.outputs["Image"], d.inputs["Normal"])
    name = os.path.splitext(os.path.basename(p))[0]
    fo.file_output_items.new("RGBA", name)
    t.links.new(d.outputs["Image"], fo.inputs[name])
print("DENOISE", len(ins), size, settings)
