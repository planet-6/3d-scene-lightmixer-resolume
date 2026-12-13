# 3D Scene Light Mixer for Resolume

**Planet 6 LightPass Mixer** plays a pre-rendered 3D scene in Resolume Arena as if its lights were live. Each light (or group of lights) is rendered once in Blender as its own pass. An FFGL source plugin then mixes the passes in real time, like a lighting desk: dimmer, colour and BPM-synced effects per light group, summed in linear light.

You get Cycles-quality light (global illumination, haze, reflections) and the control of a live rig, at the cost of a texture read per lit pass. Nothing is rendered in 3D at show time, and no Wire patch is needed.

- Arena name: **P6 LightPassMixr** (source), plugin ID `P6LM`
- Platform: macOS (Apple Silicon and Intel, universal bundle), Resolume Arena, Blender 5.x with Cycles (tested 5.2.1)
- Detailed manual: [`ffgl/LightPassMixer/README.md`](ffgl/LightPassMixer/README.md)

## Download and use

1. Download `Planet6-LightPassMixer-<version>-macOS.zip` from [the latest release](https://github.com/planet-6/3d-scene-lightmixer-resolume/releases/latest) and unzip it.
2. Quit Resolume Arena, then double-click `Install.command` in the unzipped folder. It copies the plugin into `~/Documents/Resolume Arena/Extra Effects` (Arena's default plugin folder), moves an older copy to the Trash (or to `~/Documents/Resolume Arena/Replaced Plugins` if macOS refuses), warns about copies of the plugin in other folders Arena scans, removes the download quarantine and checks the signature. If macOS refuses to open it ("not from an identified developer"), allow it in System Settings > Privacy & Security > Open Anyway (macOS 15 and newer), or right-click it > Open on older macOS.
3. Start Arena and find **P6 LightPassMixr** in the Sources.

Manual install instead of step 2:

```sh
mkdir -p "$HOME/Documents/Resolume Arena/Extra Effects"
cp -R "Planet6 LightPassMixer.bundle" "$HOME/Documents/Resolume Arena/Extra Effects/"
xattr -dr com.apple.quarantine "$HOME/Documents/Resolume Arena/Extra Effects/Planet6 LightPassMixer.bundle"
```

The bundle is ad-hoc signed, not notarized by Apple, so macOS blocks it until the quarantine flag is removed. If you keep plugins in another folder, add it in Arena > Preferences > Video > FreeFrame (FFGL) Plugin Directories. `INSTALL.txt` in the zip also covers updating and uninstalling.

The zip also holds the three Blender scripts, this README and the detailed manual as `MANUAL.md`. To make a scene for the plugin, see [Make a scene (.lpack)](#make-a-scene-lpack).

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

## Make a scene (.lpack)

The scripts are in `blender/` (in the repository and in the release zip). Run the commands from the folder that contains `blender/`.

### 1. Prepare your Blender scene

The scripts only add what the bundle needs. You set up the rest yourself:

- Cycles, a camera, and the render resolution you want (render at the composition size for 1:1 pixels)
- One Cycles **light group** per fixture you want to control, set on every light and emissive object (and on the world if it lights the scene). Names: ASCII, at most 54 characters, no `.`
- Optional: `<scene>.groups.json` next to the `.blend` to group light groups into strips, for example `{"Columns": ["col_L1", "col_L2"], "Statue": ["statue"]}`
- Clamping off, GPU (Metal) in Blender's preferences, and save the `.blend`

### 2. Render and export the bundle

```sh
B=/Applications/Blender.app/Contents/MacOS/Blender
$B -b --python-exit-code 1 scene.blend --python blender/setup_passes.py
$B -b scene.blend -f 1
$B -b --python-exit-code 1 scene.blend --python blender/verify_passes.py -- --frame 1
$B -b --python-exit-code 1 scene.blend --python blender/export_pack.py
```

The result is `lightpass/scene.lpack` next to your `.blend`. If something in the scene cannot work (a light without a group, a resolution over 8192, too many passes), a script stops with a clear message and leaves the file unchanged.

### 3. Play it in Arena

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

## Build from source and develop

```sh
git clone --recursive https://github.com/planet-6/3d-scene-lightmixer-resolume.git
cd 3d-scene-lightmixer-resolume
cmake -S ffgl/LightPassMixer -B ffgl/LightPassMixer/build -DCMAKE_BUILD_TYPE=Release
tools/install_plugin.sh     # build, ad-hoc sign, copy into the dev folder ~/Documents/Resolume/Extra Effects
```

`install_plugin.sh` installs into the developer folder `~/Documents/Resolume/Extra Effects`, not Arena's default `~/Documents/Resolume Arena/Extra Effects`: add it once in Arena > Preferences > Video > FreeFrame (FFGL) Plugin Directories. Restart Arena after installing. Requirements: Xcode command line tools and CMake 3.20 or newer. In an existing clone without the SDK, run `git submodule update --init ffgl/sdk`.

- `tools/perf_check.sh` runs the full test and performance gate (see [Testing](#testing)).
- `tools/make_release.sh v4.1.1` needs a clean, committed tree (or `--allow-dirty`) and builds a release from scratch in `build-release/` (universal, ad-hoc signed, verified, tested with `perf_check.sh` unless `--skip-tests`) and writes the zip (with `Install.command` and `INSTALL.txt` from `tools/release/`), `SHA256SUMS` and `RELEASE_NOTES.md` to `dist/v4.1.1/`. The version must match `project(... VERSION)` in `ffgl/LightPassMixer/CMakeLists.txt`; notes come from `tools/release/<version>.md`.

### Repository layout

| Path | Content |
|---|---|
| `ffgl/LightPassMixer/` | the plugin (C++, OpenGL 4.1) and its detailed README |
| `ffgl/harness/` | headless FFGL host used by the tests and benchmarks |
| `ffgl/sdk/` | FFGL SDK (git submodule) |
| `blender/` | the three user scripts: setup, verify, export |
| `tools/` | perf gate, install and release scripts, accuracy check, pack tools |
| `tools/test_scene/` | demo "temple" scene used only by the tests |

Renders, `.blend` files and `.lpack` packs are not in git.

### Testing

`tools/perf_check.sh` builds the plugin and runs the whole gate: unit tests, the frozen parameter layout, image accuracy against the Blender reference, GL state validation, leak tests and benchmarks against `tools/perf_budget.json`. On a fresh clone, run `tools/test_scene/make_test_pack.sh` once to render the test pack. `LPM_BUILD=<dir> tools/perf_check.sh` tests another build directory (the release script uses it for `build-release/`).
