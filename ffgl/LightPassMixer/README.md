# Planet6 LightPassMixer (FFGL source plugin)

Shown in Arena as **P6 LightPassMixr** (FFGL limits plugin names to 16 characters). Plugin ID `P6LM`, bundle `Planet6 LightPassMixer.bundle`.

Plays pre-rendered Blender light passes live in Resolume Arena like a lighting desk:
dimmer, colour and BPM-synced effects per light group, mixed in linear light.
No Wire required.

## Why one source per scene

- Arena composites layers in display space, so one Arena layer per pass with Add is not linear light, every layer clips at 1.0, and one tonemap over the sum is impossible.
- One instance per group has the same problem, defeats the output cache and gives each instance its own phase.
- So one FFGL source mixes all passes of a scene (linear-light sum, one tonemap, one shared texture), and the FX are console-style slots assigned to groups (grandMA3 phasers / MagicQ FX).

## Making a light-pass bundle (.lpack)

A bundle is one `.lpack` file: every light pass of one Blender scene, packed for the GPU, plus the group table the plugin shows as strips. The scripts in `blender/` work on your own saved `.blend`: they add only what the bundle needs, check the render and pack it. Scenes, renders and packs are not in git (see `.gitignore`).

### Quick start: one command

Set up the scene as in the next section and save it. Then run, from the repo root (or the unzipped release folder, which has the same `blender/` and `tools/`):

```sh
tools/make_pack.sh scene.blend                  # static pack, ~1 to 2 min for one frame
tools/make_loop.sh scene.blend --profile 75     # animated loop (.lpack + .lanim), see "Animated loops"
```

`make_pack.sh` runs steps 1 to 4 below. It renders one frame the memory-safe way (`blender/render/render_loop.sh`), shows an image of the numbered lights and asks for the groups, then checks and exports the pack. It prints where the pack is (`lightpass/<scene>.lpack` next to the `.blend`). `--groups "Walls: 1-4 8-5; Ceiling: 9 10"` skips the question; `--frame N` picks the frame.

The render step runs one Blender process per frame, on the GPU only, with a memory guard (6 GB per process by default, `--limit-mb`). A single Blender process that renders many frames leaks memory, so do not render loops with `blender -b -a`. `BLENDER=/path/to/Blender` selects another Blender.

### What you set up yourself

The scripts do not touch any of this. Where the bundle depends on it, they stop with a message instead of changing it.

- **Blender 5.x, Cycles.** Light groups exist only in Cycles. Tested with Blender 5.2.1 LTS. The scripts run in Blender's Python (`numpy`, `OpenImageIO`), not the system `python3`.
- **Light groups:** one Cycles light group per fixture you want to control (one pass each). Set it on every light and emissive object (Object Properties > Shading > Light Group) and on the world if it lights the scene (World Properties > Settings). Objects in the same light group form one pass. The rules:
  - At most 64 light groups.
  - Names must be ASCII, at most 54 characters (Blender cuts longer pass names) and without `.` (Blender renames such a light group in the view layer, so the object would end up in no pass). They must not be `combined` or start with `raw_`.
  - `setup_passes.py` stops if a visible light, emissive object or lit world has no light group.
- **Camera, resolution, samples, look, Film, exposure.** The render resolution is the pack resolution, so render at the composition size for 1:1 pixels. The plugin limits are 8192 per side and 3 GiB of passes (passes x width x height x 4 bytes).
- **GPU:** Preferences > System > Cycles Render Devices > Metal, plus Render Properties > Device > GPU Compute. Preferences belong to the Mac, not the `.blend`. Without Metal, Cycles silently renders on the CPU (much slower).
- **Clamping off** (Light Paths > Clamping, both 0), so the passes add up exactly. `setup_passes.py` warns if it is on.
- **Colour management:** any setting works. The pass EXR is always written as Linear Rec.709 (what the plugin expects), whatever the working space or view transform.
- **Groups file (the strips in Arena):** `<blend name>.groups.json` next to the `.blend`. `group_lights.py` (step 2b, part of `make_pack.sh`) writes it for you from an image of the numbered lights. Each key is one strip (`G1` to `G8` in file order, at most 8, ASCII names); its list holds the strip's light groups in chase order, with every light group exactly once. Without the file, each light group is its own strip, which works only up to 8 light groups. To keep the same settings with another background of the same rig, use the same groups in the same order (see "Switching scenes").
  ```json
  {"Column LEDs": ["col_L1", "col_L2", "col_L3"], "Statue": ["statue"], "Ambient": ["ambient"]}
  ```
- **Compositing:** if the scene already has a compositor, Post Processing > Compositing must be on; with it off, `setup_passes.py` stops rather than switching it on (that would change your render). A scene without a compositor gets one that passes the image through unchanged.
- **Save the `.blend`.** The output folder is relative to it.

### Steps

Run these from the repo root, or give the full path to the scripts. Each script also runs in an open Blender (Text Editor > Open > Run Script) with its default options.

