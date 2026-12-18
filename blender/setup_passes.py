"""
Pripravi odprto .blend sceno za izvoz light passov v paket .lpack (Blender 5.x, Cycles).

Naredi samo, kar paket potrebuje:
  - v view layer doda light groups, ki so ze dodeljene lucem, objektom ali svetu, pa jih
    seznam view layerja se nima (brez tega Cycles ne naredi passa);
  - vklopi podatke za denoise (albedo, normal) v view layerju;
  - v kompozitor doda vozlisca LPM_*: za vsako light group surovi in denoisan pass (OIDN)
    ter Combined (surov in denoisan) v en multilayer EXR, half float, Linear Rec.709
    (izhod vedno pretvori v Rec.709, ne glede na delovni barvni prostor datoteke);
  - vklopi Post Processing > Compositing, ce je izklopljen in scena se nima kompozitorja
    (sicer File Output ne pise); ce kompozitor ze ima, se ustavi, ker bi vklop spremenil render;
  - shrani .blend.

Ne spreminja vsebine scene, kamere, resolucije, samplov, naprave, barvnega upravljanja,
denoisa glavne slike ali izhodne poti rendra. Obstojeci kompozitor ostane: vozlisca LPM_*
pridejo zraven (ob ponovnem zagonu se zamenjajo).

Ce manjka kaj, kar paket nujno potrebuje (luc brez light group, resolucija nad 8192,
drug render engine, predolga glava paketa, ...), izpise vse napake in se ustavi, ne da bi
kaj spremenil (v ozadju z izhodno kodo 1).

Zagon (scena mora biti shranjena):
    blender -b scena.blend --python blender/setup_passes.py [-- --out MAPA] [--groups DATOTEKA]
ali v odprtem Blenderju: Text Editor > Open > Run Script (privzete nastavitve).

MAPA je mapa za EXR, scene.json in .lpack. Privzeto //lightpass/ (podmapa poleg .blend);
relativna pot velja glede na mapo .blend. Render zapise MAPA/lightpasses_<frame>.exr.
DATOTEKA s skupinami (kot pri verify_passes.py, privzeto <ime .blend>.groups.json) se tu
uporabi samo za oceno velikosti glave paketa.
"""

import argparse
import json
import os
import sys

import bpy

TREE_NAME = "LightPass_Comp"     # drevo, ki ga naredimo sami, ce scena kompozitorja nima
PREFIX = "LPM_"                  # vsa nasa vozlisca; ponovni zagon jih zamenja
EXR_NODE = PREFIX + "EXR"        # verify_passes.py in export_pack.py iscejo to vozlisce
EXR_FILE = "lightpasses_####"    # z #### Blender vedno doda frame (tudi pri F12)
DEFAULT_OUT = "//lightpass/"
OLD_EXR_FILE = "lightpasses"     # File Output stare verzije te skripte (drevo brez vozlisc LPM_*)

# Meje plugina (LpackFile.cpp): stranica slike, stevilo passov, velikost vseh passov
MAX_SIZE = 8192
MAX_LAYERS = 64
MAX_BYTES = 3 << 30
MAX_GROUPS = 8
HEADER_MAX = 4096
MAX_NAME = 54                    # vticnica passa "Combined_<ime>" ima najvec 63 znakov, daljse Blender skrajsa

# Vozlisca, ki oddajajo svetlobo: (vhod barve, vhod moci)
EMITTERS = {
    "ShaderNodeEmission": ("Color", "Strength"),
    "ShaderNodeBsdfPrincipled": ("Emission Color", "Emission Strength"),
    "ShaderNodeVolumePrincipled": ("Emission Color", "Emission Strength"),
    "ShaderNodeBackground": ("Color", "Strength"),
}
GEOMETRY_TYPES = {"MESH", "CURVE", "SURFACE", "META", "FONT", "CURVES", "POINTCLOUD", "VOLUME"}


def parse_args():
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    ap = argparse.ArgumentParser(prog="setup_passes.py")
    ap.add_argument("--out", default=DEFAULT_OUT,
                    help="folder for the EXR, scene.json and .lpack (default //lightpass/, relative to the .blend)")
    ap.add_argument("--groups", help="JSON with the groups (default: <blend name>.groups.json next to the .blend)")
    return ap.parse_args(argv)


class LpmStop(RuntimeError):
    """Napaka, ki jo skripta sporoci sama (sporocilo je ze jasno)."""


def stop(errors, head="stopped, nothing changed"):
    """Izpise napake in ustavi skripto; v ozadju z izhodno kodo 1."""
    msg = "LPM setup: %s:\n" % head + "\n".join("  - " + e for e in errors)
    if bpy.app.background:
        print(msg)
        sys.exit(1)
    raise LpmStop(msg)


