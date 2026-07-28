from __future__ import annotations

import csv
import json
import math
import re
import zipfile
from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np
from openpyxl import Workbook
from openpyxl.chart import LineChart, Reference, ScatterChart, Series
from openpyxl.styles import Font, PatternFill
from PIL import Image
from pptx import Presentation as PowerPointPresentation
from pptx.enum.shapes import MSO_SHAPE
from pptx.dml.color import RGBColor
from pptx.util import Inches, Pt
from skimage import morphology

from .colors import (
    PRESENTATION_CLASSES,
    color_without_hash,
    roi_color,
)
from .geometry import (
    geometry_to_mask,
    local_ring,
    shifted_mask,
    split_polyline,
)
from .kinetics import KINETICS_HEADERS, kinetics_export_row
from .render import overlay_png
from .traces import default_baseline
from .zarr_compat import zarr


def _safe_number(value):
    if value is None:
        return None
    numeric = float(value)
    return numeric if math.isfinite(numeric) else None


def _finite_mean(values: np.ndarray) -> float | None:
    finite = np.asarray(values, dtype=float)
    finite = finite[np.isfinite(finite)]
    return float(finite.mean()) if finite.size else None


def _finite_median(values: np.ndarray) -> float | None:
    finite = np.asarray(values, dtype=float)
    finite = finite[np.isfinite(finite)]
    return float(np.median(finite)) if finite.size else None


def _finite_peak_index(values: np.ndarray, mask: np.ndarray | None = None) -> int | None:
    data = np.asarray(values, dtype=float)
    eligible = np.isfinite(data)
    if mask is not None:
        eligible &= np.asarray(mask, dtype=bool)
    indices = np.flatnonzero(eligible)
    if not indices.size:
        return None
    return int(indices[np.argmax(data[indices])])


def _sem(values: np.ndarray) -> float | None:
    finite = np.asarray(values, dtype=float)
    finite = finite[np.isfinite(finite)]
    if not finite.size:
        return None
    if finite.size == 1:
        return 0.0
    return float(finite.std(ddof=1) / math.sqrt(finite.size))


def _roi_metrics_row(project: dict, roi: dict, data: dict) -> list:
    metrics = data.get("metrics") or {}
    return [
        project["id"],
        project["name"],
        Path(project["source_path"]).name,
        roi["id"],
        roi["label"],
        roi["class_name"],
        _safe_number(data.get("f0")),
        _safe_number(metrics.get("baseline_corrected")),
        _safe_number(metrics.get("baseline_dff")),
        _safe_number(metrics.get("raw_amplitude")),
        _safe_number(metrics.get("dff_amplitude")),
        metrics.get("peak_frame"),
        _safe_number(metrics.get("peak_time_s")),
        _safe_number(metrics.get("t_half_s")),
        _safe_number(metrics.get("tau_decay_s")),
        _safe_number(data.get("baseline_start_s")),
        _safe_number(data.get("baseline_end_s")),
        _safe_number(metrics.get("stimulus_start_s")),
    ]


ROI_METRIC_HEADERS = [
    "project_id",
    "project_name",
    "source_file",
    "roi_id",
    "label",
    "class",
    "f0",
    "baseline_corrected",
    "baseline_dff",
    "raw_amplitude",
    "dff_amplitude",
    "peak_frame",
    "peak_time_s",
    "t_half_s",
    "tau_decay_s",
    "baseline_start_s",
    "baseline_end_s",
    "stimulus_start_s",
]


def _trace_column_names(rois: list[dict], prefix: str) -> dict[str, str]:
    counts: dict[str, int] = {}
    result = {}
    aliases = {"punctum": "synapse", "axon_segment": "neurite"}
    for roi in rois:
        class_name = aliases.get(roi["class_name"], roi["class_name"])
        class_name = re.sub(r"[^a-z0-9]+", "_", class_name.lower()).strip("_")
        label = re.sub(r"[^a-zA-Z0-9]+", "_", roi["label"]).strip("_") or "unlabeled"
        counts[class_name] = counts.get(class_name, 0) + 1
        result[roi["id"]] = (
            f"{prefix}_{class_name}{counts[class_name]}"
            f"__{label}__roi_{roi['id']}"
        )
    return result


def _write_wide_trace(
    sheet,
    traces: list[tuple[dict, dict]],
    value_key: str,
    prefix: str,
) -> tuple[list[str], list[list]]:
    names = _trace_column_names([roi for roi, _data in traces], prefix)
    headers = ["frame", "time_s"] + [names[roi["id"]] for roi, _data in traces]
    rows = []
    if traces:
        times = traces[0][1]["time_s"]
        for frame, time_s in enumerate(times):
            rows.append(
                [frame, _safe_number(time_s)]
                + [_safe_number(data[value_key][frame]) for _roi, data in traces]
            )
    sheet.append(headers)
    for cell in sheet[1]:
        cell.font = Font(color="FFFFFF", bold=True)
        cell.fill = PatternFill("solid", fgColor="28527A")
    for row in rows:
        sheet.append(row)
    sheet.freeze_panes = "C2"
    sheet.auto_filter.ref = sheet.dimensions
    sheet.column_dimensions["A"].width = 10
    sheet.column_dimensions["B"].width = 14
    return headers, rows


