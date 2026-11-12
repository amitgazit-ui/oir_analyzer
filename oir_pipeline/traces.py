from __future__ import annotations

import math

import numpy as np
from skimage import morphology

from .geometry import geometry_to_mask, local_ring
from .kinetics import analyze_kinetics
from .timing import validate_timestamps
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
    raise ValueError("Select an explicit baseline start and exclusive end in seconds.")


def _baseline_mask(time: np.ndarray, baseline: tuple[float, float]) -> np.ndarray:
    return (time >= baseline[0]) & (time < baseline[1])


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
    f0 = _finite_mean(corrected[baseline_region])
    rows = analyze_kinetics(time, dff, baseline, events)
    event = rows[0] if rows else {}
    peak = event.get('peak_frame')
    return {
        'baseline_corrected': f0, 'baseline_dff': _finite_mean(dff[baseline_region]),
        'stimulus_start_s': events[0]['start_s'] if events else None,
        'peak_frame': peak, 'peak_time_s': event.get('peak_time_s', float('nan')),
        'raw_amplitude': float(corrected[peak] - f0) if peak is not None else float('nan'),
        'dff_amplitude': event.get('peak_amplitude', float('nan')),
        't_half_s': event.get('decay_t_half_s', float('nan')),
        'tau_decay_s': event.get('tau_decay_s', float('nan')),
        'onset_latency_s': event.get('onset_latency_s', float('nan')),
        'time_to_peak_s': event.get('time_to_peak_s', float('nan')),
        'status': event.get('fit_status', 'No recorded stimulation events'),
    }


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
    background_method: str = "manual",
) -> dict:
    return measure_traces(
        store_path, [geometry], background_geometry, timestamps_s, pixel_size_um,
        shifts, all_geometries, baseline, events, background_method,
    )[0]


# Frames decompressed per read. Large enough to amortise per-call overhead,
# small enough (~16 MB for 512x512 uint16) to keep memory flat on long movies.
_FRAME_BLOCK = 32


def measure_traces(
    store_path: str,
    geometries: list[dict],
    background_geometry: dict,
    timestamps_s: list[float],
    pixel_size_um: float,
    shifts: list[list[float]],
    all_geometries: list[dict],
    baseline: tuple[float, float],
    events: list[dict] | None = None,
    background_method: str = "manual",
) -> list[dict]:
    """Measure several ROIs in a single pass over the cached movie.

    Numerically identical to measuring each ROI separately: every frame is
    sampled with the same inverse registration shift (sparse coordinates
    reproduce scipy ``shift(order=0)`` exactly, see tests/test_axon_batch.py),
    and pixels are averaged in the same row-major order. The movie is read
    once instead of three times per ROI, and the manual and global
    backgrounds, which are shared by all ROIs, are computed once.
    """
    if background_method != "manual":
        raise ValueError("Select manual background explicitly; local/global traces are diagnostic only.")
    if not geometries:
        return []
    root = zarr.open_group(store_path, mode="r")
    movie = root["raw"]
    shape = movie.shape[1:]
    registered_masks = []
    for geometry in geometries:
        mask = geometry_to_mask(geometry, shape, pixel_size_um)
        if not mask.any():
            raise ValueError("ROI geometry produced an empty mask")
        registered_masks.append(mask)
    background_mask = geometry_to_mask(background_geometry, shape, pixel_size_um)
    if not background_mask.any():
        raise ValueError("Background ROI geometry produced an empty mask")
    occupied = np.zeros(shape, dtype=bool)
    for other in all_geometries:
        occupied |= geometry_to_mask(other, shape, pixel_size_um)
    inner_px = max(2, int(round(0.5 / max(pixel_size_um, 1e-6))))
    outer_px = max(inner_px + 2, int(round(2.0 / max(pixel_size_um, 1e-6))))
    rings = [local_ring(mask, inner_px, outer_px) & ~occupied for mask in registered_masks]
    global_background = ~morphology.dilation(
        occupied, morphology.disk(max(3, int(round(2.0 / pixel_size_um))))
    )
    reference = np.asarray(root["mean_registered" if "mean_registered" in root else "mean_raw"])
    if global_background.any():
        cutoff = np.percentile(reference[global_background], 55)
        global_background &= reference <= cutoff

    # Row order: [manual background, global background, roi_0, ring_0, roi_1, ring_1, ...]
    coordinates = [np.nonzero(background_mask), np.nonzero(global_background)]
    for mask, ring in zip(registered_masks, rings):
        coordinates.extend([np.nonzero(mask), np.nonzero(ring)])
    frames = movie.shape[0]
    values = np.empty((len(coordinates), frames), dtype=float)
    for block_start in range(0, frames, _FRAME_BLOCK):
        block = np.asarray(movie[block_start:block_start + _FRAME_BLOCK], dtype=np.float32)
        for offset, frame in enumerate(block):
            index = block_start + offset
            # Registration uses shift(frame, +shift), so registered ROI coordinates
            # map to original pixels with the inverse shift.
            inverse = tuple(-value for value in shifts[index]) if shifts else (0.0, 0.0)
            for row, coords in enumerate(coordinates):
                yy, xx = _shifted_coordinates(coords, shape, inverse)
                values[row, index] = _finite_mean(frame[yy, xx])

    time = np.asarray(timestamps_s, dtype=float)
    manual_background = values[0]
    global_bg = values[1]
    results = []
    for roi_index, mask in enumerate(registered_masks):
        raw = values[2 + 2 * roi_index]
        local_bg = values[3 + 2 * roi_index].copy()
        if not np.isfinite(local_bg).all():
            local_bg = np.where(np.isfinite(local_bg), local_bg, global_bg)
        results.append(_finish_trace(raw, manual_background.copy(), local_bg, global_bg.copy(),
                                     time, baseline, events, int(mask.sum())))
    return results


