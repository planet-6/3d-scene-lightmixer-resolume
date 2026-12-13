# 3D Scene Light Mixer for Resolume

**Planet 6 LightPass Mixer** plays a pre-rendered 3D scene in Resolume Arena as if its lights were live. Each light (or group of lights) is rendered once in Blender as its own pass. An FFGL source plugin then mixes the passes in real time, like a lighting desk: dimmer, colour and BPM-synced effects per light group, summed in linear light.

You get Cycles-quality light (global illumination, haze, reflections) and the control of a live rig, at the cost of a texture read per lit pass. Nothing is rendered in 3D at show time, and no Wire patch is needed.

- Arena name: **P6 LightPassMixr** (source), plugin ID `P6LM`
- Platform: macOS (Apple Silicon and Intel, universal bundle), Resolume Arena, Blender 5.x with Cycles (tested 5.2.1)
- Detailed manual: [`ffgl/LightPassMixer/README.md`](ffgl/LightPassMixer/README.md)

## How it works

```
Blender scene (Cycles, one light group per fixture)
   |  blender/setup_passes.py    adds the pass outputs
   |  render one frame
   |  blender/verify_passes.py   checks that the passes add up to the full image
   |  blender/export_pack.py     packs every pass into one .lpack file
   v
scene.lpack  ---->  P6 LightPassMixr in Arena  ---->  live mix: dimmers, colours, FX
```

A pass is the light of one light group on the whole scene. Because light adds up linearly, any mix of dimmers and colours is the weighted sum of the passes. The plugin does exactly that on the GPU, then tonemaps once.

## Features

- Up to 64 passes per scene, shown as up to 8 strips (groups) with dimmer and colour each
- Two shared FX engines (chase, wave, pulse, strobe, ramp, random), a colour FX with palettes, and flash, all assigned to groups with toggles, console style
- Phase-locked to Arena's BPM and bar phase across all instances, with a logged free-run fallback
- Scene switching without black: the new scene loads in the background, then crossfades in linear light
- Looks are clips of the same `.lpack`: the scene is shared in VRAM, so 20 looks cost one scene
- Loud fallbacks: every problem (missing file, bad pack, low VRAM, lost beat info) is written once to Arena's log

## Quick start

### 1. Build and install the plugin

```sh
git clone --recursive https://github.com/planet-6/3d-scene-lightmixer-resolume.git
cd 3d-scene-lightmixer-resolume
cmake -S ffgl/LightPassMixer -B ffgl/LightPassMixer/build -DCMAKE_BUILD_TYPE=Release
tools/install_plugin.sh     # into ~/Documents/Resolume/Extra Effects
```

Restart Arena after installing.

### 2. Prepare your Blender scene

The scripts only add what the bundle needs. You set up the rest yourself:

- Cycles, a camera, and the render resolution you want (render at the composition size for 1:1 pixels)
- One Cycles **light group** per fixture you want to control, set on every light and emissive object (and on the world if it lights the scene). Names: ASCII, at most 54 characters, no `.`
- Optional: `<scene>.groups.json` next to the `.blend` to group light groups into strips, for example `{"Columns": ["col_L1", "col_L2"], "Statue": ["statue"]}`
- Clamping off, GPU (Metal) in Blender's preferences, and save the `.blend`

### 3. Render and export the bundle

```sh
B=/Applications/Blender.app/Contents/MacOS/Blender
$B -b --python-exit-code 1 scene.blend --python blender/setup_passes.py
$B -b scene.blend -f 1
$B -b --python-exit-code 1 scene.blend --python blender/verify_passes.py -- --frame 1
$B -b --python-exit-code 1 scene.blend --python blender/export_pack.py
```

The result is `lightpass/scene.lpack` next to your `.blend`. If something in the scene cannot work (a light without a group, a resolution over 8192, too many passes), a script stops with a clear message and leaves the file unchanged.

### 4. Play it in Arena

Drag **P6 LightPassMixr** from the Sources onto a clip, click `Scene` and pick the `.lpack`. The strips take the group names from the scene.

## Performance

Measured on an M3 Pro with wall-clock timing (14 passes):

| Pack | Composition | Time per frame | VRAM |
|---|---|---|---|
| 720p | 1080p | ~0.6 ms | 49 MB |
| 720p | 4K | ~0.9 ms (two-pass mix) | 49 MB + 14 MB |
| 4K | 4K | ~4.8 ms (memory-bandwidth bound) | 443 MB |

- The cost is memory bandwidth per lit pass. Unlit passes are skipped, and a still look is served from a cached frame.
- The scene texture is shared by every instance that uses the same `.lpack`.
- Large packs (more than 8 MiB per pass) load in bands so the GL driver keeps no extra staging memory. A 4K scene loads in about 0.5 s at 60 fps.

Render the pack at the composition resolution: a 4K pack in a 1080p composition still reads every 4K pixel.

## Repository layout

| Path | Content |
|---|---|
| `ffgl/LightPassMixer/` | the plugin (C++, OpenGL 4.1) and its detailed README |
| `ffgl/harness/` | headless FFGL host used by the tests and benchmarks |
| `ffgl/sdk/` | FFGL SDK (git submodule) |
| `blender/` | the three user scripts: setup, verify, export |
| `tools/` | perf gate, install script, accuracy check, pack tools |
| `tools/test_scene/` | demo "temple" scene used only by the tests |

Renders, `.blend` files and `.lpack` packs are not in git.

## Testing

`tools/perf_check.sh` builds the plugin and runs the whole gate: unit tests, the frozen parameter layout, image accuracy against the Blender reference, GL state validation, leak tests and benchmarks against `tools/perf_budget.json`. On a fresh clone, run `tools/test_scene/make_test_pack.sh` once to render the test pack.
