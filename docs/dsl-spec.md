# Effect DSL Specification

## 1. Overview

This document describes the custom text DSL (Domain Specific Language) used to define video effects.
A `.dsl` file is parsed by `dullmv.parser` and rendered by `dullmv.generator` through `dullmv.engine`.

Run the renderer with:

```bash
uv run python -m dullmv examples/test.dsl
```

By default, output is written to `outputs/<dsl-stem>.mp4` under the project root. Use `-o` / `--output` to override.

### Project Layout

| Path | Purpose |
|------|---------|
| `examples/` | Sample `.dsl` files |
| `inputs/` | Source media (images, audio) — gitignored |
| `outputs/` | Rendered MP4 files — gitignored |
| `src/dullmv/` | Python package |
| `docs/dsl-spec.md` | This specification |

Media paths inside a DSL file are resolved **relative to the DSL file**. Example DSL files reference assets with `../inputs/Bloom.png`.

---

## 2. File Structure

A DSL file consists of two sections:

1. **Global Settings** — top-level key/value pairs.
2. **Effect Blocks** — one or more `effect <name> { ... }` blocks.

```
# Comment starts with '#'
<key> <value>
<key> <value>

effect <effect_name> {
    <key> <value>
    <sub_block> {
        <key> <value>
    }
}
```

Blocks are delimited by `{` and `}`.
Indentation is optional and ignored.

---

## 3. Value Types

The parser supports the following literal forms:

| Type | Syntax | Example |
|------|--------|---------|
| Integer | bare number | `30`, `1280` |
| Float | bare number with `.` | `12.0`, `0.35` |
| String | double-quoted | `"Bloom.png"`, `"ease_out_cubic"` |
| Tuple | comma-separated inside `()` | `(255, 245, 250)`, `(-600, 400)` |
| Relative tuple | `float` in `0.0~1.0` inside `()` | `(0.094, 0.167)` — auto-scaled by `width`/`height` |
| Expression | double-quoted string evaluated at runtime | `"sin(t * 0.6 + index)"` |
| List (auto) | comma-separated values | `1, 2, 3` (parsed as `[1, 2, 3]`) |

**Note:** Strings that look like Python expressions are treated as expressions and evaluated per-frame using a restricted `eval` environment.

### Relative Coordinates (0.0 ~ 1.0)

For coordinate parameters such as `anchor`, `start_pos`, and `end_pos`, you may specify values as either:

- **Absolute pixels:** integer or float > 1.0 — e.g. `(120, 400)`
- **Relative ratios:** float in the range `0.0` ~ `1.0` — e.g. `(0.094, 0.556)`

When a tuple element is a `float` between `0.0` and `1.0` (inclusive), the engine automatically multiplies it by `width` (for X) or `height` (for Y) at render time. This makes the effect resolution-independent — changing `size` does not require rewriting blob positions or text coordinates.

**Example:**
```
# At 1280x720, (0.094, 0.167) becomes approximately (120, 120)
anchor (0.094, 0.167)

# Negative relative values also work (off-screen to the left)
start_pos (-0.469, 0.556)
```

---

## 4. Global Settings