def _finish_trace(raw, manual_background, local_bg, global_bg, time,
                  baseline, events, area_px):
    time = validate_timestamps(time, len(raw))
    raw, manual_background = np.asarray(raw, float), np.asarray(manual_background, float)
    if not np.isfinite(baseline).all() or baseline[0] >= baseline[1]:
        raise ValueError("Baseline requires finite start < exclusive end, in seconds.")
    corrected = raw - manual_background
    baseline_mask = _baseline_mask(time, baseline)
    indices = np.flatnonzero(baseline_mask)
    if not len(indices):
        raise ValueError("Baseline window contains no frames")
    f0 = float(np.mean(corrected[baseline_mask]))
    # Conservative temporal variability proxy, NOT a calibrated measurement error.
    bg_uncertainty = float(np.std(manual_background[baseline_mask], ddof=1)) if len(indices) > 1 else float("nan")
    warnings = []
    reasons = []
    if len(indices) < 10:
        warnings.append("Short baseline: fewer than 10 samples; inspect drift and uncertainty.")
    if len(indices) < 2:
        reasons.append("At least two baseline samples are needed to assess background variability.")
    if not np.isfinite(corrected).all():
        reasons.append("Missing/nonfinite raw or background measurements.")
    if not np.isfinite(f0) or f0 <= 0:
        reasons.append("F0 is nonpositive or nonfinite.")
    elif np.isfinite(bg_uncertainty) and f0 <= 3 * bg_uncertainty:
        reasons.append("F0 is within 3 baseline background SDs; normalization is unreliable.")
    if np.any(corrected <= 0):
        reasons.append("Background subtraction leaves one or more samples at or below zero.")
    if any(np.any(baseline_mask & (time >= float(e['start_s']))) for e in (events or [])):
        warnings.append("Baseline includes post-stimulus samples.")
        reasons.append("Baseline includes post-stimulus samples.")
    valid = not reasons
    dff = (corrected - f0) / f0 if valid else np.full_like(corrected, np.nan)
    bleach = np.full_like(corrected, np.nan)
    kinetics = analyze_kinetics(time, dff, baseline, events)
    for row in kinetics:
        row['f0'] = f0
        if not valid:
            row.update(fit_status='Invalid normalization', rise_fit_status='Invalid normalization', decay_fit_status='Invalid normalization')
    for row in kinetics:
        peak = row.get('peak_frame')
        if peak is not None and raw[peak] <= np.mean(raw[baseline_mask]) and corrected[peak] > f0:
            row.update(fit_status='Background-driven increase; review required',
                       rise_fit_status='Background-driven increase; review required',
                       decay_fit_status='Background-driven increase; review required')
            for key in ('peak_dff', 'peak_amplitude', 'time_to_peak_s', 'tau_rise_s', 'tau_decay_s', 'rise_t_half_s', 'decay_t_half_s', 'onset_time_s', 'onset_latency_s'):
                row[key] = float('nan')
            row['peak_frame'] = None
            row['peak_time_s'] = float('nan')
            row['rise_fit'] = row['decay_fit'] = {'time_s': [], 'values': []}
            warnings.append('Corrected increase is driven by falling background while raw does not increase; event metrics unavailable.')
    baseline_details = {'start_s_inclusive': baseline[0], 'end_s_exclusive': baseline[1],
                        'frame_indices_0': indices.tolist(), 'sample_count': len(indices),
                        'actual_start_s': float(time[indices[0]]), 'actual_end_s': float(time[indices[-1]]),
                        'f0': f0, 'warnings': warnings}
    return {
        "time_s": time.tolist(),
        "raw": raw.tolist(),
        "manual_background": manual_background.tolist(),
        "local_background": local_bg.tolist(),
        "global_background": global_bg.tolist(),
        "corrected": corrected.tolist(),
        "dff": dff.tolist(),
        "bleach_corrected": bleach.tolist(),
        "metrics": trace_metrics(time, corrected, dff if not any("driven" in w for w in warnings) else np.full_like(dff, np.nan), baseline, events),
        "kinetics": kinetics,
        "f0": f0,
        "dff_valid": valid,
        "baseline": baseline_details,
        "events": events or [],
        "normalization_reasons": reasons,
        "background_uncertainty": {"value": bg_uncertainty, "method": "baseline temporal SD (includes drift)", "multiplier": 3},
        "signal_provenance": {"normalization": "raw minus manual background", "kinetics": "unmodified dff", "bleaching": "disabled", "detrending": "disabled"},
        "dff_warning": "; ".join(reasons) or None,
        "area_px": area_px,
        "background_method": "manual_roi",
        "formula": "(corrected - mean(corrected baseline)) / mean(corrected baseline)",
        "baseline_start_s": baseline[0],
        "baseline_end_s": baseline[1],
    }