def _series_color(roi: dict, index: int) -> str:
    return color_without_hash(
        roi.get("color") or roi_color(roi["class_name"], index)
    )


def _add_trace_chart(
    sheet,
    traces: list[tuple[dict, dict]],
    row_count: int,
    column_count: int,
    title: str,
) -> None:
    if row_count < 1 or column_count < 3:
        return
    chart = LineChart()
    chart.title = title
    chart.x_axis.title = "Time (s)"
    chart.y_axis.title = "Fluorescence intensity" if title.startswith("Raw") else "dF/F"
    chart.style = 13
    chart.height = 11
    chart.width = 24
    data = Reference(
        sheet,
        min_col=3,
        max_col=column_count,
        min_row=1,
        max_row=row_count + 1,
    )
    times = Reference(sheet, min_col=2, min_row=2, max_row=row_count + 1)
    chart.add_data(data, titles_from_data=True)
    chart.set_categories(times)
    class_counts: dict[str, int] = {}
    for series, (roi, _data) in zip(chart.series, traces):
        class_name = roi["class_name"]
        color_index = class_counts.get(class_name, 0)
        class_counts[class_name] = color_index + 1
        series.graphicalProperties.line.solidFill = _series_color(roi, color_index)
        series.graphicalProperties.line.width = 22000
    sheet.add_chart(chart, f"A{row_count + 4}")


def _append_kinetics_sheet(workbook: Workbook, traces: list[tuple[dict, dict]]) -> None:
    sheet = workbook.create_sheet("Kinetics")
    sheet.append(KINETICS_HEADERS)
    for cell in sheet[1]:
        cell.font = Font(color="FFFFFF", bold=True)
        cell.fill = PatternFill("solid", fgColor="28527A")
    for roi, data in traces:
        for item in data.get("kinetics") or []:
            sheet.append(kinetics_export_row(roi, item))
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions


def _geometry_center(geometry: dict) -> np.ndarray:
    if geometry.get("center"):
        return np.asarray(geometry["center"], dtype=float)
    points = np.asarray(geometry.get("points", [[0, 0]]), dtype=float)
    return points.mean(axis=0)


def _orient_axon_from_soma(
    points: list[list[float]], somas: list[dict]
) -> tuple[np.ndarray, dict | None]:
    path = np.asarray(points, dtype=float)
    if len(path) < 2 or not somas:
        return path, None
    soma = min(
        somas,
        key=lambda item: min(
            np.linalg.norm(path[0] - _geometry_center(item["geometry"])),
            np.linalg.norm(path[-1] - _geometry_center(item["geometry"])),
        ),
    )
    center = _geometry_center(soma["geometry"])
    if np.linalg.norm(path[-1] - center) < np.linalg.norm(path[0] - center):
        path = path[::-1]
    return path, soma


def _distance_along_path(path: np.ndarray, point: np.ndarray) -> float:
    if len(path) < 2:
        return 0.0
    cumulative = 0.0
    best_distance = float("inf")
    best_position = 0.0
    for start, end in zip(path[:-1], path[1:]):
        vector = end - start
        length = float(np.linalg.norm(vector))
        if length <= 0:
            continue
        fraction = float(np.clip(np.dot(point - start, vector) / (length * length), 0, 1))
        projection = start + fraction * vector
        distance = float(np.linalg.norm(point - projection))
        if distance < best_distance:
            best_distance = distance
            best_position = cumulative + fraction * length
        cumulative += length
    return best_position


def _axon_distance_rows(
    rois: list[dict],
    trace_by_id: dict[str, dict],
    pixel_size_um: float,
    events: list[dict],
) -> list[list]:
    soma_rois = [
        roi for roi in rois
        if roi["class_name"] == "soma" and roi["status"] != "rejected"
    ]
    axons = {
        roi["id"]: roi for roi in rois
        if roi["class_name"] == "axon" and roi["status"] != "rejected"
    }
    children: dict[str, list[dict]] = {}
    for roi in rois:
        if (
            roi["class_name"] == "axon_segment"
            and roi["status"] != "rejected"
            and roi.get("parent_id") in axons
            and roi["id"] in trace_by_id
        ):
            children.setdefault(roi["parent_id"], []).append(roi)
    stimulus_s = float(events[0]["start_s"]) if events else None
    rows = []
    for axon_id, segments in children.items():
        axon = axons[axon_id]
        path, soma = _orient_axon_from_soma(
            axon["geometry"].get("points", []), soma_rois
        )
        measured = []
        for segment in segments:
            center = _geometry_center(segment["geometry"])
            distance_um = _distance_along_path(path, center) * pixel_size_um
            data = trace_by_id[segment["id"]]
            times = np.asarray(data["time_s"], dtype=float)
            raw = np.asarray(data["raw"], dtype=float)
            corrected = np.asarray(data["corrected"], dtype=float)
            dff = np.asarray(data["dff"], dtype=float)
            baseline = (
                times <= stimulus_s
                if stimulus_s is not None
                else np.arange(len(times)) < max(2, round(len(times) * 0.2))
            )
            post = times >= stimulus_s if stimulus_s is not None else ~baseline
            peak_index = _finite_peak_index(dff, post)
            measured.append(
                [
                    axon["label"],
                    soma["label"] if soma else "",
                    segment["label"],
                    distance_um,
                    _finite_mean(raw[baseline]),
                    _finite_mean(corrected[baseline]),
                    float(dff[peak_index]) if peak_index is not None else None,
                    float(times[peak_index]) if peak_index is not None else None,
                    _finite_mean(dff[post]) if post.any() else None,
                ]
            )
        rows.extend(sorted(measured, key=lambda row: row[3]))
    return rows


