"""Effect rendering engine with expression evaluation."""

import bisect
import math
import random as py_random

import cv2
import numpy as np
from PIL import Image, ImageDraw

SAFE_BUILTINS = {}

DEFAULT_DESIGN_WIDTH = 1920
DEFAULT_DESIGN_HEIGHT = 1080


def _design_size(ctx):
    design = ctx.get("design_size") if ctx else None
    if design is None:
        return DEFAULT_DESIGN_WIDTH, DEFAULT_DESIGN_HEIGHT
    if isinstance(design, (tuple, list)) and len(design) >= 2:
        return int(design[0]), int(design[1])
    return DEFAULT_DESIGN_WIDTH, DEFAULT_DESIGN_HEIGHT


def _scale_blob_coords(cx, cy, rx, ry, w, h, ref_w, ref_h):
    if w == ref_w and h == ref_h:
        return int(cx), int(cy), int(rx), int(ry)
    sx = w / ref_w
    sy = h / ref_h
    return int(cx * sx), int(cy * sy), int(rx * sx), int(ry * sy)


def create_eval_env(t, width, height, ctx=None, index=None, **extra):
    """Create a safe evaluation environment for expression strings."""
    env = {
        "t": t,
        "width": width,
        "height": height,
        "pi": math.pi,
        "sin": math.sin,
        "cos": math.cos,
        "tan": math.tan,
        "sqrt": math.sqrt,
        "pow": pow,
        "abs": abs,
        "min": min,
        "max": max,
        "int": int,
        "float": float,
        "round": round,
        "random": py_random.random,
        "seed": py_random.seed,
        "radians": math.radians,
        "degrees": math.degrees,
        "exp": math.exp,
        "log": math.log,
        "ceil": math.ceil,
        "floor": math.floor,
    }
    if index is not None:
        env["index"] = index
    if ctx and "beat_times" in ctx:
        env["beat_intensity"] = lambda decay=0.35: _beat_intensity(t, ctx["beat_times"], decay)
    _inject_audio_env(env, t, ctx)
    _inject_palette_env(env, ctx)
    env.update(extra)
    return env


def _eval_param(value, env):
    """Evaluate a parameter value. Strings are treated as expressions."""
    if isinstance(value, str):
        return eval(value, {"__builtins__": SAFE_BUILTINS}, env)
    return value


def _sample_curve(t, curve, ctx):
    """Sample a per-hop-frame curve (e.g. energy) at time t; 0.0 if absent."""
    if curve is None or len(curve) == 0:
        return 0.0
    sr = ctx.get("sr", 44100)
    hop = ctx.get("hop", 512)
    idx = min(int(t * sr / hop), len(curve) - 1)
    return float(curve[idx])


def _drop_intensity(t, drop_times, decay):
    """1.0 at a detected drop, linearly easing to 0 over `decay` seconds."""
    if drop_times is None or len(drop_times) == 0 or decay <= 0:
        return 0.0
    best = 0.0
    for dt in drop_times:
        d = t - float(dt)
        if 0.0 <= d < decay:
            best = max(best, 1.0 - d / decay)
    return best


def _inject_audio_env(env, t, ctx):
    """Expose musical-sync signals to expressions; neutral (0.0) when absent."""
    if not ctx:
        env["downbeat_intensity"] = lambda decay=0.6: 0.0
        env["energy"] = lambda: 0.0
        env["drop_intensity"] = lambda: 0.0
        env["build_intensity"] = lambda: 0.0
        return
    dbt = ctx.get("downbeat_times")
    if dbt is not None and len(dbt):
        dd = ctx.get("downbeat_decay", 0.6)
        env["downbeat_intensity"] = lambda decay=dd: _beat_intensity(t, dbt, decay)
    else:
        env["downbeat_intensity"] = lambda decay=0.6: 0.0
    env["energy"] = lambda: _sample_curve(t, ctx.get("energy_curve"), ctx)
    env["build_intensity"] = lambda: _sample_curve(t, ctx.get("build_curve"), ctx)
    env["drop_intensity"] = lambda: _drop_intensity(
        t, ctx.get("drop_times"), ctx.get("drop_decay", 4.0)
    )


def _inject_palette_env(env, ctx):
    """Expose palette(i) and palette_n; default to white when no palette."""
    pal = ctx.get("palette") if ctx else None
    if pal:
        env["palette"] = lambda i=0: pal[int(i) % len(pal)]
        env["palette_n"] = len(pal)
    else:
        env["palette"] = lambda i=0: (255, 255, 255)
        env["palette_n"] = 1


def _resolve_color(value, env, default=(255, 255, 255)):
    """Resolve a color field: eval if it's an expression string, else coerce a tuple."""
    if value is None:
        return default
    if isinstance(value, str):
        c = _eval_param(value, env)
        return tuple(int(round(v)) for v in c)
    if isinstance(value, (tuple, list)):
        return tuple(int(v) for v in value)
    return default


def _beat_intensity(t, beat_times, decay):

    idx = bisect.bisect_left(beat_times, t)
    best = 0.0
    for i in (idx, idx - 1):
        if 0 <= i < len(beat_times):
            diff = t - beat_times[i]
            if 0 <= diff < decay:
                best = max(best, 1.0 - (diff / decay))
    return best


def _resolve_tuple(value, w, h):
    """Interpret a 2-element tuple as either relative (-1.0~1.0 float) or absolute pixels."""
    if not isinstance(value, (tuple, list)) or len(value) < 2:
        return value
    x, y = value[0], value[1]
    if isinstance(x, float) and -1.0 <= x <= 1.0:
        rx = int(x * w + (0.5 if x >= 0 else -0.5))
    else:
        rx = x
    if isinstance(y, float) and -1.0 <= y <= 1.0:
        ry = int(y * h + (0.5 if y >= 0 else -0.5))
    else:
        ry = y
    return (int(rx), int(ry))