def _shifted_coordinates(coordinates, shape, shift):
    # Match scipy order=0, mode="constant", including fractional edge clipping.
    y, x = coordinates
    dy, dx = shift
    yy = y - int(np.floor(-dy + 0.5))
    xx = x - int(np.floor(-dx + 0.5))
    valid = ((yy >= 0) & (yy < shape[0]) & (xx >= 0) & (xx < shape[1])
             & (yy - dy >= 0) & (yy - dy <= shape[0] - 1)
             & (xx - dx >= 0) & (xx - dx <= shape[1] - 1))
    return yy[valid], xx[valid]


def measure_axon_traces(store_path, geometries, background_geometry, timestamps_s,
                        pixel_size_um, shifts, baseline, events=None):
    """Measure axon circles and their shared manual background in one movie pass.

    Axon profiles only expose raw and manual-background-corrected dF/F; auxiliary
    local/global background traces are not needed for this path.
    """
    if not geometries:
        return []
    root = zarr.open_group(store_path, mode="r")
    movie = root["raw"]
    shape = movie.shape[1:]
    coordinates = []
    for geometry in [background_geometry, *geometries]:
        mask = geometry_to_mask(geometry, shape, pixel_size_um)
        if not mask.any():
            raise ValueError("ROI geometry produced an empty mask")
        coordinates.append(np.nonzero(mask))
    values = np.empty((len(coordinates), movie.shape[0]), dtype=float)
    for index in range(movie.shape[0]):
        frame = np.asarray(movie[index], dtype=np.float32)
        inverse = tuple(-v for v in shifts[index]) if shifts else (0.0, 0.0)
        for roi_index, coords in enumerate(coordinates):
            yy, xx = _shifted_coordinates(coords, shape, inverse)
            values[roi_index, index] = _finite_mean(frame[yy, xx])
    manual = values[0]
    time = np.asarray(timestamps_s, dtype=float)
    unused = np.full_like(time, np.nan)
    return [_finish_trace(raw, manual, unused, unused, time, baseline, events,
                          len(coords[0]))
            for raw, coords in zip(values[1:], coordinates[1:])]