def header_bytes(w, h, layers, groups):
    """Velikost glave paketa (enako kot export_pack.py); groups je seznam (ime, stevilo passov)."""
    lines = ["LPK1", "width %d" % w, "height %d" % h, "format rgb9e5", "data_offset %d" % HEADER_MAX,
             "layer_bytes %d" % (w * h * 4), "layers %d" % len(layers)]
    lines += ["layer %s" % n for n in layers]
    lines.append("groups %d" % len(groups))
    first = 0
    for g, n in groups:
        lines.append("group %d %d %s" % (first, n, g))
        first += n
    lines.append("end")
    return len(("\n".join(lines) + "\n").encode("utf-8"))


def node_emits(node):
    """Ali vozlisce oddaja svetlobo (moc in barva nista nic ali sta povezana)."""
    if node.bl_idname == "ShaderNodeGroup" and node.node_tree:
        return any(node_emits(n) for n in node.node_tree.nodes)
    keys = EMITTERS.get(node.bl_idname)
    if not keys:
        return False
    col, strength = node.inputs[keys[0]], node.inputs[keys[1]]
    s_on = strength.is_linked or strength.default_value > 0
    c_on = col.is_linked or any(c > 0 for c in col.default_value[:3])
    return s_on and c_on


def tree_emits(tree):
    """Ali do aktivnega izhoda materiala/sveta pride kaksno svetlece vozlisce."""
    if tree is None:
        return False
    outs = [n for n in tree.nodes if n.bl_idname in ("ShaderNodeOutputMaterial", "ShaderNodeOutputWorld")
            and n.is_active_output]
    seen, stack = set(), outs
    while stack:
        n = stack.pop()
        if n.name in seen:
            continue
        seen.add(n.name)
        if node_emits(n):
            return True
        stack += [l.from_node for s in n.inputs for l in s.links]
    return False


def hidden_collections(scene):
    """Imena zbirk, skritih v renderju (same ali prek nadrejene zbirke)."""
    hidden = set()

    def walk(coll, off):
        for ch in coll.children:
            ch_off = off or ch.hide_render
            if ch_off:
                hidden.add(ch.name)
            walk(ch, ch_off)
    walk(scene.collection, False)
    return hidden


def renders(ob, hidden):
    """Objekt je viden v renderju: ni skrit in je v vsaj eni vidni zbirki."""
    return not ob.hide_render and any(c.name not in hidden for c in ob.users_collection)


def lights_up(ob):
    """Luc z mocjo nad 0 ali objekt s svetlecim materialom."""
    if ob.type == "LIGHT":
        return ob.data.energy > 0 and any(c > 0 for c in ob.data.color)
    if ob.type in GEOMETRY_TYPES:
        return any(s.material and tree_emits(s.material.node_tree) for s in ob.material_slots)
    return False


