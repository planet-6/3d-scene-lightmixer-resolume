# Pusti v LPM_EXR samo izhode, nastete v okolju KEEP (vejica), ostale odstrani (z njihovimi denoise vozlisci).
# MAINOUT (neobvezno): kam gre glavna slika kompozitorja (da ne smeti v mapo scene).
import os, bpy
s = bpy.context.scene
t = s.compositing_node_group
exr = t.nodes["LPM_EXR"]
keep = set(os.environ["KEEP"].split(","))
unknown = keep - {i.name for i in exr.file_output_items}
assert not unknown, "unknown outputs: %s" % unknown
for name in [i.name for i in exr.file_output_items if i.name not in keep]:
    sock = exr.inputs[name]
    src = sock.links[0].from_node if sock.is_linked else None
    item = next(i for i in exr.file_output_items if i.name == name)
    exr.file_output_items.remove(item)
    if src is not None and src.bl_idname == "CompositorNodeDenoise":
        t.nodes.remove(src)
if os.environ.get("MAINOUT"):
    s.render.filepath = os.environ["MAINOUT"]
print("KEEP", [i.name for i in exr.file_output_items], s.render.compositor_device)
