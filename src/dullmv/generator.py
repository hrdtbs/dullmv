"""Generate video from DSL effect description."""

from __future__ import annotations

import bisect
import math
import os
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import librosa
import numpy as np
from moviepy import AudioFileClip
from moviepy.video.io.ffmpeg_writer import FFMPEG_VideoWriter
from PIL import Image, ImageFont

from dullmv.engine import (
    RENDERERS,
    _get_light_overlay_blobs,
    _get_smoke_blobs,
    _get_sparkle_blobs,
    _post_process,
    composite_add_linear,
    composite_over_linear,
    get_blob_buffers,
    precompute_blob_lookup,
    precompute_sparkle_lookup,
    precompute_text_overlay_lookup,
    render_blob_layers,
    resolve_blob_style,
)
from dullmv.parser import parse_file


@dataclass
class ProfileStats:
    """Timing breakdown for frame generation and encoding.

    Rendering and encoding are overlapped (frames stream straight into the
    encoder), so they can no longer be measured as disjoint phases; we report
    the combined wall-clock total plus cumulative per-effect time.
    """

    total_seconds: float = 0.0
    effect_seconds: dict[str, float] = field(default_factory=dict)
    n_frames: int = 0
    workers: int = 1

    def print_summary(self) -> None:
        print("--- Profile ---")
        print(f"Frames: {self.n_frames} (workers={self.workers})")
        print(f"Total (render+encode overlapped): {self.total_seconds:.2f}s")
        if self.effect_seconds:
            print("Effect time (cumulative across frames):")
            for name, secs in sorted(self.effect_seconds.items(), key=lambda x: -x[1]):
                print(f"  {name}: {secs:.2f}s")


_WORKER_CTX: dict | None = None
_WORKER_EFFECTS: list | None = None
_WORKER_PROFILE: bool = False


def _to_tuple(val, default=(1920, 1080)):
    if isinstance(val, (tuple, list)):
        return tuple(int(v) for v in val)
    if isinstance(val, str):
        parts = val.split()
        return tuple(int(v) for v in parts)
    return default


def _to_float(val, default=0.0):
    if isinstance(val, (int, float)):
        return float(val)
    try:
        return float(val)
    except (ValueError, TypeError):
        return default


def _to_int(val, default: int) -> int:
    if isinstance(val, int):
        return val
    try:
        return int(val)
    except (ValueError, TypeError):
        return default


def find_project_root(start: Path) -> Path:
    """Walk up from start until pyproject.toml is found; fallback to cwd."""
    current = start.resolve()
    for candidate in [current, *current.parents]:
        if (candidate / "pyproject.toml").is_file():
            return candidate
    return Path.cwd().resolve()


def default_output_path(dsl_path: Path) -> Path:
    project_root = find_project_root(dsl_path.parent)
    outputs_dir = project_root / "outputs"
    outputs_dir.mkdir(parents=True, exist_ok=True)
    return outputs_dir / f"{dsl_path.stem}.mp4"


def resolve_media_path(path: Path | str, base_dir: Path) -> Path:
    """Resolve a media path relative to base_dir unless already absolute."""
    resolved = Path(path)
    if not resolved.is_absolute():
        resolved = base_dir / resolved
    return resolved.resolve()


def _load_font(font_path: str, font_size: int):
    try:
        return ImageFont.truetype(font_path, font_size)
    except Exception:
        return ImageFont.load_default()


def _extract_palette(img_np: np.ndarray, k: int = 6, seed: int = 0) -> list[tuple[int, int, int]]:
    """Extract k dominant RGB colors from the base image via k-means.

    Deterministic (fixed RNG seed). Returns colors ordered most-dominant first.
    """
    small = cv2.resize(img_np, (160, 90), interpolation=cv2.INTER_AREA)
    samples = small.reshape(-1, 3).astype(np.float32)
    k = max(1, min(int(k), samples.shape[0]))
    criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 20, 1.0)
    cv2.setRNGSeed(seed)
    _, labels, centers = cv2.kmeans(samples, k, None, criteria, 3, cv2.KMEANS_PP_CENTERS)
    centers = np.clip(centers, 0, 255).astype(np.int32)
    counts = np.bincount(labels.flatten(), minlength=k)
    order = np.argsort(-counts)
    return [tuple(int(c) for c in centers[i]) for i in order]


def _bayer_matrix(n: int) -> np.ndarray:
    """Recursive Bayer ordered-dither matrix of size n×n, values in (0,1)."""
    m = np.array([[0]], dtype=np.float64)
    size = 1
    while size < n:
        m = np.block([[4 * m, 4 * m + 2], [4 * m + 3, 4 * m + 1]])
        size *= 2
    return ((m + 0.5) / (n * n)).astype(np.float32)


