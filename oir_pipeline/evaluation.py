from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

import numpy as np

from .calibration import mask_metrics, skeleton_metrics
from .geometry import geometry_to_mask


CLASSES = ("soma", "axon", "punctum")


def _score_counts(true_positive: int, false_positive: int, false_negative: int) -> dict:
    precision = true_positive / max(true_positive + false_positive, 1)
    recall = true_positive / max(true_positive + false_negative, 1)
    return {
        "true_positive": true_positive,
        "false_positive": false_positive,
        "false_negative": false_negative,
        "precision": precision,
        "recall": recall,
        "f1": 2 * precision * recall / max(precision + recall, 1e-12),
    }


def _union_mask(
    rois: list[dict],
    class_name: str,
    shape: tuple[int, int],
    pixel_size_um: float,
) -> np.ndarray:
    mask = np.zeros(shape, dtype=bool)
    for roi in rois:
        if roi["class_name"] == class_name:
            mask |= geometry_to_mask(roi["geometry"], shape, pixel_size_um)
    return mask


def evaluate_reviewed_project(service, project_id: str) -> dict[str, Any]:
    project = service.db.get_project(project_id)
    recording = service.db.get_recording(project_id)
    rois = service.db.list_rois(project_id)
    primary = [
        roi
        for roi in rois
        if roi["class_name"] in CLASSES and roi["source"] != "automatic"
        or (
            roi["source"] == "automatic"
            and roi["class_name"] in CLASSES
        )
    ]
    truth = [
        roi
        for roi in primary
        if roi["status"] == "accepted" and roi["visible"]
    ]
    automatic = [roi for roi in primary if roi["source"] == "automatic"]
    assisted = [
        roi for roi in primary if roi["source"] in {"automatic", "olympus"}
    ]

    metrics = {}
    for class_name in CLASSES:
        truth_class = [roi for roi in truth if roi["class_name"] == class_name]
        auto_class = [
            roi for roi in automatic if roi["class_name"] == class_name
        ]
        assisted_class = [
            roi for roi in assisted if roi["class_name"] == class_name
        ]
        auto_tp = sum(roi["status"] == "accepted" for roi in auto_class)
        assisted_tp = sum(roi["status"] == "accepted" for roi in assisted_class)
        metrics[class_name] = {
            "automatic": _score_counts(
                auto_tp,
                sum(roi["status"] == "rejected" for roi in auto_class),
                len(truth_class) - auto_tp,
            ),
            "assisted": _score_counts(
                assisted_tp,
                sum(roi["status"] == "rejected" for roi in assisted_class),
                len(truth_class) - assisted_tp,
            ),
        }

    shape = (recording["height"], recording["width"])
    pixel_size = recording["pixel_size_um"] or 1.0
    geometry_metrics = {}
    for class_name in ("soma", "punctum"):
        predicted = _union_mask(automatic, class_name, shape, pixel_size)
        target = _union_mask(truth, class_name, shape, pixel_size)
        geometry_metrics[class_name] = mask_metrics(predicted, target)
    predicted_axons = _union_mask(automatic, "axon", shape, pixel_size)
    target_axons = _union_mask(truth, "axon", shape, pixel_size)
    geometry_metrics["axon"] = skeleton_metrics(
        predicted_axons,
        target_axons,
        tolerance_px=max(1, round(0.9 / pixel_size)),
    )

    unchanged_accepted = 0
    accepted_automatic = [
        roi for roi in automatic if roi["status"] == "accepted"
    ]
    with service.db.connect() as connection:
        for roi in accepted_automatic:
            first = connection.execute(
                """
                SELECT geometry_json FROM roi_revisions
                WHERE roi_id = ? AND revision = 1
                """,
                (roi["id"],),
            ).fetchone()
            if first and json.loads(first["geometry_json"]) == roi["geometry"]:
                unchanged_accepted += 1

    truth_counts = Counter(roi["class_name"] for roi in truth)
    manual_counts = Counter(
        roi["class_name"] for roi in truth if roi["source"] == "manual"
    )
    report = {
        "project_id": project_id,
        "project_name": project["name"],
        "source_name": Path(project["source_path"]).name,
        "parameters": project["parameters"],
        "truth_counts": dict(truth_counts),
        "automatic_prediction_counts": dict(
            Counter(roi["class_name"] for roi in automatic)
        ),
        "assisted_prediction_counts": dict(
            Counter(roi["class_name"] for roi in assisted)
        ),
        "manual_additions": dict(manual_counts),
        "object_metrics": metrics,
        "geometry_metrics": geometry_metrics,
        "accepted_automatic_unchanged": {
            "count": unchanged_accepted,
            "total": len(accepted_automatic),
            "fraction": unchanged_accepted / max(len(accepted_automatic), 1),
        },
        "review_effort": {
            "final_truth_rois": len(truth),
            "manual_rois_drawn": sum(manual_counts.values()),
            "fraction_not_drawn_manually": 1
            - sum(manual_counts.values()) / max(len(truth), 1),
        },
    }
    return report


def write_evaluation_report(
    service, project_id: str, output_dir: str | Path | None = None
) -> tuple[Path, Path]:
    report = evaluate_reviewed_project(service, project_id)
    project = service.db.get_project(project_id)
    destination = Path(output_dir or Path(project["project_dir"]) / "evaluation")
    destination.mkdir(parents=True, exist_ok=True)
    json_path = destination / "blind_evaluation_metrics.json"
    json_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    lines = [
        "# Blind Detection Evaluation",
        "",
        f"- Recording: `{report['source_name']}`",
        f"- Project: `{report['project_id']}`",
        "",
        "## Object metrics",
        "",
        "| Class | Mode | Precision | Recall | F1 | TP | FP | FN |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for class_name in CLASSES:
        for mode in ("automatic", "assisted"):
            item = report["object_metrics"][class_name][mode]
            lines.append(
                f"| {class_name} | {mode} | {item['precision']:.3f} | "
                f"{item['recall']:.3f} | {item['f1']:.3f} | "
                f"{item['true_positive']} | {item['false_positive']} | "
                f"{item['false_negative']} |"
            )
    lines += [
        "",
        "## Geometry",
        "",
        f"- Soma Dice: {report['geometry_metrics']['soma']['dice']:.3f}",
        f"- Punctum Dice: {report['geometry_metrics']['punctum']['dice']:.3f}",
        f"- Axon skeleton precision: "
        f"{report['geometry_metrics']['axon']['precision']:.3f}",
        f"- Axon skeleton recall: "
        f"{report['geometry_metrics']['axon']['recall']:.3f}",
        "",
        "## Review effort",
        "",
        f"- Final ROIs: {report['review_effort']['final_truth_rois']}",
        f"- Manually drawn ROIs: {report['review_effort']['manual_rois_drawn']}",
        f"- Fraction not drawn manually: "
        f"{report['review_effort']['fraction_not_drawn_manually']:.3f}",
    ]
    markdown_path = destination / "blind_evaluation_report.md"
    markdown_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return json_path, markdown_path
