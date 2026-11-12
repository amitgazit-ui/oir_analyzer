from __future__ import annotations

from dataclasses import asdict, dataclass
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
    smoothing_frames: int = 1
    prominence: float | None = None


@dataclass(frozen=True)
class StimulationProtocol:
    cycles: int = 4
    pre_stim_frames: int = 10
    stim_frames: int = 1
    post_stim_frames: int = 40
    initial_offset_frames: int = 0
    exclude_stim_frame_from_fitting: bool = True

    @property
    def cycle_frames(self) -> int:
        return self.pre_stim_frames + self.post_stim_frames

    @property
    def required_frames(self) -> int:
        return self.initial_offset_frames + self.cycles * self.cycle_frames

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


KINETICS_HEADERS = [
    "roi_id",
    "cycle",
    "peak_dff",
    "time_to_peak_s",
    "tau_rise_s",
    "rise_t_half_s",
    "tau_decay_s",
    "decay_t_half_s",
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


def _tau_t_half(tau_s: Any, status: str | None) -> float:
    numeric = _safe_float(tau_s)
    if status != "Valid" or numeric is None:
        return float("nan")
    return float(numeric * math.log(2.0))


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
    max_tau_s: float | None = None,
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
    if max_tau_s is not None and tau > max_tau_s:
        return {"status": "Tau too large", "tau_s": float("nan")}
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
    max_tau_s: float | None = None,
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
    if max_tau_s is not None and tau > max_tau_s:
        return {"status": "Tau too large", "tau_s": float("nan")}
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
    return []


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


def protocol_from_payload(payload: dict[str, Any] | None = None) -> StimulationProtocol:
    data = payload or {}
    return StimulationProtocol(
        cycles=max(1, int(data.get("cycles") or 4)),
        pre_stim_frames=max(1, int(data.get("pre_stim_frames") or 10)),
        stim_frames=max(1, int(data.get("stim_frames") or 1)),
        post_stim_frames=max(1, int(data.get("post_stim_frames") or 40)),
        initial_offset_frames=max(0, int(data.get("initial_offset_frames") or 0)),
        exclude_stim_frame_from_fitting=bool(
            data.get("exclude_stim_frame_from_fitting", True)
        ),
    )


def protocol_cycles(
    frame_count: int,
    protocol: StimulationProtocol | None = None,
) -> list[dict[str, Any]]:
    selected = protocol or StimulationProtocol()
    cycles = []
    for index in range(selected.cycles):
        cycle_start = selected.initial_offset_frames + index * selected.cycle_frames
        baseline_start = cycle_start
        baseline_end = baseline_start + selected.pre_stim_frames - 1
        post_start = baseline_end + 1
        response_end = post_start + selected.post_stim_frames - 1
        fit_start = post_start
        cycle_end = response_end
        cycles.append(
            {
                "cycle_number": index + 1,
                "cycle_start_frame": cycle_start,
                "baseline_start_frame": baseline_start,
                "baseline_end_frame": baseline_end,
                "stimulation_after_frame": baseline_end,
                "stimulation_before_frame": post_start,
                "stimulation_start_frame": post_start,
                "stimulation_end_frame": post_start,
                "post_start_frame": post_start,
                "fit_start_frame": fit_start,
                "response_end_frame": response_end,
                "cycle_end_frame": cycle_end,
                "required_frames": selected.required_frames,
                "complete": (
                    baseline_start >= 0
                    and baseline_end < frame_count
                    and post_start < frame_count
                    and response_end < frame_count
                ),
            }
        )
    return cycles


def _empty_cycle_row(cycle: dict[str, Any], time: np.ndarray) -> dict[str, Any]:
    post_frame = cycle["post_start_frame"]
    stimulus_s = float(time[post_frame]) if 0 <= post_frame < len(time) else float("nan")
    row = {
        "stimulation_number": cycle["cycle_number"],
        "cycle_number": cycle["cycle_number"],
        "cycle_start_frame": cycle["cycle_start_frame"],
        "baseline_start_frame": cycle["baseline_start_frame"],
        "baseline_end_frame": cycle["baseline_end_frame"],
        "stimulation_start_frame": cycle["stimulation_start_frame"],
        "stimulation_end_frame": cycle["stimulation_end_frame"],
        "stimulation_after_frame": cycle["stimulation_after_frame"],
        "stimulation_before_frame": cycle["stimulation_before_frame"],
        "fit_start_frame": cycle["fit_start_frame"],
        "response_end_frame": cycle["response_end_frame"],
        "cycle_end_frame": cycle["cycle_end_frame"],
        "stimulus_start_s": stimulus_s,
        "baseline_start_s": (
            float(time[cycle["baseline_start_frame"]])
            if 0 <= cycle["baseline_start_frame"] < len(time)
            else float("nan")
        ),
        "baseline_end_s": (
            float(time[cycle["baseline_end_frame"]])
            if 0 <= cycle["baseline_end_frame"] < len(time)
            else float("nan")
        ),
        "baseline_corrected": float("nan"),
        "baseline_dff": 0.0,
        "f0": float("nan"),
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
        "cycle_time_s": [],
        "cycle_dff": [],
        "rise_fit": {"time_s": [], "values": []},
        "decay_fit": {"time_s": [], "values": []},
    }
    if not cycle.get("complete"):
        row["rise_fit_status"] = "Incomplete cycle"
        row["decay_fit_status"] = "Incomplete cycle"
        row["fit_status"] = "Incomplete cycle"
    return row


def analyze_protocol_kinetics(
    time_s: list[float] | np.ndarray,
    corrected: list[float] | np.ndarray,
    protocol: StimulationProtocol | None = None,
    parameters: KineticsParameters | None = None,
) -> list[dict[str, Any]]:
    params = parameters or KineticsParameters()
    if protocol is None:
        return []
    selected_protocol = protocol
    time = np.asarray(time_s, dtype=float)
    values = np.asarray(corrected, dtype=float)
    if time.size != values.size or time.size == 0:
        return []
    rows = []
    for cycle in protocol_cycles(len(time), selected_protocol):
        row = _empty_cycle_row(cycle, time)
        if not cycle["complete"]:
            rows.append(row)
            continue
        baseline_indices = np.arange(
            cycle["baseline_start_frame"], cycle["baseline_end_frame"] + 1
        )
        f0 = _finite_mean(values[baseline_indices])
        row["baseline_corrected"] = f0
        row["f0"] = f0
        if not np.isfinite(f0) or f0 <= 0:
            row["fit_status"] = "Invalid baseline"
            row["rise_fit_status"] = "Invalid baseline"
            row["decay_fit_status"] = "Invalid baseline"
            rows.append(row)
            continue
        denominator = f0
        cycle_indices = np.arange(
            cycle["cycle_start_frame"], cycle["cycle_end_frame"] + 1
        )
        dff = (values - f0) / denominator
        row["cycle_time_s"] = (
            time[cycle_indices] - time[cycle["stimulation_start_frame"]]
        ).tolist()
        row["cycle_dff"] = dff[cycle_indices].tolist()

        response_indices = np.arange(
            cycle["post_start_frame"], cycle["response_end_frame"] + 1
        )
        response_mask = np.zeros_like(dff, dtype=bool)
        response_mask[response_indices] = True
        peak = _peak_index(time, dff, response_mask, params)
        if peak is None:
            row["fit_status"] = "Fit failed"
            rows.append(row)
            continue

        peak_value = float(dff[peak])
        peak_time = float(time[peak])
        row.update(
            {
                "peak_dff": peak_value,
                "peak_amplitude": peak_value,
                "peak_frame": int(peak),
                "peak_time_s": peak_time,
                "time_to_peak_s": float(peak_time - time[cycle["stimulation_start_frame"]]),
            }
        )
        fit_start = cycle["fit_start_frame"]
        if peak <= fit_start or peak >= cycle["response_end_frame"]:
            edge_status = "Peak at window end"
        else:
            edge_status = None
        rise_fit = (
            {"status": edge_status}
            if edge_status
            else _fit_growth(
                time[fit_start: peak + 1],
                dff[fit_start: peak + 1],
                peak_value,
                params.min_r2,
                max_tau_s=float(time[cycle["response_end_frame"]] - time[fit_start]),
            )
        )
        row["rise_fit_status"] = rise_fit.get("status", "Fit failed")
        row["tau_rise_s"] = rise_fit.get("tau_s", float("nan"))
        row["rise_r2"] = rise_fit.get("r2", float("nan"))
        row["rise_t_half_s"] = _tau_t_half(
            row["tau_rise_s"],
            row["rise_fit_status"],
        )
        if rise_fit.get("fit_time_s"):
            row["rise_fit"] = {
                "time_s": rise_fit["fit_time_s"],
                "values": rise_fit["fit_values"],
            }

        decay_indices = np.arange(peak, cycle["response_end_frame"] + 1)
        decay_fit = (
            {"status": edge_status}
            if edge_status
            else {"status": "Not enough points"}
            if decay_indices.size < 5
            else _fit_decay(
                time[decay_indices],
                dff[decay_indices],
                peak_value,
                params.min_r2,
                max_tau_s=float(time[cycle["response_end_frame"]] - time[peak]),
            )
        )
        row["decay_fit_status"] = decay_fit.get("status", "Fit failed")
        row["tau_decay_s"] = decay_fit.get("tau_s", float("nan"))
        row["decay_yinf"] = decay_fit.get("yinf", float("nan"))
        row["fitted_amplitude"] = decay_fit.get("amplitude", float("nan"))
        row["decay_r2"] = decay_fit.get("r2", float("nan"))
        row["decay_t_half_s"] = _tau_t_half(
            row["tau_decay_s"],
            row["decay_fit_status"],
        )
        if decay_fit.get("fit_time_s"):
            row["decay_fit"] = {
                "time_s": decay_fit["fit_time_s"],
                "values": decay_fit["fit_values"],
            }
        if row["rise_fit_status"] == "Valid" and row["decay_fit_status"] == "Valid":
            row["fit_status"] = "Valid"
        elif row["decay_fit_status"] != "Valid":
            row["fit_status"] = row["decay_fit_status"]
        else:
            row["fit_status"] = row["rise_fit_status"]
        rows.append(row)
    return rows


def analyze_kinetics(
    time_s: list[float] | np.ndarray,
    dff: list[float] | np.ndarray,
    baseline: tuple[float, float],
    events: list[dict] | None = None,
    parameters: KineticsParameters | None = None,
) -> list[dict[str, Any]]:
    # Compatibility path for callers that still provide a dF/F trace and events.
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
        baseline_start, baseline_end = baseline
        baseline_mask = (time >= baseline_start) & (time < baseline_end)
        baseline_dff = _finite_mean(values[baseline_mask])
        window = event.get('response_window_s', params.response_window_s)
        response_end = stimulus_s + float(window) if window is not None else stimulus_s
        if next_stimulus_s is not None:
            response_end = min(response_end, next_stimulus_s)
        response_mask = (time >= stimulus_s) & (time < response_end)
        if next_stimulus_s is not None:
            response_mask &= time < next_stimulus_s
        peak = _peak_index(time, values, response_mask, params)
        row = {
            "stimulation_number": event_index + 1,
            "cycle_number": event_index + 1,
            "response_end_s_exclusive": response_end,
            "onset_time_s": float("nan"),
            "onset_latency_s": float("nan"),
            "onset_definition": "first response sample > baseline mean + 3 SD",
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
        if window is None:
            row["fit_status"] = "Response window required"
        if peak is None or not np.isfinite(baseline_dff):
            results.append(row)
            continue
        baseline_sd = float(np.std(values[baseline_mask], ddof=1)) if baseline_mask.sum() > 1 else float("nan")
        onset = np.flatnonzero(response_mask & (values > baseline_dff + 3 * baseline_sd))
        if len(onset):
            row['onset_time_s'] = float(time[onset[0]])
            row['onset_latency_s'] = float(time[onset[0]] - stimulus_s)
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
        rise_fit = (
            {"status": edge_status}
            if edge_status
            else _fit_growth(time[int(np.flatnonzero(response_mask)[0]): peak + 1], values[int(np.flatnonzero(response_mask)[0]): peak + 1], peak_value, params.min_r2)
        )
        row["rise_fit_status"] = rise_fit.get("status", "Fit failed")
        row["tau_rise_s"] = rise_fit.get("tau_s", float("nan"))
        row["rise_r2"] = rise_fit.get("r2", float("nan"))
        row["rise_t_half_s"] = _tau_t_half(
            row["tau_rise_s"],
            row["rise_fit_status"],
        )
        if rise_fit.get("fit_time_s"):
            row["rise_fit"] = {
                "time_s": rise_fit["fit_time_s"],
                "values": rise_fit["fit_values"],
            }

        decay_end = (
            params.decay_end_s
            if params.decay_end_s is not None
            else response_end
        )
        decay_end = min(decay_end, response_end)
        if next_stimulus_s is not None:
            decay_end = min(decay_end, next_stimulus_s)
        decay_mask = (time >= peak_time) & (time < decay_end)
        if next_stimulus_s is not None:
            decay_mask &= time < next_stimulus_s
        decay_indices = np.flatnonzero(decay_mask)
        decay_fit = (
            {"status": edge_status}
            if edge_status
            else {"status": "Not enough points"}
            if decay_indices.size < 5
            else _fit_decay(time[decay_indices], values[decay_indices], peak_value, params.min_r2)
        )
        row["decay_fit_status"] = decay_fit.get("status", "Fit failed")
        row["tau_decay_s"] = decay_fit.get("tau_s", float("nan"))
        row["decay_yinf"] = decay_fit.get("yinf", float("nan"))
        row["fitted_amplitude"] = decay_fit.get("amplitude", float("nan"))
        row["decay_r2"] = decay_fit.get("r2", float("nan"))
        row["decay_t_half_s"] = _tau_t_half(
            row["tau_decay_s"],
            row["decay_fit_status"],
        )
        if decay_fit.get("fit_time_s"):
            row["decay_fit"] = {
                "time_s": decay_fit["fit_time_s"],
                "values": decay_fit["fit_values"],
            }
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
        item.get("cycle_number"),
        _safe_float(item.get("peak_dff")),
        _safe_float(item.get("time_to_peak_s")),
        _safe_float(item.get("tau_rise_s")),
        _safe_float(item.get("rise_t_half_s")),
        _safe_float(item.get("tau_decay_s")),
        _safe_float(item.get("decay_t_half_s")),
        item.get("fit_status"),
    ]