def _build_tone_lut(contrast: float, gain: float, gamma: float, lift: float) -> np.ndarray:
    """256-entry uint8 tone curve: lift/gain, gamma, then a soft S-curve contrast."""
    x = np.arange(256, dtype=np.float32) / 255.0
    x = lift + x * (gain - lift)
    x = np.clip(x, 0.0, 1.0) ** gamma
    if contrast:
        s = x * x * (3.0 - 2.0 * x)  # smoothstep
        x = x * (1.0 - contrast) + s * contrast
    return np.clip(x * 255.0, 0, 255).astype(np.uint8)


def _build_post_config(g: dict) -> dict | None:
    """Build the post-FX config dict from DSL globals, or None when disabled."""
    if not _to_int(g.get("post_fx"), 0):
        return None

    def gi(k, d):
        return _to_int(g.get(k), d)

    def gf(k, d):
        return _to_float(g.get(k), d)

    return {
        "bloom": gi("bloom", 1),
        "bloom_threshold": gf("bloom_threshold", 0.65),
        "bloom_intensity": gf("bloom_intensity", 0.55),
        "bloom_beat": gf("bloom_beat", 0.6),
        "bloom_sigma": gf("bloom_sigma", 6.0),
        "bloom_scales": gi("bloom_scales", 2),
        "bloom_mono": gi("bloom_mono", 0),
        "grade": gi("grade", 1),
        "grade_saturation": gf("grade_saturation", 1.18),
        "vignette": gi("vignette", 1),
        "vignette_strength": gf("vignette_strength", 0.32),
        "vignette_power": gf("vignette_power", 2.4),
        "vignette_beat": gf("vignette_beat", 0.05),
        "grain": gi("grain", 1),
        "grain_amount": gf("grain_amount", 4.0),
        "grain_luma": gi("grain_luma", 1),
        "chromatic": gi("chromatic", 0),
        "ca_amount": gf("ca_amount", 0.0025),
        "dof": gi("dof", 0),
        "dof_strength": gf("dof_strength", 0.35),
        "dof_sigma": gf("dof_sigma", 7.0),
        "dof_beat": gf("dof_beat", 0.15),
        "dof_power": gf("dof_power", 2.0),
        "dither": gi("dither", 1),
        "dither_strength": gf("dither_strength", 1.0),
        "tone_lut": _build_tone_lut(
            gf("grade_contrast", 0.18),
            gf("grade_gain", 1.02),
            gf("grade_gamma", 0.98),
            gf("grade_lift", 0.0),
        ),
        "bayer": _bayer_matrix(8),
        "grain_tile": np.random.default_rng(12345).standard_normal((256, 256)).astype(np.float32),
    }


def _compute_musical_sync(
    stft: np.ndarray,
    sr: int,
    hop: int,
    beat_times: np.ndarray,
    *,
    build_window: float = 4.0,
) -> dict:
    """Precompute EDM-oriented musical signals from the (already computed) STFT.

    Returns small per-hop arrays / event lists (all picklable, ~bass_curve size):
      energy_curve   - normalized RMS loudness, 0..1 per hop frame
      downbeat_times - bar starts via a 4/4 heuristic (phase by max beat energy)
      drop_times     - detected drops, snapped to the nearest downbeat
      build_curve    - 0->1 riser over build_window seconds before each drop
    """
    n = stft.shape[1]
    rms = librosa.feature.rms(S=stft, hop_length=hop)[0]
    if rms.shape[0] != n:
        rms = np.resize(rms, n)
    p99 = float(np.percentile(rms, 99)) if n else 1.0
    energy = np.clip(rms / (p99 + 1e-9), 0.0, 1.0).astype(np.float32)

    beat_times = np.asarray(beat_times, dtype=np.float64)
    if len(beat_times) >= 4 and n:
        bidx = np.clip((beat_times * sr / hop).astype(int), 0, n - 1)
        be = energy[bidx]
        phase = int(np.argmax([be[p::4].sum() for p in range(4)]))
        downbeat_times = beat_times[phase::4].astype(np.float32)
    else:
        downbeat_times = beat_times.astype(np.float32)

    # Drop = sustained energy jump from an earlier window into a loud window.
    win = max(1, int(round(sr / hop)))  # ~1 second
    e_smooth = np.convolve(energy, np.ones(win) / win, mode="same")
    pre = np.empty_like(e_smooth)
    if n > 2 * win:
        pre[: 2 * win] = 0.0
        pre[2 * win :] = e_smooth[: n - 2 * win]
    else:
        pre[:] = 0.0
    cand = np.where((e_smooth - pre > 0.22) & (e_smooth > 0.55))[0]
    refractory = int(round(sr / hop * 4.0))
    drop_frames: list[int] = []
    last = -refractory * 2
    for i in cand:
        if i - last > refractory:
            drop_frames.append(int(i) - win)  # back up to the jump onset
            last = i
    drop_times = np.array([max(0, f) for f in drop_frames], dtype=np.float32) * hop / sr
    if len(downbeat_times) and len(drop_times):
        snapped = [
            float(downbeat_times[np.argmin(np.abs(downbeat_times - dt))]) for dt in drop_times
        ]
        drop_times = np.unique(np.array(snapped, dtype=np.float32))

    build = np.zeros(n, dtype=np.float32)
    bw = max(1, int(round(sr / hop * build_window)))
    for dt in drop_times:
        di = int(dt * sr / hop)
        s = max(0, di - bw)
        if di > s:
            build[s:di] = np.linspace(0.0, 1.0, di - s, dtype=np.float32)

    return {
        "energy_curve": energy,
        "downbeat_times": downbeat_times,
        "drop_times": drop_times,
        "build_curve": build,
    }


