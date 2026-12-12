"""
Nastavi kompozitor za izvoz light passov (Blender 5.x).

Za vsako Cycles light group:
  - surovi pass (noisy) in denoisan pass (OIDN z albedo in normal) v multilayer EXR
    (half float, linearno, scene-referred), za kontrolo in za float mesalnike;
  - denoisan pass kot 16-bit PNG (Standard view, sRGB krivulja) za Resolume still klipe.
Poleg tega se shrani Combined (surov in denoisan) kot referenca.

Izhod: renders/passes/<ime>/... Pricakuje sceno iz build_scene.py.
Zagon:
    exec(open("/Users/gregor/Documents/world_lights_resolume/blender/setup_passes.py").read())
"""

import os

import bpy

PROJECT_DIR = "/Users/gregor/Documents/world_lights_resolume"
OUT_DIR = os.path.join(PROJECT_DIR, "renders", "passes")
TREE_NAME = "LightPass_Comp"


def setup(samples=256):
    scene = bpy.context.scene
    vl = scene.view_layers[0]
    groups = [lg.name for lg in vl.lightgroups]

    scene.cycles.samples = samples
    scene.cycles.use_denoising = False        # denoise delamo sami, po passih
    vl.cycles.denoising_store_passes = True
    scene.render.use_compositing = True

    old = bpy.data.node_groups.get(TREE_NAME)
    if old:
        bpy.data.node_groups.remove(old)
    ng = bpy.data.node_groups.new(TREE_NAME, "CompositorNodeTree")
    scene.compositing_node_group = ng
    ng.interface.new_socket("Image", in_out="OUTPUT", socket_type="NodeSocketColor")

    nodes, links = ng.nodes, ng.links
    rl = nodes.new("CompositorNodeRLayers")
    rl.scene = scene
    rl.location = (-600, 0)

    def denoise(src_socket, y):
        dn = nodes.new("CompositorNodeDenoise")
        dn.location = (-200, y)
        links.new(src_socket, dn.inputs["Image"])
        links.new(rl.outputs["Denoising Albedo"], dn.inputs["Albedo"])
        links.new(rl.outputs["Denoising Normal"], dn.inputs["Normal"])
        return dn.outputs["Image"]

    # Multilayer EXR: linearni podatki (surovi in denoisani)
    exr = nodes.new("CompositorNodeOutputFile")
    exr.location = (300, 200)
    exr.directory = os.path.join(OUT_DIR, "exr") + os.sep
    exr.file_name = "lightpasses"
    exr.format.file_format = "OPEN_EXR_MULTILAYER"
    exr.format.color_depth = "16"
    exr.format.exr_codec = "ZIP"

    # PNG: en 16-bit RGB pass na skupino, Standard view (sRGB)
    png = nodes.new("CompositorNodeOutputFile")
    png.location = (300, -400)
    png.directory = os.path.join(OUT_DIR, "png") + os.sep
    png.file_name = ""
    png.format.media_type = "IMAGE"           # v 5.x je treba najprej izbrati vrsto medija
    png.format.file_format = "PNG"
    png.format.color_depth = "16"
    png.format.color_mode = "RGB"
    png.save_as_render = True

    def add_item(node, name):
        node.file_output_items.new("RGBA", name)
        return node.inputs[name]

    y = 600
    for g in groups:
        raw = rl.outputs["Combined_" + g]
        den = denoise(raw, y)
        y -= 160
        links.new(raw, add_item(exr, "raw_" + g))
        links.new(den, add_item(exr, g))
        links.new(den, add_item(png, g))

    den_comb = denoise(rl.outputs["Image"], y)
    links.new(rl.outputs["Image"], add_item(exr, "raw_combined"))
    links.new(den_comb, add_item(exr, "combined"))
    links.new(den_comb, add_item(png, "combined"))

    out = nodes.new("NodeGroupOutput")
    out.location = (300, 600)
    links.new(den_comb, out.inputs["Image"])

    return groups


groups = setup()
bpy.ops.wm.save_mainfile()
result = {"groups": groups, "out_dir": OUT_DIR,
          "tree": bpy.context.scene.compositing_node_group.name}
