from __future__ import annotations

import csv
import math
from pathlib import Path
from typing import Iterable

import numpy as np
from scipy.optimize import linear_sum_assignment
from scipy.spatial import cKDTree
from skimage import measure, morphology


def _polygon_area(points: list[list[float]]) -> float:
    coordinates = np.asarray(points, dtype=float)
    if len(coordinates) < 3:
        return 0.0
    x = coordinates[:, 0]
    y = coordinates[:, 1]
    return float(abs(np.dot(x, np.roll(y, 1)) - np.dot(y, np.roll(x, 1))) / 2)


def _geometry_size_um(
    geometry: dict, class_name: str, pixel_size_um: float
) -> float | None:
    if geometry.get("type") == "ellipse":
        radii = geometry.get("radii", [0, 0])
        if class_name == "soma":
            return 2 * math.sqrt(max(float(radii[0]) * float(radii[1]), 0)) * pixel_size_um
        if class_name == "punctum":
            return math.sqrt(max(float(radii[0]) * float(radii[1]), 0)) * pixel_size_um
    if geometry.get("type") == "polygon" and class_name == "soma":
        area_um2 = _polygon_area(geometry.get("points", [])) * pixel_size_um**2
        return 2 * math.sqrt(max(area_um2, 0) / math.pi)
    return None


def _polyline_length_um(geometry: dict, pixel_size_um: float) -> float | None:
    if geometry.get("type") != "polyline":
        return None
    points = np.asarray(geometry.get("points", []), dtype=float)
    if len(points) < 2:
        return None
    return float(np.linalg.norm(np.diff(points, axis=0), axis=1).sum() * pixel_size_um)


def _point_to_paths_um(
    point: np.ndarray, axon_geometries: list[dict], pixel_size_um: float
) -> float | None:
    path_points = [
        np.asarray(geometry.get("points", []), dtype=float)
        for geometry in axon_geometries
        if geometry.get("type") == "polyline"
    ]
    path_points = [points for points in path_points if len(points)]
    if not path_points:
        return None
    tree = cKDTree(np.vstack(path_points))
    distance, _index = tree.query(point)
    return float(distance * pixel_size_um)


def reviewed_detection_profile(
    database, exclude_project_id: str | None = None, maximum_projects: int = 5
) -> dict:
    selected = []
    seen_sources = set()
    for row in database.list_projects():
        if row["id"] == exclude_project_id:
            continue
        project = database.get_project(row["id"])
        source = project["source_path"]
        if source in seen_sources or "synthetic_" in source:
            continue
        rois = database.list_rois(row["id"])
        reviewed = [
            roi
            for roi in rois
            if roi["revision"] > 1 or roi["source"] == "manual"
        ]
        if not reviewed:
            continue
        accepted = [
            roi
            for roi in rois
            if roi["visible"]
            and roi["status"] == "accepted"
            and roi["class_name"] in {"soma", "axon", "punctum"}
        ]
        recording = database.get_recording(row["id"])
        selected.append((project, recording, accepted, reviewed))
        seen_sources.add(source)
        if len(selected) >= maximum_projects:
            break

    counts = {class_name: [] for class_name in ("soma", "axon", "punctum")}
    sizes = {"soma": [], "punctum": []}
    axon_lengths = []
    axon_widths = []
    punctum_axon_distances = []
    rejected_confidences = []
    for _project, recording, rois, _reviewed in selected:
        rejected_confidences.extend(
            float(roi["confidence"])
            for roi in _reviewed
            if roi["source"] == "automatic"
            and roi["status"] == "rejected"
        )
        if len(rois) < 3:
            continue
        pixel_size = recording["pixel_size_um"] or 1.0
        for class_name in counts:
            counts[class_name].append(
                sum(roi["class_name"] == class_name for roi in rois)
            )
        for roi in rois:
            size = _geometry_size_um(
                roi["geometry"], roi["class_name"], pixel_size
            )
            if size is not None and size > 0:
                sizes[roi["class_name"]].append(size)
            if roi["class_name"] == "axon":
                length = _polyline_length_um(roi["geometry"], pixel_size)
                if length is not None:
                    axon_lengths.append(length)
                width = roi["geometry"].get("width_um")
                if width:
                    axon_widths.append(float(width))
        accepted_axons = [
            roi["geometry"] for roi in rois if roi["class_name"] == "axon"
        ]
        for roi in rois:
            if roi["class_name"] != "punctum":
                continue
            center = np.asarray(roi["geometry"].get("center", []), dtype=float)
            if center.shape != (2,):
                continue
            distance = _point_to_paths_um(center, accepted_axons, pixel_size)
            if distance is not None:
                punctum_axon_distances.append(distance)

    candidate_limits = {}
    for class_name, values in counts.items():
        if values:
            candidate_limits[class_name] = max(
                1,
                int(
                    math.ceil(
                        max(
                            np.quantile(values, 0.75) * 1.5,
                            np.median(values) + 2,
                            max(values) + 2,
                        )
                    )
                ),
            )
    size_priors = {}
    for class_name, values in sizes.items():
        if len(values) >= 3:
            low, high = np.quantile(values, (0.1, 0.9))
            size_priors[class_name] = [
                float(max(0.05, low * 0.75)),
                float(high * 1.25),
            ]
    return {
        "method": "robust priors from accepted visible reviewed ROIs",
        "project_count": len(selected),
        "projects": [
            {
                "project_id": project["id"],
                "source_name": Path(project["source_path"]).name,
                "accepted_roi_count": len(accepted),
                "reviewed_roi_count": len(reviewed),
            }
            for project, _recording, accepted, reviewed in selected
        ],
        "accepted_counts": counts,
        "candidate_limits": candidate_limits,
        "size_priors_um": size_priors,
        "axon_priors": {
            "minimum_length_um": (
                float(
                    np.clip(
                        np.quantile(axon_lengths, 0.1) * 0.25,
                        3.0,
                        10.0,
                    )
                )
                if axon_lengths
                else 4.0
            ),
            "width_um": (
                float(np.median(axon_widths)) if axon_widths else 0.8
            ),
            "duplicate_overlap_fraction": 0.65,
            "duplicate_tolerance_um": 0.9,
        },
        "punctum_max_axon_distance_um": (
            float(
                np.clip(
                    np.quantile(punctum_axon_distances, 0.75),
                    0.8,
                    2.0,
                )
            )
            if punctum_axon_distances
            else 1.2
        ),
        "recommended_confidence_threshold": (
            float(np.clip(np.quantile(rejected_confidences, 0.99), 0.72, 0.82))
            if rejected_confidences
            else 0.72
        ),
    }