Top-level keys outside any `effect` block. All paths are relative to the `.dsl` file's directory.

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `size` | tuple `(w, h)` | `(1920, 1080)` | Output resolution in pixels. |
| `design_size` | tuple `(w, h)` | `(1920, 1080)` | Reference resolution for `light_overlay` and `smoke` blob expressions. Blob positions and radii are evaluated at this size, then scaled to `size`. |
| `fps` | int | `30` | Frames per second. |
| `duration` | float | *(auto)* | Total video duration in seconds. If omitted, the length of the `audio` file is used automatically. |
| `opening_duration` | float | `3.0` | Duration of the opening text phase. |
| `base_image` | string | `"Bloom.png"` | Background image file path. |
| `audio` | string | `"Bloom.wav"` | Audio file path. |
| `blob_scale` | int | `8` | Downscale factor for blob rendering optimization. Lower = sharper blobs but markedly slower (cost grows ~quadratically). |
| `blob_interp` | string | `"cubic"` | Blob upscale interpolation: `"cubic"` (smooth, default), `"linear"` (fastest), `"lanczos"` (sharpest). |
| `blob_blur` | float | `0.0` | Extra Gaussian softening of blob layers, in units of `blob_scale` (e.g. `0.5` → sigma `0.5*blob_scale`). `0` disables. |
| `linear_light` | int | `0` | When `1`, blob/sparkle/spectrum compositing is done in linear (gamma-correct) light for richer glows and smoother additive bloom. Higher quality but ~30% slower per frame. |
| `spectrum_smoothing` | float | `0.6` | Temporal smoothing of the spectrum (instant attack, eased release) to remove flicker. `0` disables; closer to `1` = smoother/slower decay. |
| `beat_decay` | float | `0.35` | Beat intensity decay time in seconds. |
| `preset` | string | `"medium"` | x264 encoding preset. Slower presets yield better compression. Options: `"ultrafast"`, `"superfast"`, `"veryfast"`, `"faster"`, `"fast"`, `"medium"`, `"slow"`, `"slower"`, `"veryslow"`. |
| `workers` | int | *(CPU count)* | Parallel processes for frame generation. Use `1` to force single-threaded rendering. |
| `threads` | int | *(CPU count)* | FFmpeg encoder thread count. |
| `font` | string | `"C:\\Windows\\Fonts\\impact.ttf"` | Font file path for text effects. |
| `font_size` | int | `140` | Font size for text effects. |

### 4.1 Palette

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `palette_size` | int | `6` | Number of dominant colors extracted from the base image (k-means). Exposed to expressions as `palette(i)` (see §5). |
| `auto_palette` | int | `0` | When `1`, reassigns every literal effect `color` from the palette cyclically (expression-string colors are left untouched). |

### 4.2 Post-processing grade (`post_fx`)

A whole-frame grade applied after all effects. Enabled by `post_fx 1`; each stage has its own toggle.

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `post_fx` | int | `0` | Master toggle for the post-processing grade stage. |
| `bloom` | int | `1` | HDR bloom — bright areas glow (linear-light). The signature EDM look; also the priciest stage. |
| `bloom_threshold` | float | `0.65` | Linear-light brightness above which pixels bloom. |
| `bloom_intensity` | float | `0.55` | Bloom add-back strength. |
| `bloom_beat` | float | `0.6` | Extra bloom intensity scaled by bass intensity (beat-pulsed glow). |
| `bloom_sigma` | float | `6.0` | Blur radius of the bloom. |
| `bloom_scales` | int | `2` | Number of blur scales (1–3). Main performance knob. |
| `bloom_mono` | int | `0` | `1` = single-channel bloom (cheaper, whiter). |
| `grade` | int | `1` | Tone curve (S-curve contrast + lift/gamma/gain) + saturation. |
| `grade_contrast` | float | `0.18` | Soft S-curve contrast amount. |
| `grade_saturation` | float | `1.18` | Saturation multiplier. |
| `grade_gain` | float | `1.02` | Highlight gain. |
| `grade_gamma` | float | `0.98` | Gamma adjustment. |
| `grade_lift` | float | `0.0` | Shadow lift. |
| `vignette` | int | `1` | Radial edge darkening. |
| `vignette_strength` | float | `0.32` | Darkening amount at the corners. |
| `vignette_power` | float | `2.4` | Falloff curve. |
| `vignette_beat` | float | `0.05` | Eases the vignette open on the beat. |
| `dither` | int | `1` | Ordered (Bayer) dithering before 8-bit quantization — removes banding. |
| `dither_strength` | float | `1.0` | Dither amplitude in LSB. |
| `grain` | int | `1` | Luminance-aware film grain. |
| `grain_amount` | float | `4.0` | Grain strength. |
| `grain_luma` | int | `1` | `1` = more grain in shadows. |
| `chromatic` | int | `0` | Radial chromatic aberration (R/B split toward edges). |
| `ca_amount` | float | `0.0025` | Aberration magnitude. |
| `dof` | int | `0` | Radial pseudo depth-of-field: sharp center, blurred edges. |
| `dof_strength` | float | `0.35` | Max edge blur weight. |
| `dof_sigma` | float | `7.0` | Background blur radius. |
| `dof_beat` | float | `0.15` | Beat-pulses the blur weight. |
| `dof_power` | float | `2.0` | Radial falloff of the blur. |

