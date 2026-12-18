"""
Testna scena templja (fiksture za tools/perf_check.sh), ni del uporabniskega postopka.

Zgradi preprosto dvorano: tla, strop, stranski in zadnja stena z dvema oknoma, 6 stebrov z LED
cevmi, kip (Suzanne) na podstavku, 4 stropne letve, rahla meglica in fiksna kamera. Vse luci so
bele; vsaka fikstura (in svet, "ambient") ima svojo Cycles light group, 14 skupaj. Kot pravi
uporabnik nastavi tudi render (Cycles na GPU, resolucija, samples, Standard view, brez clampa).
Skupine za mesalnik so v temple.groups.json poleg te skripte.

Celoten testni paket naredi tools/test_scene/make_test_pack.sh. Rocno:
    blender -b --factory-startup --python tools/test_scene/build_temple.py -- \
        --blend renders/passes/temple.blend [--res 1280x720] [--samples 128]
"""

import argparse
import math
import os
import sys

import bpy

# Mere dvorane v metrih
HALL_HALF_W = 6.0      # stranski steni na x = +-6
HALL_Y_FRONT = -10.0
HALL_Y_BACK = 12.0     # zadnja stena
HALL_H = 7.0           # visina stropa

COLUMN_X = 3.6
COLUMN_YS = [-2.0, 3.0, 8.0]
COLUMN_R = 0.45
COLUMN_H = HALL_H

WINDOWS = [("win_L", -1.6), ("win_R", 1.6)]   # x sredisca okna v zadnji steni
WIN_W, WIN_Z0, WIN_Z1 = 0.9, 2.2, 5.4

BATTEN_YS = [1.0, 4.5, 8.0, 11.0]   # vse v kadru kamere

# Moci (bela luc), nastavljene za Standard view pri exposure 0
TUBE_EMISSION = 12.0
BATTEN_EMISSION = 8.0
STATUE_SPOT_W = 1000.0
WINDOW_SPOT_W = 40000.0
WINDOW_SKY_EMISSION = 3.0   # vidno "nebo" za oknom, v isti light group kot spot
WORLD_STRENGTH = 0.1     # svetlo renderiraj, v mesalniku zatemni (manj suma)
HAZE_DENSITY = 0.004


def clear_scene():
    """Pobrise vse objekte in osirotele podatke v trenutni datoteki."""
    for ob in list(bpy.data.objects):
        bpy.data.objects.remove(ob, do_unlink=True)
    for coll in list(bpy.data.collections):
        bpy.data.collections.remove(coll)
    for block_list in (bpy.data.meshes, bpy.data.materials, bpy.data.lights,
                       bpy.data.cameras, bpy.data.worlds):
        for block in list(block_list):
            if block.users == 0:
                block_list.remove(block)


def collection(name):
    coll = bpy.data.collections.new(name)
    bpy.context.scene.collection.children.link(coll)
    return coll


def link(ob, coll):
    coll.objects.link(ob)
    return ob


def add_box(name, coll, size, location, material):
    """Kvader iz data API (brez operatorjev, da ni odvisen od konteksta)."""
    import bmesh
    mesh = bpy.data.meshes.new(name)
    bm = bmesh.new()
    bmesh.ops.create_cube(bm, size=1.0)
    bmesh.ops.scale(bm, vec=size, verts=bm.verts)
    bm.to_mesh(mesh)
    bm.free()
    mesh.materials.append(material)
    ob = bpy.data.objects.new(name, mesh)
    ob.location = location
    return link(ob, coll)


def add_cylinder(name, coll, radius, depth, location, material, segments=32):
    import bmesh
    mesh = bpy.data.meshes.new(name)
    bm = bmesh.new()
    bmesh.ops.create_cone(bm, cap_ends=True, segments=segments,
                          radius1=radius, radius2=radius, depth=depth)
    bm.to_mesh(mesh)
    bm.free()
    for poly in mesh.polygons:
        poly.use_smooth = True
    mesh.materials.append(material)
    ob = bpy.data.objects.new(name, mesh)
    ob.location = location
    return link(ob, coll)