```sh
B=/Applications/Blender.app/Contents/MacOS/Blender
$B -b --python-exit-code 1 scene.blend --python blender/setup_passes.py                 # 1. passes + EXR output, saves the .blend
$B -b scene.blend -f 1                                                                  # 2. render frame 1 (or F12 in Blender)
$B -b --python-exit-code 1 scene.blend --python blender/group_lights.py -- --frame 1    # 2b. choose light groups (asks)
$B -b --python-exit-code 1 scene.blend --python blender/verify_passes.py -- --frame 1   # 3. check, write scene.json
$B -b --python-exit-code 1 scene.blend --python blender/export_pack.py                  # 4. write lightpass/scene.lpack
```

1. `setup_passes.py [-- --out DIR] [--groups FILE]`. `DIR` holds the EXR, `scene.json` and the pack. It defaults to `//lightpass/`, a folder next to the `.blend`; a relative `DIR` is taken relative to the `.blend`. `FILE` (default as in step 3) is used only to check, before rendering, that the pack header fits into 4096 bytes. The script:
   - adds to the view layer any light groups that objects use but the view layer does not list yet;
   - turns on Denoising Data (view layer), and Post Processing > Compositing when the scene has no compositor yet;
   - adds `LPM_*` nodes to the scene's compositor, or creates `LightPass_Comp` if the scene has none. They write each light group's raw pass and an OIDN-denoised pass (albedo + normal), plus Combined, into one multilayer EXR, `DIR/lightpasses_<frame>.exr` (half float). Your own compositor nodes stay; a re-run replaces only the `LPM_*` nodes;
   - saves the `.blend`.

   Run it again after adding or renaming light groups or changing Render > Denoise.
2. Render one frame. The main image goes to your output path; the bundle uses only the EXR.

   2b. `group_lights.py [-- --frame N] [--exr EXR] [--groups FILE] [--set SPEC] [--sheet-only] [--no-open]` (optional, recommended).
   It writes `DIR/<blend name>_lights.png`: all lights together, each numbered where it shines most, and every light on its own.
   It suggests groups from the names (`wall_L1..4` -> `Wall L`; with more than 8 names, left and right are merged into one
   group that runs in a circle) and asks for the groups, one per line: `Walls: 1-4 8-5` (numbers from the image, ranges forward
   or backward, or light group names). The order is the chase order. Enter keeps the suggestion. It then writes the groups file
   (default as in step 3) and `DIR/<blend name>_groups.png`, which shows each group's chase path. `--set "Walls: 1-4 8-5; Ceiling: 9 10"`
   writes without asking; `--sheet-only` only makes the image and prints the suggestion. If the groups file exists, it is the suggestion.
3. `verify_passes.py [-- --frame N] [--groups FILE]`. `N` defaults to the scene's current frame (what F12 renders). The script prints `VERIFY {...}` and one `PASS <name> {mean, max, pct_over_1}` line per pass (`pct_over_1` is the share of pixels above 1.0; the pack keeps them). Then it writes `DIR/scene.json`. It writes no `scene.json` and stops in these cases:
   - the EXR is not Linear Rec.709;
   - the groups file leaves out a light group, lists one twice or names an unknown one;
   - there are more than 8 groups;
   - the raw passes differ from raw Combined by more than 1 %: some light is in no light group, or clamping is on.
4. `export_pack.py [-- --out FILE.lpack]`. It packs the denoised passes as RGB9E5 and writes the pack atomically (`.tmp`, then rename), by default to `DIR/<blend name>.lpack`. It prints `PACK {path, size_mb, width, height, layers, groups, vram_mb, rgb9e5_max_rel_err}`; the error should be about 0.002. It stops at the plugin limits: 8192 per side, 64 passes, 8 groups, 3 GiB, ASCII names, and a header of at most 4096 bytes (too many or too long names). `-- --dir DIR` exports without opening the `.blend` (start Blender with `--factory-startup`).

On a problem a script prints `LPM <step>: stopped: ...` with the reason (an unexpected exception is shown as its name and message) and exits with code 1. `setup_passes.py` prints `LPM setup: stopped, nothing changed:` with a list of problems, or `LPM setup: error:` for an exception. A script running inside Blender raises an error instead. `--python-exit-code 1` also makes Blender exit with 1 on any error the scripts do not catch themselves.

| Path | From | Content |
|---|---|---|
| `DIR/lightpasses_<frame>.exr` | 2 | multilayer EXR, half float, Linear Rec.709: `<light group>` (denoised) and `raw_<light group>` per light group, `combined`, `raw_combined` |
| `DIR/scene.json` | 3 | resolution, EXR name, groups and their light groups |
| `DIR/<blend name>.lpack` | 4 | the bundle for the plugin |

### What is in a .lpack

- The header lists the size, one `layer <name>` per pass (in groups-file order, so the passes of a group are consecutive), and one `group <first> <count> <name>` per group. Format details in the next section and in `export_pack.py`.
- Each pass is one Cycles light group at the render resolution. The plugin stretches it to the clip size with linear filtering, so render at the composition resolution for 1:1 pixels.
- Limits checked when loading: at most 64 passes, width and height at most 8192, at most 3 GiB of passes. Groups beyond 8 are ignored (logged).
- Memory: VRAM = passes x width x height x 4 bytes. 14 passes are 49 MB at 720p, ~111 MB at 1080p and ~443 MB at 4K. In a composition with more than 4x the pixels of the pack, two-pass mixing adds 16 bytes per pack pixel while it is in use (14 MB at 720p, see "Performance design"). While switching scenes both are in VRAM. The file is the same size plus 4 KB. RAM during loading: two passes up to 1080p, above that four bands of at most 8 MB; nothing after.