### 4.3 Camera (`camera`)

A per-frame affine move applied to the base image (a slow push-in + drift + drop-reactive zoom).

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `camera` | int | `0` | Master toggle for the camera move. |
| `cam_push` | float | `0.12` | Total slow push-in (zoom) over the clip. |
| `cam_drift_x` | float | `8.0` | Horizontal drift amplitude (px). |
| `cam_drift_y` | float | `6.0` | Vertical drift amplitude (px). |
| `cam_drift_period` | float | `18.0` | Drift period in seconds. |
| `cam_drop` | float | `0.10` | Extra sustained zoom scaled by audio energy (punch-in on the drop). |
| `cam_zoom_floor` | float | `1.04` | Baseline zoom (>1 prevents border reveal under drift). |

---

## 5. Expression Evaluation

Any string value is evaluated as a Python expression at **frame generation time**.

### Available Variables

| Variable | Description |
|----------|-------------|
| `t` | Current time in seconds. |
| `width` | Frame width in pixels. |
| `height` | Frame height in pixels. |
| `index` | Zero-based index within the containing list (e.g., blob index). |
| `anchor_x` | X coordinate of the blob's `anchor`. |
| `anchor_y` | Y coordinate of the blob's `anchor`. |
| `dist_ratio` | Normalized distance from center (0.0~1.0), computed automatically in `smoke` blobs. |

### Available Functions

| Function | Description |
|----------|-------------|
| `sin(x)`, `cos(x)`, `tan(x)` | Trigonometric functions (radians). |
| `sqrt(x)` | Square root. |
| `pow(x, y)` | Power. |
| `abs(x)` | Absolute value. |
| `min(...)`, `max(...)` | Minimum / maximum. |
| `int(x)`, `float(x)` | Type conversion. |
| `round(x)` | Rounding. |
| `random()` | Random float in `[0.0, 1.0)`. |
| `seed(x)` | Set random seed. |
| `radians(x)`, `degrees(x)` | Angle conversion. |
| `exp(x)`, `log(x)` | Exponential / natural logarithm. |
| `ceil(x)`, `floor(x)` | Ceiling / floor. |
| `pi` | Mathematical constant π. |
| `beat_intensity(decay=0.35)` | Beat proximity intensity (0.0~1.0). |
| `downbeat_intensity(decay=0.6)` | Bar-start (downbeat) proximity intensity (0.0~1.0); bigger, slower accents than `beat_intensity`. |
| `energy()` | Normalized RMS loudness at time `t` (0.0~1.0). The master "how full is it now" signal. |
| `drop_intensity()` | 1.0 at a detected drop, easing to 0 over `drop_decay` seconds. |
| `build_intensity()` | 0→1 riser over the bars leading into a drop; 0 elsewhere. |
| `palette(i)` | The i-th dominant base-image color as an `(r, g, b)` tuple (wraps). For `color` fields. |
| `palette_n` | Number of palette colors. |

Audio signals return `0.0` when audio analysis is unavailable. **`color` fields accept expressions** when given as a quoted string, e.g. `color "palette(0)"`.

### Eval-able numeric fields

Besides blob `cx/cy/rx/ry/alpha`, these now accept expressions too: spectrum `alpha`/`boost`, glitch `probability`, sparkle `spots`. This lets effects react to the music, e.g. `boost "1.2 + 1.3 * drop_intensity()"`.

### Example Expressions

```
"80 + 50 * sin(t * 0.6 + index)"
"int(120 + 110 * drop_intensity())"
"1.2 + 1.3 * drop_intensity() + 0.4 * energy()"
"int(4 + 14 * drop_intensity())"
"palette(0)"
```

---

## 6. Effect Definitions

Each effect is declared as:

```
effect <effect_name> {
    ...
}
```

Effects are applied in the order they appear in the file.