def mat_stone(name, base, rough, bump_scale=4.0):
    """Kamen: siva z rahlo sumno variacijo barve in bumpom."""
    m = bpy.data.materials.new(name)
    m.use_nodes = True
    nt = m.node_tree
    bsdf = nt.nodes["Principled BSDF"]
    bsdf.inputs["Roughness"].default_value = rough
    noise = nt.nodes.new("ShaderNodeTexNoise")
    noise.inputs["Scale"].default_value = bump_scale
    noise.inputs["Detail"].default_value = 3.0
    ramp = nt.nodes.new("ShaderNodeValToRGB")
    ramp.color_ramp.elements[0].color = (base * 0.6, base * 0.58, base * 0.55, 1)
    ramp.color_ramp.elements[1].color = (base, base * 0.97, base * 0.93, 1)
    nt.links.new(noise.outputs["Fac"], ramp.inputs["Fac"])
    nt.links.new(ramp.outputs["Color"], bsdf.inputs["Base Color"])
    bump = nt.nodes.new("ShaderNodeBump")
    bump.inputs["Strength"].default_value = 0.12
    nt.links.new(noise.outputs["Fac"], bump.inputs["Height"])
    nt.links.new(bump.outputs["Normal"], bsdf.inputs["Normal"])
    return m


def mat_emission(name, strength):
    """Bel emisivni material (LED cev, letev)."""
    m = bpy.data.materials.new(name)
    m.use_nodes = True
    nt = m.node_tree
    for n in list(nt.nodes):
        nt.nodes.remove(n)
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    em = nt.nodes.new("ShaderNodeEmission")
    em.inputs["Color"].default_value = (1, 1, 1, 1)
    em.inputs["Strength"].default_value = strength
    nt.links.new(em.outputs["Emission"], out.inputs["Surface"])
    return m


def mat_haze(name, density):
    m = bpy.data.materials.new(name)
    m.use_nodes = True
    nt = m.node_tree
    for n in list(nt.nodes):
        nt.nodes.remove(n)
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    vol = nt.nodes.new("ShaderNodeVolumePrincipled")
    vol.inputs["Density"].default_value = density
    vol.inputs["Anisotropy"].default_value = 0.3
    nt.links.new(vol.outputs["Volume"], out.inputs["Volume"])
    return m


