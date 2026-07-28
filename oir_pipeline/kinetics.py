from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any

import numpy as np
from scipy.optimize import curve_fit
from scipy.signal import find_peaks


@dataclass(frozen=True)
class KineticsParameters:
    response_window_s: float | None = None
    decay_end_s: float | None = None
    min_r2: float = 0.7
    peak_detection: str = "moving_average"
    smoothing_frames: int = 3
    prominence: float | None = None


KINETICS_HEADERS = [
    "roi_id",
    "label",
    "class",
    "stimulation_number",
    "stimulus_start_s",
    "baseline_start_s",
    "baseline_end_s",
    "baseline_dff",
    "peak_dff",
    "peak_amplitude",
    "peak_frame",
    "time_to_peak_s",
    "rise_t_half_s",
    "decay_t_half_s",
    "tau_rise_s",
    "tau_decay_s",
    "decay_yinf",
    "fitted_amplitude",
    "rise_r2",
    "decay_r2",
    "rise_fit_status",
    "decay_fit_status",
    "fit_status",
]


def _finite_mean(values: np.ndarray) -> float:
    finite = np.asarray(values, dtype=float)
    finite = finite[np.isfinite(finite)]
    return float(finite.mean()) if finite.size else float("nan")


def _safe_float(value: Any) -> float | None:
    if value is None:
        return None
    numeric = float(value)
    return numeric if math.isfinite(numeric) else None