BLOB_PAD = 50

# Gaussian truncation radius in units of the blob's scaled sigma. At 7 sigma the
# dropped tail — including the slower 0.3-decay halo — is < 1e-4 of peak, far
# below the uint8 quantization step, so the bounding-box render is effectively
# identical to evaluating exp() over the whole canvas.
_BLOB_SIGMA_CUTOFF = 7.0


def _make_blob_buffers(w, h, scale):
    sw, sh = w // scale, h // scale
    pad = BLOB_PAD
    psw, psh = sw + 2 * pad, sh + 2 * pad
    ys, xs = np.ogrid[:psh, :psw]
    return {
        "pad": pad,
        "sw": sw,
        "sh": sh,
        "psw": psw,
        "psh": psh,
        "xs": xs,
        "ys": ys,
        "acc_rgb": np.zeros((psh, psw, 3), dtype=np.float32),
        "acc_alpha": np.zeros((psh, psw), dtype=np.float32),
        "canvas": np.zeros((psh, psw, 4), dtype=np.float32),
    }


def get_blob_buffers(ctx, w, h, scale):
    """Return reusable scratch buffers for blob rendering, cached on ctx."""
    cache = ctx.setdefault("_blob_buffers", {})
    key = (w, h, scale)
    bufs = cache.get(key)
    if bufs is None:
        bufs = _make_blob_buffers(w, h, scale)
        cache[key] = bufs
    return bufs


_BLOB_INTERP = {
    "linear": cv2.INTER_LINEAR,
    "cubic": cv2.INTER_CUBIC,
    "lanczos": cv2.INTER_LANCZOS4,
}


def resolve_blob_style(ctx):
    """Resolve upscale interpolation + post-blur sigma from ctx globals.

    Defaults to bicubic upscaling (much smoother than the old bilinear at
    negligible cost) with no extra blur.
    """
    interp = _BLOB_INTERP.get(ctx.get("blob_interp", "cubic"), cv2.INTER_CUBIC)
    blur = float(ctx.get("blob_blur", 0.0) or 0.0)
    return interp, blur


def render_blob_layers(w, h, blobs, scale=8, bufs=None, *, interp=cv2.INTER_CUBIC, blur_sigma=0.0):
    if bufs is None:
        bufs = _make_blob_buffers(w, h, scale)
    pad = bufs["pad"]
    sw, sh, psw, psh = bufs["sw"], bufs["sh"], bufs["psw"], bufs["psh"]
    xs, ys = bufs["xs"], bufs["ys"]
    acc_rgb = bufs["acc_rgb"]
    acc_alpha = bufs["acc_alpha"]
    canvas = bufs["canvas"]
    acc_rgb.fill(0.0)
    acc_alpha.fill(0.0)
    for b in blobs:
        cx_s = b["cx"] / scale + pad
        cy_s = b["cy"] / scale + pad
        sx = max(b["rx"] / scale * 1.2, 1.0)
        sy = max(b["ry"] / scale * 1.2, 1.0)
        # Restrict the expensive exp() to the blob's bounding box; the Gaussian
        # tail beyond the cutoff is negligible.
        x0 = max(0, int(cx_s - _BLOB_SIGMA_CUTOFF * sx))
        x1 = min(psw, int(cx_s + _BLOB_SIGMA_CUTOFF * sx) + 1)
        y0 = max(0, int(cy_s - _BLOB_SIGMA_CUTOFF * sy))
        y1 = min(psh, int(cy_s + _BLOB_SIGMA_CUTOFF * sy) + 1)
        if x0 >= x1 or y0 >= y1:
            continue
        xw = xs[:, x0:x1]
        yw = ys[y0:y1, :]
        d2 = ((xw - cx_s) / sx) ** 2 + ((yw - cy_s) / sy) ** 2
        base = np.exp(-d2)
        halo = 0.25 * np.exp(-d2 * 0.3)
        alpha = b["alpha"] * (base + halo)
        cr, cg, cb = b["color"]
        acc_rgb[y0:y1, x0:x1, 0] += cr * alpha
        acc_rgb[y0:y1, x0:x1, 1] += cg * alpha
        acc_rgb[y0:y1, x0:x1, 2] += cb * alpha
        acc_alpha[y0:y1, x0:x1] += alpha
    mask = acc_alpha > 0
    safe_alpha = np.where(mask, acc_alpha, 1.0)
    for c in range(3):
        canvas[:, :, c] = np.where(mask, acc_rgb[:, :, c] / safe_alpha, 0)
    canvas[:, :, 3] = np.clip(acc_alpha, 0, 255)
    canvas_u8 = np.clip(canvas, 0, 255).astype(np.uint8)
    cropped = canvas_u8[pad : pad + sh, pad : pad + sw]
    upscaled = cv2.resize(cropped, (w, h), interpolation=interp)
    if blur_sigma > 0:
        upscaled = cv2.GaussianBlur(upscaled, (0, 0), blur_sigma)
    return upscaled.astype(np.uint16)


# ---------------------------------------------------------------------------
# Gamma-correct (linear-light) blending
# ---------------------------------------------------------------------------

_GAMMA = 2.2
_LIN_N = 4096
_GAMMA_LUTS = None


def gamma_luts():
    """Return (to_linear[256] float, from_linear[_LIN_N] float in 0..255).

    to_linear maps an sRGB 0..255 code to linear 0..1; from_linear maps a
    quantized linear 0..1 value back to an sRGB 0..255 float. Cached module-wide
    since gamma is constant.
    """
    global _GAMMA_LUTS
    if _GAMMA_LUTS is None:
        to_lin = ((np.arange(256, dtype=np.float32) / 255.0) ** _GAMMA).astype(np.float32)
        j = np.arange(_LIN_N, dtype=np.float32) / (_LIN_N - 1)
        from_lin = (255.0 * (j ** (1.0 / _GAMMA))).astype(np.float32)
        _GAMMA_LUTS = (to_lin, from_lin)
    return _GAMMA_LUTS