def _virtual_axon_distance_rows(
    project: dict,
    recording: dict,
    rois: list[dict],
    events: list[dict],
) -> list[list]:
    somas = [roi for roi in rois if roi["class_name"] == "soma"]
    axons = [roi for roi in rois if roi["class_name"] == "axon"]
    if not axons:
        return []
    pixel_size_um = recording["pixel_size_um"] or 1.0
    segment_length_px = 5.0 / max(pixel_size_um, 1e-6)
    timestamps = np.asarray(recording["timestamps_s"], dtype=float)
    stimulus_s = float(events[0]["start_s"]) if events else None
    store_path = str(Path(project["project_dir"]) / "movie.zarr")
    shape = (recording["height"], recording["width"])
    occupied = np.zeros(shape, dtype=bool)
    for roi in rois:
        occupied |= geometry_to_mask(roi["geometry"], shape, pixel_size_um)
    inner_px = max(2, int(round(0.5 / max(pixel_size_um, 1e-6))))
    outer_px = max(inner_px + 2, int(round(2.0 / max(pixel_size_um, 1e-6))))
    global_background = ~morphology.dilation(
        occupied,
        morphology.disk(max(3, int(round(2.0 / pixel_size_um)))),
    )
    descriptors = []
    for axon_number, axon in enumerate(axons, 1):
        path, soma = _orient_axon_from_soma(
            axon["geometry"].get("points", []), somas
        )
        soma_label = soma["label"] if soma else "no soma"
        axon_name = f"Axon {axon_number} ({axon['label']}, nearest {soma_label})"
        segments = split_polyline(path.tolist(), segment_length_px)
        cumulative_um = 0.0
        for index, points in enumerate(segments, 1):
            segment_path = np.asarray(points, dtype=float)
            length_um = float(
                np.linalg.norm(np.diff(segment_path, axis=0), axis=1).sum()
                * pixel_size_um
            )
            geometry = {
                "type": "polyline",
                "points": points,
                "width_um": axon["geometry"].get("width_um", 0.8),
            }
            mask = geometry_to_mask(geometry, shape, pixel_size_um)
            ring = local_ring(mask, inner_px, outer_px) & ~occupied
            descriptors.append(
                {
                    "axon": axon_name,
                    "soma": soma["label"] if soma else "",
                    "segment": f"{axon['label']} segment {index}",
                    "distance_um": cumulative_um + length_um / 2,
                    "mask": mask,
                    "background": ring if ring.any() else global_background,
                    "raw": [],
                    "bg": [],
                }
            )
            cumulative_um += length_um
    root = zarr.open_group(store_path, mode="r")
    movie = root["raw"]
    shifts = recording["shifts"]
    for frame_index in range(movie.shape[0]):
        frame = np.asarray(movie[frame_index], dtype=np.float32)
        inverse = (
            tuple(-value for value in shifts[frame_index])
            if shifts
            else (0.0, 0.0)
        )
        for descriptor in descriptors:
            mask = shifted_mask(descriptor["mask"], inverse)
            background = shifted_mask(descriptor["background"], inverse)
            descriptor["raw"].append(
                _finite_mean(frame[mask]) if mask.any() else None
            )
            descriptor["bg"].append(
                _finite_mean(frame[background]) if background.any() else None
            )
    baseline_window = default_baseline(timestamps, events)
    baseline = (
        timestamps < stimulus_s
        if stimulus_s is not None
        else np.arange(len(timestamps)) < max(2, round(len(timestamps) * 0.2))
    )
    if not baseline.any():
        baseline = (timestamps >= baseline_window[0]) & (
            timestamps <= baseline_window[1]
        )
    post = timestamps >= stimulus_s if stimulus_s is not None else ~baseline
    rows = []
    for descriptor in descriptors:
        raw = np.asarray(descriptor["raw"], dtype=float)
        corrected = raw - np.asarray(descriptor["bg"], dtype=float)
        f0 = _finite_mean(corrected[baseline])
        if f0 is None:
            dff = np.full_like(corrected, np.nan)
        else:
            denominator = abs(f0) if abs(f0) > 1e-9 else 1.0
            dff = (corrected - f0) / denominator
        peak_index = _finite_peak_index(dff, post)
        if peak_index is None:
            peak_index = _finite_peak_index(dff)
        rows.append(
            [
                descriptor["axon"],
                descriptor["soma"],
                descriptor["segment"],
                descriptor["distance_um"],
                _finite_mean(raw[baseline]),
                _finite_mean(corrected[baseline]),
                float(dff[peak_index]) if peak_index is not None else None,
                float(timestamps[peak_index]) if peak_index is not None else None,
                _finite_mean(dff[post]) if post.any() else None,
            ]
        )
    return rows


