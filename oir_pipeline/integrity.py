from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import math
from pathlib import Path
from typing import Any

import numpy as np

from .kinetics import StimulationProtocol, protocol_from_payload
from .zarr_compat import zarr


INTEGRITY_WARNING_MESSAGE = (
    "Possible duplicated movie segment detected in the combined recording. "
    "The duplication may have occurred during append in the microscope software. "
    "Please verify the original combined movie before interpreting time-dependent results."
)


@dataclass(frozen=True)
class IntegrityWarning:
    code: str
    message: str
    details: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _safe_float(value: Any) -> float | None:
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    return numeric if math.isfinite(numeric) else None


def _frame_stats(movie) -> tuple[np.ndarray, np.ndarray]:
    means: list[float] = []
    stds: list[float] = []
    for index in range(movie.shape[0]):
        frame = np.asarray(movie[index], dtype=np.float64)
        means.append(float(np.mean(frame)))
        stds.append(float(np.std(frame)))
    return np.asarray(means), np.asarray(stds)


def _exact_pair_indices_movie(movie) -> list[int]:
    indices = []
    for index in range(0, max(int(movie.shape[0]) - 1, 0), 2):
        if np.array_equal(np.asarray(movie[index]), np.asarray(movie[index + 1])):
            indices.append(index)
    return indices


def _exact_pair_indices_trace(values: np.ndarray) -> list[int]:
    indices = []
    for index in range(0, max(values.size - 1, 0), 2):
        if np.isfinite(values[index]) and values[index] == values[index + 1]:
            indices.append(index)
    return indices


def _longest_even_pair_run(indices: list[int]) -> int:
    if not indices:
        return 0
    longest = 1
    current = 1
    for previous, index in zip(indices, indices[1:]):
        if index == previous + 2:
            current += 1
        else:
            longest = max(longest, current)
            current = 1
    return max(longest, current)


def _repeated_block_pairs(
    means: np.ndarray,
    stds: np.ndarray,
    block_frames: int,
) -> list[dict[str, Any]]:
    if block_frames < 2 or means.size < block_frames * 2:
        return []
    blocks = means.size // block_frames
    pairs = []
    for first in range(blocks):
        first_slice = slice(first * block_frames, (first + 1) * block_frames)
        first_mean = means[first_slice]
        first_std = stds[first_slice]
        for second in range(first + 1, blocks):
            second_slice = slice(second * block_frames, (second + 1) * block_frames)
            second_mean = means[second_slice]
            second_std = stds[second_slice]
            mean_delta = float(np.nanmean(np.abs(first_mean - second_mean)))
            std_delta = float(np.nanmean(np.abs(first_std - second_std)))
            scale = max(
                float(np.nanmean(np.abs(first_mean))),
                float(np.nanmean(np.abs(second_mean))),
                1.0,
            )
            if np.allclose(first_mean, second_mean, rtol=1e-6, atol=1e-6) and np.allclose(
                first_std, second_std, rtol=1e-6, atol=1e-6
            ):
                kind = "exact"
            elif mean_delta / scale <= 1e-4 and std_delta / scale <= 1e-4:
                kind = "near"
            else:
                continue
            pairs.append(
                {
                    "first_block": first + 1,
                    "second_block": second + 1,
                    "block_frames": block_frames,
                    "similarity": kind,
                    "mean_abs_delta": mean_delta,
                    "std_abs_delta": std_delta,
                }
            )
    return pairs


def _warning_signature(report: dict[str, Any]) -> str:
    payload = {
        "detected_frames": report.get("detected_frames"),
        "expected_frames": report.get("expected_frames"),
        "warnings": report.get("warnings", []),
    }
    return hashlib.sha256(
        repr(payload).encode("utf-8", errors="replace")
    ).hexdigest()[:16]


