from __future__ import annotations

import numpy as np
from skimage import morphology

from .geometry import geometry_to_mask, local_ring, shifted_mask
from .kinetics import analyze_kinetics
from .zarr_compat import zarr


def _finite_mean(values: np.ndarray) -> float:
    finite = np.asarray(values, dtype=float)
    finite = finite[np.isfinite(finite)]
    return float(finite.mean()) if finite.size else float("nan")


def _finite_median(values: np.ndarray) -> float:
    finite = np.asarray(values, dtype=float)
    finite = finite[np.isfinite(finite)]
    return float(np.median(finite)) if finite.size else float("nan")


def default_baseline(
    timestamps_s: np.ndarray, events: list[dict]
) -> tuple[float, float]:
    start = float(timestamps_s[0])
    if events:
        end = float(events[0]["start_s"])
        if end > start:
            return start, end
    count = max(2, int(round(len(timestamps_s) * 0.2)))
    return start, float(timestamps_s[min(count - 1, len(timestamps_s) - 1)])


def _baseline_mask(time: np.ndarray, baseline: tuple[float, float]) -> np.ndarray:
    return (time >= baseline[0]) & (time <= baseline[1])


def _peak_index(values: np.ndarray, eligible: np.ndarray) -> int | None:
    mask = np.isfinite(values) & eligible
    indices = np.flatnonzero(mask)
    if not indices.size:
        return None
    return int(indices[np.argmax(values[indices])])


def trace_metrics(
    time: np.ndarray,
    corrected: np.ndarray,
    dff: np.ndarray,
    baseline: tuple[float, float],
    events: list[dict] | None = None,
) -> dict:
    baseline_region = _baseline_mask(time, baseline)
    if not baseline_region.any():
        return {}
    stimulus_s = float(events[0]["start_s"]) if events else baseline[1]
    response_region = time >= stimulus_s
    if not response_region.any():
        response_region = ~baseline_region
    peak = _peak_index(dff, response_region)
    corrected_baseline = _finite_mean(corrected[baseline_region])
    dff_baseline = _finite_mean(dff[baseline_region])
    result = {
        "baseline_corrected": corrected_baseline,
        "baseline_dff": dff_baseline,
        "stimulus_start_s": stimulus_s,
        "raw_amplitude": float("nan"),
        "dff_amplitude": float("nan"),
        "peak_frame": None,
        "peak_time_s": float("nan"),
        "t_half_s": float("nan"),
        "tau_decay_s": float("nan"),
    }
    if peak is None:
        return result
    result["peak_frame"] = int(peak)
    result["peak_time_s"] = float(time[peak])
    result["raw_amplitude"] = float(corrected[peak] - corrected_baseline)
    result["dff_amplitude"] = float(dff[peak] - dff_baseline)

    target = dff_baseline + (dff[peak] - dff_baseline) / 2.0
    after_peak = np.arange(peak + 1, len(dff))
    crossings = [
        index for index in after_peak
        if np.isfinite(dff[index]) and dff[index] <= target
    ]
    if crossings:
        result["t_half_s"] = float(time[crossings[0]] - time[peak])

    decay_mask = (
        (time > time[peak])
        & np.isfinite(dff)
        & ((dff - dff_baseline) > 0)
    )
    if decay_mask.sum() >= 3 and np.isfinite(dff_baseline):
        x = time[decay_mask] - time[peak]
        y = np.log(dff[decay_mask] - dff_baseline)
        try:
            slope, _intercept = np.polyfit(x, y, 1)
            if np.isfinite(slope) and slope < 0:
                result["tau_decay_s"] = float(-1.0 / slope)
        except (TypeError, ValueError, np.linalg.LinAlgError):
            pass
    return result


def _mean_trace_for_geometry(
    movie,
    registered_mask: np.ndarray,
    shifts: list[list[float]],
) -> np.ndarray:
    values = []
    for index in range(movie.shape[0]):
        inverse = tuple(-value for value in shifts[index]) if shifts else (0.0, 0.0)
        roi_mask = shifted_mask(registered_mask, inverse)
        frame = np.asarray(movie[index], dtype=np.float32)
        values.append(_finite_mean(frame[roi_mask]))
    return np.asarray(values)