def _write_axon_profiles(sheet, distance_rows: list[list]) -> None:
    grouped: dict[str, list[list]] = {}
    for row in distance_rows:
        grouped.setdefault(row[0], []).append(row)
    headers = []
    for axon_name in grouped:
        headers.extend(
            [f"{axon_name} distance_um", f"{axon_name} peak_dff"]
        )
    sheet.append(headers or ["No accepted axons"])
    for cell in sheet[1]:
        cell.font = Font(color="FFFFFF", bold=True)
        cell.fill = PatternFill("solid", fgColor="28527A")
    maximum = max((len(rows) for rows in grouped.values()), default=0)
    for index in range(maximum):
        row_values = []
        for rows in grouped.values():
            if index < len(rows):
                row_values.extend([rows[index][3], rows[index][6]])
            else:
                row_values.extend([None, None])
        sheet.append(row_values)
    sheet.freeze_panes = "A2"
    if not grouped:
        return
    chart = ScatterChart()
    chart.scatterStyle = "lineMarker"
    chart.title = "Axon activation profile"
    chart.x_axis.title = "Distance from nearest soma along axon (um)"
    chart.y_axis.title = "Peak dF/F after stimulation"
    for index, (axon_name, rows) in enumerate(grouped.items()):
        distance_column = 1 + index * 2
        response_column = distance_column + 1
        x_values = Reference(
            sheet, min_col=distance_column, min_row=2, max_row=len(rows) + 1
        )
        y_values = Reference(
            sheet, min_col=response_column, min_row=2, max_row=len(rows) + 1
        )
        series = Series(y_values, x_values, title=axon_name)
        series.marker.symbol = "circle"
        series.marker.size = 6
        series.graphicalProperties.line.solidFill = color_without_hash(
            roi_color("axon", index)
        )
        series.graphicalProperties.line.width = 24000
        chart.series.append(series)
    chart.height = 10
    chart.width = 18
    sheet.add_chart(chart, f"A{maximum + 4}")


def _write_trace_plot(
    traces: list[tuple[dict, dict]],
    value_key: str,
    title: str,
    y_label: str,
    events: list[dict],
    path: Path,
) -> None:
    fig, ax = plt.subplots(figsize=(9.2, 3.35), dpi=180)
    for index, (roi, data) in enumerate(traces):
        values = np.asarray(data[value_key], dtype=float)
        ax.plot(
            data["time_s"],
            values,
            color=roi.get("color") or roi_color(roi["class_name"], index),
            linewidth=1.8,
            label=roi["label"],
        )
    for event in events:
        ax.axvline(
            float(event["start_s"]),
            color="#7b2cbf",
            linewidth=1.1,
            linestyle="--",
            alpha=0.75,
        )
    ax.set_title(title, fontsize=15, fontweight="bold", pad=8)
    ax.set_xlabel("Time (s)", fontsize=10, fontweight="bold")
    ax.set_ylabel(y_label, fontsize=10, fontweight="bold")
    ax.grid(axis="y", color="#8c8c8c", linewidth=0.8, alpha=0.55)
    ax.spines[["top", "right"]].set_visible(False)
    ax.tick_params(labelsize=8)
    if traces:
        ax.legend(
            loc="upper center",
            bbox_to_anchor=(0.5, -0.24),
            ncol=min(3, max(1, len(traces))),
            frameon=False,
            fontsize=7,
        )
    fig.subplots_adjust(left=0.1, right=0.99, top=0.86, bottom=0.3)
    fig.savefig(path, facecolor="white")
    plt.close(fig)


def _add_contained_picture(
    slide,
    path: Path,
    left: float,
    top: float,
    width: float,
    height: float,
) -> None:
    with Image.open(path) as image:
        image_ratio = image.width / max(image.height, 1)
    box_ratio = width / height
    if image_ratio >= box_ratio:
        picture_width = width
        picture_height = width / image_ratio
    else:
        picture_height = height
        picture_width = height * image_ratio
    x = left + (width - picture_width) / 2
    y = top + (height - picture_height) / 2
    slide.shapes.add_picture(
        str(path),
        Inches(x),
        Inches(y),
        width=Inches(picture_width),
        height=Inches(picture_height),
    )


def _new_summary_presentation() -> PowerPointPresentation:
    presentation = PowerPointPresentation()
    presentation.slide_width = Inches(13.333)
    presentation.slide_height = Inches(7.5)
    return presentation