def _moving_average(values: np.ndarray, width: int) -> np.ndarray:
    width = int(width)
    if width <= 1 or values.size < 3:
        return values.copy()
    width = min(width, values.size)
    kernel = np.ones(width, dtype=float) / width
    padded = np.pad(values, (width // 2, width - 1 - width // 2), mode="edge")
    return np.convolve(padded, kernel, mode="valid")


def _r2(observed: np.ndarray, fitted: np.ndarray) -> float:
    mask = np.isfinite(observed) & np.isfinite(fitted)
    if mask.sum() < 2:
        return float("nan")
    y = observed[mask]
    yhat = fitted[mask]
    ss_res = float(np.sum((y - yhat) ** 2))
    ss_tot = float(np.sum((y - y.mean()) ** 2))
    if ss_tot <= 1e-12:
        return 1.0 if ss_res <= 1e-12 else 0.0
    return float(1.0 - ss_res / ss_tot)


def _crossing_time(
    time: np.ndarray,
    values: np.ndarray,
    start_index: int,
    end_index: int,
    target: float,
    direction: str,
) -> float:
    step = 1 if end_index >= start_index else -1
    previous = start_index
    for index in range(start_index + step, end_index + step, step):
        y0 = values[previous]
        y1 = values[index]
        if not np.isfinite(y0) or not np.isfinite(y1):
            previous = index
            continue
        crossed = (
            y0 <= target <= y1
            if direction == "up"
            else y0 >= target >= y1
        )
        if crossed:
            if abs(y1 - y0) <= 1e-12:
                return float(time[index])
            fraction = float((target - y0) / (y1 - y0))
            return float(time[previous] + fraction * (time[index] - time[previous]))
        previous = index
    return float("nan")


def _growth_model(time: np.ndarray, y0: float, amplitude: float, tau: float) -> np.ndarray:
    return y0 + amplitude * (1.0 - np.exp(-time / tau))


def _decay_model(time: np.ndarray, yinf: float, amplitude: float, tau: float) -> np.ndarray:
    return yinf + amplitude * np.exp(-time / tau)


def _fit_growth(
    time: np.ndarray,
    values: np.ndarray,
    peak_value: float,
    min_r2: float,
) -> dict[str, Any]:
    mask = np.isfinite(time) & np.isfinite(values)
    x = np.asarray(time[mask], dtype=float)
    y = np.asarray(values[mask], dtype=float)
    if y.size < 5:
        return {"status": "Not enough points"}
    duration = max(float(x[-1] - x[0]), 1e-6)
    x0 = x - x[0]
    initial_y0 = float(y[0])
    initial_amp = max(float(peak_value - initial_y0), 1e-6)
    try:
        params, _cov = curve_fit(
            _growth_model,
            x0,
            y,
            p0=(initial_y0, initial_amp, max(duration / 2, 1e-6)),
            bounds=([-np.inf, 0.0, 1e-9], [np.inf, np.inf, np.inf]),
            maxfev=10000,
        )
    except (RuntimeError, ValueError, FloatingPointError):
        return {"status": "Fit failed"}
    y0, amplitude, tau = (float(value) for value in params)
    if not np.isfinite(tau):
        return {"status": "Fit failed"}
    if tau <= 0:
        return {"status": "Negative tau", "tau_s": tau}
    fitted = _growth_model(x0, y0, amplitude, tau)
    fit_r2 = _r2(y, fitted)
    if not np.isfinite(fit_r2) or fit_r2 < min_r2:
        status = "Low R²"
    else:
        status = "Valid"
    return {
        "status": status,
        "y0": y0,
        "amplitude": amplitude,
        "tau_s": tau,
        "r2": fit_r2,
        "fit_time_s": x.tolist(),
        "fit_values": fitted.tolist(),
    }


def _fit_decay(
    time: np.ndarray,
    values: np.ndarray,
    peak_value: float,
    min_r2: float,
) -> dict[str, Any]:
    mask = np.isfinite(time) & np.isfinite(values)
    x = np.asarray(time[mask], dtype=float)
    y = np.asarray(values[mask], dtype=float)
    if y.size < 5:
        return {"status": "Not enough points"}
    duration = max(float(x[-1] - x[0]), 1e-6)
    x0 = x - x[0]
    initial_yinf = float(np.median(y[-max(2, y.size // 5):]))
    initial_amp = max(float(peak_value - initial_yinf), 1e-6)
    try:
        params, _cov = curve_fit(
            _decay_model,
            x0,
            y,
            p0=(initial_yinf, initial_amp, max(duration / 2, 1e-6)),
            bounds=([-np.inf, 0.0, 1e-9], [np.inf, np.inf, np.inf]),
            maxfev=10000,
        )
    except (RuntimeError, ValueError, FloatingPointError):
        return {"status": "Fit failed"}
    yinf, _fit_amplitude, tau = (float(value) for value in params)
    amplitude = float(peak_value - yinf)
    if not np.isfinite(tau) or not np.isfinite(yinf) or not np.isfinite(amplitude):
        return {"status": "Fit failed"}
    if tau <= 0:
        return {"status": "Negative tau", "tau_s": tau}
    if amplitude <= 0:
        return {"status": "Invalid amplitude", "yinf": yinf, "amplitude": amplitude}
    fitted = _decay_model(x0, yinf, amplitude, tau)
    fit_r2 = _r2(y, fitted)
    if not np.isfinite(fit_r2) or fit_r2 < min_r2:
        status = "Low R²"
    else:
        status = "Valid"
    return {
        "status": status,
        "yinf": yinf,
        "amplitude": amplitude,
        "tau_s": tau,
        "r2": fit_r2,
        "fit_time_s": x.tolist(),
        "fit_values": fitted.tolist(),
    }


def _events_or_default(time: np.ndarray, events: list[dict] | None, fallback_s: float) -> list[dict]:
    if events:
        return events
    return [{"label": "Stimulus", "start_s": fallback_s, "end_s": None}]


def _peak_index(
    time: np.ndarray,
    values: np.ndarray,
    eligible: np.ndarray,
    parameters: KineticsParameters,
) -> int | None:
    indices = np.flatnonzero(eligible & np.isfinite(values))
    if not indices.size:
        return None
    signal = values[indices]
    detection_signal = signal
    if parameters.smoothing_frames > 1:
        detection_signal = _moving_average(signal, parameters.smoothing_frames)
    if parameters.peak_detection == "prominence":
        kwargs = {}
        if parameters.prominence is not None:
            kwargs["prominence"] = parameters.prominence
        peaks, properties = find_peaks(detection_signal, **kwargs)
        if peaks.size:
            if "prominences" in properties:
                return int(indices[peaks[np.argmax(properties["prominences"])]])
            return int(indices[peaks[np.argmax(detection_signal[peaks])]])
    return int(indices[int(np.argmax(detection_signal))])


def analyze_kinetics(
    time_s: list[float] | np.ndarray,
    dff: list[float] | np.ndarray,
    baseline: tuple[float, float],
    events: list[dict] | None = None,
    parameters: KineticsParameters | None = None,
) -> list[dict[str, Any]]:
    params = parameters or KineticsParameters()
    time = np.asarray(time_s, dtype=float)
    values = np.asarray(dff, dtype=float)
    if time.size != values.size or time.size == 0:
        return []
    event_list = _events_or_default(time, events, baseline[1])
    baseline_duration = max(float(baseline[1] - baseline[0]), 0.0)
    results = []
    for event_index, event in enumerate(event_list):
        stimulus_s = float(event["start_s"])
        next_stimulus_s = (
            float(event_list[event_index + 1]["start_s"])
            if event_index + 1 < len(event_list)
            else None
        )
        baseline_start = (
            stimulus_s - baseline_duration
            if baseline_duration > 0
            else float(baseline[0])
        )
        baseline_end = stimulus_s
        baseline_mask = (time >= baseline_start) & (time <= baseline_end)
        if not baseline_mask.any() and event_index == 0:
            baseline_start, baseline_end = baseline
            baseline_mask = (time >= baseline_start) & (time <= baseline_end)
        baseline_dff = _finite_mean(values[baseline_mask])
        response_end = (
            stimulus_s + params.response_window_s
            if params.response_window_s is not None
            else float(time[-1])
        )
        if next_stimulus_s is not None:
            response_end = min(response_end, next_stimulus_s)
        response_mask = (time >= stimulus_s) & (time <= response_end)
        peak = _peak_index(time, values, response_mask, params)
        row = {
            "stimulation_number": event_index + 1,
            "stimulus_start_s": stimulus_s,
            "baseline_start_s": float(baseline_start),
            "baseline_end_s": float(baseline_end),
            "baseline_dff": baseline_dff,
            "peak_dff": float("nan"),
            "peak_amplitude": float("nan"),
            "peak_frame": None,
            "peak_time_s": float("nan"),
            "time_to_peak_s": float("nan"),
            "rise_t_half_s": float("nan"),
            "decay_t_half_s": float("nan"),
            "tau_rise_s": float("nan"),
            "tau_decay_s": float("nan"),
            "decay_yinf": float("nan"),
            "fitted_amplitude": float("nan"),
            "rise_r2": float("nan"),
            "decay_r2": float("nan"),
            "rise_fit_status": "Fit failed",
            "decay_fit_status": "Fit failed",
            "fit_status": "Fit failed",
            "rise_fit": {"time_s": [], "values": []},
            "decay_fit": {"time_s": [], "values": []},
        }
        if peak is None or not np.isfinite(baseline_dff):
            results.append(row)
            continue
        peak_value = float(values[peak])
        peak_time = float(time[peak])
        peak_amplitude = float(peak_value - baseline_dff)
        row.update(
            {
                "peak_dff": peak_value,
                "peak_amplitude": peak_amplitude,
                "peak_frame": int(peak),
                "peak_time_s": peak_time,
                "time_to_peak_s": float(peak_time - stimulus_s),
            }
        )
        if peak <= np.flatnonzero(response_mask)[0] or peak >= np.flatnonzero(response_mask)[-1]:
            edge_status = "Peak at window end"
        else:
            edge_status = None
        half_rise = baseline_dff + 0.5 * peak_amplitude
        rise_cross = _crossing_time(time, values, int(np.flatnonzero(response_mask)[0]), peak, half_rise, "up")
        if np.isfinite(rise_cross):
            row["rise_t_half_s"] = float(rise_cross - stimulus_s)

        rise_fit = (
            {"status": edge_status}
            if edge_status
            else _fit_growth(time[int(np.flatnonzero(response_mask)[0]): peak + 1], values[int(np.flatnonzero(response_mask)[0]): peak + 1], peak_value, params.min_r2)
        )
        row["rise_fit_status"] = rise_fit.get("status", "Fit failed")
        row["tau_rise_s"] = rise_fit.get("tau_s", float("nan"))
        row["rise_r2"] = rise_fit.get("r2", float("nan"))
        if rise_fit.get("fit_time_s"):
            row["rise_fit"] = {
                "time_s": rise_fit["fit_time_s"],
                "values": rise_fit["fit_values"],
            }

        decay_end = (
            params.decay_end_s
            if params.decay_end_s is not None
            else float(time[-1])
        )
        if next_stimulus_s is not None:
            decay_end = min(decay_end, next_stimulus_s)
        decay_mask = (time >= peak_time) & (time <= decay_end)
        decay_indices = np.flatnonzero(decay_mask)
        decay_fit = (
            {"status": "Not enough points"}
            if decay_indices.size < 5
            else _fit_decay(time[decay_indices], values[decay_indices], peak_value, params.min_r2)
        )
        row["decay_fit_status"] = decay_fit.get("status", "Fit failed")
        row["tau_decay_s"] = decay_fit.get("tau_s", float("nan"))
        row["decay_yinf"] = decay_fit.get("yinf", float("nan"))
        row["fitted_amplitude"] = decay_fit.get("amplitude", float("nan"))
        row["decay_r2"] = decay_fit.get("r2", float("nan"))
        if decay_fit.get("fit_time_s"):
            row["decay_fit"] = {
                "time_s": decay_fit["fit_time_s"],
                "values": decay_fit["fit_values"],
            }
        endpoint = row["decay_yinf"]
        if not np.isfinite(endpoint) and decay_indices.size:
            tail = values[decay_indices][-max(2, decay_indices.size // 5):]
            endpoint = _finite_mean(tail)
        if np.isfinite(endpoint):
            half_decay = endpoint + 0.5 * (peak_value - endpoint)
            decay_cross = _crossing_time(
                time,
                values,
                peak,
                int(decay_indices[-1]) if decay_indices.size else peak,
                half_decay,
                "down",
            )
            if np.isfinite(decay_cross):
                row["decay_t_half_s"] = float(decay_cross - peak_time)
        if row["rise_fit_status"] == "Valid" and row["decay_fit_status"] == "Valid":
            row["fit_status"] = "Valid"
        elif row["decay_fit_status"] != "Valid":
            row["fit_status"] = row["decay_fit_status"]
        else:
            row["fit_status"] = row["rise_fit_status"]
        results.append(row)
    return results


def kinetics_export_row(roi: dict, item: dict[str, Any]) -> list[Any]:
    return [
        roi["id"],
        roi["label"],
        roi["class_name"],
        item.get("stimulation_number"),
        _safe_float(item.get("stimulus_start_s")),
        _safe_float(item.get("baseline_start_s")),
        _safe_float(item.get("baseline_end_s")),
        _safe_float(item.get("baseline_dff")),
        _safe_float(item.get("peak_dff")),
        _safe_float(item.get("peak_amplitude")),
        item.get("peak_frame"),
        _safe_float(item.get("time_to_peak_s")),
        _safe_float(item.get("rise_t_half_s")),
        _safe_float(item.get("decay_t_half_s")),
        _safe_float(item.get("tau_rise_s")),
        _safe_float(item.get("tau_decay_s")),
        _safe_float(item.get("decay_yinf")),
        _safe_float(item.get("fitted_amplitude")),
        _safe_float(item.get("rise_r2")),
        _safe_float(item.get("decay_r2")),
        item.get("rise_fit_status"),
        item.get("decay_fit_status"),
        item.get("fit_status"),
    ]
