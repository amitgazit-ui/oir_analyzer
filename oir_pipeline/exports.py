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

from .axon_spatial import spatial_rows, spatial_slope_rows
from .colors import (
    PRESENTATION_CLASSES,
    color_without_hash,
    roi_color,
)
from .geometry import (
    geometry_to_mask,
)
from .integrity import warning_summary
from .kinetics import KINETICS_HEADERS, kinetics_export_row
from .kinetics import analyze_protocol_kinetics, protocol_from_payload
from .render import overlay_png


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


def _append_kinetics_sheet(
    workbook: Workbook,
    traces: list[tuple[dict, dict]],
    protocol_payload: dict | None = None,
) -> None:
    sheet = workbook.create_sheet("Kinetics")
    sheet.append(KINETICS_HEADERS)
    for cell in sheet[1]:
        cell.font = Font(color="FFFFFF", bold=True)
        cell.fill = PatternFill("solid", fgColor="28527A")
    for roi, data in traces:
        kinetics = data.get("kinetics") or []
        for item in kinetics:
            sheet.append(kinetics_export_row(roi, item))
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions


def _append_axon_traces_sheet(workbook: Workbook, profile: dict | None) -> None:
    if not profile or not profile.get("rois"):
        return
    sheet = workbook.create_sheet("Axon Traces")
    rois = profile["rois"]
    headers = ["frame", "time_s"]
    for item in rois:
        distance = float(item.get("distance_um", 0.0))
        label = item.get("axon_label") or "Axon"
        headers.append(f"{label} ROI {item['roi_number']} raw ({distance:g} µm)")
    for item in rois:
        distance = float(item.get("distance_um", 0.0))
        label = item.get("axon_label") or "Axon"
        headers.append(f"{label} ROI {item['roi_number']} dF/F ({distance:g} µm)")
    sheet.append(headers)
    for cell in sheet[1]:
        cell.font = Font(color="FFFFFF", bold=True)
        cell.fill = PatternFill("solid", fgColor="28527A")
    time = rois[0]["trace"]["time_s"] if rois else []
    for frame, time_s in enumerate(time):
        row = [frame, _safe_number(time_s)]
        row.extend(
            _safe_number(item["trace"]["raw"][frame])
            if frame < len(item["trace"]["raw"])
            else None
            for item in rois
        )
        row.extend(
            _safe_number(item["trace"]["dff"][frame])
            if frame < len(item["trace"]["dff"])
            else None
            for item in rois
        )
        sheet.append(row)
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions


AXON_SPATIAL_KINETICS_HEADERS = [
    "Segment ID",
    "Distance_um",
    "Cycle",
    "Peak_dFF",
    "Time_to_peak_s",
    "Decay_tau_s",
    "Decay_t_half_s",
    "Decay_R2",
    "Fit_status",
    "decay_fit_usable",
]

AXON_SPATIAL_SLOPE_HEADERS = [
    "axon_id",
    "axon_label",
    "cycle",
    "metric",
    "slope",
    "intercept",
    "R2",
    "n_segments_used",
    "regression_status",
]


def _safe_sheet_title(workbook: Workbook, title: str) -> str:
    cleaned = re.sub(r"[\[\]:*?/\\]", "_", title).strip() or "Axon"
    base = cleaned[:31]
    candidate = base
    suffix = 2
    while candidate in workbook.sheetnames:
        marker = f" {suffix}"
        candidate = f"{base[:31 - len(marker)]}{marker}"
        suffix += 1
    return candidate