def _add_summary_slide(
    presentation: PowerPointPresentation,
    project: dict,
    overlay_path: Path,
    raw_plot_path: Path,
    dff_plot_path: Path,
) -> None:
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    background = slide.background.fill
    background.solid()
    background.fore_color.rgb = RGBColor(255, 255, 255)

    title_box = slide.shapes.add_textbox(
        Inches(0.42), Inches(0.18), Inches(5.1), Inches(0.65)
    )
    paragraph = title_box.text_frame.paragraphs[0]
    paragraph.text = project["name"]
    paragraph.font.name = "Arial"
    paragraph.font.size = Pt(30)
    paragraph.font.bold = True
    paragraph.font.color.rgb = RGBColor(20, 33, 43)

    rule = slide.shapes.add_shape(
        MSO_SHAPE.RECTANGLE,
        Inches(5.65),
        Inches(0.48),
        Inches(7.25),
        Inches(0.015),
    )
    rule.fill.solid()
    rule.fill.fore_color.rgb = RGBColor(120, 128, 130)
    rule.line.fill.background()

    _add_contained_picture(slide, overlay_path, 0.35, 1.0, 5.15, 6.15)
    _add_contained_picture(slide, raw_plot_path, 5.65, 0.62, 7.35, 3.25)
    _add_contained_picture(slide, dff_plot_path, 5.65, 3.92, 7.35, 3.25)

    footer = slide.shapes.add_textbox(
        Inches(0.42), Inches(7.12), Inches(5.0), Inches(0.22)
    )
    footer_paragraph = footer.text_frame.paragraphs[0]
    footer_paragraph.text = Path(project["source_path"]).name
    footer_paragraph.font.name = "Arial"
    footer_paragraph.font.size = Pt(7)
    footer_paragraph.font.color.rgb = RGBColor(108, 123, 134)


def _build_summary_presentation(
    project: dict,
    overlay_path: Path,
    raw_plot_path: Path,
    dff_plot_path: Path,
    output_path: Path,
) -> None:
    presentation = _new_summary_presentation()
    _add_summary_slide(
        presentation,
        project,
        overlay_path,
        raw_plot_path,
        dff_plot_path,
    )
    presentation.save(output_path)


def _included_presentation_rois(rois: list[dict]) -> list[dict]:
    class_order = {"soma": 0, "axon": 1, "stim": 2}
    return sorted(
        (
            roi
            for roi in rois
            if (
                roi["visible"]
                and roi["status"] == "accepted"
                and roi["class_name"] in PRESENTATION_CLASSES
            )
        ),
        key=lambda roi: (
            class_order.get(roi["class_name"], 99),
            roi["label"].lower(),
        ),
    )


def _rois_overlapping_recording(
    rois: list[dict],
    recording: dict,
) -> list[dict]:
    shape = (recording["height"], recording["width"])
    pixel_size_um = recording["pixel_size_um"] or 1.0
    return [
        roi
        for roi in rois
        if geometry_to_mask(roi["geometry"], shape, pixel_size_um).any()
    ]


def _measure_presentation_traces(
    service: "PipelineService",
    project_id: str,
    included_rois: list[dict],
) -> list[tuple[dict, dict]]:
    traces = []
    for roi in included_rois:
        trace = service.get_or_measure_trace(project_id, roi["id"])
        traces.append((roi, trace["data"]))
    return traces


def _prepare_summary_assets(
    service: "PipelineService",
    project_id: str,
) -> dict | None:
    project = service.db.get_project(project_id)
    recording = service.db.get_recording(project_id)
    events = service.db.list_events(project_id)
    included_rois = _included_presentation_rois(
        service._ensure_roi_colors(project_id)
    )
    included_rois = _rois_overlapping_recording(included_rois, recording)
    if not included_rois:
        return None
    traces = _measure_presentation_traces(service, project_id, included_rois)
    export_dir = Path(project["project_dir"]) / "export"
    export_dir.mkdir(parents=True, exist_ok=True)
    overlay_path = export_dir / "roi_overlay.png"
    raw_plot_path = export_dir / "raw_f_graph.png"
    dff_plot_path = export_dir / "dff_graph.png"
    overlay_path.write_bytes(
        overlay_png(
            str(Path(project["project_dir"]) / "movie.zarr"),
            included_rois,
            recording["pixel_size_um"] or 1.0,
        )
    )
    _write_trace_plot(
        traces,
        "raw",
        "Raw fluorescence traces",
        "Fluorescence intensity",
        events,
        raw_plot_path,
    )
    _write_trace_plot(
        traces,
        "dff",
        "dF/F traces",
        "dF/F",
        events,
        dff_plot_path,
    )
    return {
        "project": project,
        "recording": recording,
        "events": events,
        "included_rois": included_rois,
        "traces": traces,
        "overlay_path": overlay_path,
        "raw_plot_path": raw_plot_path,
        "dff_plot_path": dff_plot_path,
    }


def build_combined_presentation(
    service: "PipelineService",
) -> tuple[Path, int, int]:
    projects = []
    seen_sources = set()
    skipped = 0
    for row in service.db.list_projects():
        source_path = row["source_path"]
        if source_path in seen_sources:
            continue
        seen_sources.add(source_path)
        if row["status"] not in {"ready", "review"}:
            skipped += 1
            continue
        try:
            assets = _prepare_summary_assets(service, row["id"])
        except (KeyError, FileNotFoundError):
            skipped += 1
            continue
        if assets is None:
            skipped += 1
            continue
        projects.append(assets)
    projects.sort(
        key=lambda item: (
            str(Path(item["project"]["source_path"]).parent).lower(),
            Path(item["project"]["source_path"]).name.lower(),
        )
    )
    if not projects:
        raise ValueError(
            "No analyzed projects have accepted Soma, Axon, or Stim ROIs"
        )
    presentation = _new_summary_presentation()
    for assets in projects:
        _add_summary_slide(
            presentation,
            assets["project"],
            assets["overlay_path"],
            assets["raw_plot_path"],
            assets["dff_plot_path"],
        )
    output_path = service.config.instance_dir / "all_experiments_summary.pptx"
    presentation.save(output_path)
    return output_path, len(projects), skipped