def _apply_auto_palette(effects: list, palette: list) -> None:
    """Reassign literal effect colors from the image palette (cyclically).

    Leaves expression-string colors (e.g. "palette(0)") untouched so explicit
    choices win. Mutates the effect dicts in place before precompute.
    """
    if not palette:
        return
    i = 0
    for eff in effects:
        blobs = eff.get("blob")
        items = blobs if isinstance(blobs, list) else ([blobs] if isinstance(blobs, dict) else [])
        for b in items:
            if isinstance(b.get("color"), (tuple, list)):
                b["color"] = palette[i % len(palette)]
                i += 1
        if eff.get("_name") in ("spectrum", "sparkle", "text") and isinstance(
            eff.get("color"), (tuple, list)
        ):
            eff["color"] = palette[i % len(palette)]
            i += 1


def _smooth_spectrum(spectrum_norm: np.ndarray, smoothing: float) -> np.ndarray:
    """Temporally smooth the per-frame spectrum to remove flicker.

    Asymmetric: instant attack (bars jump up immediately on transients) but an
    eased release (they fall back smoothly). ``smoothing`` is the release factor
    in [0, 1); 0 disables it.
    """
    if smoothing <= 0 or spectrum_norm.shape[0] < 2:
        return spectrum_norm
    s = min(float(smoothing), 0.99)
    out = spectrum_norm.copy()
    for i in range(1, out.shape[0]):
        decayed = (1.0 - s) * spectrum_norm[i] + s * out[i - 1]
        out[i] = np.maximum(spectrum_norm[i], decayed)
    return out


def _make_bass_intensity(bass_curve: list[float], sr: int, hop: int):
    def bass_intensity(t):
        idx = min(int(t * sr / hop), len(bass_curve) - 1)
        return float(bass_curve[idx])

    return bass_intensity


def _serialize_ctx(ctx: dict) -> dict:
    """Return a pickle-safe copy of the render context."""
    skip = {
        "font",
        "bass_intensity",
        "_sparkle_state",
        "_text_overlay_cache",
        "_frame_buffer",
        "_float_buffer",
        "_blob_buffers",
        "_spectrum_grid",
        "_vignette_mask",
        "_ca_maps",
        "_dof_mask",
        # Workers don't need the raw STFT: spectrum uses the precomputed
        # spectrum_norm and sparkle uses its precomputed lookup. Shipping it to
        # every worker wastes tens of MB each (it's the largest ctx array).
        "stft",
    }
    serialized = {k: v for k, v in ctx.items() if k not in skip}
    serialized["font_path"] = ctx.get("font_path")
    serialized["font_size"] = ctx.get("font_size")
    return serialized


def _deserialize_ctx(serialized: dict) -> dict:
    ctx = dict(serialized)
    ctx["font"] = _load_font(ctx["font_path"], ctx["font_size"])
    ctx["bass_intensity"] = _make_bass_intensity(ctx["bass_curve"], ctx["sr"], ctx["hop"])
    return ctx


def _init_worker(serialized_ctx: dict, effects: list, profile: bool) -> None:
    global _WORKER_CTX, _WORKER_EFFECTS, _WORKER_PROFILE
    _WORKER_CTX = _deserialize_ctx(serialized_ctx)
    _WORKER_EFFECTS = effects
    _WORKER_PROFILE = profile
    h, w = _WORKER_CTX["height"], _WORKER_CTX["width"]
    _WORKER_CTX["_frame_buffer"] = np.empty((h, w, 3), dtype=np.uint16)
    _WORKER_CTX["_float_buffer"] = np.empty((h, w, 3), dtype=np.float32)