def build():
    scene = bpy.context.scene
    clear_scene()
    scene.unit_settings.system = "METRIC"
    scene.unit_settings.scale_length = 1.0

    c_arch = collection("Architecture")
    c_col = collection("Columns")
    c_fix = collection("Fixtures")
    c_fx = collection("Atmosphere")

    stone = mat_stone("Stone", 0.55, 0.8)
    floor_m = mat_stone("Floor", 0.35, 0.35, bump_scale=1.5)
    wall_m = mat_stone("Wall", 0.45, 0.9, bump_scale=2.0)
    statue_m = mat_stone("Statue", 0.7, 0.6, bump_scale=10.0)
    tube_m = mat_emission("LED_Tube", TUBE_EMISSION)
    batten_m = mat_emission("Batten", BATTEN_EMISSION)
    haze_m = mat_haze("Haze", HAZE_DENSITY)

    hall_len = HALL_Y_BACK - HALL_Y_FRONT
    mid_y = (HALL_Y_BACK + HALL_Y_FRONT) / 2
    t = 0.3  # debelina sten

    # Tla, strop, stranski steni
    add_box("Floor", c_arch, (2 * HALL_HALF_W, hall_len, t), (0, mid_y, -t / 2), floor_m)
    add_box("Ceiling", c_arch, (2 * HALL_HALF_W, hall_len, t), (0, mid_y, HALL_H + t / 2), wall_m)
    for side, sx in (("L", -1), ("R", 1)):
        add_box("Wall_" + side, c_arch, (t, hall_len, HALL_H),
                (sx * (HALL_HALF_W + t / 2), mid_y, HALL_H / 2), wall_m)

    # Zadnja stena iz kosov okoli dveh oken
    wy = HALL_Y_BACK + t / 2
    xs = sorted([x for _, x in WINDOWS])
    edges = [-HALL_HALF_W]
    for x in xs:
        edges += [x - WIN_W / 2, x + WIN_W / 2]
    edges.append(HALL_HALF_W)
    for i in range(0, len(edges), 2):       # polni stebri stene med okni
        x0, x1 = edges[i], edges[i + 1]
        add_box("BackWall_%d" % i, c_arch, (x1 - x0, t, HALL_H), ((x0 + x1) / 2, wy, HALL_H / 2), wall_m)
    for _, x in WINDOWS:                   # preklada nad in parapet pod oknom
        add_box("BackWall_sill_%+.1f" % x, c_arch, (WIN_W, t, WIN_Z0), (x, wy, WIN_Z0 / 2), wall_m)
        top_h = HALL_H - WIN_Z1
        add_box("BackWall_lintel_%+.1f" % x, c_arch, (WIN_W, t, top_h), (x, wy, WIN_Z1 + top_h / 2), wall_m)

    lightgroups = []

    # Stebri z LED cevmi na notranji strani
    for side, sx in (("L", -1), ("R", 1)):
        for i, y in enumerate(COLUMN_YS, start=1):
            name = "col_%s%d" % (side, i)
            add_cylinder("Column_%s%d" % (side, i), c_col, COLUMN_R, COLUMN_H,
                         (sx * COLUMN_X, y, COLUMN_H / 2), stone)
            tube = add_cylinder("Tube_%s%d" % (side, i), c_fix, 0.06, COLUMN_H - 1.2,
                                (sx * (COLUMN_X - COLUMN_R - 0.05), y, COLUMN_H / 2), tube_m, 16)
            tube.lightgroup = name
            lightgroups.append(name)

    # Kip na podstavku in spot od spodaj spredaj
    add_box("Pedestal", c_arch, (1.2, 1.2, 1.2), (0, 7.0, 0.6), stone)
    import bmesh
    mesh = bpy.data.meshes.new("Statue")
    bm = bmesh.new()
    bmesh.ops.create_monkey(bm)
    bm.to_mesh(mesh)
    bm.free()
    mesh.materials.append(statue_m)
    statue = link(bpy.data.objects.new("Statue", mesh), c_arch)
    statue.location = (0, 7.0, 2.4)
    statue.rotation_euler = (0, 0, 0)          # bmesh opica gleda v -Y, torej proti kameri
    statue.scale = (1.3, 1.3, 1.3)
    sub = statue.modifiers.new("Subdiv", "SUBSURF")
    sub.levels = 1
    sub.render_levels = 2
    for p in mesh.polygons:
        p.use_smooth = True

    spot = bpy.data.lights.new("Statue_Spot", "SPOT")
    spot.energy = STATUE_SPOT_W
    spot.spot_size = math.radians(35)
    spot.spot_blend = 0.4
    spot.shadow_soft_size = 0.1
    sob = link(bpy.data.objects.new("Statue_Spot", spot), c_fix)
    sob.location = (0, 4.6, 0.3)
    _aim(sob, (0, 7.0, 2.3))
    sob.lightgroup = "statue"
    lightgroups.append("statue")

    # Okna: mocan ozek spot zunaj, ki sveti skozi odprtino na tla (snop v meglici),
    # in emisivna ploskev za oknom kot vidno nebo. Oboje v isti light group.
    sky_m = mat_emission("Window_Sky", WINDOW_SKY_EMISSION)
    for name, x in WINDOWS:
        sky = add_box("Sky_" + name, c_fix, (WIN_W + 0.6, 0.05, WIN_Z1 - WIN_Z0 + 0.6),
                      (x, HALL_Y_BACK + 1.5, (WIN_Z0 + WIN_Z1) / 2), sky_m)
        sky.lightgroup = name
        sky.visible_shadow = False   # nebo ne sme zastirati spota za njim
        light = bpy.data.lights.new(name, "SPOT")
        light.energy = WINDOW_SPOT_W
        light.spot_size = math.radians(12)
        light.spot_blend = 0.1
        light.shadow_soft_size = 0.05
        ob = link(bpy.data.objects.new(name, light), c_fix)
        ob.location = (x, HALL_Y_BACK + 8.0, 8.0)
        _aim(ob, (x, HALL_Y_BACK, (WIN_Z0 + WIN_Z1) / 2))   # skozi sredino okna
        ob.lightgroup = name
        lightgroups.append(name)

    # Stropne letve
    for i, y in enumerate(BATTEN_YS, start=1):
        name = "batten_%d" % i
        b = add_box("Batten_%d" % i, c_fix, (2 * COLUMN_X - 1.6, 0.12, 0.06),
                    (0, y, HALL_H - 0.25), batten_m)
        b.lightgroup = name
        lightgroups.append(name)

    # Meglica cez celo dvorano
    haze = add_box("Haze", c_fx, (2 * HALL_HALF_W, hall_len, HALL_H),
                   (0, mid_y, HALL_H / 2), haze_m)
    haze.visible_shadow = False

    # Svet (ambient)
    world = bpy.data.worlds.new("World_Ambient")
    world.use_nodes = True
    bg = world.node_tree.nodes["Background"]
    bg.inputs["Color"].default_value = (1, 1, 1, 1)
    bg.inputs["Strength"].default_value = WORLD_STRENGTH
    scene.world = world
    world.lightgroup = "ambient"
    lightgroups.append("ambient")

    # Kamera
    cam_data = bpy.data.cameras.new("Camera")
    cam_data.lens = 22
    cam = link(bpy.data.objects.new("Camera", cam_data), c_arch)
    cam.location = (0, -9.0, 1.7)
    _aim(cam, (0, 10.0, 2.9))
    scene.camera = cam
    return lightgroups