def _write_header(sheet, headers: list[str]) -> None:
    sheet.append(headers)
    for cell in sheet[1]:
        cell.font = Font(color="FFFFFF", bold=True)
        cell.fill = PatternFill("solid", fgColor="28527A")


def _trace_label(project: dict, roi: dict) -> str:
    source = Path(project["source_path"]).stem
    label = re.sub(r"[^a-zA-Z0-9]+", "_", roi["label"]).strip("_") or "roi"
    return f"{source}__{roi['class_name']}__{label}__roi_{roi['id']}"


def _source_stem(project: dict) -> str:
    return Path(project["source_path"]).stem


def _write_mean_sem_sheet(
    sheet,
    traces: list[tuple[dict, dict, dict]],
    value_key: str,
) -> None:
    _write_header(sheet, ["frame", "mean", "sem", "n"])
    maximum = max((len(data[value_key]) for _project, _roi, data in traces), default=0)
    for frame in range(maximum):
        values = []
        for _project, _roi, data in traces:
            if frame < len(data[value_key]):
                values.append(data[value_key][frame])
        finite = np.asarray(values, dtype=float)
        finite = finite[np.isfinite(finite)]
        sheet.append(
            [
                frame,
                float(finite.mean()) if finite.size else None,
                _sem(finite),
                int(finite.size),
            ]
        )
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions


def _write_all_roi_graph_sheet(
    workbook: Workbook,
    traces: list[tuple[dict, dict, dict]],
) -> None:
    sheet = workbook.create_sheet("All ROI Graph")
    labels = [_trace_label(project, roi) for project, roi, _data in traces]
    _write_header(sheet, ["frame"] + labels)
    maximum = max((len(data["dff"]) for _project, _roi, data in traces), default=0)
    for frame in range(maximum):
        sheet.append(
            [frame]
            + [
                _safe_number(data["dff"][frame]) if frame < len(data["dff"]) else None
                for _project, _roi, data in traces
            ]
        )
    if maximum and traces:
        chart = LineChart()
        chart.title = "All selected ROI dF/F traces"
        chart.x_axis.title = "Frame"
        chart.y_axis.title = "dF/F"
        chart.height = 12
        chart.width = 24
        data_ref = Reference(
            sheet, min_col=2, max_col=len(traces) + 1, min_row=1, max_row=maximum + 1
        )
        frames_ref = Reference(sheet, min_col=1, min_row=2, max_row=maximum + 1)
        chart.add_data(data_ref, titles_from_data=True)
        chart.set_categories(frames_ref)
        sheet.add_chart(chart, f"A{maximum + 4}")


def _write_mean_sem_graph_sheet(workbook: Workbook) -> None:
    source = workbook["Mean SEM dF_F"]
    graph = workbook.create_sheet("Mean SEM Graph")
    _write_header(graph, ["frame", "mean", "mean_plus_sem", "mean_minus_sem"])
    for row in source.iter_rows(min_row=2, values_only=True):
        frame, mean, sem, _n = row
        graph.append(
            [
                frame,
                mean,
                mean + sem if mean is not None and sem is not None else None,
                mean - sem if mean is not None and sem is not None else None,
            ]
        )
    maximum = graph.max_row - 1
    if maximum > 0:
        chart = LineChart()
        chart.title = "Mean dF/F ± SEM"
        chart.x_axis.title = "Frame"
        chart.y_axis.title = "dF/F"
        chart.height = 12
        chart.width = 18
        data_ref = Reference(graph, min_col=2, max_col=4, min_row=1, max_row=maximum + 1)
        frames_ref = Reference(graph, min_col=1, min_row=2, max_row=maximum + 1)
        chart.add_data(data_ref, titles_from_data=True)
        chart.set_categories(frames_ref)
        for index, series in enumerate(chart.series):
            series.graphicalProperties.line.solidFill = (
                "087F76" if index == 0 else "9EC9C3"
            )
            series.graphicalProperties.line.width = 26000 if index == 0 else 13000
        graph.add_chart(chart, f"A{maximum + 4}")