def check(scene, vl, groups_path):
    """Preveri, kar paket nujno potrebuje. Vrne (napake, opozorila, manjkajoce light groups)."""
    errors, warnings = [], []
    if not bpy.data.filepath:
        errors.append("the scene is not saved: save the .blend (the output folder is relative to it)")
    if scene.render.engine != "CYCLES":
        errors.append("render engine is %s: light groups exist only in Cycles" % scene.render.engine)

    used, no_group = set(), []
    hidden = hidden_collections(scene)
    for ob in vl.objects:
        if not renders(ob, hidden):
            continue
        if ob.lightgroup:
            used.add(ob.lightgroup)
        elif lights_up(ob):
            no_group.append(ob.name)
    if no_group:
        listed = ", ".join(sorted(no_group)[:20]) + (" ..." if len(no_group) > 20 else "")
        errors.append("lights or emissive objects without a light group (they would be missing in Arena, but Combined "
                      "would include them): %s. Set Object Properties > Shading > Light Group" % listed)
    world = scene.world
    if world and world.lightgroup:
        used.add(world.lightgroup)
    elif world and tree_emits(world.node_tree):
        errors.append("the World emits light but has no light group: World Properties > Settings > Light Group, "
                      "or set the background strength to 0")

    existing = [lg.name for lg in vl.lightgroups]
    missing = sorted(used - set(existing))
    names = existing + missing
    if not names:
        errors.append("no light groups: each light (or group of lights) must have its own")
    # Ime s piko Blender v view layerju tiho spremeni (objekt bi ostal brez passa), predolgo skrajsa pri passu
    bad = [n for n in names if not n.isascii() or "." in n or len(n) > MAX_NAME
           or n == "combined" or n.startswith("raw_")]
    if bad:
        errors.append("light group names must be ASCII, without a dot, at most %d characters, not 'combined' and "
                      "not starting with 'raw_': %s" % (MAX_NAME, bad))
    empty = sorted(set(existing) - used)
    if empty:
        warnings.append("light groups without a visible light (dark pass): %s" % ", ".join(empty))

    r = scene.render
    w, h = r.resolution_x * r.resolution_percentage // 100, r.resolution_y * r.resolution_percentage // 100
    if w > MAX_SIZE or h > MAX_SIZE:
        errors.append("resolution %dx%d: the plugin accepts at most %d per side" % (w, h, MAX_SIZE))
    if len(names) > MAX_LAYERS:
        errors.append("%d light groups: the plugin accepts at most %d passes" % (len(names), MAX_LAYERS))
    if len(names) * w * h * 4 > MAX_BYTES:
        errors.append("%d passes at %dx%d is %.1f GiB: the plugin accepts at most 3 GiB"
                      % (len(names), w, h, len(names) * w * h * 4 / 2**30))

    # Glava paketa (najvec 4096 B) je odvisna od imen light groups in skupin: preverimo pred renderjem
    groups = None
    if os.path.exists(groups_path):
        try:
            with open(groups_path) as fh:
                data = json.load(fh)
            groups = [(str(g), len(fx)) for g, fx in data.items()]
        except (ValueError, AttributeError, TypeError) as exc:
            errors.append("%s is not valid JSON {\"group\": [\"light group\", ...]}: %s" % (groups_path, exc))
    elif len(names) <= MAX_GROUPS:
        groups = [(n, 1) for n in names]
    else:
        warnings.append("%s not found: verify_passes.py will need it (more than %d light groups)"
                        % (groups_path, MAX_GROUPS))
        groups = [("x" * 32, 1)] * MAX_GROUPS     # ocena z dolgimi imeni skupin
    if groups is not None:
        size = header_bytes(w, h, names, groups)
        if size > HEADER_MAX:
            errors.append("the pack header would be %d B (at most %d): fewer or shorter light group and group names"
                          % (size, HEADER_MAX))

    if not scene.render.use_compositing and scene.compositing_node_group is not None:
        errors.append("Post Processing > Compositing is off, but the scene has a compositor '%s': turning it on would "
                      "change your render. Turn Compositing on yourself (and check the compositor) or remove "
                      "the scene compositor, then run again" % scene.compositing_node_group.name)

    if scene.cycles.sample_clamp_direct > 0 or scene.cycles.sample_clamp_indirect > 0:
        warnings.append("Clamping (Light Paths > Clamping) is on: the pass sum may differ "
                        "from Combined; set it to 0 for an accurate mixer")
    return errors, warnings, missing