### Loading it in Arena

1. Build and install the plugin (see "Build and install"), then restart Arena.
2. Drag **P6 LightPassMixr** from the Sources onto a clip slot.
3. In the clip's parameters, click `Scene` (the first row) and pick the `.lpack` (the file parameter is filtered to `.lpack`). Arena stores the absolute path in the composition, so a moved or renamed pack does not load until you pick it again.
4. The first load lights passes as they reach the GPU: one per frame up to 1080p; above that a pass goes up in bands of at most 8 MB, about 4 ms of bands per frame (usually two). The strips then show the group names and unused slots are hidden. Without a scene all 8 slots show static names (`G1 Dimmer`, ...).

The plugin writes to Arena's log, `~/Library/Logs/Resolume Arena/Resolume Arena log.txt`, in lines starting with `FFGL: Planet6 LightPassMixer:`:

| Log | Meaning |
|---|---|
| `ready 14 passes 1280x720, VRAM 49 MB (shared by 1 instance(s))` | loaded |
| `cannot load <path>: cannot open file` | missing file, moved, or the disk is not mounted |
| `cannot load <path>: cannot read header`, `not an LPK1 file`, `unsupported format ...`, `header without end`, `bad resolution`, `bad layer size or data offset`, `header lists ... but declares ...`, `group out of range: ...`, `groups overlap: ...` | not a valid pack; export again |
| `cannot load <path>: too many layers (max 64)`, `scene too large (max 3 GiB of passes)` | pack over the limits |
| `cannot load <path>: file is truncated` | interrupted copy or export |
| `cannot load <path>: not enough GPU memory for this scene`, `texture allocation failed` | the GPU cannot hold it |
| `cannot load <path>: read error ...` | the disk failed during loading |
| `scene has more than 8 groups, extra groups are ignored`; `k of n passes in <path> are in no usable group and stay dark`; `<path> has no light groups, nothing can be lit` | group table problems; fix the groups file, verify and export again |
| `loading <path> made no progress for 10 s (k of n passes on the GPU)`, with `, keeping the current scene` at the end when a scene is already playing | a stuck disk or network share |
| `group N is now '<new>' (was '<old>'), check the group order in the export` | a new scene with the same group layout but another name at that slot; the levels carry over, so check the order in the groups file |

On a failed load a running clip keeps its current scene (`(keeping the current scene)` at the end of the line). After fixing the file, pick the same path again: it reloads when the last load failed or the file is newer.

## Animated loops (.lanim, optional)

A scene can move (a waving flag, a moving reflection) while every light stays live-mixable. The static mode is unchanged: a `.lpack` without a `.lanim` next to it gets nothing extra (no thread, no decoder session, no memory, no work), and its output is bit-identical to v4.1.1.

