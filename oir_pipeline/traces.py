from __future__ import annotations

import numpy as np
from skimage import morphology

from .geometry import geometry_to_mask, local_ring, shifted_mask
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


def measure_trace(
    store_path: str,
    geometry: dict,
    timestamps_s: list[float],
    pixel_size_um: float,
    shifts: list[list[float]],
    all_geometries: list[dict],
    baseline: tuple[float, float],
    background_method: str = "local",
) -> dict:
    root = zarr.open_group(store_path, mode="r")
    movie = root["raw"]
    shape = movie.shape[1:]
    registered_mask = geometry_to_mask(geometry, shape, pixel_size_um)
    if not registered_mask.any():
        raise ValueError("ROI geometry produced an empty mask")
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
    raw_values = []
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
        raw_values.append(_finite_mean(frame[roi_mask]))
        local_values.append(
            _finite_mean(frame[local_mask]) if local_mask.any() else float("nan")
        )
        global_values.append(
            _finite_mean(frame[global_mask]) if global_mask.any() else float("nan")
        )
    raw = np.asarray(raw_values)
    local_bg = np.asarray(local_values)
    global_bg = np.asarray(global_values)
    if not np.isfinite(local_bg).all():
        local_bg = np.where(np.isfinite(local_bg), local_bg, global_bg)
    selected_bg = global_bg if background_method == "global" else local_bg
    selected_bg = np.where(np.isfinite(selected_bg), selected_bg, 0.0)
    corrected = raw - selected_bg
    baseline_mask = (time >= baseline[0]) & (time <= baseline[1])
    if not baseline_mask.any():
        raise ValueError("Baseline window contains no frames")
    f0 = _finite_median(corrected[baseline_mask])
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
    return {
        "time_s": time.tolist(),
        "raw": raw.tolist(),
        "local_background": local_bg.tolist(),
        "global_background": global_bg.tolist(),
        "corrected": corrected.tolist(),
        "dff": dff.tolist(),
        "bleach_corrected": bleach.tolist(),
        "f0": f0,
        "area_px": int(registered_mask.sum()),
        "background_method": background_method,
        "baseline_start_s": baseline[0],
        "baseline_end_s": baseline[1],
    }