def build_tree(scene, vl, groups, out_dir):
    """Doda vozlisca LPM_* v kompozitor scene (ali naredi novo drevo, ce ga ni)."""
    tree = scene.compositing_node_group
    # Drevo stare verzije te skripte pobrisemo samo, ce ima izkljucno njena vozlisca (Render Layers,
    # Denoise, File Output, izhod) in File Output "lightpasses" z absolutno potjo. Ce je uporabnik
    # dodal karkoli svojega, drevo ostane in dobi le vozlisca LPM_*.
    def _absolute_dir(n):
        d = getattr(n, "directory", None) or getattr(n, "base_path", "") or ""
        return os.path.isabs(d) and not d.startswith("//")
    old_types = {"CompositorNodeRLayers", "CompositorNodeDenoise", "CompositorNodeOutputFile",
                 "NodeGroupOutput", "CompositorNodeComposite", "NodeReroute"}
    old_version = (tree is not None and tree.name.startswith(TREE_NAME)
                   and not any(n.name.startswith(PREFIX) for n in tree.nodes)
                   and all(n.bl_idname in old_types for n in tree.nodes)
                   and any(n.bl_idname == "CompositorNodeOutputFile" and n.file_name == OLD_EXR_FILE
                           and _absolute_dir(n) for n in tree.nodes))
    if tree is None or old_version:
        # novo drevo: Render Layers -> izhod, da je koncna slika enaka kot brez kompozitorja
        if tree is None:
            tree = bpy.data.node_groups.new(TREE_NAME, "CompositorNodeTree")
            tree.interface.new_socket("Image", in_out="OUTPUT", socket_type="NodeSocketColor")
            scene.compositing_node_group = tree
        tree.nodes.clear()
        rl0 = tree.nodes.new("CompositorNodeRLayers")
        rl0.location = (-900, 300)
        gout = tree.nodes.new("NodeGroupOutput")
        gout.location = (-500, 300)
        tree.links.new(rl0.outputs["Image"], gout.inputs[0])
    else:
        # obstojeci kompozitor (tudi nase drevo z uporabnikovimi vozlisci) ostane, zamenjamo samo LPM_*
        for n in [n for n in tree.nodes if n.name.startswith(PREFIX)]:
            tree.nodes.remove(n)

    nodes, links = tree.nodes, tree.links

    def new(kind, name, loc):
        n = nodes.new(kind)
        n.name = n.label = PREFIX + name
        n.location = loc
        return n

    rl = new("CompositorNodeRLayers", "RenderLayers", (-900, -300))
    rl.scene = scene
    rl.layer = vl.name

    exr = new("CompositorNodeOutputFile", "EXR", (100, -300))   # ime = EXR_NODE
    exr.directory = out_dir
    exr.file_name = EXR_FILE
    fmt = exr.format
    fmt.media_type = "MULTI_LAYER_IMAGE"
    fmt.file_format = "OPEN_EXR_MULTILAYER"
    fmt.color_depth = "16"
    fmt.exr_codec = "ZIP"
    fmt.color_management = "OVERRIDE"            # plugin pricakuje linearni Rec.709
    fmt.linear_colorspace_settings.name = "Linear Rec.709"

    y = [-300]

    def denoise(src):
        dn = new("CompositorNodeDenoise", "Denoise_%d" % len(nodes), (-400, y[0]))
        y[0] -= 160
        links.new(src, dn.inputs["Image"])
        links.new(rl.outputs["Denoising Albedo"], dn.inputs["Albedo"])
        links.new(rl.outputs["Denoising Normal"], dn.inputs["Normal"])
        return dn.outputs["Image"]

    def write(src, name):
        exr.file_output_items.new("RGBA", name)
        links.new(src, exr.inputs[name])

    for g in groups:
        raw = rl.outputs["Combined_" + g]
        write(raw, "raw_" + g)
        write(denoise(raw), g)

    # Combined samo za kontrolo aditivnosti. Ce Cycles sam denoisa glavno sliko, je surova "Noisy Image".
    if scene.cycles.use_denoising:
        write(rl.outputs["Noisy Image"], "raw_combined")
        write(rl.outputs["Image"], "combined")
    else:
        write(rl.outputs["Image"], "raw_combined")
        write(denoise(rl.outputs["Image"]), "combined")
    return tree


def main():
    args = parse_args()
    scene = bpy.context.scene
    vl = bpy.context.view_layer
    stem = os.path.splitext(os.path.basename(bpy.data.filepath))[0]
    groups_path = args.groups or os.path.join(os.path.dirname(bpy.data.filepath), stem + ".groups.json")
    if args.groups and not os.path.exists(args.groups):
        stop(["groups file not found: %s" % args.groups])
    errors, warnings, missing = check(scene, vl, groups_path)
    if errors:
        stop(errors)

    out_dir = args.out
    if not out_dir.startswith("//") and not out_dir.startswith("/"):
        out_dir = "//" + out_dir                 # relativno na mapo .blend
    if not out_dir.endswith("/"):
        out_dir += "/"

    changes = []
    for name in missing:
        if vl.lightgroups.add(name=name).name != name:     # check() to izkljuci; za vsak primer
            stop(["Blender renamed the light group '%s'" % name], head="error")
        changes.append("light group '%s' added to the view layer" % name)
    if not vl.cycles.denoising_store_passes:
        vl.cycles.denoising_store_passes = True
        changes.append("Denoising Data turned on (view layer, for denoising the passes)")
    if not scene.render.use_compositing:
        # samo ko scena kompozitorja se nima (check()): novo drevo sliko samo prepusti
        scene.render.use_compositing = True
        changes.append("Post Processing > Compositing turned on (the scene had no compositor)")

    groups = [lg.name for lg in vl.lightgroups]
    tree = build_tree(scene, vl, groups, out_dir)
    bpy.ops.wm.save_mainfile()

    for c in changes:
        print("LPM setup: " + c)
    for w in warnings:
        print("LPM setup: WARNING " + w)
    print("LPM setup: %d light groups -> %s%s.exr (compositor '%s'), saved %s"
          % (len(groups), out_dir, EXR_FILE, tree.name, bpy.data.filepath))


try:
    main()
except LpmStop:
    raise
except Exception as exc:                     # nepricakovana napaka: jasno sporocilo in koda 1
    stop(["%s: %s" % (type(exc).__name__, exc)], head="error")
