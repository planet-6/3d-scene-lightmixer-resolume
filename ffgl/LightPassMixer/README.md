# Planet6 LightPassMixer (FFGL source plugin)

Shown in Arena as **P6 LightPassMixr** (FFGL limits plugin names to 16 characters). Plugin ID `P6LM`, bundle `Planet6 LightPassMixer.bundle`.

Plays pre-rendered Blender light passes live in Resolume Arena like a lighting desk:
dimmer, colour and BPM-synced effects per light group, mixed in linear light.
No Wire required.

## Pipeline

1. `blender/build_scene.py` builds the scene. Every fixture is its own Cycles light group.
2. `blender/setup_passes.py` creates the compositor: a denoise per pass, a multilayer EXR and PNGs.
3. Render (F12 or `bpy.ops.render.render(write_still=True)`).
4. `blender -b --python blender/verify_passes.py` checks additivity and writes `scene.json`. Group order is the chase order. It stops with an error (and writes nothing) if a light group in the EXR is missing from its `GROUPS` table, or a `GROUPS` entry is missing from the EXR, so no light drops out of the pack silently. Poor additivity of the raw passes (above 1 %) only prints a warning.
5. `blender -b --factory-startup --python blender/export_pack.py` writes `renders/passes/temple.lpack`.
6. In Arena, load **P6 LightPassMixr** as a source and pick the `.lpack` in its `Scene` parameter.

## .lpack format (v1)

- A 4096-byte ASCII header (see `export_pack.py`), then raw `GL_RGB9_E5` layers (4 bytes/pixel, rows bottom-up).
- RGB9E5 keeps HDR values (> 1.0) at half the VRAM of RGBA16F.
- Upload needs no CPU conversion.
- The maximum error is about 0.2 % of the pixel's brightest channel.

## Parameters (v4, frozen layout, see `tools/params_v4.txt`)

The console model (grandMA3 phasers / MagicQ FX). Groups are playbacks, and the FX are few, shared and assigned to groups with toggles.

The panel is ordered **by function, not by group**: what you play is at the top and always open; FX settings and toggles sit in collapsible Arena groups (FFGL `SetParamGroup`). With 5 scene groups and the blocks folded, the whole panel fits on one screen.

| Block (Arena group) | Parameters |
|---|---|
| Top (no group) | `Scene` (file), `Master` %, `Blackout`, `Fade` s, `All Color` (RGB picker), `All Color Mix` %, `Scene Fade` s (v4.1, "Cut" at 0) |
| Strips (no group), 8 slots | `G<n> Dimmer` %, directly followed by `G<n> Color` (HSBA picker) |
| `FX A`, `FX B` | `Form` (Chase, Wave, Pulse, Strobe, Ramp, Random), `Rate` (4 bars to 1/8 beat), `Size` %, `Phase` deg, `Width` %, `Dir` (Fwd, Back, Bounce, Out, In, Random), then 8 member toggles `G<n> FX A` |
| `Color FX` | `Col Mode` (Static, Step, Fade), `Col Palette` (A-B, Rainbow, Fire, Ice, Neon, Sunset, Warm-Cool, RGB), `Col Rate`, `Col Phase` deg, `Col Size` %, `Color A` and `Color B` (RGB pickers), then 8 toggles `G<n> Col FX` |
| `Flash` | 8 toggles `G<n> Flash` |
| `Output` | `Exposure` EV, `Tonemap` (Clip / Soft), `Dither` |

UI rules:
- **Static names** (`G1 Dimmer`, `G3 FX A`, at most 16 characters) are what Arena stores and MIDI-maps. **Display names** follow the loaded scene: the dimmer and every toggle show the Blender group name (`Column LEDs`, without a suffix Arena would cut off); the colour row shows `Color`, because it sits directly under its dimmer.
- Unused group slots are hidden. Without a scene all 8 slots are shown with static names.
- Rows are hidden only by **mode**, never by toggle state: `Color A` and `Color B` are shown only for palette A-B. Rows must not move under the operator's finger during a show.
- Toggles stay toggles (one APC pad with LED each), not merged option lists.
- Value text is formatted by the plugin (`100%`, `360 deg`, `+0.5 EV`, `0.30 s`, `Off`, RGB channels 0-255), ASCII only.