def build_aggregate_export(
    service: "PipelineService",
    selected_roi_ids: list[str],
) -> Path:
    if not selected_roi_ids:
        raise ValueError("Select at least one ROI for aggregate export.")
    traces: list[tuple[dict, dict, dict]] = []
    for roi_id in selected_roi_ids:
        roi = service.db.get_roi(roi_id)
        if roi["class_name"] == "background":
            continue
        if not roi["visible"] or roi["status"] != "accepted":
            continue
        project = service.db.get_project(roi["project_id"])
        try:
            service.background_roi(project["id"])
            trace = service.get_or_measure_trace(project["id"], roi_id)
        except ValueError as exc:
            raise ValueError(
                f"{Path(project['source_path']).name}: {exc}"
            ) from exc
        traces.append((project, roi, trace["data"]))
    if not traces:
        raise ValueError("No selected accepted visible signal ROIs are available.")

    workbook = Workbook()
    trace_sheet = workbook.active
    trace_sheet.title = "Selected ROI Traces"
    trace_headers = [
        "project_id",
        "project_name",
        "source_file",
        "roi_id",
        "label",
        "class",
        "frame",
        "time_s",
        "raw",
        "manual_background",
        "corrected",
        "dff",
    ]
    _write_header(trace_sheet, trace_headers)
    for project, roi, data in traces:
        for frame, time_s in enumerate(data["time_s"]):
            trace_sheet.append(
                [
                    project["id"],
                    project["name"],
                    Path(project["source_path"]).name,
                    roi["id"],
                    roi["label"],
                    roi["class_name"],
                    frame,
                    _safe_number(time_s),
                    _safe_number(data["raw"][frame]),
                    _safe_number(data["manual_background"][frame]),
                    _safe_number(data["corrected"][frame]),
                    _safe_number(data["dff"][frame]),
                ]
            )
    trace_sheet.freeze_panes = "A2"
    trace_sheet.auto_filter.ref = trace_sheet.dimensions

    raw_sheet = workbook.create_sheet("Mean SEM Raw")
    _write_mean_sem_sheet(raw_sheet, traces, "corrected")
    dff_sheet = workbook.create_sheet("Mean SEM dF_F")
    _write_mean_sem_sheet(dff_sheet, traces, "dff")

    metric_sheet = workbook.create_sheet("ROI Metrics")
    _write_header(metric_sheet, ROI_METRIC_HEADERS)
    for project, roi, data in traces:
        metric_sheet.append(_roi_metrics_row(project, roi, data))
    metric_sheet.freeze_panes = "A2"
    metric_sheet.auto_filter.ref = metric_sheet.dimensions

    _write_all_roi_graph_sheet(workbook, traces)
    _write_mean_sem_graph_sheet(workbook)
    _append_kinetics_sheet(
        workbook,
        [(roi, data) for _project, roi, data in traces],
    )

    output_path = service.config.instance_dir / "saved_roi_mean_sem.xlsx"
    workbook.save(output_path)
    return output_path