def _from_linear(ol):
    """Map linear [0,1] floats back to sRGB [0,255] floats via LUT."""
    _, from_lin = gamma_luts()
    idx = np.clip(ol * (_LIN_N - 1), 0, _LIN_N - 1).astype(np.intp)
    return from_lin[idx]


def composite_over_linear(base_u16, rgb_u16, alpha):
    """Alpha-`over` composite performed in linear light. Inputs are 0..255."""
    to_lin, _ = gamma_luts()
    ol = to_lin[base_u16] * (1.0 - alpha) + to_lin[rgb_u16] * alpha
    return _from_linear(ol)


def composite_add_linear(base_u16, rgb_u16, alpha, boost):
    """Additive composite performed in linear light (smooth bloom, no flat clip)."""
    to_lin, _ = gamma_luts()
    ol = to_lin[base_u16] + to_lin[rgb_u16] * (alpha * boost)
    np.clip(ol, 0.0, 1.0, out=ol)
    return _from_linear(ol)


# ---------------------------------------------------------------------------
# Post-processing grade stage (bloom / color grade / vignette / grain / dither)
# ---------------------------------------------------------------------------

_LUMA = np.array([0.299, 0.587, 0.114], dtype=np.float32)


def _apply_bloom(f, t, ctx, post):
    """HDR bloom: extract bright areas in linear light, multi-scale blur, add back."""
    to_lin, _ = gamma_luts()
    lin = to_lin[np.clip(f, 0, 255).astype(np.uint8)]
    h, w = f.shape[:2]
    thr = post["bloom_threshold"]
    sigma = post["bloom_sigma"]
    scales = [4, 8, 16][: max(1, int(post.get("bloom_scales", 2)))]
    if post.get("bloom_mono"):
        lum = lin @ _LUMA
        bright = np.maximum(lum - thr, 0.0)
        acc = np.zeros((h, w), np.float32)
        for ds in scales:
            small = cv2.resize(
                bright, (max(1, w // ds), max(1, h // ds)), interpolation=cv2.INTER_AREA
            )
            small = cv2.GaussianBlur(small, (0, 0), sigma)
            acc += cv2.resize(small, (w, h), interpolation=cv2.INTER_LINEAR)
        acc = acc[..., None]
    else:
        bright = np.maximum(lin - thr, 0.0)
        acc = np.zeros((h, w, 3), np.float32)
        for ds in scales:
            small = cv2.resize(
                bright, (max(1, w // ds), max(1, h // ds)), interpolation=cv2.INTER_AREA
            )
            small = cv2.GaussianBlur(small, (0, 0), sigma)
            acc += cv2.resize(small, (w, h), interpolation=cv2.INTER_LINEAR)
    intensity = post["bloom_intensity"]
    beat = post.get("bloom_beat", 0.0)
    if beat and ctx.get("bass_intensity"):
        intensity *= 1.0 + beat * float(ctx["bass_intensity"](t))
    return _from_linear(lin + acc * intensity)


def _vignette_mask(ctx, w, h, post):
    cache = ctx.setdefault("_vignette_mask", {})
    key = (w, h, post["vignette_strength"], post["vignette_power"])
    m = cache.get(key)
    if m is None:
        yy, xx = np.ogrid[:h, :w]
        cx, cy = w / 2.0, h / 2.0
        r = np.sqrt(((xx - cx) / cx) ** 2 + ((yy - cy) / cy) ** 2) / math.sqrt(2.0)
        m = (1.0 - post["vignette_strength"] * np.clip(r, 0, 1) ** post["vignette_power"]).astype(
            np.float32
        )[..., None]
        cache[key] = m
    return m


def _ca_maps(ctx, w, h, amount):
    cache = ctx.setdefault("_ca_maps", {})
    key = (w, h, amount)
    maps = cache.get(key)
    if maps is None:
        xx, yy = np.meshgrid(np.arange(w, dtype=np.float32), np.arange(h, dtype=np.float32))
        cx, cy = w / 2.0, h / 2.0
        dx, dy = xx - cx, yy - cy
        maps = (
            (cx + dx * (1 + amount)).astype(np.float32),
            (cy + dy * (1 + amount)).astype(np.float32),
            (cx + dx * (1 - amount)).astype(np.float32),
            (cy + dy * (1 - amount)).astype(np.float32),
        )
        cache[key] = maps
    return maps


def _apply_chromatic(f, ctx, post):
    h, w = f.shape[:2]
    mxr, myr, mxb, myb = _ca_maps(ctx, w, h, post["ca_amount"])
    out = f.copy()
    rb = cv2.BORDER_REFLECT_101
    out[:, :, 0] = cv2.remap(f[:, :, 0], mxr, myr, cv2.INTER_LINEAR, borderMode=rb)
    out[:, :, 2] = cv2.remap(f[:, :, 2], mxb, myb, cv2.INTER_LINEAR, borderMode=rb)
    return out


def _dof_mask(ctx, w, h, power):
    cache = ctx.setdefault("_dof_mask", {})
    key = (w, h, power)
    m = cache.get(key)
    if m is None:
        yy, xx = np.ogrid[:h, :w]
        cx, cy = w / 2.0, h / 2.0
        r = np.sqrt(((xx - cx) / cx) ** 2 + ((yy - cy) / cy) ** 2) / math.sqrt(2.0)
        m = (np.clip(r, 0, 1) ** power).astype(np.float32)[..., None]
        cache[key] = m
    return m


def _apply_dof(f, t, ctx, post):
    """Radial pseudo-DOF: sharp center, blurred edges (optionally beat-pulsed)."""
    blurred = cv2.GaussianBlur(f, (0, 0), post.get("dof_sigma", 7.0))
    m = _dof_mask(ctx, f.shape[1], f.shape[0], post.get("dof_power", 2.0))
    k = post.get("dof_strength", 0.35)
    beat = post.get("dof_beat", 0.0)
    if beat and ctx.get("bass_intensity"):
        k *= 1.0 + beat * float(ctx["bass_intensity"](t))
    wgt = np.clip(m * k, 0.0, 1.0)
    return f * (1.0 - wgt) + blurred * wgt


def _apply_grain(f, ctx, post):
    tile = post["grain_tile"]
    ts = tile.shape[0]
    fi = int(ctx.get("_frame_index", 0))
    rng = np.random.default_rng(fi * 9781 + 12345)
    oy, ox = int(rng.integers(0, ts)), int(rng.integers(0, ts))
    h, w = f.shape[:2]
    ys = (np.arange(h) + oy) % ts
    xs = (np.arange(w) + ox) % ts
    noise = tile[np.ix_(ys, xs)][..., None]
    amt = post["grain_amount"]
    if post.get("grain_luma", 1):
        lum = (f @ _LUMA)[..., None]
        return f + noise * (amt * (0.5 + 0.5 * (1.0 - lum / 255.0)))
    return f + noise * amt


def _bayer_tile(w, h, bayer):
    bs = bayer.shape[0]
    ys = np.arange(h) % bs
    xs = np.arange(w) % bs
    return bayer[np.ix_(ys, xs)][..., None]


def _post_process(arr_u16, t, ctx):
    """Apply the post-processing grade stage; returns a final uint8 frame."""
    post = ctx["post"]
    h, w = arr_u16.shape[:2]
    f = np.clip(arr_u16, 0, 255).astype(np.float32)

    if post.get("bloom"):
        f = _apply_bloom(f, t, ctx, post)
    if post.get("grade"):
        u = cv2.LUT(np.clip(f, 0, 255).astype(np.uint8), post["tone_lut"])
        f = u.astype(np.float32)
        sat = post.get("grade_saturation", 1.0)
        if sat != 1.0:
            gray = (f @ _LUMA)[..., None]
            f = gray + (f - gray) * sat
    if post.get("dof"):
        f = _apply_dof(f, t, ctx, post)
    if post.get("chromatic"):
        f = _apply_chromatic(f, ctx, post)
    if post.get("vignette"):
        m = _vignette_mask(ctx, w, h, post)
        beat = post.get("vignette_beat", 0.0)
        if beat and ctx.get("bass_intensity"):
            k = beat * float(ctx["bass_intensity"](t))
            f = f * (m + (1.0 - m) * k)
        else:
            f = f * m
    if post.get("grain"):
        f = _apply_grain(f, ctx, post)
    if post.get("dither"):
        f = f + (_bayer_tile(w, h, post["bayer"]) - 0.5) * post.get("dither_strength", 1.0)
        np.clip(f, 0, 255, out=f)
        return f.astype(np.uint8)
    np.clip(f, 0, 255, out=f)
    return (f + 0.5).astype(np.uint8)


def get_corners(h, w, ratio=0.25):
    cw = int(w * ratio)
    ch = int(h * ratio)
    return [
        (0, 0, cw, ch),
        (w - cw, 0, w, ch),
        (0, h - ch, cw, h),
        (w - cw, h - ch, w, h),
    ]


def shift_region_horizontal(region, shift):
    h, w = region.shape[:2]
    if shift == 0:
        return region.copy()
    result = np.zeros_like(region)
    if shift > 0:
        result[:, shift:] = region[:, :-shift]
    else:
        result[:, : w + shift] = region[:, -shift:]
    return result


def ease_out_cubic(x):
    return 1 - pow(1 - x, 3)


def ease_in_cubic(x):
    return x * x * x


def ease_in_out_cubic(x):
    if x < 0.5:
        return 4 * x * x * x
    return 1 - pow(-2 * x + 2, 3) / 2


def ease_out_quint(x):
    return 1 - pow(1 - x, 5)


def ease_out_expo(x):
    return 1.0 if x >= 1 else 1 - pow(2, -10 * x)


def ease_out_back(x):
    """Eased with a slight overshoot past the target (springy slide-in)."""
    c1 = 1.70158
    c3 = c1 + 1
    return 1 + c3 * pow(x - 1, 3) + c1 * pow(x - 1, 2)


EASINGS = {
    "linear": lambda x: x,
    "ease_in_cubic": ease_in_cubic,
    "ease_out_cubic": ease_out_cubic,
    "ease_in_out_cubic": ease_in_out_cubic,
    "ease_out_quint": ease_out_quint,
    "ease_out_expo": ease_out_expo,
    "ease_out_back": ease_out_back,
}


# ---------------------------------------------------------------------------
# Effect renderers
# ---------------------------------------------------------------------------


def _eval_effect_blob(bdef, t, ctx, index, *, compute_dist_ratio=False):
    """Evaluate a blob at design resolution, then scale coords to output size."""
    w, h = ctx["width"], ctx["height"]
    ref_w, ref_h = _design_size(ctx)
    env = create_eval_env(t, ref_w, ref_h, ctx, index=index)
    anchor = bdef.get("anchor", (0, 0))
    if isinstance(anchor, list):
        anchor = tuple(anchor)
    anchor = _resolve_tuple(anchor, ref_w, ref_h)
    color = _resolve_color(bdef.get("color"), env)
    env["anchor_x"] = anchor[0] if len(anchor) > 0 else 0
    env["anchor_y"] = anchor[1] if len(anchor) > 1 else 0
    cx = _eval_param(bdef.get("cx", anchor[0]), env)
    cy = _eval_param(bdef.get("cy", anchor[1]), env)
    if compute_dist_ratio:
        max_dist = math.sqrt((ref_w / 2) ** 2 + (ref_h / 2) ** 2)
        dx = cx - ref_w / 2
        dy = cy - ref_h / 2
        dist = math.sqrt(dx * dx + dy * dy)
        env["dist_ratio"] = min(dist / max_dist, 1.0) if max_dist > 0 else 0
    rx = _eval_param(bdef.get("rx", 100), env)
    ry = _eval_param(bdef.get("ry", 100), env)
    alpha = _eval_param(bdef.get("alpha", 255 if not compute_dist_ratio else 100), env)
    cx, cy, rx, ry = _scale_blob_coords(cx, cy, rx, ry, w, h, ref_w, ref_h)
    return {
        "cx": cx,
        "cy": cy,
        "rx": rx,
        "ry": ry,
        "color": color,
        "alpha": int(alpha),
    }


def _lookup_blobs_from_cache(params, t, ctx):
    blob_id = params.get("_blob_id")
    lookup = ctx.get("_blob_lookup")
    if blob_id is None or lookup is None or blob_id not in lookup:
        return None
    fi = ctx.get("_frame_index", int(round(t * ctx.get("fps", 30))))
    fi = min(max(fi, 0), len(lookup[blob_id]) - 1)
    return lookup[blob_id][fi]


def precompute_blob_lookup(params, n_frames, fps, ctx, *, compute_dist_ratio=False):
    """Precompute blob lists per frame for parallel rendering."""
    lookup: list[list] = []
    for fi in range(n_frames):
        t = fi / fps
        ctx["_frame_index"] = fi
        if compute_dist_ratio:
            lookup.append(_get_smoke_blobs(params, t, ctx, _use_cache=False))
        else:
            lookup.append(_get_light_overlay_blobs(params, t, ctx, _use_cache=False))
    return lookup


def _get_light_overlay_blobs(params, t, ctx, *, _use_cache=True):
    if _use_cache:
        cached = _lookup_blobs_from_cache(params, t, ctx)
        if cached is not None:
            return cached
    blobs_def = params.get("blob", [])
    if not isinstance(blobs_def, list):
        blobs_def = [blobs_def]
    return [_eval_effect_blob(bdef, t, ctx, i) for i, bdef in enumerate(blobs_def)]


def render_light_overlay(params, frame, t, ctx):
    blobs = _get_light_overlay_blobs(params, t, ctx)
    if blobs:
        w, h = ctx["width"], ctx["height"]
        scale = ctx.get("blob_scale", 8)
        interp, blur = resolve_blob_style(ctx)
        layer_arr = render_blob_layers(
            w,
            h,
            blobs,
            scale,
            get_blob_buffers(ctx, w, h, scale),
            interp=interp,
            blur_sigma=blur * scale,
        )
        alpha = layer_arr[:, :, 3:4] / 255.0
        rgb = layer_arr[:, :, :3]
        frame = (frame * (1 - alpha) + rgb * alpha).astype(np.uint16)
    return frame


def _spectrum_grid(ctx, w, h, n_bars, interp):
    """Cache the per-frame-invariant column/row index arrays for the spectrum.

    With ``interp`` the per-column bar lookup is a linear blend between the two
    nearest bars (smooth envelope); without it, nearest-bar (stepped).
    """
    cache = ctx.setdefault("_spectrum_grid", {})
    key = (w, h, n_bars, interp)
    grid = cache.get(key)
    if grid is None:
        bar_w = w / n_bars
        rows_col = np.arange(h, dtype=np.int32)[:, None]
        if interp:
            pos = (np.arange(w, dtype=np.float32) + 0.5) / bar_w - 0.5
            lo = np.floor(pos).astype(np.int32)
            frac = (pos - lo).astype(np.float32)
            grid = {
                "rows_col": rows_col,
                "lo": np.clip(lo, 0, n_bars - 1),
                "hi": np.clip(lo + 1, 0, n_bars - 1),
                "frac": frac,
            }
        else:
            cols = np.arange(w, dtype=np.int32)
            bar_idx = np.minimum((cols / bar_w).astype(np.int32), n_bars - 1)
            grid = {"rows_col": rows_col, "bar_idx": bar_idx}
        cache[key] = grid
    return grid


def render_spectrum(params, frame, t, ctx):
    h, w = frame.shape[:2]
    n_bars = params.get("bars", 96)
    max_h_ratio = params.get("max_height_ratio", 0.35)
    env = create_eval_env(t, w, h, ctx)
    color = _resolve_color(params.get("color"), env)
    alpha = float(_eval_param(params.get("alpha", 150), env))
    boost = float(_eval_param(params.get("boost", 1.2), env))
    interp = bool(params.get("spectrum_interp", 1))

    max_h = int(h * max_h_ratio)

    sr = ctx["sr"]
    hop = ctx["hop"]
    spectrum_norm = ctx.get("spectrum_norm")

    frame_idx = min(int(t * sr / hop), spectrum_norm.shape[0] - 1)
    norms = spectrum_norm[frame_idx]
    # Soft-knee (tanh) compression instead of a hard clip, so loud bars taper
    # smoothly toward max_h instead of slamming flat.
    heights = max_h * np.tanh(norms * boost)

    cr, cg, cb = color
    base_alpha = alpha / 255.0
    inv_alpha = 1.0 - base_alpha

    grid = _spectrum_grid(ctx, w, h, n_bars, interp)
    if interp:
        frac = grid["frac"]
        bar_heights = heights[grid["lo"]] * (1.0 - frac) + heights[grid["hi"]] * frac
    else:
        bar_heights = heights[grid["bar_idx"]]
    mask = grid["rows_col"] >= (h - bar_heights)[None, :]

    if ctx.get("linear_light"):
        to_lin, _ = gamma_luts()
        result = to_lin[frame]
        bar_color = to_lin[[cr, cg, cb]]
        for c in range(3):
            result[:, :, c] = np.where(
                mask, result[:, :, c] * inv_alpha + bar_color[c] * base_alpha, result[:, :, c]
            )
        return _from_linear(result).astype(np.uint16)

    result = frame.astype(np.float32)
    result[:, :, 0] = np.where(mask, result[:, :, 0] * inv_alpha + cr * base_alpha, result[:, :, 0])
    result[:, :, 1] = np.where(mask, result[:, :, 1] * inv_alpha + cg * base_alpha, result[:, :, 1])
    result[:, :, 2] = np.where(mask, result[:, :, 2] * inv_alpha + cb * base_alpha, result[:, :, 2])
    return np.clip(result, 0, 255).astype(np.uint16)


def _get_smoke_blobs(params, t, ctx, *, _use_cache=True):
    if _use_cache:
        cached = _lookup_blobs_from_cache(params, t, ctx)
        if cached is not None:
            return cached
    blobs_def = params.get("blob", [])
    if not isinstance(blobs_def, list):
        blobs_def = [blobs_def]
    return [
        _eval_effect_blob(bdef, t, ctx, i, compute_dist_ratio=True)
        for i, bdef in enumerate(blobs_def)
    ]


def render_smoke(params, frame, t, ctx):
    blobs = _get_smoke_blobs(params, t, ctx)
    if blobs:
        w, h = ctx["width"], ctx["height"]
        scale = ctx.get("blob_scale", 8)
        interp, blur = resolve_blob_style(ctx)
        layer_arr = render_blob_layers(
            w,
            h,
            blobs,
            scale,
            get_blob_buffers(ctx, w, h, scale),
            interp=interp,
            blur_sigma=blur * scale,
        )
        alpha = layer_arr[:, :, 3:4] / 255.0
        rgb = layer_arr[:, :, :3]
        frame = (frame * (1 - alpha) + rgb * alpha).astype(np.uint16)
    return frame


def _build_text_overlay_rgba(params, t, ctx):
    w, h = ctx["width"], ctx["height"]
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    font = ctx.get("font")
    color = _resolve_color(params.get("color"), create_eval_env(t, w, h, ctx))

    fade_out_start = params.get("fade_out_start", 2.0)
    fade_out_duration = params.get("fade_out_duration", 1.0)

    if t < fade_out_start:
        fade_out = 1.0
    else:
        fade_out = max(0.0, 1.0 - (t - fade_out_start) / fade_out_duration)

    lines_def = params.get("line", [])
    if not isinstance(lines_def, list):
        lines_def = [lines_def]

    for ldef in lines_def:
        text_str = ldef.get("text", "")
        start_time = ldef.get("start_time", 0.0)
        slide_dur = ldef.get("slide_duration", 0.9)
        fade_dur = ldef.get("fade_duration", 0.6)

        start_pos = ldef.get("start_pos", (0, 0))
        if isinstance(start_pos, list):
            start_pos = tuple(start_pos)
        start_pos = _resolve_tuple(start_pos, w, h)
        end_pos = ldef.get("end_pos", (0, 0))
        if isinstance(end_pos, list):
            end_pos = tuple(end_pos)
        end_pos = _resolve_tuple(end_pos, w, h)

        easing_name = ldef.get("easing", "ease_out_cubic")
        easing_fn = EASINGS.get(easing_name, lambda x: x)

        prog = min(max((t - start_time) / slide_dur, 0.0), 1.0)
        fade_prog = min(max((t - start_time) / fade_dur, 0.0), 1.0)

        x = int(start_pos[0] + (end_pos[0] - start_pos[0]) * easing_fn(prog))
        y = int(start_pos[1] + (end_pos[1] - start_pos[1]) * easing_fn(prog))
        # Clamp: overshoot easings (e.g. ease_out_back) can push the fade past 1.
        alpha = max(0, min(255, int(255 * easing_fn(fade_prog) * fade_out)))

        cr, cg, cb = color
        draw.text((x, y), text_str, font=font, fill=(cr, cg, cb, alpha))

    return np.array(overlay)


def precompute_text_overlay_lookup(params, n_frames, fps, ctx, opening_duration):
    """Precompute RGBA text overlays for the opening phase."""
    n_open = min(n_frames, int(math.ceil(opening_duration * fps)))
    lookup: dict[int, np.ndarray] = {}
    for fi in range(n_open):
        t = fi / fps
        lookup[fi] = _build_text_overlay_rgba(params, t, ctx)
    return lookup


def _get_text_overlay(params, t, ctx):
    fps = ctx.get("fps", 30)
    fi = ctx.get("_frame_index", int(round(t * fps)))
    text_id = params.get("_text_id")
    precomputed = ctx.get("_text_overlay_lookup")
    if text_id is not None and precomputed is not None and text_id in precomputed:
        overlay = precomputed[text_id].get(fi)
        if overlay is not None:
            return overlay
    cache_key = (id(params), fi)
    cache = ctx.setdefault("_text_overlay_cache", {})
    if cache_key not in cache:
        cache[cache_key] = _build_text_overlay_rgba(params, t, ctx)
    return cache[cache_key]


def _alpha_composite_overlay(frame, overlay_rgba):
    """Composite RGBA overlay over frame using PIL-equivalent integer math."""
    base_rgb = np.clip(frame, 0, 255).astype(np.uint8)
    base_img = Image.fromarray(base_rgb).convert("RGBA")
    result = Image.alpha_composite(base_img, Image.fromarray(overlay_rgba))
    return np.array(result.convert("RGB")).astype(np.uint16)


def render_text(params, frame, t, ctx):
    opening_dur = ctx.get("opening_duration", 3.0)
    if t >= opening_dur:
        return frame

    overlay = _get_text_overlay(params, t, ctx)
    return _alpha_composite_overlay(frame, overlay)


def _apply_wave_shifts(region, shifts, min_shift):
    """Apply per-row horizontal shifts to a corner region block."""
    out = region.copy()
    for i, shift in enumerate(shifts):
        if abs(shift) < min_shift:
            continue
        row = region[i]
        if shift > 0:
            out[i, shift:] = row[:-shift]
        elif shift < 0:
            out[i, :shift] = row[-shift:]
    return out


def render_glitch(params, frame, t, ctx):
    h, w = frame.shape[:2]
    prob = float(_eval_param(params.get("probability", 0.10), create_eval_env(t, w, h, ctx)))
    corner_ratio = params.get("corner_ratio", 0.22)
    max_waves = params.get("max_waves", 2)
    min_shift = params.get("min_shift", 2)

    np.random.seed(int(t * 1000) % 2**16)
    result = frame.copy()
    corners = get_corners(h, w, corner_ratio)

    if np.random.random() < prob:
        for x1, y1, x2, y2 in corners:
            ch = y2 - y1
            n_waves = 1 + int(np.random.random() * max_waves)
            for _ in range(n_waves):
                env = create_eval_env(t, w, h, ctx)
                env["random"] = np.random.random
                wave_h_expr = params.get("wave_height", "8 + random() * 12")
                wave_h = int(_eval_param(wave_h_expr, env))

                wave_y = y1 + int(np.random.random() * max(1, ch - wave_h))
                y_end = min(wave_y + wave_h, y2)
                if wave_y >= y_end:
                    continue

                base_shift_expr = params.get("base_shift", "(random() - 0.5) * 10")
                base_shift = int(_eval_param(base_shift_expr, env))

                wave_rows = np.arange(wave_y, y_end)
                progress = (wave_rows - wave_y) / wave_h
                shifts = (base_shift * np.sin(progress * math.pi)).astype(np.int32)
                region = result[wave_y:y_end, x1:x2]
                result[wave_y:y_end, x1:x2] = _apply_wave_shifts(region, shifts, min_shift)
    return result


def render_bass_shake(params, frame, t, ctx):
    fps = ctx.get("fps", 30)
    pre_sx = ctx.get("pre_sx")
    pre_sy = ctx.get("pre_sy")
    if pre_sx is None or pre_sy is None:
        return frame
    pre_zoom = ctx.get("pre_zoom")

    rgb_split = params.get("rgb_split", 5)
    direction = params.get("direction", "both")
    osc_freq = params.get("oscillation_freq", 14.0)

    fi = min(int(round(t * fps)), len(pre_sx) - 1)
    tx = float(pre_sx[fi])
    ty = float(pre_sy[fi])
    z = float(pre_zoom[fi]) if pre_zoom is not None else 1.0

    if direction == "horizontal":
        ty = 0.0
    elif direction == "vertical":
        tx = 0.0

    # Sub-pixel shift + zoom + per-channel chromatic split are combined into one
    # affine transform per channel (cv2.warpAffine), so motion is smooth instead
    # of the old integer-pixel stepping. Skip work when the motion is negligible.
    if abs(tx) < 0.05 and abs(ty) < 0.05 and abs(z - 1.0) < 1e-3:
        return frame

    h, w = frame.shape[:2]
    cx, cy = w / 2.0, h / 2.0
    horiz = direction in ("horizontal", "both")
    vert = direction in ("vertical", "both")

    def _affine(extra_x, extra_y):
        ox = (tx + extra_x) if horiz else 0.0
        oy = (ty + extra_y) if vert else 0.0
        return np.array(
            [[z, 0.0, ox + (1.0 - z) * cx], [0.0, z, oy + (1.0 - z) * cy]],
            dtype=np.float32,
        )

    if rgb_split > 0:
        phase = t * osc_freq
        offsets = (
            (math.sin(phase), math.cos(phase)),
            (math.sin(phase + 2.1), math.cos(phase + 2.1)),
            (math.sin(phase + 4.2), math.cos(phase + 4.2)),
        )
        result = np.empty_like(frame)
        for c, (ox_raw, oy_raw) in enumerate(offsets):
            m = _affine(rgb_split * ox_raw, rgb_split * oy_raw)
            result[:, :, c] = cv2.warpAffine(
                frame[:, :, c],
                m,
                (w, h),
                flags=cv2.INTER_LINEAR,
                borderMode=cv2.BORDER_REPLICATE,
            )
        return result

    return cv2.warpAffine(
        frame,
        _affine(0.0, 0.0),
        (w, h),
        flags=cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_REPLICATE,
    )


def _pick_sparkle_pos(w, h, edge_bias, central_exclusion):
    """Pick a sparkle position respecting edge_bias and central_exclusion."""
    margin = min(w, h) // 8
    max_attempts = 50
    for _ in range(max_attempts):
        if np.random.random() < edge_bias:
            edge = np.random.randint(0, 4)
            if edge == 0:
                x = np.random.randint(0, margin)
                y = np.random.randint(0, h)
            elif edge == 1:
                x = np.random.randint(w - margin, w)
                y = np.random.randint(0, h)
            elif edge == 2:
                x = np.random.randint(0, w)
                y = np.random.randint(0, margin)
            else:
                x = np.random.randint(0, w)
                y = np.random.randint(h - margin, h)
        else:
            x = np.random.randint(0, w)
            y = np.random.randint(0, h)

        if central_exclusion > 0:
            dx = abs(x - w / 2) / (w / 2)
            dy = abs(y - h / 2) / (h / 2)
            if dx < central_exclusion and dy < central_exclusion:
                continue
        return x, y
    edge = np.random.randint(0, 4)
    if edge == 0:
        return np.random.randint(0, margin), np.random.randint(0, h)
    if edge == 1:
        return np.random.randint(w - margin, w), np.random.randint(0, h)
    if edge == 2:
        return np.random.randint(0, w), np.random.randint(0, margin)
    return np.random.randint(0, w), np.random.randint(h - margin, h)


def _sparkle_intensity(params, t, ctx):
    intensity_scale = params.get("intensity_scale", 1.5)
    bass_fn = ctx.get("bass_intensity")
    if bass_fn:
        intensity = bass_fn(t)
    else:
        sr = ctx.get("sr", 44100)
        hop = ctx.get("hop", 512)
        stft = ctx.get("stft")
        global_max_mean = ctx.get("global_max_mean", 1.0)
        if stft is not None and global_max_mean > 0:
            frame_idx = min(int(t * sr / hop), stft.shape[1] - 1)
            freqs = stft[:, frame_idx]
            intensity = float(np.mean(freqs)) / global_max_mean
        else:
            intensity = 0.0
    return intensity * intensity_scale


def _sparkle_blobs_from_state(params, t, state):
    decay = params.get("decay", 0.15)
    fade_mode = params.get("fade_mode", "exponential")
    alpha_cutoff = params.get("alpha_cutoff", 0.0)
    brightness_boost = params.get("brightness_boost", 2.5)
    fade_sharpness = params.get("fade_sharpness", 3.0)

    blobs = []
    for s in state:
        age = t - s["birth_t"]
        if age < 0:
            continue
        life_ratio = age / decay if decay > 0 else 1.0
        if fade_mode == "linear":
            fade = max(0.0, 1.0 - life_ratio)
        else:
            fade = math.exp(-fade_sharpness * life_ratio)
        alpha = s["max_alpha"] * fade
        if alpha <= alpha_cutoff:
            continue
        blobs.append(
            {
                "cx": s["cx"],
                "cy": s["cy"],
                "rx": s["rx"],
                "ry": s["ry"],
                "color": s["color"],
                "alpha": int(alpha),
            }
        )
    return blobs, brightness_boost


def _advance_sparkle_state(params, t, fps, ctx, state):
    w, h = ctx["width"], ctx["height"]
    env = create_eval_env(t, w, h, ctx)
    n_spots = int(_eval_param(params.get("spots", 20), env))
    base_radius = params.get("base_radius", 30)
    radius_var = params.get("radius_var", 15)
    base_alpha = params.get("base_alpha", 150)
    color = _resolve_color(params.get("color"), env)
    edge_bias = params.get("edge_bias", 0.7)
    pulse_freq = params.get("pulse_freq", 8.0)
    decay = params.get("decay", 0.15)
    threshold = params.get("threshold", 0.0)

    intensity = _sparkle_intensity(params, t, ctx)
    state[:] = [s for s in state if (t - s["birth_t"]) < decay]

    current_alive = len(state)
    available = max(0, n_spots - current_alive)
    # Below threshold, the passage is too quiet to spawn new sparkles.
    desired = int(n_spots * min(intensity, 1.0)) if intensity >= threshold else 0
    new_count = min(available, desired)
    if new_count > 0:
        np.random.seed(int(t * fps * 1000) % 2**16)
        for _ in range(new_count):
            x, y = _pick_sparkle_pos(w, h, edge_bias, params.get("central_exclusion", 0.35))
            r = base_radius + np.random.random() * radius_var
            r = r * (0.5 + 0.5 * intensity)
            max_alpha = base_alpha * intensity
            if pulse_freq > 0:
                max_alpha *= 0.5 + 0.5 * abs(
                    math.sin(t * pulse_freq * 2 * math.pi + np.random.random() * math.pi)
                )
            state.append(
                {
                    "birth_t": t,
                    "cx": int(x),
                    "cy": int(y),
                    "rx": int(r),
                    "ry": int(r),
                    "color": color,
                    "max_alpha": float(min(max_alpha, 255)),
                }
            )


def precompute_sparkle_lookup(params, n_frames, fps, ctx):
    """Precompute sparkle blobs per frame for parallel rendering."""
    state: list[dict] = []
    lookup: list[tuple[list, float]] = []
    for fi in range(n_frames):
        t = fi / fps
        _advance_sparkle_state(params, t, fps, ctx, state)
        lookup.append(_sparkle_blobs_from_state(params, t, state))
    return lookup


def _get_sparkle_blobs(params, t, ctx):
    sparkle_id = params.get("_sparkle_id")
    lookup = ctx.get("_sparkle_lookup")
    if sparkle_id is not None and lookup is not None and sparkle_id in lookup:
        fi = ctx.get("_frame_index", int(round(t * ctx.get("fps", 30))))
        fi = min(max(fi, 0), len(lookup[sparkle_id]) - 1)
        return lookup[sparkle_id][fi]

    fps = ctx.get("fps", 30)
    state_key = "_sparkle_state"
    if state_key not in ctx:
        ctx[state_key] = []
    state = ctx[state_key]
    _advance_sparkle_state(params, t, fps, ctx, state)
    ctx[state_key] = state
    return _sparkle_blobs_from_state(params, t, state)


def render_sparkle(params, frame, t, ctx):
    blobs, brightness_boost = _get_sparkle_blobs(params, t, ctx)
    if blobs:
        w, h = ctx["width"], ctx["height"]
        scale = ctx.get("blob_scale", 8)
        interp, blur = resolve_blob_style(ctx)
        layer_arr = render_blob_layers(
            w,
            h,
            blobs,
            scale,
            get_blob_buffers(ctx, w, h, scale),
            interp=interp,
            blur_sigma=blur * scale,
        )
        layer_alpha = layer_arr[:, :, 3:4].astype(np.float32) / 255.0
        layer_rgb = layer_arr[:, :, :3].astype(np.float32)
        frame = np.clip(
            frame.astype(np.float32) + layer_rgb * layer_alpha * brightness_boost, 0, 255
        ).astype(np.uint16)
    return frame


RENDERERS = {
    "light_overlay": render_light_overlay,
    "spectrum": render_spectrum,
    "smoke": render_smoke,
    "text": render_text,
    "glitch": render_glitch,
    "bass_shake": render_bass_shake,
    "sparkle": render_sparkle,
}