Freeze rules (checked by `perf_check`, columns `index|name|type|default|min|max|group|visibility`):
- Existing rows never change; new parameters go at the end (the `Output` block is last, so new global settings land there).
- Each block has hidden **spare slots** (`Spare 2`, `FX A Spare 1/2`, `FX B Spare 1/2`, `Col Spare 1/2`, `Flash Spare 1`). A new parameter of that block may replace a spare in place (same index and group), so blocks can grow without moving anything.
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
- Every clock mode change is logged once per process: "clock follows the host bar phase", or "FX free-run at N BPM" with the reason: the host bar phase stopped moving (transport stopped?), the host sent an invalid bar phase or an invalid BPM, or no instance receives beat info from the host (never, or the instance that did was removed).
  - Following the host phase is logged at once. A free-run mode is logged after it has lasted 1 s, so a stopped transport shows up in the log about 2 s after the stop (1 s to detect the frozen phase, then 1 s).

### Looks

- A look is a clip with the same `.lpack`. The texture is shared, so 20 looks cost one scene in VRAM.
- `Fade` smooths every change inside a clip (dimmer, colour, FX, blackout) in linear light. It has a lamp-like curve, keeps the hue, and ends in about 4.6 x Fade at any brightness.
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
- Loading: a worker thread reads layers with `pread` (1 MB chunks) into two alternating buffers, and the GL thread uploads one layer per frame, so there is no hitch and at most two layers in RAM (freed when the scene is on the GPU).
  - No mmap: a disk error or a file that shrinks during loading (unplugged drive, dropped network share) becomes a load error ("read error", the current scene stays) instead of a SIGBUS that would kill Arena.
  - The header is bounds-checked in 64 bits (`data_offset` must lie inside the file), so a damaged pack cannot cause an out-of-bounds read.
- The output cache checks its framebuffer once per size; if allocation fails (e.g. low VRAM at a large output) the plugin draws every frame instead.
- Hot code between `// PERF-HOT-BEGIN` and `// PERF-HOT-END` has no allocation, GL queries, logging, I/O or locks.
  - `tools/perf_lint.py` enforces this.

## Testing

- `tools/perf_check.sh` runs the full gate in ~10 s:
  - lint and build without warnings;
  - phaser, colour and clock unit tests;
  - the frozen parameter table (`tools/params_v4.txt`, names of at most 16 characters, groups, default visibility);
  - the Arena UI check in `scenarios` (display names after scene load, hidden slots, Color A/B by palette, value text) and colour checks (All Color 100 % equals group colours, A-B gives exactly Color A);
  - image accuracy against the EXR reference (direct path, cached path, and a colour + dimmer test);
  - a GL-state check with the FFGL_DEBUG bundle;
  - leak tests (reload and lifecycle);
  - benchmarks at 720p and 1080p, and with 2 instances.
- Every test of the main path also checks that it really ran: no `ProcessOpenGL` failed, the plugin logged no fallback (cache allocation, shader, load, groups, clock free-run), the render run's clock followed the host phase, and each benchmark's output is not black and changes in every frame (dynamic) or in none (static), so a timing cannot be a cached copy or an empty frame.
- Limits are in `tools/perf_budget.json`. The report is written to `.perf/report.json`.
- **How performance is measured** (robust to other apps using the GPU or CPU):
  - **GPU:** `frame_ratio` is the plugin frame time divided by a full-screen copy pass (the "floor").
    - Both are timed in alternating blocks of 100 frames with `glFinish`.
    - Both alternate between two render targets, otherwise the tile GPU drops overdrawn passes.
    - Absolute ms and per-draw timer queries are informative only. They move 2-5x when Chrome or WindowServer load the GPU.
  - **CPU:**
    - `fx_cpu_us_64_fixtures` is the plugin logic for 64 fixtures without GL. It is deterministic, about 4-5 µs.
    - `thread_cpu_ms_p50` is the thread CPU time per frame (plugin + Apple GL driver, about 0.06 ms), measured in a paced loop so that driver back-pressure does not count.
- `ffgl/harness/lpm_harness.mm` is a headless FFGL host (CGL, OpenGL 4.1 Core) that loads the bundle through `plugMain`, as Arena does.
- Claude Code hooks (`.claude/settings.json`):
  - After each edit, `tools/hooks/post_edit.sh` runs the lint.
  - On stop, `tools/hooks/stop_perf.sh` runs `perf_check.sh` if plugin code changed.

## Build and install

```sh
cmake -S ffgl/LightPassMixer -B ffgl/LightPassMixer/build -DCMAKE_BUILD_TYPE=Release
tools/install_plugin.sh     # universal arm64 + x86_64, ad-hoc signed, into ~/Documents/Resolume/Extra Effects
```

Restart Arena after installing.