---

### 6.1 `light_overlay`

Renders soft Gaussian-like light blobs drifting in circular patterns.

**Sub-block:** `blob { }` (repeatable)

| Parameter | Type | Description |
|-----------|------|-------------|
| `anchor` | tuple `(x, y)` | Base position for drift calculation. Supports **relative** `0.0~1.0` floats (see §3). |
| `color` | tuple `(r, g, b)` | Blob color. |
| `cx` | expression / int | Center X (evaluated per frame). Use `anchor_x` to follow the resolved anchor. |
| `cy` | expression / int | Center Y (evaluated per frame). Use `anchor_y` to follow the resolved anchor. |
| `rx` | expression / int | Horizontal radius (evaluated per frame). |
| `ry` | expression / int | Vertical radius (evaluated per frame). |
| `alpha` | expression / int | Alpha intensity (0~255). |

---

### 6.2 `spectrum`

Renders audio spectrum bars at the bottom of the frame.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `bars` | int | `96` | Number of frequency bars. |
| `max_height_ratio` | float | `0.35` | Maximum bar height as a ratio of frame height. |
| `color` | tuple `(r, g, b)` | `(255, 255, 255)` | Bar color. |
| `alpha` | int | `150` | Bar alpha (0~255). |
| `boost` | float | `1.2` | Height boost. Heights use a `tanh` soft-knee, so loud bars taper toward `max_h` instead of hard-clipping flat. |
| `spectrum_interp` | int | `1` | When `1`, bar heights are linearly interpolated between adjacent bars for a smooth envelope (no stepped edges); `0` = nearest-bar (stepped). |

Temporal flicker is removed via the global `spectrum_smoothing` setting (see §4).

---

### 6.3 `smoke`

Renders colored soft blobs that drift using multi-frequency sinusoidal motion.

**Sub-block:** `blob { }` (repeatable)

| Parameter | Type | Description |
|-----------|------|-------------|
| `anchor` | tuple `(x, y)` | Base position for drift calculation. Supports **relative** `0.0~1.0` floats (see §3). |
| `color` | tuple `(r, g, b)` | Blob color. |
| `cx` | expression / int | Center X (evaluated per frame). Use `anchor_x` to follow the resolved anchor. |
| `cy` | expression / int | Center Y (evaluated per frame). Use `anchor_y` to follow the resolved anchor. |
| `rx` | expression / int | Horizontal radius (evaluated per frame). |
| `ry` | expression / int | Vertical radius (evaluated per frame). |
| `alpha` | expression / int | Alpha intensity (0~255). |

**Auto-computed variable:** `dist_ratio` — normalized distance of the blob from the screen center.

---

### 6.4 `text`

Renders sliding/fading text during the opening phase (`t < opening_duration`).

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `color` | tuple `(r, g, b)` | `(255, 255, 255)` | Text color. |
| `fade_out_start` | float | `2.0` | Time (seconds) when fade-out begins. |
| `fade_out_duration` | float | `1.0` | Fade-out duration in seconds. |

**Sub-block:** `line { }` (repeatable)

| Parameter | Type | Description |
|-----------|------|-------------|
| `text` | string | Display text. |
| `start_time` | float | When this line starts animating. |
| `slide_duration` | float | Duration of the slide-in motion. |
| `fade_duration` | float | Duration of the fade-in. |
| `start_pos` | tuple `(x, y)` | Starting position. Supports **relative** `0.0~1.0` floats (see §3). |
| `end_pos` | tuple `(x, y)` | Ending position. Supports **relative** `0.0~1.0` floats (see §3). |
| `easing` | string | Easing name (see §7 for the full list). |

---

### 6.5 `glitch`

Applies horizontal slice-shift glitch artifacts in the corners with a random probability.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `probability` | float | `0.10` | Chance (0.0~1.0) to trigger glitch per frame. |
| `corner_ratio` | float | `0.22` | Corner rectangle size ratio. |
| `max_waves` | int | `2` | Maximum number of wave shifts per corner. |
| `min_shift` | int | `2` | Minimum absolute shift to apply. |
| `wave_height` | expression / int | `"8 + random() * 12"` | Height of each glitch wave slice. |
| `base_shift` | expression / int | `"(random() - 0.5) * 10"` | Base horizontal shift amount. |