def compare_vendor_trace(
    pipeline_values: Iterable[float],
    vendor_values: Iterable[float],
    pipeline_times: Iterable[float] | None = None,
    vendor_times: Iterable[float] | None = None,
) -> dict[str, float]:
    observed = np.asarray(list(pipeline_values), dtype=float)
    reference = np.asarray(list(vendor_values), dtype=float)
    if observed.shape != reference.shape or not observed.size:
        raise ValueError("Pipeline and vendor traces must have the same non-zero length")
    denominator = np.maximum(np.abs(reference), 1e-9)
    relative = np.abs(observed - reference) / denominator
    result = {
        "median_relative_error": float(np.median(relative)),
        "max_relative_error": float(np.max(relative)),
        "correlation": float(np.corrcoef(observed, reference)[0, 1])
        if len(observed) > 1
        else 1.0,
    }
    if pipeline_times is not None and vendor_times is not None:
        left = np.asarray(list(pipeline_times), dtype=float)
        right = np.asarray(list(vendor_times), dtype=float)
        if left.shape != right.shape:
            raise ValueError("Pipeline and vendor timestamps must have the same length")
        result["max_timestamp_error_s"] = float(np.max(np.abs(left - right)))
    return result


def load_vendor_csv(
    path: str | Path,
    value_column: str,
    time_column: str | None = None,
) -> tuple[np.ndarray | None, np.ndarray]:
    times = []
    values = []
    with Path(path).open(newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            values.append(float(row[value_column]))
            if time_column:
                times.append(float(row[time_column]))
    return (
        np.asarray(times, dtype=float) if time_column else None,
        np.asarray(values, dtype=float),
    )


def mask_metrics(predicted: np.ndarray, truth: np.ndarray) -> dict[str, float]:
    predicted = predicted.astype(bool)
    truth = truth.astype(bool)
    intersection = int(np.logical_and(predicted, truth).sum())
    predicted_count = int(predicted.sum())
    truth_count = int(truth.sum())
    precision = intersection / predicted_count if predicted_count else 0.0
    recall = intersection / truth_count if truth_count else 0.0
    dice = (
        2 * intersection / (predicted_count + truth_count)
        if predicted_count + truth_count
        else 1.0
    )
    return {"precision": precision, "recall": recall, "dice": dice}


def skeleton_metrics(
    predicted: np.ndarray, truth: np.ndarray, tolerance_px: int = 2
) -> dict[str, float]:
    predicted_skeleton = morphology.skeletonize(predicted)
    truth_skeleton = morphology.skeletonize(truth)
    predicted_match = predicted_skeleton & morphology.dilation(
        truth_skeleton, morphology.disk(tolerance_px)
    )
    truth_match = truth_skeleton & morphology.dilation(
        predicted_skeleton, morphology.disk(tolerance_px)
    )
    precision = (
        predicted_match.sum() / predicted_skeleton.sum()
        if predicted_skeleton.any()
        else 0.0
    )
    recall = truth_match.sum() / truth_skeleton.sum() if truth_skeleton.any() else 0.0
    return {"precision": float(precision), "recall": float(recall)}


def object_metrics(
    predicted: np.ndarray, truth: np.ndarray, minimum_iou: float = 0.3
) -> dict[str, float]:
    predicted_labels = measure.label(predicted)
    truth_labels = measure.label(truth)
    predicted_ids = range(1, predicted_labels.max() + 1)
    truth_ids = range(1, truth_labels.max() + 1)
    if not predicted_labels.max() or not truth_labels.max():
        return {
            "precision": 0.0 if predicted_labels.max() else 1.0,
            "recall": 0.0 if truth_labels.max() else 1.0,
            "matched": 0,
        }
    costs = np.ones((predicted_labels.max(), truth_labels.max()), dtype=float)
    for pred_id in predicted_ids:
        pred = predicted_labels == pred_id
        for truth_id in truth_ids:
            target = truth_labels == truth_id
            union = np.logical_or(pred, target).sum()
            iou = np.logical_and(pred, target).sum() / union if union else 0
            costs[pred_id - 1, truth_id - 1] = 1 - iou
    rows, columns = linear_sum_assignment(costs)
    matched = sum(costs[row, column] <= 1 - minimum_iou for row, column in zip(rows, columns))
    return {
        "precision": matched / predicted_labels.max(),
        "recall": matched / truth_labels.max(),
        "matched": int(matched),
    }