- The animated scene's `.lpack` holds the **time mean** of every pass (it plays like any static pack). Next to it, `<scene>.lanim` holds the moving part: per pass, the difference to the mean inside tight rectangles around the motion, as an all-intra HEVC 10-bit atlas, bound to the pack by a SHA-256 of its pixels. The profile is named after the core render's resolution: **75** (core at 75 %, 4:2:0) or **100** (core at 100 %, 4:4:4).
- `Loop` (top block, on by default) plays it. A clip saved with v4.1.x may load with `Loop` off (the hidden `Spare 2` slot it replaced was 0): switch it on once in such a clip before giving it an animated scene. The plugin decodes with one hardware VideoToolbox session per instance (only when a `.lanim` is found), zero-copy into GL (IOSurface), and mixes each animated pass as `DC + residual` in a separate shader; other passes, the output cache and the two-pass mix work as before. Any error (missing hardware decoder, damaged file, `.lanim` of another pack) logs one line and the scene stays static.
- Output larger than the pack (at least 1.5x the pixels, e.g. a 1080p pack in a 4K composition): animated passes are mixed at pack resolution and upscaled once (like the static two-pass mix), so the residual curve is applied on pack texels; 1080p pack in 4K costs about the same as the static scene. If the host GL state does not allow it (blend, scissor or colour mask set), it draws in one pass, which differs slightly on sharp edges.
- Clock: `Loop Sync` Free plays the loop at its own fps; a beat length (1/2 beat to 4 bars) locks the whole loop to that many beats of the shared FX clock, so every clip and instance shows the same frame and a host phase jump lands on the right frame at once (every frame is a keyframe). The loop start is aligned to the clock's bar count since the clock started, not to the song's bar number. Clips of one scene should use the same `Loop Sync`: they share one decoder, and different settings make it alternate between frames. Instances of one scene share one decoder session; the session opens on the first lit animated pass and closes after 3 s without one.
- Making one: `tools/make_loop.sh scene.blend --profile 75` (or `100`). It needs `ffmpeg` and `ffprobe` with the `libx265` encoder (for example `brew install ffmpeg`; Homebrew's in `/opt/homebrew/bin` or `/usr/local/bin` is used first, then `PATH`; `LPM_FFMPEG` and `LPM_FFPROBE` select others) and checks them before rendering. The scene must loop seamlessly from `frame_start` to `frame_end`, with an even number of frames (at least 30). The script:
  1. renders a scout (whole frame at 25 %, every second frame) and finds the crop around the motion and the passes that reflect outside it (`blender/anim/lanim_plan.py`; image `lightpass/<scene>_<profile>_plan.png`: crop green, motion red, reflections yellow);
  2. renders the first base and core frame, prints an estimate of GPU time and disk space, and asks before going on (`--yes` skips the question);
  3. asks for the light groups (as in `make_pack.sh`), so you can leave during the long render;
  4. renders the base (5 frames) and the core (every frame, crop only), builds and checks `lightpass/<scene>_<profile>.lpack` and `.lanim`.

  A second run continues where it stopped: rendered frames are skipped. Each render folder keeps a stamp (frame range, resolution, render settings, crop); if it does not match, the script stops. After you change the scene itself (animation, lights, materials), run with `--fresh`, which deletes the loop renders (scout, base and this profile's core) and the plan first. How the three renders are used and how noise is handled: see "How a loop is built and how noise is handled" below. Without a terminal, `--yes` and an existing `<scene>.groups.json` (or `--groups`) let it run unattended. Measured on the test scene (1080 x 1920, 13 passes, 5 s at 30 fps, profile 75): 68 min GPU, 8.4 GB of renders, 10 MB `.lanim`, about 10 min to build.
- What the script does by hand: render the scene in three parts (a scout at 1/4 resolution every second frame, a few full base frames, and the crop around the motion every frame with an animated seed; 75 % or 100 %, matching the profile), with the denoise guides kept. Then `blender/anim/lanim_tool.py build --profile 75` (Blender's Python) writes `<scene>.lpack` and `<scene>.lanim`; it stops if the core resolution does not match the profile. `lanim_tool.py check` verifies a pair. Typical size: profile 75 ~2 MB, profile 100 ~6.4 MB per loop second.

## How a loop is built and how noise is handled

This is the reference for what `tools/make_loop.sh` renders and how the finished loop gets its noise level. The numbers live in code: sample counts and frames in `tools/make_loop.sh`, the filter in `blender/anim/lanim_compose.py` (module docstring and `compose_pass`).

### The three renders

All three use Cycles on the GPU, adaptive sampling off, 512 px tiles, one Blender process per frame. Each saves, per pass, the raw image (`raw_<group>`) and the OIDN-denoised image (`<group>`, Blender's compositor Denoise node with that frame's own Denoising Albedo and Normal) in `lightpasses_NNNN.exr`.

| Render | Folder | Frames | Resolution | Samples | Seed | Used for |
|---|---|---|---|---|---|---|
| Scout | `loop_scout` | every second frame (N/2 frames) | whole image at 25 % | 256 | animated | the plan: crop around the motion, passes whose reflection moves outside it; also the reflection ratio outside the crop (denoised layers) |
| Base | `loop_base` | 5 evenly spaced frames (first frame + k N/5, k = 0 to 4) | whole image at 100 % | 256 | fixed (1000) | the static part (time mean, DC) of the whole picture; guides kept |
| Core | `loop_core_<profile>` | every frame (N) | crop only, at 75 or 100 % of the crop's pack resolution (the profile) | 128 | animated | the moving part, and the static part inside the motion region (profile 100: also inside the crop); guides kept |

The base seed is fixed, so do not count on 5 x 256 independent samples: in tests on Metal, the noise of fixed-seed frames stayed partly correlated (correlation 0.54 to 0.83).

### Denoising

OIDN runs per light group (pass), never on the sum.

- **Time mean (DC):** the raw images of the base (profile 100: also of the core) are averaged, the guides are averaged the same way, and then one OIDN pass per light group denoises the mean (`write_dc_inputs`, `run_denoise`, same Denoise settings as `setup_passes.py`). This is the `.lpack`.
- **Single frames:** the core's per-frame denoised images (and the scout's) are never averaged into the DC. They are the source of the moving part, and that is where the temporal noise filter works.

### Where the static part comes from

| Area | Profile 75 | Profile 100 |
|---|---|---|
| Outside the crop | denoised mean of the 5 base frames | same |
| Inside the crop, no motion | same (the core is not used for the DC) | denoised mean of the raw base and core frames; core weight rises from 0 at the crop edge to 1 over 32 px, so inside the crop it is the mean of N x 128 samples |
| Inside the motion region | mean of the N per-frame denoised core frames, faded in by a soft mask | same |

Outside the crop the static part is frozen: it does not flicker, it only carries the noise OIDN leaves on the 5-frame mean (blotches, not grain). Reflections that move outside the crop are added as a smooth ratio from the denoised scout (only for passes the plan finds).

### The motion mask and the temporal noise filter

`compose_pass` runs for every pass and **in both profiles**:

1. **Motion mask** (`block_mask`): blocks of 8 px (x core scale, so 6 px at 75 %) where the power of the slow harmonics (from one cycle per loop up to 3 Hz) is more than 20 times the noise power (harmonics from 12 Hz to Nyquist) and the swing is visible (more than 0.5 of an 8-bit sRGB code at brightness x1, x4 or x16). Isolated blocks (fewer than 3 in their 3 x 3 neighbourhood) are dropped, the rest is grown by 2 blocks. The filter region is this mask grown by 4 px (x scale). Outside it the loop adds nothing and the picture is static.
2. **Noise level**: per pixel and channel, the mean power of the harmonics from 12 Hz to Nyquist (no real signal is assumed up there), median over 9 x 9 px (x scale), corrected for the median of a chi-squared distribution.
3. **Wiener shrinkage**: inside the region every harmonic of the loop is multiplied by `max(0, 1 - noise power / signal power)`. The signal power is smoothed over 5 x 5 px up to 3 Hz and 3 x 3 px above, and summed over the colour channels so all three channels get the same gain (otherwise colour fringes). Slow, smooth motion keeps its signal; harmonics that are only noise go to 0.
4. **Fast edges (E30)**: where harmonics from 4 to 12 Hz carry significant signal (power more than 2.5 times the noise expectation and visible above 0.5 code), grown by 2 px, inside the region, shrinkage is replaced:
   - profile 75: a `[1 2 1] / 4` filter over time. If the frame noise is independent, its rms drops to about 0.61 of a single frame (0.375 in variance), at the cost of slightly softer fast motion. The DC there comes from the enlarged core mean.
   - profile 100: the exact denoised frames, **no temporal filtering**. The noise there is that of one 128-sample denoised frame.

So the filter is the same in both profiles; the profiles differ in the fast-edge band, the chroma (4:2:0 against 4:4:4) and where the DC comes from.

| Area | Profile 75 | Profile 100 |
|---|---|---|
| Static (outside the motion region) | frozen, no flicker; depends on base samples | frozen, no flicker; inside the crop depends on core and base samples |
| Slow, smooth motion | Wiener-filtered, low flicker | same |
| Fast edges (E30) | `[1 2 1] / 4` filtered single frames | exact single frames, unfiltered noise |

### What this means for you

- A single rendered frame (`lightpasses_NNNN.exr`) is noisier than the finished loop: it has had no averaging and no temporal filter. Judge noise on the built `.lanim` in Arena, or say that a frame you looked at is before the filter.
- What still depends on the sample count: the fast edges (core, 128 samples per frame), the static part (base 256 samples x 5, in profile 100 also the core mean), and the reflection outside the crop (scout, 256 samples at 25 %).
- The sample counts are constants in `tools/make_loop.sh` (`SCOUT_PY`, `BASE_PY`, `CORE_PY`); there is no command line option. They are part of each render folder's stamp, so after you change them the script stops with "run with --fresh". `--fresh` deletes `loop_scout`, `loop_base`, `loop_core_<profile>` and the plan. The scout and base folders are shared by both profiles, so the other profile's renders need rendering again too.

### How a static pack differs

`tools/make_pack.sh` renders one frame with the scene's own settings (samples, adaptive sampling and seed as saved in the `.blend`; nothing is overridden), denoises each pass with OIDN on that frame with its guides, and exports those denoised passes. There is no mean, no mask and no temporal filter. The noise of a static pack is what the scene's sample count and OIDN give for one frame.

## .lpack format (v1)

- A 4096-byte ASCII header (see `export_pack.py`), then raw `GL_RGB9_E5` layers (4 bytes/pixel, rows bottom-up).
- RGB9E5 keeps HDR values (> 1.0) at half the VRAM of RGBA16F.
- Upload needs no CPU conversion.
- The maximum error is about 0.2 % of the pixel's brightest channel.

## Parameters (v4, frozen layout)

The console model (grandMA3 phasers / MagicQ FX). Groups are playbacks, and the FX are few, shared and assigned to groups with toggles.

The panel is ordered **by function, not by group**: what you play is at the top and always open; FX settings and toggles sit in collapsible Arena groups (FFGL `SetParamGroup`). With 5 scene groups and the blocks folded, the whole panel fits on one screen.

| Block (Arena group) | Parameters |
|---|---|
| Top (no group) | `Scene` (file), `Master` %, `Blackout`, `Fade` s, `All Color` (RGB picker), `All Color Mix` %, `Scene Fade` s (v4.1, "Cut" at 0), `Loop` (v4.2, animated loop on/off; no effect without a `.lanim`) |
| Strips (no group), 8 slots | `G<n> Dimmer` %, directly followed by `G<n> Color` (HSBA picker) |
| `FX A`, `FX B` | `Form` (Chase, Wave, Pulse, Strobe, Ramp, Random), `Rate` (4 bars to 1/8 beat), `Size` %, `Phase` deg, `Width` %, `Dir` (Fwd, Back, Bounce, Out, In, Random), then 8 member toggles `G<n> FX A` |
| `Color FX` | `Col Mode` (Static, Step, Fade), `Col Palette` (A-B, Rainbow, Fire, Ice, Neon, Sunset, Warm-Cool, RGB), `Col Rate`, `Col Phase` deg, `Col Size` %, `Color A` and `Color B` (RGB pickers), then 8 toggles `G<n> Col FX` |
| `Flash` | 8 toggles `G<n> Flash` |
| `Output` | `Exposure` EV, `Tonemap` (Clip / Soft), `Dither`, `Loop Sync` (v4.2: Free, 1/2 beat, 1 beat, 2 beats, 1 bar, 2 bars, 4 bars) |

UI rules:
- **Static names** (`G1 Dimmer`, `G3 FX A`, at most 16 characters) are what Arena stores and MIDI-maps. **Display names** follow the loaded scene: the dimmer and every toggle show the Blender group name (`Column LEDs`, without a suffix Arena would cut off); the colour row shows `Color`, because it sits directly under its dimmer.
- Unused group slots are hidden. Without a scene all 8 slots are shown with static names.
- Rows are hidden only by **mode**, never by toggle state: `Color A` and `Color B` are shown only for palette A-B. Rows must not move under the operator's finger during a show.
- Toggles stay toggles (one APC pad with LED each), not merged option lists.
- Value text is formatted by the plugin (`100%`, `360 deg`, `+0.5 EV`, `0.30 s`, `Off`, RGB channels 0-255), ASCII only.

Freeze rules (checked by the maintainer's local test tools, which are not in this repository):
- Existing rows never change; new parameters go at the end (the `Output` block is last, so new global settings land there).
- Each block has hidden **spare slots** (`FX A Spare 1/2`, `FX B Spare 1/2`, `Col Spare 1/2`, `Flash Spare 1`; the top block's spares became `Scene Fade` in v4.1 and `Loop` in v4.2, so clips saved with v4.1.x load `Loop` as off). A new parameter of that block may replace a spare in place (same index and group), so blocks can grow without moving anything.
- v3 replaced the v2 layout (grouped by group) and v4 added the RGB colours (12. 12. 2026), both before any show used them. Compositions saved with an older layout load with wrong values; re-create the clip.

### FX semantics

- `Rate` is the beat grid: one hit (a chase step, a strobe flash, one wave).
- `Phase` is the delay between neighbouring fixtures in degrees of one Rate.
  - 360 = the next fixture one Rate later (a classic chase).
  - 0 = all fixtures together.
- Cycles are whole numbers of Rates, so every cycle starts on the beat grid.
- `Size` 0 = no effect.
- `Width`: chase tail, wave softness, pulse decay, strobe duty, or Random density.
- Selection order is groups in order, then fixtures in order, as in grandMA. A chase runs across every group whose toggle is on.
- `Strobe` (v4.1.1) flashes **all** selected fixtures (every fixture in every group whose FX toggle is on) together, hard on and off, once per `Rate`. Each flash starts on the Rate grid and stays on for 5 % of one Rate at `Width` 0 up to 50 % at `Width` 100 % (`0.05 + 0.45 x Width`), then is off until the next Rate; at `Rate` 1/4 beat and `Width` 50 % that is four flashes per beat, each 27.5 % of a quarter beat long. `Phase` and `Dir` are ignored. Their rows stay visible, so the FX block keeps its shape when `Form` changes during a show (the same holds for `Random`). Up to v4.1.0 the flash followed `Phase` and walked from fixture to fixture like a chase, so it looked like `Pulse` with hard edges. For a flash that runs across the fixtures, use `Pulse` (soft decay) or `Chase` with `Width` 0 (hard steps).
- `Random` also ignores `Phase` and `Dir`: every Rate it picks new fixtures.
- `Fade` (top block) smooths the FX too: with `Fade` above 0 the strobe edges and chase steps are softened and short flashes may no longer reach full level. Use `Fade` 0 (Off) for hard flashes.

### Colour

- Picker colours are converted sRGB to linear.
- Palette transitions are interpolated in OKLab, so they do not pass through a muddy, darker middle.
- Brightness is applied homogeneously: linear × k equals Lab × cbrt(k).
- The light itself is always summed in linear light.
- Colour chain per group: own colour (HSBA picker), then mixed in OKLab towards `All Color` by `All Color Mix` (100 % = exactly `All Color` on every group), then mixed towards the colour FX by `Col Size`.
- Palette `A-B` runs from `Color A` to `Color B` (RGB pickers, each channel a separate parameter for a MIDI knob). All palettes, A-B included, take the brightness of the group's base colour, so a group's `Bri` acts the same with any palette.
- The dimmer uses a square law.

### Clock

- One process-wide clock follows Arena's `SetBeatInfo`, so every instance and every look clip is phase-locked.
- The clock checks the BPM, and if barPhase stays frozen for more than 1 s it counts time from BPM instead. In that free-run mode it counts the whole elapsed time (also across Arena stalls, capped at 10 s), so chases stay on the tempo grid.
- Every clock mode change is logged once per process: "clock follows the host bar phase", or "FX free-run at N BPM" with the reason: the host bar phase stopped moving (transport stopped?), the host sent an invalid bar phase or an invalid BPM, or no rendering instance receives beat info from the host (never, or the instance that did was removed or is bypassed while another instance renders). In that last case, and after an invalid BPM, the free-run uses the last valid BPM the host sent ("last host BPM" in the no-host line). Only if the host never sent a valid one does it use the instance's own BPM ("host never sent a valid BPM") or, for an invalid BPM, the corrected one (120, or clamped to 1..999).
  - Following the host phase is logged at once. A free-run mode is logged after it has lasted 1 s, so a stopped transport shows up in the log about 2 s after the stop (1 s to detect the frozen phase, then 1 s).

### Looks

- A look is a clip with the same `.lpack`. The texture is shared, so 20 looks cost one scene in VRAM.
- `Fade` smooths every change inside a clip (dimmer, colour, FX, blackout) in linear light. It has a lamp-like curve, keeps the hue, and ends in about 4.6 x Fade at any brightness. It also softens FX edges (strobe, chase steps), so set it to 0 (Off) for hard strobe flashes.
- Switching between look clips uses Arena's layer transition.
  - Automatic takeover of the previous clip's levels was tried and removed. FFGL does not tell a plugin whether a new clip replaced another one on the same layer or runs on a second layer, so any timing heuristic misfires in some setup (code review, 12. 12. 2026).
  - A deterministic way would be look slots inside one clip. That is not built.
- **Removed: shared "Live" dimmers across look clips.** Five rounds of code review showed it cannot be made reliable inside the plugin. FFGL does not let a plugin tell a user's fader move from host writes (defaults on clip creation, composition restore, value echoes), so any rule misfires in some setup, and the lights jump on stage.
- A reliable alternative, if needed: group masters in a single dedicated instance (one writer), for example a small "masters" clip or effect whose 8 faders all look clips read.

### Switching scenes (same lights, another background)

- A scene is one `.lpack`. Every background needs its own render of all passes (a pass is one light on that geometry), but the parameters are per **group slot** (G1..G8). A pack with the same groups in the same order works with the same settings, FX and MIDI mapping.
- Choosing another `Scene` in a running clip does not go black. The old image stays until the new pack is fully on the GPU, then the plugin crossfades over **Scene Fade** seconds (default 1 s, 0 = cut in one frame). If the group layout is the same (same number of passes per group), the light levels carry over, so there is no fade-in from black. During loading and the crossfade both scenes are in VRAM (2 x ~53 MB for the test scene); the old one is released when the crossfade ends.
- If the group names differ at the same slot, the log warns ("group 3 is now ..."). Keep the group order identical in every export.
- Choosing the same path again reloads it when the last load failed (disk not mounted) or when the file is newer (re-exported from Blender). The scene cache compares mtime, size and inode, so instances that still use the old export keep it until they release it.
- A failed load keeps the current scene on the output (log: "keeping the current scene").
- A load where no pass reaches the GPU for 10 s of rendering is logged once ("made no progress for 10 s ... k of n passes on the GPU"). Only time while the clip renders counts, so a clip that is not drawn, or a disk that delivers at least one pass every 10 s, does not raise it.
- Passes that are in no group (or in a group beyond 8) can never be lit; the log says how many. A header whose `layers` / `groups` count does not match its lists is rejected.
- A pack above 3 GiB of passes is rejected before any allocation, and a failed GPU allocation is reported instead of continuing.
- The crossfade mixes both scenes in linear light in the same shader pass (old scene weight 1 - t, new t, smoothstep curve), like both rigs lit at once. It costs the lit passes of both scenes only while it runs; no extra framebuffer.
  - Same group layout: the old scene gets the same live levels as the new one, so FX keep running through the fade.
  - Different layout: the old scene's levels are frozen at the switch and fade out while the new scene fades in from black.
  - A new scene that finishes loading during a crossfade cuts the oldest scene away and starts a new crossfade from the current one.
- Scene Fade was added in v4.1 in the hidden top slot `Spare 1` (index 8), so the frozen layout did not move.
- `Scene` is a file path and cannot be mapped to MIDI/DMX. To switch backgrounds from a controller, use one clip per background and trigger the clips.

### Threading

- Arena calls the setters from its MIDI/OSC thread, so parameter values are `std::atomic<float>`.
- A setter never returns `FF_FAIL`, because the SDK would delete the instance.

## Performance design

- Every pass sits in one `GL_TEXTURE_2D_ARRAY`.
  - Instances that use the same `.lpack` in the same GL share group share it (`SceneCache`).
- One full-screen triangle per frame. Only lit passes are sampled.
  - The cost is memory bandwidth, about 0.03 ms per lit pass at 720p on an M3 Pro.
- Output cache: if no light changed since the last frame, the plugin copies a cached RGB10_A2 image instead of re-reading the passes.
  - Static looks cost ~0.02 ms at 720p.
  - Not in the black frames at the start of a banded first load (no lit pass on the GPU yet): they would otherwise allocate the cache (4 bytes per output pixel) depending on disk timing, even for a look that never stands still.
- Loading: a worker thread reads the passes with `pread` (1 MB chunks) into alternating buffers, and the GL thread uploads them (freed when the scene is on the GPU).
  - A band is a whole pass up to 8 MB (720p and 1080p: one pass per frame, two buffers, as before), else a strip of rows of at most 8 MB (4K: a quarter pass). Banded scenes use four buffers (32 MB) and upload bands until ~4 ms of the frame are spent (an 8 MB band costs ~1.5-2 ms, so usually two per frame). The budget is per scene: several clips loading the same scene share it. A 14-pass 4K scene (56 bands) takes ~30 frames, so the load time still scales with the frame rate: ~0.5 s at 60 fps, ~1 s at 30 fps, ~3 s at 10 fps.
  - Why not whole 4K passes: Apple's GL driver sends a large `glTexSubImage3D` (33 MB) through its own staging pool, which stays allocated. With bands a 4K scene uses ~120 MB less memory after loading and at the peak of a scene switch at 60 fps (measured 13. 12. 2026: 479 instead of 602 MB, 917 instead of 1040 MB), ~180-320 MB less with fast frames, and the read buffers shrink from 2 x 33 MB to 4 x 8 MB. Whole passes loaded a 14-pass 4K scene in 15 frames (0.25 s at 60 fps), bands take ~30.
  - Only banded scenes (more than 8 MiB per pass, e.g. 1920x1200, 2048x1080 or 4K) bind their texture late and use the warm binding below (with a separate copy shader); with passes up to 8 MiB (1080p and below) the texture is bound from the first frame and the GL calls are exactly as before.
  - Apple's GL on Metal creates the GPU texture only at the first draw that uses it, and then copies every band uploaded so far (a 4K scene: 20-60 ms if that is the first frame of a new scene). So the scene that is loading is bound, unsampled, to texture unit 1 from its first band on (`warmTex`), and the one-time creation (~13-20 ms at 4K, as with whole passes) happens during loading, not at the switch. Not covered: a scene that finishes loading during a running Scene Fade (unit 1 then holds the old scene).
  - No mmap: a disk error or a file that shrinks during loading (unplugged drive, dropped network share) becomes a load error ("read error", the current scene stays) instead of a SIGBUS that would kill Arena.
  - The header is bounds-checked in 64 bits (`data_offset` must lie inside the file), so a damaged pack cannot cause an out-of-bounds read.
- The output cache checks its framebuffer once per size; if allocation fails (e.g. low VRAM at a large output) the plugin draws every frame instead.
- Two-pass mixing for packs much smaller than the composition (13. 12. 2026):
  - One pass reads every lit pass in every output pixel. When the composition has more than 4x the pixels of the pack and `lit passes x (comp pixels - pack pixels) >= 44 x pack pixels`, the plugin first sums the lit passes at pack resolution (`texelFetch`, one fragment per texel) into an RGBA32F texture, then upscales that sum once with the same linear filter and coordinates and applies tonemap, sRGB and dither as before. A 720p pack in a 4K comp uses it from 6 lit passes on; 720p in 1080p or 1440p and 1080p in 4K never use it.
  - Threshold from alternating A/B blocks (one pass vs two passes in the same build): the gain is ~0.0084 ms per lit pass and million pixels of difference, the extra pass costs ~0.23 ms with a 720p pack and ~0.63 ms with a 1080p pack, so the break-even is ~36; 44 leaves margin for measurement noise. At 4x or less there was no gain.
  - Gain against v4.1 (HEAD 997123f, 8 alternating rounds, dynamic look): 720p pack in a 4K comp 1.78 to 0.90 ms per frame with 1 instance, 3.58 to 1.83 ms with 2 instances.
  - Image: linear filtering is linear, so only rounding differs. 8-bit output against v4.1, 30 frames (FX, colour FX, still look): 0.41 % of the pixels differ by 1 step, max 1, mean 0.0014 steps. An RGBA16F texture would be 0.1-0.3 ms faster but changes 1.6 % of the pixels, so RGBA32F is used. Below the threshold the image is bit-identical to v4.1.
  - Memory: 16 bytes per pack pixel (14 MB for 720p, 32 MB for 1080p), allocated at the first two-pass draw and freed as soon as the scene or the comp size no longer qualifies, or after 2 s without a two-pass draw (still look, few lit passes) while the clip keeps rendering. The check runs only when the clip renders: a clip that stops rendering (not triggered, layer bypassed) keeps its reference until it renders again or is deleted, so a shared texture stays while any such clip holds it. Instances in the same GL context share one texture (pass 1 rewrites it and pass 2 reads it right away; only within one context are GL commands ordered, and FBOs are per context).
  - Not used during a Scene Fade between packs of different size, or when the host's GL state would change pass 1 (blend, logic op, scissor on, or a colour mask): then one pass as before. These are read with five GL state queries (draw FBO and viewport for the return of pass 2, colour mask, blend, scissor, logic op), only on frames where two-pass would otherwise run; all other frames make the same GL calls as v4.1. No `glGetError`, and the size of the host's attachment is not needed.
  - A `glClear` before the output pass (to skip loading the old target contents on the tile GPU) was tried and removed: no measurable gain on the M3 Pro at 1080p or 4K (within +-0.01 ms, also in a standalone full-screen test), for ~2-5 us of CPU per frame in state queries.
- Hot code between `// PERF-HOT-BEGIN` and `// PERF-HOT-END` has no allocation, GL queries, logging, I/O or locks (checked by a local lint, not in this repository).
  - The only GL state queries outside loading are in `HostStateAllowsTwoPass` (above), outside the hot sections.

## Build and install

```sh
git submodule update --init ffgl/sdk    # FFGL SDK (once, after cloning)
cmake -S ffgl/LightPassMixer -B ffgl/LightPassMixer/build -DCMAKE_BUILD_TYPE=Release
tools/install_plugin.sh     # universal arm64 + x86_64, ad-hoc signed, into ~/Documents/Resolume/Extra Effects
```

- `install_plugin.sh` builds the `LightPassMixer` target in the existing build directory (configure it once with the `cmake -S` line), signs `Planet6 LightPassMixer.bundle`, replaces any older copy in `~/Documents/Resolume/Extra Effects` and prints its architectures. That is a developer folder: Arena's default is `~/Documents/Resolume Arena/Extra Effects`, so add this one once in Arena > Preferences > Video > FreeFrame (FFGL) Plugin Directories. Users install the release zip with its `Install.command`.
- Restart Arena after installing; it reads plugins at startup.