---

### 6.6 `bass_shake`

Applies bass-onset-driven camera shake with optional RGB chromatic split. Shift values are precomputed at startup from the bass intensity curve.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `amount` | float | `18` | Shake amplitude multiplier. |
| `direction` | string | `"both"` | Shake axis: `"horizontal"`, `"vertical"`, or `"both"`. |
| `decay` | float | `0.4` | Onset impulse decay time in seconds. |
| `oscillation_freq` | float | `14.0` | Oscillation frequency for shake and RGB split. |
| `rgb_split` | int | `5` | RGB channel offset in pixels (0 disables split). |
| `idle_amount` | float | `2.5` | Micro-shake amplitude during sustained bass. |
| `idle_freq` | float | `3.0` | Micro-shake frequency. |
| `y_ratio` | float | `1.0` | Vertical shake multiplier relative to horizontal. |
| `zoom` | float | `0.0` | Max scale-up punch-in on bass onsets (e.g. `0.03` = up to +3%), eased by the onset envelope. Applied via the same affine transform as the shake. |

Shift, zoom, and RGB split are combined into one sub-pixel `cv2.warpAffine` per channel, so motion is smooth instead of stepping at integer pixels.

---

### 6.7 `sparkle`

Renders additive sparkle blobs driven by bass intensity. Sparkles spawn near frame edges, decay over time, and are composited additively on top of prior effects.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `spots` | int | `20` | Maximum simultaneous sparkles on screen. |
| `base_radius` | int | `30` | Base blob radius in pixels. |
| `radius_var` | int | `15` | Random radius variation. |
| `base_alpha` | int | `150` | Base alpha (0~255). |
| `color` | tuple `(r, g, b)` | `(255, 255, 255)` | Sparkle color. |
| `edge_bias` | float | `0.7` | Probability (0~1) to spawn near frame edges. |
| `threshold` | float | `0.0` | Minimum (scaled) bass intensity required to spawn sparkles; quieter passages spawn none. |
| `intensity_scale` | float | `1.5` | Bass intensity multiplier. |
| `pulse_freq` | float | `8.0` | Alpha pulse frequency. |
| `decay` | float | `0.15` | Sparkle lifetime in seconds. |
| `central_exclusion` | float | `0.35` | Excluded central region ratio (0~1). |
| `brightness_boost` | float | `2.5` | Additive blend multiplier. |
| `fade_mode` | string | `"exponential"` | Fade curve: `"exponential"` or `"linear"`. |
| `fade_sharpness` | float | `3.0` | Exponential fade steepness (only when `fade_mode` is `"exponential"`); higher = snappier fade-out. |
| `alpha_cutoff` | float | `0.0` | Skip blobs below this alpha. |

---

## 7. Easing Functions

Available easing names for the `text` effect:

| Name | Description |
|------|-------------|
| `linear` | `x` (no easing) |
| `ease_in_cubic` | `x^3` (slow start) |
| `ease_out_cubic` | `1 - (1 - x)^3` (slow end) |
| `ease_in_out_cubic` | slow start and end |
| `ease_out_quint` | `1 - (1 - x)^5` (stronger ease-out) |
| `ease_out_expo` | exponential ease-out (very fast settle) |
| `ease_out_back` | slight overshoot past the target (springy) |

---

## 8. Complete Example

