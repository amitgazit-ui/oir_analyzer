from __future__ import annotations

from collections import defaultdict
import math
from typing import Any

import numpy as np


SPATIAL_METRICS = ("Peak_dFF", "Time_to_peak_s")


def safe_number(value: Any) -> float | None:
    if value is None:
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    return numeric if math.isfinite(numeric) else None


def grouped_axons(profile: dict | None) -> list[dict[str, Any]]:
    if not profile or not profile.get("rois"):
        return []
    groups: dict[str, dict[str, Any]] = {}
    for item in profile["rois"]:
        axon_id = item.get("axon_id") or item.get("axon_label") or "Axon"
        group = groups.setdefault(
            axon_id,
            {
                "axon_id": axon_id,
                "axon_label": item.get("axon_label") or axon_id,
                "rois": [],
            },
        )
        group["rois"].append(item)
    for group in groups.values():
        group["rois"].sort(
            key=lambda item: (
                safe_number(item.get("distance_um"))
                if safe_number(item.get("distance_um")) is not None
                else float("inf"),
                item.get("roi_number") or 0,
            )
        )
    return list(groups.values())


def decay_fit_usable(kinetics: dict[str, Any]) -> bool:
    r2 = safe_number(kinetics.get("decay_r2"))
    tau = safe_number(kinetics.get("tau_decay_s"))
    return (
        kinetics.get("decay_fit_status") == "Valid"
        and r2 is not None
        and r2 >= 0.7
        and tau is not None
    )


def decay_t_half_s(kinetics: dict[str, Any]) -> float | None:
    if not decay_fit_usable(kinetics):
        return None
    tau = safe_number(kinetics.get("tau_decay_s"))
    return None if tau is None else float(tau * math.log(2.0))


def spatial_rows(
    profile: dict | None,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for axon in grouped_axons(profile):
        for item in axon["rois"]:
            for kinetics in item.get("trace", {}).get("kinetics") or []:
                usable_decay = decay_fit_usable(kinetics)
                rows.append(
                    {
                        "axon_id": axon["axon_id"],
                        "axon_label": axon["axon_label"],
                        "segment_id": item.get("id"),
                        "distance_um": safe_number(item.get("distance_um")),
                        "cycle": kinetics.get("cycle_number"),
                        "peak_dff": safe_number(kinetics.get("peak_dff")),
                        "time_to_peak_s": safe_number(kinetics.get("time_to_peak_s")),
                        "decay_tau_s": safe_number(kinetics.get("tau_decay_s")) if usable_decay else None,
                        "decay_t_half_s": decay_t_half_s(kinetics),
                        "decay_r2": safe_number(kinetics.get("decay_r2")),
                        "fit_status": kinetics.get("fit_status"),
                        "decay_fit_status": kinetics.get("decay_fit_status"),
                        "decay_fit_usable": usable_decay,
                    }
                )
    return rows


def _linear_regression(points: list[tuple[float, float]]) -> dict[str, Any]:
    if len(points) < 2 or len({point[0] for point in points}) < 2:
        return {
            "slope": None,
            "intercept": None,
            "R2": None,
            "n_segments_used": len(points),
            "regression_status": "Not enough valid segments",
        }
    x = np.asarray([point[0] for point in points], dtype=float)
    y = np.asarray([point[1] for point in points], dtype=float)
    slope, intercept = np.polyfit(x, y, 1)
    fitted = slope * x + intercept
    ss_res = float(np.sum((y - fitted) ** 2))
    ss_tot = float(np.sum((y - y.mean()) ** 2))
    r2 = 1.0 if ss_tot <= 1e-12 and ss_res <= 1e-12 else (
        0.0 if ss_tot <= 1e-12 else 1.0 - ss_res / ss_tot
    )
    return {
        "slope": float(slope),
        "intercept": float(intercept),
        "R2": float(r2),
        "n_segments_used": len(points),
        "regression_status": "Valid",
    }


def spatial_slope_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, int], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        cycle = row.get("cycle")
        if cycle is None:
            continue
        grouped[(row["axon_id"], int(cycle))].append(row)

    output: list[dict[str, Any]] = []
    for (axon_id, cycle), cycle_rows in sorted(
        grouped.items(),
        key=lambda item: (item[0][0], item[0][1]),
    ):
        axon_label = cycle_rows[0].get("axon_label") or axon_id
        metric_map = {
            "Peak_dFF": "peak_dff",
            "Time_to_peak_s": "time_to_peak_s",
        }
        for metric, key in metric_map.items():
            points = []
            for row in cycle_rows:
                distance = safe_number(row.get("distance_um"))
                value = safe_number(row.get(key))
                if distance is not None and value is not None:
                    points.append((distance, value))
            fit = _linear_regression(points)
            output.append(
                {
                    "axon_id": axon_id,
                    "axon_label": axon_label,
                    "cycle": cycle,
                    "metric": metric,
                    **fit,
                }
            )
    return output
