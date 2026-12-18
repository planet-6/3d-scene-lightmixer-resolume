"""
Drugi korak renderja v dveh procesih: kompozitor (denoise passov) iz shranjenega render
rezultata, brez Cyclesa. Render Layers vozlisce v drevesu LPM zamenja z Image vozliscem, ki
bere multilayer EXR (32-bit, brez izgub) iz prvega koraka, in povezave prenese po imenu.
Ker drevo potem nima Render Layers vozlisca, Blender ne renderira, samo kompozitira.

Zagon: blender -b scene.blend --python composite_from_exr.py -f N -- RR_EXR [OUTDIR]
"""

import sys

import bpy

args = sys.argv[sys.argv.index("--") + 1:]
rr_path = args[0]
s = bpy.context.scene
t = s.compositing_node_group if getattr(s, "compositing_node_group", None) else s.node_tree
rls = [n for n in t.nodes if n.bl_idname == "CompositorNodeRLayers"]
assert rls, "no Render Layers node in the tree"
img = bpy.data.images.load(rr_path, check_existing=False)
img.colorspace_settings.name = "Non-Color"     # podatki so ze linearni Rec.709, brez pretvorbe
node = t.nodes.new("CompositorNodeImage")
node.image = img
if hasattr(node, "layer"):
    node.layer = s.view_layers[0].name
outs = {o.name: o for o in node.outputs}
missing = []
moved = 0
for rl in rls:                                  # vsa Render Layers vozlisca (tudi uporabnikovo)
    for o in rl.outputs:
        for link in list(o.links):
            name = o.name if o.name in outs else ("Combined" if o.name == "Image" and "Combined" in outs else None)
            if name is None:
                missing.append(o.name)
                continue
            t.links.new(outs[name], link.to_socket)
            moved += 1
    t.nodes.remove(rl)
if len(args) > 1:
    t.nodes["LPM_EXR"].directory = args[1]
print("COMPOSITE", {"render_layers": len(rls), "moved": moved, "missing": sorted(set(missing)), "outputs": sorted(outs)[:6]})
if missing:
    sys.exit("passes missing in the EXR: %s" % missing)