def _append_axon_spatial_kinetics_sheet(
    workbook: Workbook,
    profile: dict | None,
) -> None:
    if not profile or not profile.get("rois"):
        return
    rows = spatial_rows(profile)
    grouped: dict[str, dict] = {}
    for item in rows:
        group = grouped.setdefault(
            item["axon_id"],
            {
                "label": item.get("axon_label") or item.get("axon_id") or "Axon",
                "rows": [],
            },
        )
        group["rows"].append(
            [
                item.get("segment_id"),
                _safe_number(item.get("distance_um")),
                item.get("cycle"),
                _safe_number(item.get("peak_dff")),
                _safe_number(item.get("time_to_peak_s")),
                _safe_number(item.get("decay_tau_s")),
                _safe_number(item.get("decay_t_half_s")),
                _safe_number(item.get("decay_r2")),
                item.get("fit_status"),
                bool(item.get("decay_fit_usable")),
            ]
        )
    for group in grouped.values():
        rows = group["rows"]
        if not rows:
            continue
        axon_label = group["label"]
        rows.sort(key=lambda row: (row[2] or 0, row[1] or 0))
        sheet = workbook.create_sheet(
            _safe_sheet_title(workbook, f"{axon_label} Spatial Kinetics")
        )
        sheet["A1"] = axon_label
        sheet["A1"].font = Font(bold=True, size=14)
        sheet.append(AXON_SPATIAL_KINETICS_HEADERS)
        for cell in sheet[2]:
            cell.font = Font(color="FFFFFF", bold=True)
            cell.fill = PatternFill("solid", fgColor="28527A")
        for row in rows:
            sheet.append(row)
        sheet.freeze_panes = "A3"
        sheet.auto_filter.ref = f"A2:J{sheet.max_row}"

        cycle_ranges: dict[int, list[int]] = {}
        for row_index, row in enumerate(rows, 3):
            cycle = row[2]
            if cycle is None:
                continue
            cycle_ranges.setdefault(int(cycle), []).append(row_index)

        chart_specs = [
            ("Peak ΔF/F vs Distance", "Peak ΔF/F", 4, "J2"),
            ("Time to Peak vs Distance", "Time to peak (s)", 5, "J20"),
            ("Decay Tau vs Distance", "Decay tau (s)", 6, "J38"),
        ]
        for title, y_axis_title, value_col, anchor in chart_specs:
            chart = ScatterChart()
            chart.title = f"{axon_label} - {title}"
            chart.x_axis.title = "Distance along axon (µm)"
            chart.y_axis.title = y_axis_title
            chart.height = 11
            chart.width = 18
            chart.style = 13
            for cycle, indices in sorted(cycle_ranges.items()):
                start = min(indices)
                end = max(indices)
                xvalues = Reference(sheet, min_col=2, min_row=start, max_row=end)
                values = Reference(sheet, min_col=value_col, min_row=start, max_row=end)
                series = Series(values, xvalues, title=f"Cycle {cycle}")
                series.graphicalProperties.line.width = 22000
                chart.series.append(series)
            sheet.add_chart(chart, anchor)


def _append_axon_spatial_slopes_sheet(
    workbook: Workbook,
    profile: dict | None,
) -> None:
    rows = spatial_slope_rows(spatial_rows(profile))
    if not rows:
        return
    sheet = workbook.create_sheet(_safe_sheet_title(workbook, "Axon Spatial Slopes"))
    sheet.append(AXON_SPATIAL_SLOPE_HEADERS)
    for cell in sheet[1]:
        cell.font = Font(color="FFFFFF", bold=True)
        cell.fill = PatternFill("solid", fgColor="28527A")
    for row in rows:
        sheet.append(
            [
                row["axon_id"],
                row["axon_label"],
                row["cycle"],
                row["metric"],
                _safe_number(row["slope"]),
                _safe_number(row["intercept"]),
                _safe_number(row["R2"]),
                row["n_segments_used"],
                row["regression_status"],
            ]
        )
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions


def _append_aggregate_axon_sheets(
    workbook: Workbook,
    axon_profiles: list[tuple[dict, dict, dict]],
) -> None:
    if not axon_profiles:
        return
    metric_headers = [
        "project_id",
        "project_name",
        "source_file",
        "saved_axon_roi_id",
        "saved_axon_label",
        "axon_id",
        "axon_label",
        *AXON_SPATIAL_KINETICS_HEADERS,
    ]
    metric_sheet = workbook.create_sheet(
        _safe_sheet_title(workbook, "Saved Axon Spatial Metrics")
    )
    _write_header(metric_sheet, metric_headers)
    slope_sheet = workbook.create_sheet(
        _safe_sheet_title(workbook, "Saved Axon Spatial Slopes")
    )
    _write_header(
        slope_sheet,
        ["project_id", "project_name", "source_file", *AXON_SPATIAL_SLOPE_HEADERS],
    )
    slope_rows = []
    for project, roi, profile in axon_profiles:
        source_file = Path(project["source_path"]).name
        for row in spatial_rows(profile):
            metric_sheet.append(
                [
                    project["id"],
                    project["name"],
                    source_file,
                    roi["id"],
                    roi["label"],
                    row["axon_id"],
                    row["axon_label"],
                    row["segment_id"],
                    _safe_number(row["distance_um"]),
                    row["cycle"],
                    _safe_number(row["peak_dff"]),
                    _safe_number(row["time_to_peak_s"]),
                    _safe_number(row["decay_tau_s"]),
                    _safe_number(row["decay_t_half_s"]),
                    _safe_number(row["decay_r2"]),
                    row["fit_status"],
                    bool(row["decay_fit_usable"]),
                ]
            )
        for row in spatial_slope_rows(spatial_rows(profile)):
            slope_row = [
                project["id"],
                project["name"],
                source_file,
                row["axon_id"],
                row["axon_label"],
                row["cycle"],
                row["metric"],
                _safe_number(row["slope"]),
                _safe_number(row["intercept"]),
                _safe_number(row["R2"]),
                row["n_segments_used"],
                row["regression_status"],
            ]
            slope_rows.append(slope_row)
            slope_sheet.append(slope_row)
    for sheet in (metric_sheet, slope_sheet):
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
    summary_sheet = workbook.create_sheet(
        _safe_sheet_title(workbook, "Saved Axon Slope Mean SEM")
    )
    _write_header(
        summary_sheet,
        ["cycle", "metric", "mean_slope", "sem_slope", "n_axons"],
    )
    grouped: dict[tuple[int, str], list[float]] = {}
    for row in slope_rows:
        cycle = row[5]
        metric = row[6]
        slope = _safe_number(row[7])
        status = row[11]
        if cycle is None or slope is None or status != "Valid":
            continue
        grouped.setdefault((int(cycle), str(metric)), []).append(slope)
    for (cycle, metric), values in sorted(grouped.items()):
        array = np.asarray(values, dtype=float)
        summary_sheet.append(
            [
                cycle,
                metric,
                _safe_number(array.mean()),
                _sem(array),
                int(array.size),
            ]
        )
    summary_sheet.freeze_panes = "A2"
    summary_sheet.auto_filter.ref = summary_sheet.dimensions


def _axon_trace_plot_traces(profile: dict) -> list[tuple[dict, dict]]:
    traces = []
    for item in profile.get("rois", []):
        distance = float(item.get("distance_um", 0.0))
        label = item.get("axon_label") or "Axon"
        traces.append(
            (
                {
                    "label": f"{label} ROI {item['roi_number']}, {distance:g} µm",
                    "class_name": "axon",
                    "color": item.get("color"),
                },
                item["trace"],
            )
        )
    return traces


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
    baseline: tuple[float, float] | None = None,
) -> list[tuple[dict, dict]]:
    # One pass over the movie for every ROI that is not cached yet.
    measured = service.get_or_measure_traces(
        project_id, [roi["id"] for roi in included_rois], baseline=baseline,
    )
    return [(roi, trace["data"]) for roi, trace in zip(included_rois, measured)]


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
            included_rois + [r for r in service.db.list_rois(project_id) if r["class_name"] == "background"],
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
    protocol_payload: dict | None = None,
    axon_profile_payload: dict | None = None,
) -> Path:
    if not selected_roi_ids:
        raise ValueError("Select at least one ROI for aggregate export.")
    traces: list[tuple[dict, dict, dict]] = []
    axon_profiles: list[tuple[dict, dict, dict]] = []
    # Warm the trace cache with one movie pass per recording; the loop below
    # then reads from cache and still reports any per-ROI error as before.
    by_project: dict[str, list[str]] = {}
    for roi_id in selected_roi_ids:
        roi = service.db.get_roi(roi_id)
        if roi["class_name"] != "background" and roi["visible"] and roi["status"] == "accepted":
            by_project.setdefault(roi["project_id"], []).append(roi_id)
    for project_id, roi_ids in by_project.items():
        if len(roi_ids) > 1:
            try:
                service.get_or_measure_traces(project_id, roi_ids)
            except Exception:
                pass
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
            if roi["class_name"] == "axon":
                profile_payload = dict(axon_profile_payload or {})
                profile_payload["axon_roi_id"] = roi_id
                if protocol_payload is not None:
                    profile_payload["protocol"] = protocol_payload
                profile = service.axon_profile(project["id"], profile_payload)
                axon_profiles.append((project, roi, profile))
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
    _append_aggregate_axon_sheets(workbook, axon_profiles)

    output_path = service.config.instance_dir / "saved_roi_mean_sem.xlsx"
    workbook.save(output_path)
    return output_path