def _render_frame_worker(fi: int) -> tuple[int, np.ndarray, dict[str, float] | None]:
    assert _WORKER_CTX is not None and _WORKER_EFFECTS is not None
    timings = {} if _WORKER_PROFILE else None
    frame = render_frame(
        fi, _WORKER_EFFECTS, _WORKER_CTX, profile_timings=timings, reuse_buffers=True
    )
    return fi, frame, timings


def _pool_chunksize(n_frames: int, workers: int) -> int:
    # Cap the chunk so the number of in-flight (rendered-but-not-yet-encoded)
    # frames stays bounded while streaming into the encoder.
    return max(1, min(32, n_frames // max(workers * 8, 1)))


def render_frame(
    fi: int,
    effects: list,
    ctx: dict,
    *,
    profile_timings: dict[str, float] | None = None,
    reuse_buffers: bool = False,
) -> np.ndarray:
    """Render a single frame by index."""
    fps = ctx["fps"]
    t = fi / fps
    ctx["_frame_index"] = fi
    w, h = ctx["width"], ctx["height"]
    scale = ctx.get("blob_scale", 8)

    base = ctx["img_np"]
    cam_zoom = ctx.get("cam_zoom")
    if ctx.get("camera") and cam_zoom is not None:
        ci = min(fi, len(cam_zoom) - 1)
        z = float(cam_zoom[ci])
        tx = float(ctx["cam_tx"][ci])
        ty = float(ctx["cam_ty"][ci])
        cx, cy = w / 2.0, h / 2.0
        m = np.array([[z, 0.0, tx + (1.0 - z) * cx], [0.0, z, ty + (1.0 - z) * cy]], np.float32)
        base = cv2.warpAffine(
            base, m, (w, h), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT_101
        )

    if reuse_buffers and "_frame_buffer" in ctx:
        arr = ctx["_frame_buffer"]
        np.copyto(arr, base)
    else:
        arr = np.array(base, dtype=np.uint16, copy=True)

    if reuse_buffers:
        if "_float_buffer" not in ctx:
            ctx["_float_buffer"] = np.empty((h, w, 3), dtype=np.float32)
        arr_f = ctx["_float_buffer"]
    else:
        arr_f = None

    deferred_alpha: list = []
    deferred_sparkle = None
    deferred_sparkle_boost = 2.5

    blob_bufs = get_blob_buffers(ctx, w, h, scale)
    blob_interp, blob_blur = resolve_blob_style(ctx)
    blob_blur_sigma = blob_blur * scale
    linear_light = bool(ctx.get("linear_light"))

    def _flush_blobs():
        nonlocal arr, deferred_alpha, deferred_sparkle
        if deferred_alpha:
            layer_arr = render_blob_layers(
                w,
                h,
                deferred_alpha,
                scale,
                blob_bufs,
                interp=blob_interp,
                blur_sigma=blob_blur_sigma,
            )
            alpha = layer_arr[:, :, 3:4].astype(np.float32) / 255.0
            if linear_light:
                arr[:] = composite_over_linear(arr, layer_arr[:, :, :3], alpha).astype(np.uint16)
            else:
                rgb = layer_arr[:, :, :3].astype(np.float32)
                if arr_f is None:
                    blended = arr.astype(np.float32)
                else:
                    blended = arr_f
                    blended[:] = arr
                blended[:] = blended * (1.0 - alpha) + rgb * alpha
                np.clip(blended, 0, 255, out=blended)
                arr[:] = blended.astype(np.uint16)
            deferred_alpha.clear()
        if deferred_sparkle is not None:
            layer_arr = render_blob_layers(
                w,
                h,
                deferred_sparkle,
                scale,
                blob_bufs,
                interp=blob_interp,
                blur_sigma=blob_blur_sigma,
            )
            layer_alpha = layer_arr[:, :, 3:4].astype(np.float32) / 255.0
            if linear_light:
                arr[:] = composite_add_linear(
                    arr, layer_arr[:, :, :3], layer_alpha, deferred_sparkle_boost
                ).astype(np.uint16)
            else:
                layer_rgb = layer_arr[:, :, :3].astype(np.float32)
                if arr_f is None:
                    blended = arr.astype(np.float32)
                else:
                    blended = arr_f
                    blended[:] = arr
                blended[:] = blended + layer_rgb * layer_alpha * deferred_sparkle_boost
                np.clip(blended, 0, 255, out=blended)
                arr[:] = blended.astype(np.uint16)
            deferred_sparkle = None

    for effect in effects:
        name = effect["_name"]
        if name == "light_overlay":
            deferred_alpha.extend(_get_light_overlay_blobs(effect, t, ctx))
        elif name == "smoke":
            deferred_alpha.extend(_get_smoke_blobs(effect, t, ctx))
        elif name == "sparkle":
            blobs, boost = _get_sparkle_blobs(effect, t, ctx)
            if blobs:
                deferred_sparkle = blobs
                deferred_sparkle_boost = boost
        else:
            _flush_blobs()
            renderer = RENDERERS.get(name)
            if renderer:
                if profile_timings is not None:
                    start = time.perf_counter()
                    arr = renderer(effect, arr, t, ctx)
                    profile_timings[name] = profile_timings.get(name, 0.0) + (
                        time.perf_counter() - start
                    )
                else:
                    arr = renderer(effect, arr, t, ctx)

    _flush_blobs()
    if ctx.get("post"):
        return _post_process(arr, t, ctx)
    return np.clip(arr, 0, 255).astype(np.uint8)


def _iter_frames_parallel(
    n_frames: int,
    effects: list,
    ctx: dict,
    workers: int,
    profile: bool,
    stats: ProfileStats,
):
    """Yield rendered frames in index order, streaming from the worker pool.

    ProcessPoolExecutor.map yields results in submission order, so frames
    arrive as 0..n_frames-1 regardless of which worker produced them — the
    same ordering the previous list-based implementation guaranteed.
    """
    serialized = _serialize_ctx(ctx)
    chunksize = _pool_chunksize(n_frames, workers)
    produced = 0
    with ProcessPoolExecutor(
        max_workers=workers,
        initializer=_init_worker,
        initargs=(serialized, effects, profile),
    ) as pool:
        for _fi, frame, timings in pool.map(
            _render_frame_worker, range(n_frames), chunksize=chunksize
        ):
            if timings:
                for name, secs in timings.items():
                    stats.effect_seconds[name] = stats.effect_seconds.get(name, 0.0) + secs
            produced += 1
            yield frame
    if produced != n_frames:
        missing = n_frames - produced
        raise RuntimeError(f"Parallel frame rendering incomplete: {missing} missing frame(s)")


def _iter_frames_sequential(
    n_frames: int,
    effects: list,
    ctx: dict,
    profile: bool,
    stats: ProfileStats,
):
    """Yield rendered frames in index order (single process)."""
    h, w = ctx["height"], ctx["width"]
    ctx["_frame_buffer"] = np.empty((h, w, 3), dtype=np.uint16)
    ctx["_float_buffer"] = np.empty((h, w, 3), dtype=np.float32)
    for fi in range(n_frames):
        timings = {} if profile else None
        frame = render_frame(fi, effects, ctx, profile_timings=timings, reuse_buffers=True)
        if timings:
            for name, secs in timings.items():
                stats.effect_seconds[name] = stats.effect_seconds.get(name, 0.0) + secs
        yield frame


def _prepare_audio_temp(audio_clip) -> Path:
    """Write the audio track to a temp .m4a (AAC) and return its path.

    Must run before opening the video writer, which needs the audio file at
    construction time.
    """
    fd, temp_audio = tempfile.mkstemp(suffix=".m4a")
    os.close(fd)
    temp_audio_path = Path(temp_audio)
    audio_clip.write_audiofile(str(temp_audio_path), codec="aac", logger=None)
    return temp_audio_path


def _open_video_writer(
    out_path: Path,
    *,
    fps: int,
    size: tuple[int, int],
    preset: str,
    threads: int,
    audio_path: Path,
) -> FFMPEG_VideoWriter:
    """Open a streaming MP4/H.264 writer muxing the pre-encoded audio track."""
    return FFMPEG_VideoWriter(
        str(out_path),
        size=size,
        fps=fps,
        codec="libx264",
        audiofile=str(audio_path),
        audio_codec="copy",
        preset=preset,
        threads=threads,
    )


def _write_one_frame(writer: FFMPEG_VideoWriter, frame: np.ndarray) -> None:
    if frame.dtype != np.uint8:
        frame = np.clip(frame, 0, 255).astype(np.uint8)
    writer.write_frame(np.ascontiguousarray(frame))


def _precompute_effect_lookups(
    effects: list,
    n_frames: int,
    fps: int,
    ctx: dict,
    opening_duration: float,
) -> None:
    ctx.setdefault("_blob_lookup", {})
    ctx.setdefault("_sparkle_lookup", {})
    ctx.setdefault("_text_overlay_lookup", {})

    for idx, effect in enumerate(effects):
        name = effect.get("_name")
        if name == "sparkle":
            sparkle_id = f"sparkle_{idx}"
            effect["_sparkle_id"] = sparkle_id
            print(f"Precomputing sparkle lookup ({n_frames} frames)...")
            ctx["_sparkle_lookup"][sparkle_id] = precompute_sparkle_lookup(
                effect, n_frames, fps, ctx
            )
        elif name in ("light_overlay", "smoke"):
            blob_id = f"{name}_{idx}"
            effect["_blob_id"] = blob_id
            compute_dist = name == "smoke"
            print(f"Precomputing {name} lookup ({n_frames} frames)...")
            ctx["_blob_lookup"][blob_id] = precompute_blob_lookup(
                effect, n_frames, fps, ctx, compute_dist_ratio=compute_dist
            )
        elif name == "text":
            text_id = f"text_{idx}"
            effect["_text_id"] = text_id
            n_open = min(n_frames, int(math.ceil(opening_duration * fps)))
            print(f"Precomputing text overlay lookup ({n_open} frames)...")
            ctx["_text_overlay_lookup"][text_id] = precompute_text_overlay_lookup(
                effect, n_frames, fps, ctx, opening_duration
            )


def generate(
    dsl_path: Path,
    out_path: Path | None = None,
    *,
    base_image: Path | str | None = None,
    audio: Path | str | None = None,
    workers: int | None = None,
    profile: bool | None = None,
) -> Path:
    dsl_path = dsl_path.resolve()
    dsl = parse_file(str(dsl_path))

    if profile is None:
        profile = os.environ.get("DULLMV_PROFILE", "").lower() in ("1", "true", "yes")

    g = dsl.get("globals", {})
    base_dir = dsl_path.parent
    img_ref = base_image if base_image is not None else g.get("base_image", "Bloom.png")
    audio_ref = audio if audio is not None else g.get("audio", "Bloom.wav")
    img_path = resolve_media_path(img_ref, base_dir)
    audio_path = resolve_media_path(audio_ref, base_dir)
    size = _to_tuple(g.get("size"))
    design_size = _to_tuple(g.get("design_size"))
    fps = int(g.get("fps", 30))
    opening_duration = _to_float(g.get("opening_duration"), 3.0)
    blob_scale = int(g.get("blob_scale", 8))
    beat_decay = _to_float(g.get("beat_decay"), 0.35)
    preset = g.get("preset", "medium")
    if isinstance(preset, list):
        preset = preset[0]
    blob_interp = g.get("blob_interp", "cubic")
    if isinstance(blob_interp, list):
        blob_interp = blob_interp[0] if blob_interp else "cubic"
    blob_blur = _to_float(g.get("blob_blur"), 0.0)
    linear_light = bool(_to_int(g.get("linear_light"), 0))
    camera_on = bool(_to_int(g.get("camera"), 0))
    encode_threads = _to_int(g.get("threads"), os.cpu_count() or 4)

    if workers is None:
        workers = _to_int(g.get("workers"), os.cpu_count() or 1)
    workers = max(1, workers)

    print("Loading audio and analyzing beats...")
    audio_full = AudioFileClip(str(audio_path))
    duration = _to_float(g.get("duration"), audio_full.duration)
    audio = audio_full.subclipped(0, duration)
    y, sr = librosa.load(str(audio_path), sr=None, offset=0.0, duration=duration)
    tempo, beat_frames = librosa.beat.beat_track(y=y, sr=sr)
    tempo = float(np.asarray(tempo).flat[0])
    beat_times = librosa.frames_to_time(beat_frames, sr=sr)
    print(f"Tempo: {tempo:.1f} BPM, Beats: {len(beat_times)}, Duration: {duration:.2f}s")

    hop = 512
    stft = np.abs(librosa.stft(y, n_fft=2048, hop_length=hop))

    n_bars = 96
    freqs_bin = librosa.fft_frequencies(sr=sr, n_fft=2048)
    bass_mask = (freqs_bin >= 20) & (freqs_bin <= 150)
    # Vectorized per-column binning: group the frequency axis into n_bars bins
    # (matching np.array_split's uneven grouping) and take each bin's mean over
    # all STFT columns at once, instead of looping column by column.
    split = np.array_split(np.arange(stft.shape[0]), n_bars)
    bin_starts = np.array([g[0] for g in split], dtype=np.intp)
    bin_counts = np.array([len(g) for g in split], dtype=stft.dtype)
    raw_heights = (np.add.reduceat(stft, bin_starts, axis=0) / bin_counts[:, None]).T
    bass_curve = stft[bass_mask].mean(axis=0)
    global_max_mean = float(raw_heights.max()) if raw_heights.size else 1.0
    print(f"Global max spectrum mean: {global_max_mean:.2f}")

    spectrum_norm = (
        raw_heights / global_max_mean if global_max_mean > 0 else np.zeros_like(raw_heights)
    )
    spectrum_norm = _smooth_spectrum(spectrum_norm, _to_float(g.get("spectrum_smoothing"), 0.6))

    kernel = np.ones(3) / 3.0
    bass_curve_smooth = np.convolve(np.array(bass_curve), kernel, mode="same")
    bass_max = float(np.max(bass_curve_smooth)) if len(bass_curve_smooth) else 1.0
    bass_curve_list = (
        (bass_curve_smooth / bass_max).tolist() if bass_max > 0 else [0.0] * len(bass_curve_smooth)
    )

    bass_onsets = []
    for i in range(1, len(bass_curve_list) - 1):
        if (
            bass_curve_list[i] > bass_curve_list[i - 1]
            and bass_curve_list[i] > bass_curve_list[i + 1]
            and bass_curve_list[i] > 0.25
        ):
            bass_onsets.append(i * hop / sr)
    print(f"Detected bass onsets: {len(bass_onsets)}")

    sync = _compute_musical_sync(stft, sr, hop, beat_times)
    print(f"Downbeats: {len(sync['downbeat_times'])}, Drops: {len(sync['drop_times'])}")

    bass_shake_params = None
    for eff in dsl.get("effects", []):
        if eff.get("_name") == "bass_shake":
            bass_shake_params = eff
            break
    n_frames = int(np.ceil(duration * fps)) + 1
    pre_zoom = np.ones(n_frames, dtype=np.float32)
    if bass_shake_params and bass_onsets:
        bs = bass_shake_params
        amount = bs.get("amount", 18)
        decay = bs.get("decay", 0.4)
        osc_freq = bs.get("oscillation_freq", 14.0)
        idle_amount = bs.get("idle_amount", 2.5)
        idle_freq = bs.get("idle_freq", 3.0)
        y_ratio = bs.get("y_ratio", 1.0)
        zoom = _to_float(bs.get("zoom"), 0.0)
        pre_sx = np.zeros(n_frames, dtype=np.float32)
        pre_sy = np.zeros(n_frames, dtype=np.float32)
        for fi in range(n_frames):
            t = fi / fps
            tx = 0.0
            ty = 0.0
            zoom_env = 0.0
            onset_start = bisect.bisect_left(bass_onsets, t - decay)
            onset_end = bisect.bisect_right(bass_onsets, t)
            for j in range(onset_start, onset_end):
                onset_t = bass_onsets[j]
                dt = t - onset_t
                idx = min(int(onset_t * sr / hop), len(bass_curve_list) - 1)
                strength = bass_curve_list[idx] if idx < len(bass_curve_list) else 0.0
                env = math.exp(-dt / (decay / 2.5)) * strength
                phase = dt * osc_freq * 2 * math.pi
                impulse = env * math.sin(phase)
                tx += impulse
                ty += impulse * y_ratio
                # Zoom punches in on the (non-oscillating) onset envelope so it
                # doesn't flicker at the shake's zero-crossings.
                zoom_env = max(zoom_env, env)
            idx = min(int(t * sr / hop), len(bass_curve_list) - 1)
            idle_intensity = bass_curve_list[idx] if idx < len(bass_curve_list) else 0.0
            idle_shift = idle_amount * idle_intensity
            idle_phase = t * idle_freq * 2 * math.pi
            tx += idle_shift * math.sin(idle_phase)
            ty += idle_shift * math.cos(idle_phase) * y_ratio
            pre_sx[fi] = tx * amount
            pre_sy[fi] = ty * amount
            if zoom:
                pre_zoom[fi] = 1.0 + zoom * min(1.0, zoom_env)
    else:
        pre_sx = np.zeros(n_frames, dtype=np.float32)
        pre_sy = np.zeros(n_frames, dtype=np.float32)

    cam_zoom = cam_tx = cam_ty = None
    if camera_on:
        cam_push = _to_float(g.get("cam_push"), 0.12)
        cam_drift_x = _to_float(g.get("cam_drift_x"), 8.0)
        cam_drift_y = _to_float(g.get("cam_drift_y"), 6.0)
        cam_drift_period = max(_to_float(g.get("cam_drift_period"), 18.0), 1e-3)
        cam_drop = _to_float(g.get("cam_drop"), 0.10)
        cam_zoom_floor = _to_float(g.get("cam_zoom_floor"), 1.04)
        energy = sync["energy_curve"]
        dur = max(duration, 1e-6)
        cam_zoom = np.empty(n_frames, dtype=np.float32)
        cam_tx = np.empty(n_frames, dtype=np.float32)
        cam_ty = np.empty(n_frames, dtype=np.float32)
        for fi in range(n_frames):
            t = fi / fps
            e = float(energy[min(int(t * sr / hop), len(energy) - 1)]) if len(energy) else 0.0
            cam_zoom[fi] = cam_zoom_floor + cam_push * (t / dur) + cam_drop * e
            cam_tx[fi] = cam_drift_x * math.sin(2 * math.pi * t / cam_drift_period)
            cam_ty[fi] = cam_drift_y * math.cos(2 * math.pi * t / cam_drift_period)

    img = Image.open(img_path).convert("RGB")
    w0, h0 = img.size
    if w0 / h0 > size[0] / size[1]:
        new_h = size[1]
        new_w = int(w0 * new_h / h0)
    else:
        new_w = size[0]
        new_h = int(h0 * new_w / w0)
    img_tmp = img.resize((new_w, new_h), Image.LANCZOS)
    left = (new_w - size[0]) // 2
    t_crop = (new_h - size[1]) // 2
    img_base = img_tmp.crop((left, t_crop, left + size[0], t_crop + size[1]))
    img_np = np.array(img_base)

    font_path = g.get("font", "C:\\Windows\\Fonts\\impact.ttf")
    if isinstance(font_path, list):
        font_path = font_path[0]
    font_size = int(g.get("font_size", 140))
    font = _load_font(font_path, font_size)

    palette = _extract_palette(img_np, k=_to_int(g.get("palette_size"), 6))
    print(f"Palette ({len(palette)}): {palette}")
    post_config = _build_post_config(g)

    ctx = {
        "width": size[0],
        "height": size[1],
        "design_size": design_size,
        "beat_times": beat_times,
        "stft": stft,
        "sr": sr,
        "hop": hop,
        "global_max_mean": global_max_mean,
        "font": font,
        "font_path": font_path,
        "font_size": font_size,
        "img_np": img_np,
        "blob_scale": blob_scale,
        "blob_interp": blob_interp,
        "blob_blur": blob_blur,
        "linear_light": linear_light,
        "beat_decay": beat_decay,
        "opening_duration": opening_duration,
        "bass_intensity": _make_bass_intensity(bass_curve_list, sr, hop),
        "bass_curve": bass_curve_list,
        "bass_onsets": bass_onsets,
        "spectrum_norm": spectrum_norm,
        "palette": palette,
        "palette_n": len(palette),
        "energy_curve": sync["energy_curve"],
        "downbeat_times": sync["downbeat_times"],
        "drop_times": sync["drop_times"],
        "build_curve": sync["build_curve"],
        "drop_decay": _to_float(g.get("drop_decay"), 4.0),
        "downbeat_decay": _to_float(g.get("downbeat_decay"), 0.6),
        "pre_sx": pre_sx,
        "pre_sy": pre_sy,
        "pre_zoom": pre_zoom,
        "post": post_config,
        "camera": camera_on,
        "cam_zoom": cam_zoom,
        "cam_tx": cam_tx,
        "cam_ty": cam_ty,
        "fps": fps,
        "_sparkle_lookup": {},
        "_blob_lookup": {},
        "_text_overlay_lookup": {},
    }

    effects = dsl.get("effects", [])
    if _to_int(g.get("auto_palette"), 0):
        _apply_auto_palette(effects, palette)
    _precompute_effect_lookups(effects, n_frames, fps, ctx, opening_duration)

    if out_path is None:
        out_path = default_output_path(dsl_path)
    else:
        out_path = out_path.resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)

    print(f"Rendering {duration:.1f}s clip ({n_frames} frames, workers={workers})...")
    profile_stats = ProfileStats(n_frames=n_frames, workers=workers)
    if workers > 1:
        frame_iter = _iter_frames_parallel(n_frames, effects, ctx, workers, profile, profile_stats)
    else:
        frame_iter = _iter_frames_sequential(n_frames, effects, ctx, profile, profile_stats)

    # Stream frames straight into the encoder so rendering and H.264 encoding
    # overlap, and peak memory stays bounded (no full-video frame buffer).
    t0 = time.perf_counter()
    temp_audio_path = _prepare_audio_temp(audio)
    writer = None
    try:
        writer = _open_video_writer(
            out_path,
            fps=fps,
            size=size,
            preset=preset,
            threads=encode_threads,
            audio_path=temp_audio_path,
        )
        for frame in frame_iter:
            _write_one_frame(writer, frame)
        writer.close()
        writer = None
    finally:
        if writer is not None:
            writer.close()
        temp_audio_path.unlink(missing_ok=True)
    profile_stats.total_seconds = time.perf_counter() - t0

    if profile:
        profile_stats.print_summary()

    print(f"Saved: {out_path}")
    print("All done!")
    return out_path