def measure_trace(
    store_path: str,
    geometry: dict,
    background_geometry: dict,
    timestamps_s: list[float],
    pixel_size_um: float,
    shifts: list[list[float]],
    all_geometries: list[dict],
    baseline: tuple[float, float],
    events: list[dict] | None = None,
    background_method: str = "local",
) -> dict:
    root = zarr.open_group(store_path, mode="r")
    movie = root["raw"]
    shape = movie.shape[1:]
    registered_mask = geometry_to_mask(geometry, shape, pixel_size_um)
    if not registered_mask.any():
        raise ValueError("ROI geometry produced an empty mask")
    background_mask = geometry_to_mask(background_geometry, shape, pixel_size_um)
    if not background_mask.any():
        raise ValueError("Background ROI geometry produced an empty mask")
    occupied = np.zeros(shape, dtype=bool)
    for other in all_geometries:
        occupied |= geometry_to_mask(other, shape, pixel_size_um)
    inner_px = max(2, int(round(0.5 / max(pixel_size_um, 1e-6))))
    outer_px = max(inner_px + 2, int(round(2.0 / max(pixel_size_um, 1e-6))))
    ring = local_ring(registered_mask, inner_px, outer_px) & ~occupied
    global_background = ~morphology.dilation(
        occupied, morphology.disk(max(3, int(round(2.0 / pixel_size_um))))
    )
    reference = np.asarray(root["mean_registered" if "mean_registered" in root else "mean_raw"])
    if global_background.any():
        cutoff = np.percentile(reference[global_background], 55)
        global_background &= reference <= cutoff
    time = np.asarray(timestamps_s, dtype=float)
    raw = _mean_trace_for_geometry(movie, registered_mask, shifts)
    manual_background = _mean_trace_for_geometry(movie, background_mask, shifts)
    local_values = []
    global_values = []
    for index in range(movie.shape[0]):
        # Registration uses shift(frame, +shift), so registered ROI coordinates
        # map to original pixels with the inverse shift.
        inverse = tuple(-value for value in shifts[index]) if shifts else (0.0, 0.0)
        roi_mask = shifted_mask(registered_mask, inverse)
        local_mask = shifted_mask(ring, inverse)
        global_mask = shifted_mask(global_background, inverse)
        frame = np.asarray(movie[index], dtype=np.float32)
        local_values.append(
            _finite_mean(frame[local_mask]) if local_mask.any() else float("nan")
        )
        global_values.append(
            _finite_mean(frame[global_mask]) if global_mask.any() else float("nan")
        )
    local_bg = np.asarray(local_values)
    global_bg = np.asarray(global_values)
    if not np.isfinite(local_bg).all():
        local_bg = np.where(np.isfinite(local_bg), local_bg, global_bg)
    manual_background = np.where(np.isfinite(manual_background), manual_background, 0.0)
    corrected = raw - manual_background
    baseline_mask = _baseline_mask(time, baseline)
    if not baseline_mask.any():
        raise ValueError("Baseline window contains no frames")
    f0 = _finite_mean(corrected[baseline_mask])
    if np.isfinite(f0):
        denominator = abs(f0) if abs(f0) > 1e-9 else 1.0
        dff = (corrected - f0) / denominator
    else:
        dff = np.full_like(corrected, np.nan)

    bleach = np.full_like(corrected, np.nan)
    positive = corrected > 0
    if positive.sum() >= 4:
        slope, intercept = np.polyfit(
            time[positive], np.log(corrected[positive]), 1
        )
        trend = np.exp(intercept + slope * time)
        baseline_trend = _finite_median(trend[baseline_mask])
        if np.isfinite(baseline_trend):
            bleach = corrected / np.maximum(trend, 1e-9) * baseline_trend
    kinetics = analyze_kinetics(time, dff, baseline, events)
    return {
        "time_s": time.tolist(),
        "raw": raw.tolist(),
        "manual_background": manual_background.tolist(),
        "local_background": local_bg.tolist(),
        "global_background": global_bg.tolist(),
        "corrected": corrected.tolist(),
        "dff": dff.tolist(),
        "bleach_corrected": bleach.tolist(),
        "metrics": trace_metrics(time, corrected, dff, baseline, events),
        "kinetics": kinetics,
        "f0": f0,
        "area_px": int(registered_mask.sum()),
        "background_method": "manual_roi",
        "formula": "(corrected - mean(corrected baseline)) / mean(corrected baseline)",
        "baseline_start_s": baseline[0],
        "baseline_end_s": baseline[1],
    }