def build_export(
    service: "PipelineService",
    project_id: str,
    protocol_payload: dict | None = None,
    axon_profile_payload: dict | None = None,
    baseline: tuple[float, float] | None = None,
) -> Path:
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
            included_rois + [r for r in rois if r["class_name"] == "background"],
            recording["pixel_size_um"] or 1.0,
        )
    )
    trace_rows = []
    traces = _measure_presentation_traces(service, project_id, included_rois, baseline=baseline)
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
    axon_profile = None
    axon_raw_plot_path = export_dir / "Axon_Raw_Fluorescence_Traces.png"
    axon_dff_plot_path = export_dir / "Axon_DeltaF_over_F_Traces.png"
    if axon_profile_payload:
        axon_profile = service.axon_profile(project_id, axon_profile_payload)
        axon_plot_traces = _axon_trace_plot_traces(axon_profile)
        _write_trace_plot(
            axon_plot_traces,
            "raw",
            "Axon raw fluorescence traces",
            "Raw fluorescence",
            events,
            axon_raw_plot_path,
        )
        _write_trace_plot(
            axon_plot_traces,
            "dff",
            "Axon ΔF/F traces",
            "ΔF/F",
            events,
            axon_dff_plot_path,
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
    qc_sheet.append(["Timing provenance", json.dumps({k: project['metadata'].get(k) for k in ('timing_source', 'timing_kind', 'frame_interval_s')})])
    qc_sheet.append(["Frame indexing", "zero-based; baseline start inclusive, end exclusive; seconds"])
    qc_sheet.append(["Recorded events", json.dumps(events)])
    qc_sheet.append(["Signal processing", "raw - manual background; no bleaching or detrending"])
    for roi, data in traces:
        qc_sheet.append([roi['label'] + ' baseline', json.dumps(data.get('baseline'))])
        qc_sheet.append([roi['label'] + ' normalization', data.get('dff_warning') or 'Available'])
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
    integrity = service.integrity_report(project_id, protocol_payload)
    qc_sheet.append(["Integrity warning", "yes" if integrity.get("suspicious") else "no"])
    qc_sheet.append(["Integrity acknowledged", "yes" if integrity.get("acknowledged") else "no"])
    qc_sheet.append(["Expected protocol frames", integrity.get("expected_frames")])
    qc_sheet.append(["Detected movie frames", integrity.get("detected_frames")])
    qc_sheet.append(["Integrity warning summary", warning_summary(integrity)])
    qc_sheet.append(
        [
            "Kinetics potentially invalid",
            "yes" if integrity.get("potentially_invalid") else "no",
        ]
    )
    event_sheet = workbook.create_sheet("Event measurements")
    event_sheet.append(["roi_id", "event_number", "stimulus_start_s", "response_end_s_exclusive", "onset_latency_s", "peak_frame_index_0", "peak_time_s", "time_to_peak_s", "peak_dff", "status", "signal"])
    for roi, data in traces:
        for event in data.get('kinetics', []):
            event_sheet.append([roi['id'], event.get('stimulation_number'), event.get('stimulus_start_s'), event.get('response_end_s_exclusive'), _safe_number(event.get('onset_latency_s')), event.get('peak_frame'), _safe_number(event.get('peak_time_s')), _safe_number(event.get('time_to_peak_s')), _safe_number(event.get('peak_dff')), event.get('fit_status'), 'unmodified dff; baseline mean + 3 SD onset threshold'])
    event_sheet.freeze_panes = 'A2'
    _append_kinetics_sheet(workbook, traces, protocol_payload)
    _append_axon_traces_sheet(workbook, axon_profile)
    _append_axon_spatial_kinetics_sheet(workbook, axon_profile)
    _append_axon_spatial_slopes_sheet(workbook, axon_profile)
    workbook_path = export_dir / f"{source_stem}_fluorescence_results.xlsx"
    workbook.save(workbook_path)

    zip_path = project_dir / f"{source_stem}_results.zip"
    export_paths = [
        workbook_path,
        overlay_path,
        raw_plot_path,
        dff_plot_path,
    ]
    if axon_profile:
        export_paths.extend([axon_raw_plot_path, axon_dff_plot_path])
    # XLSX and PNG files are already compressed, so storing them directly is faster.
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as archive:
        for path in export_paths:
            archive.write(path, path.name)
    return zip_path