def build_export(service: "PipelineService", project_id: str) -> Path:
    project = service.db.get_project(project_id)
    recording = service.db.get_recording(project_id)
    rois = service._ensure_roi_colors(project_id)
    events = service.db.list_events(project_id)
    project_dir = Path(project["project_dir"])
    export_dir = project_dir / "export"
    export_dir.mkdir(parents=True, exist_ok=True)
    source_stem = _source_stem(project)

    metadata_headers = [
        "roi_id",
        "label",
        "class",
        "color",
        "confidence",
        "status",
        "source",
        "parent_id",
        "revision",
        "geometry_json",
    ]

    included_rois = _rois_overlapping_recording(
        _included_presentation_rois(rois),
        recording,
    )
    overlay_path = export_dir / f"{source_stem}_roi_overlay.png"
    overlay_path.write_bytes(
        overlay_png(
            str(project_dir / "movie.zarr"),
            included_rois,
            recording["pixel_size_um"] or 1.0,
        )
    )
    trace_rows = []
    traces = _measure_presentation_traces(service, project_id, included_rois)
    for roi, data in traces:
        for index, time_s in enumerate(data["time_s"]):
            trace_rows.append(
                [
                    roi["id"],
                    roi["label"],
                    roi["class_name"],
                    index,
                    time_s,
                    data["raw"][index],
                    data["manual_background"][index],
                    data["local_background"][index],
                    data["global_background"][index],
                    data["corrected"][index],
                    data["dff"][index],
                    data["bleach_corrected"][index],
                ]
            )
    trace_headers = [
        "roi_id",
        "label",
        "class",
        "frame",
        "time_s",
        "raw",
        "manual_background",
        "local_background",
        "global_background",
        "corrected",
        "dff",
        "bleach_corrected",
    ]

    workbook = Workbook()
    raw_sheet = workbook.active
    raw_sheet.title = "Raw Traces"
    raw_headers, raw_rows = _write_wide_trace(raw_sheet, traces, "raw", "raw")
    _add_trace_chart(
        raw_sheet,
        traces,
        len(raw_rows),
        len(raw_headers),
        "Raw fluorescence traces",
    )
    dff_sheet = workbook.create_sheet("dF_F")
    dff_headers, dff_rows = _write_wide_trace(dff_sheet, traces, "dff", "dff")
    _add_trace_chart(
        dff_sheet,
        traces,
        len(dff_rows),
        len(dff_headers),
        "dF/F traces",
    )
    raw_plot_path = export_dir / f"{source_stem}_raw_f_graph.png"
    dff_plot_path = export_dir / f"{source_stem}_dff_graph.png"
    _write_trace_plot(
        traces,
        "raw",
        "Raw fluorescence traces",
        "Fluorescence intensity",
        events,
        raw_plot_path,
    )
    _write_trace_plot(
        traces,
        "dff",
        "dF/F traces",
        "dF/F",
        events,
        dff_plot_path,
    )

    traces_sheet = workbook.create_sheet("Long Traces")
    traces_sheet.append(trace_headers)
    for cell in traces_sheet[1]:
        cell.font = Font(color="FFFFFF", bold=True)
        cell.fill = PatternFill("solid", fgColor="28527A")
    for row in trace_rows:
        traces_sheet.append(row)
    traces_sheet.freeze_panes = "A2"

    metric_sheet = workbook.create_sheet("ROI Metrics")
    metric_sheet.append(ROI_METRIC_HEADERS)
    for cell in metric_sheet[1]:
        cell.font = Font(color="FFFFFF", bold=True)
        cell.fill = PatternFill("solid", fgColor="28527A")
    for roi, data in traces:
        metric_sheet.append(_roi_metrics_row(project, roi, data))
    metric_sheet.freeze_panes = "A2"
    metric_sheet.auto_filter.ref = metric_sheet.dimensions

    trace_map_sheet = workbook.create_sheet("Trace Map")
    trace_map_sheet.append(
        [
            "raw_column",
            "dff_column",
            "roi_id",
            "label",
            "class",
            "color",
            "status",
            "source",
        ]
    )
    for cell in trace_map_sheet[1]:
        cell.font = Font(color="FFFFFF", bold=True)
        cell.fill = PatternFill("solid", fgColor="28527A")
    raw_names = _trace_column_names(included_rois, "raw")
    dff_names = _trace_column_names(included_rois, "dff")
    for roi in included_rois:
        trace_map_sheet.append(
            [
                raw_names[roi["id"]],
                dff_names[roi["id"]],
                roi["id"],
                roi["label"],
                roi["class_name"],
                roi["color"],
                roi["status"],
                roi["source"],
            ]
        )
    trace_map_sheet.freeze_panes = "A2"
    trace_map_sheet.auto_filter.ref = trace_map_sheet.dimensions

    distance_headers = [
        "axon",
        "nearest_soma",
        "segment",
        "distance_from_soma_um",
        "baseline_raw",
        "baseline_corrected",
        "peak_dff",
        "peak_time_s",
        "mean_post_stim_dff",
    ]
    distance_rows = _virtual_axon_distance_rows(
        project,
        recording,
        included_rois,
        events,
    )
    distance_rows.sort(key=lambda row: (row[0], row[3]))
    distance_sheet = workbook.create_sheet("Axon Distance")
    _write_axon_profiles(distance_sheet, distance_rows)

    detail_sheet = workbook.create_sheet("Axon Segment Details")
    detail_sheet.append(distance_headers)
    for cell in detail_sheet[1]:
        cell.font = Font(color="FFFFFF", bold=True)
        cell.fill = PatternFill("solid", fgColor="28527A")
    for row in distance_rows:
        detail_sheet.append(
            [_safe_number(value) if isinstance(value, float) else value for value in row]
        )
    detail_sheet.freeze_panes = "A2"
    detail_sheet.auto_filter.ref = detail_sheet.dimensions

    roi_sheet = workbook.create_sheet("ROIs")
    roi_sheet.append(metadata_headers)
    for cell in roi_sheet[1]:
        cell.font = Font(color="FFFFFF", bold=True)
        cell.fill = PatternFill("solid", fgColor="28527A")
    for roi in rois:
        roi_sheet.append(
            [
                roi["id"],
                roi["label"],
                roi["class_name"],
                roi["color"],
                roi["confidence"],
                roi["status"],
                roi["source"],
                roi["parent_id"],
                roi["revision"],
                json.dumps(roi["geometry"]),
            ]
        )

    qc_sheet = workbook.create_sheet("QC")
    qc_sheet.append(["Metric", "Value"])
    qc_sheet.append(["Source", project["source_path"]])
    qc_sheet.append(["Frames", recording["frames"]])
    qc_sheet.append(["Pixel size (um)", recording["pixel_size_um"]])
    qc_sheet.append(["Accepted ROIs", sum(r["status"] == "accepted" for r in rois)])
    qc_sheet.append(
        [
            "Exported trace ROIs",
            len(included_rois),
        ]
    )
    qc_sheet.append(["Pending ROIs", sum(r["status"] == "pending" for r in rois)])
    qc_sheet.append(["Rejected ROIs", sum(r["status"] == "rejected" for r in rois)])
    _append_kinetics_sheet(workbook, traces)
    workbook_path = export_dir / f"{source_stem}_fluorescence_results.xlsx"
    workbook.save(workbook_path)

    zip_path = project_dir / f"{source_stem}_results.zip"
    export_paths = (
        workbook_path,
        overlay_path,
        raw_plot_path,
        dff_plot_path,
    )
    # XLSX and PNG files are already compressed, so storing them directly is faster.
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as archive:
        for path in export_paths:
            archive.write(path, path.name)
    return zip_path