def _aim(ob, target):
    """Usmeri objekt (-Z os) proti tocki."""
    from mathutils import Vector
    direction = Vector(target) - Vector(ob.location)
    ob.rotation_euler = direction.to_track_quat("-Z", "Y").to_euler()


def setup_render(scene, lightgroups, res, samples):
    """Cycles na GPU, Standard view, brez clampa, light groups v view layerju."""
    scene.render.engine = "CYCLES"
    # Napravo (Metal) izbere uporabnik v Preferences; brez nje Cycles renderira na CPU
    scene.cycles.device = "GPU"
    scene.render.resolution_x, scene.render.resolution_y = res
    scene.render.resolution_percentage = 100
    scene.render.filepath = "//render_"         # glavna slika poleg .blend (paket je ne rabi)
    scene.cycles.samples = samples
    scene.cycles.use_adaptive_sampling = True
    scene.cycles.use_denoising = False          # denoise po passih v kompozitorju (setup_passes.py)
    scene.cycles.sample_clamp_direct = 0.0
    scene.cycles.sample_clamp_indirect = 0.0
    scene.cycles.max_bounces = 6
    scene.cycles.volume_bounces = 1

    vs = scene.view_settings
    vs.view_transform = "Standard"
    vs.look = "None"
    vs.exposure = 0.0
    vs.gamma = 1.0

    vl = scene.view_layers[0]
    existing = {lg.name for lg in vl.lightgroups}
    for name in lightgroups:
        if name not in existing:
            vl.lightgroups.add(name=name)


def main():
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    ap = argparse.ArgumentParser(prog="build_temple.py")
    ap.add_argument("--blend", required=True, help="where to save the scene (.blend)")
    ap.add_argument("--res", default="1280x720", help="resolution WxH (perf_check expects 1280x720)")
    ap.add_argument("--samples", type=int, default=128)
    args = ap.parse_args(argv)
    res = tuple(int(v) for v in args.res.lower().split("x"))

    groups = build()
    setup_render(bpy.context.scene, groups, res, args.samples)
    path = os.path.abspath(args.blend)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    bpy.ops.wm.save_as_mainfile(filepath=path)
    print("TEMPLE", {"lightgroups": len(groups), "saved": path, "res": res, "samples": args.samples})


main()