```
# Global settings
size 1920 1080
fps 30
opening_duration 3.0
base_image "../inputs/Bloom.png"
audio "../inputs/Bloom.wav"
blob_scale 8
beat_decay 0.35
preset "medium"
font "C:\\Windows\\Fonts\\impact.ttf"
font_size 140

# Light Overlay
effect light_overlay {
    blob {
        anchor (0.094, 0.167)
        color (255, 245, 250)
        cx "int(max(100, min(width - 100, anchor_x + (80 + 50 * sin(t * 0.6 + 0)) * cos(radians((t * 20) % 360 + 0 * 90)))))"
        cy "int(max(100, min(height - 100, anchor_y + (80 + 50 * sin(t * 0.6 + 0)) * sin(radians((t * 20) % 360 + 0 * 90)))))"
        rx "int(180 * (0.9 + 0.1 * sin(t * 0.9 + 0)))"
        ry "int(120 * (0.9 + 0.1 * cos(t * 0.8 + 0)))"
        alpha 110
    }
    # ... more blobs using relative anchors
}

# Spectrum Bars
effect spectrum {
    bars 96
    max_height_ratio 0.35
    color (255, 255, 255)
    alpha 150
    boost 1.2
}

# Colored Smoke
effect smoke {
    blob {
        anchor (0.094, 0.167)
        color (255, 248, 252)
        cx "int(max(80, min(width - 80, anchor_x + 50 * sin(t * (1.6 + 0 * 0.20) + 0 * 1.1 + 0.3) + 30 * cos(t * (0.48 + 0 * 0.08) + 0 * 1.7 + 0.5))))"
        cy "int(max(80, min(height - 80, anchor_y + 50 * cos(t * (1.40 + 0 * 0.16) + 0 * 1.1 + 0.3) + 25 * sin(t * (0.36 + 0 * 0.06) + 0 * 1.7 + 0.5))))"
        rx "int((140 + 70 * dist_ratio) * (0.95 + 0.05 * sin(t * 0.6 + 0 * 0.8)))"
        ry "int((100 + 50 * dist_ratio) * (0.95 + 0.05 * cos(t * 0.5 + 0 * 1.1)))"
        alpha "int(25 + dist_ratio * 90)"
    }
    # ... more blobs using relative anchors
}

# Opening Text
effect text {
    color (255, 255, 255)
    fade_out_start 2.0
    fade_out_duration 1.0

    line {
        text "TITLE LINE ONE"
        start_time 0.0
        slide_duration 0.9
        fade_duration 0.6
        start_pos (-0.469, 0.556)
        end_pos (0.062, 0.556)
        easing "ease_out_cubic"
    }
    line {
        text "TITLE LINE TWO"
        start_time 0.35
        slide_duration 0.9
        fade_duration 0.6
        start_pos (-0.391, 0.750)
        end_pos (0.062, 0.750)
        easing "ease_out_cubic"
    }
}

# Glitch
effect glitch {
    probability 0.10
    corner_ratio 0.22
    max_waves 2
    min_shift 2
    wave_height "8 + random() * 12"
    base_shift "(random() - 0.5) * 10"
}

# Bass Shake
effect bass_shake {
    amount 4
    direction both
    decay 0.4
    oscillation_freq 7.0
    rgb_split 2
    idle_amount 1
    idle_freq 1.0
    y_ratio 2
}

# Sparkle
effect sparkle {
    spots 4
    base_radius 25
    radius_var 20
    base_alpha 200
    color (255, 255, 255)
    edge_bias 0.8
    intensity_scale 2.0
    pulse_freq 10.0
    decay 0.35
    central_exclusion 0.4
    brightness_boost 3.5
    fade_mode "exponential"
}
```

---

## 9. Tips

- **Effect ON/OFF:** Comment out or delete the entire `effect <name> { ... }` block.
- **Reorder:** Move `effect` blocks up or down to change compositing order.
- **Parameter Tuning:** Edit numbers or expressions without restarting the Python interpreter.
- **Path Resolution:** `base_image`, `audio`, and `font` paths are resolved relative to the `.dsl` file location. In this repo, place media in `inputs/` and reference it from `examples/` with `../inputs/...`.
- **Default Output:** Unless `-o` is passed, rendered videos go to `outputs/<dsl-stem>.mp4` under the project root.
- **Resolution Independence:** Use **relative coordinates** (`0.0~1.0`) for `anchor`, `start_pos`, and `end_pos`. For `light_overlay` and `smoke`, pixel literals in expressions (e.g. `50`, `140`) are evaluated at `design_size` (default `1920 1080`) and automatically scaled to match `size`, so changing output resolution does not require rewriting blob expressions.