def movie_integrity_report(
    store_path: str | Path,
    protocol: StimulationProtocol | dict[str, Any] | None = None,
) -> dict[str, Any]:
    selected = (
        protocol_from_payload(protocol)
        if isinstance(protocol, dict)
        else protocol
    )
    root = zarr.open_group(str(store_path), mode="r")
    movie = root["raw"]
    detected_frames = int(movie.shape[0])
    expected_frames = selected.required_frames if selected else None
    warnings: list[IntegrityWarning] = []
    if expected_frames is not None and detected_frames != expected_frames:
        warnings.append(
            IntegrityWarning(
                "frame_count_mismatch",
                (
                    f"Protocol expects {expected_frames} acquired fluorescence "
                    f"frames, but the loaded movie contains {detected_frames}."
                ),
                {
                    "expected_frames": expected_frames,
                    "detected_frames": detected_frames,
                    "cycle_frames": (selected.cycle_frames if selected else 0),
                    "cycles": (selected.cycles if selected else 0),
                },
            )
        )

    means, stds = _frame_stats(movie)
    pair_indices = _exact_pair_indices_movie(movie)
    pair_total = detected_frames // 2
    pair_fraction = len(pair_indices) / pair_total if pair_total else 0.0
    pair_run = _longest_even_pair_run(pair_indices)
    if pair_total and (pair_fraction >= 0.8 or pair_run >= min(20, max(8, pair_total // 4))):
        warnings.append(
            IntegrityWarning(
                "systematic_pairwise_duplication",
                "Many consecutive even/odd frame pairs are exactly identical.",
                {
                    "duplicated_pair_count": len(pair_indices),
                    "pair_count": pair_total,
                    "duplicated_pair_fraction": pair_fraction,
                    "longest_run_pairs": pair_run,
                    "example_start_frames": pair_indices[:10],
                },
            )
        )

    repeated_blocks = _repeated_block_pairs(
        means,
        stds,
        (selected.cycle_frames if selected else 0),
    )
    if repeated_blocks:
        warnings.append(
            IntegrityWarning(
                "repeated_cycle_sized_block",
                "One or more cycle-sized frame blocks are exactly or nearly identical.",
                {"blocks": repeated_blocks[:10]},
            )
        )

    report = {
        "scope": "movie",
        "message": INTEGRITY_WARNING_MESSAGE,
        "expected_frames": expected_frames,
        "detected_frames": detected_frames,
        "cycle_frames": (selected.cycle_frames if selected else 0),
        "cycles": (selected.cycles if selected else 0),
        "warnings": [warning.as_dict() for warning in warnings],
        "suspicious": bool(warnings),
    }
    report["signature"] = _warning_signature(report) if report["suspicious"] else None
    return report


def trace_integrity_report(
    time_s: list[float] | np.ndarray,
    trace_values: dict[str, list[float] | np.ndarray],
    protocol: StimulationProtocol | dict[str, Any] | None = None,
    movie_report: dict[str, Any] | None = None,
) -> dict[str, Any]:
    selected = (
        protocol_from_payload(protocol)
        if isinstance(protocol, dict)
        else protocol
    )
    time = np.asarray(time_s, dtype=float)
    detected_frames = int(time.size)
    expected_frames = selected.required_frames if selected else None
    warnings: list[IntegrityWarning] = []
    if expected_frames is not None and detected_frames != expected_frames:
        warnings.append(
            IntegrityWarning(
                "trace_frame_count_mismatch",
                (
                    f"Protocol expects {expected_frames} acquired fluorescence "
                    f"frames, but the extracted trace contains {detected_frames}."
                ),
                {
                    "expected_frames": expected_frames,
                    "detected_frames": detected_frames,
                },
            )
        )
    if not np.all(np.isfinite(time)):
        warnings.append(
            IntegrityWarning(
                "invalid_timestamps",
                "Trace timestamps contain missing or invalid values.",
                {},
            )
        )

    pair_details = []
    for name, values in trace_values.items():
        numeric = np.asarray(values, dtype=float)
        if numeric.size != detected_frames:
            warnings.append(
                IntegrityWarning(
                    "trace_value_length_mismatch",
                    f"Trace column {name} has {numeric.size} values for {detected_frames} time points.",
                    {"column": name, "values": int(numeric.size), "time_points": detected_frames},
                )
            )
            continue
        pair_indices = _exact_pair_indices_trace(numeric)
        pair_total = numeric.size // 2
        pair_run = _longest_even_pair_run(pair_indices)
        pair_fraction = len(pair_indices) / pair_total if pair_total else 0.0
        if pair_total and (pair_fraction >= 0.8 or pair_run >= min(20, max(8, pair_total // 4))):
            pair_details.append(
                {
                    "column": name,
                    "duplicated_pair_count": len(pair_indices),
                    "pair_count": pair_total,
                    "duplicated_pair_fraction": pair_fraction,
                    "longest_run_pairs": pair_run,
                    "example_start_frames": pair_indices[:10],
                }
            )
    if pair_details:
        warnings.append(
            IntegrityWarning(
                "trace_pairwise_duplication",
                "The extracted ROI trace contains systematic repeated consecutive pairs.",
                {"columns": pair_details},
            )
        )

    inherited = []
    if movie_report and movie_report.get("suspicious"):
        inherited = movie_report.get("warnings", [])
    report = {
        "scope": "trace",
        "message": INTEGRITY_WARNING_MESSAGE,
        "expected_frames": expected_frames,
        "detected_frames": detected_frames,
        "cycle_frames": (selected.cycle_frames if selected else 0),
        "cycles": (selected.cycles if selected else 0),
        "warnings": inherited + [warning.as_dict() for warning in warnings],
        "suspicious": bool(inherited or warnings),
    }
    report["signature"] = _warning_signature(report) if report["suspicious"] else None
    return report


def warning_summary(report: dict[str, Any] | None) -> str:
    if not report or not report.get("suspicious"):
        return ""
    parts = []
    for warning in report.get("warnings", []):
        details = warning.get("details") or {}
        if warning.get("code") in {"frame_count_mismatch", "trace_frame_count_mismatch"}:
            parts.append(
                f"expected frames {details.get('expected_frames')}, detected frames {details.get('detected_frames')}"
            )
        elif warning.get("code") == "systematic_pairwise_duplication":
            parts.append(
                f"{details.get('duplicated_pair_count')} duplicated even/odd frame pairs"
            )
        elif warning.get("code") == "repeated_cycle_sized_block":
            pairs = details.get("blocks") or []
            if pairs:
                first = pairs[0]
                parts.append(
                    f"block {first.get('first_block')} repeats block {first.get('second_block')}"
                )
        elif warning.get("code") == "trace_pairwise_duplication":
            parts.append("systematic repeated pairs in extracted trace")
        else:
            parts.append(warning.get("message", warning.get("code", "warning")))
    return "; ".join(parts)
