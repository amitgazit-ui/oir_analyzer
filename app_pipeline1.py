from __future__ import annotations

import traceback
from pathlib import Path

from flask import Flask, jsonify, render_template, request, send_file

from oir_pipeline import PipelineConfig, PipelineService
from oir_pipeline.service import CacheCorruptionError, IntegrityAcknowledgementRequired


app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 32 * 1024 * 1024
service = PipelineService(PipelineConfig.from_environment(Path(__file__).parent))


def api_error(exc: Exception, status: int = 400):
    traceback.print_exc()
    return jsonify({"error": str(exc)}), status


@app.get("/")
def index():
    return render_template("pipeline.html")


@app.get("/api/files")
def files():
    return jsonify(
        {
            "files": service.available_files(),
            "roots": [str(path) for path in service.config.data_roots],
        }
    )


@app.get("/api/projects")
def projects():
    return jsonify({"projects": service.db.list_projects()})


@app.get("/api/saved-analysis")
def saved_analysis():
    try:
        return jsonify(service.saved_analysis_payload())
    except Exception as exc:
        return api_error(exc, 500)


@app.post("/api/saved-analysis")
def save_analysis_roi():
    data = request.get_json(silent=True) or {}
    try:
        return jsonify(service.save_analysis_roi(data["roi_id"])), 201
    except Exception as exc:
        return api_error(exc)


@app.delete("/api/saved-analysis/<roi_id>")
def remove_analysis_roi(roi_id: str):
    try:
        return jsonify(service.remove_analysis_roi(roi_id))
    except Exception as exc:
        return api_error(exc)


@app.post("/api/aggregate/export")
def aggregate_export():
    try:
        from oir_pipeline.exports import build_aggregate_export

        data = request.get_json(silent=True) or {}
        roi_ids = data.get("roi_ids") or service.db.saved_analysis_roi_ids()
        path = build_aggregate_export(service, roi_ids)
        return jsonify(
            {
                "download_url": "/api/aggregate/download",
                "filename": path.name,
            }
        )
    except Exception as exc:
        return api_error(exc, 500)


@app.get("/api/aggregate/download")
def aggregate_download():
    try:
        path = service.config.instance_dir / "saved_roi_mean_sem.xlsx"
        if not path.exists():
            raise FileNotFoundError("No aggregate workbook has been created yet.")
        return send_file(path, as_attachment=True, download_name=path.name)
    except Exception as exc:
        return api_error(exc, 404)


@app.get("/api/roi-layouts")
def roi_layouts():
    return jsonify({"layouts": service.list_roi_layouts()})


@app.post("/api/projects")
def create_project():
    data = request.get_json(silent=True) or {}
    try:
        payload = service.create_project(
            data["source_path"],
            data.get("name"),
            int(data.get("channel", 0)),
            int(data.get("z_index", 0)),
        )
        return jsonify(payload), 201
    except Exception as exc:
        return api_error(exc)


@app.post("/api/projects/synthetic")
def create_synthetic():
    data = request.get_json(silent=True) or {}
    try:
        return jsonify(
            service.create_synthetic_project(int(data.get("seed", 7)))
        ), 201
    except Exception as exc:
        return api_error(exc)


@app.get("/api/projects/<project_id>")
def project(project_id: str):
    try:
        return jsonify(service.project_payload(project_id))
    except Exception as exc:
        return api_error(exc, 404)


@app.post("/api/projects/<project_id>/analyze")
def analyze(project_id: str):
    try:
        return jsonify(service.analyze_project(project_id))
    except Exception as exc:
        service.db.update_project(project_id, status="failed", error=str(exc))
        return api_error(exc, 500)


@app.get("/api/projects/<project_id>/preview.png")
def preview(project_id: str):
    try:
        return service.preview(project_id), 200, {"Content-Type": "image/png"}
    except Exception as exc:
        return api_error(exc, 404)


@app.get("/api/projects/<project_id>/overlay.png")
def overlay(project_id: str):
    try:
        return service.overlay(project_id), 200, {"Content-Type": "image/png"}
    except Exception as exc:
        return api_error(exc, 404)


@app.post("/api/projects/<project_id>/rois")
def add_roi(project_id: str):
    try:
        return jsonify(service.add_roi(project_id, request.get_json() or {})), 201
    except Exception as exc:
        return api_error(exc)


@app.post("/api/projects/<project_id>/roi-layouts")
def save_roi_layout(project_id: str):
    data = request.get_json(silent=True) or {}
    try:
        return jsonify(service.save_roi_layout(project_id, data.get("name"))), 201
    except Exception as exc:
        return api_error(exc)


@app.post("/api/projects/<project_id>/apply-roi-layout")
def apply_roi_layout(project_id: str):
    data = request.get_json(silent=True) or {}
    try:
        return jsonify(service.apply_roi_layout(project_id, data["layout_id"]))
    except Exception as exc:
        return api_error(exc)


@app.patch("/api/rois/<roi_id>")
def update_roi(roi_id: str):
    try:
        return jsonify(service.update_roi(roi_id, request.get_json() or {}))
    except Exception as exc:
        return api_error(exc)


@app.post("/api/projects/<project_id>/events")
def update_events(project_id: str):
    data = request.get_json(silent=True) or {}
    try:
        return jsonify({"events": service.set_events(project_id, data.get("events", []))})
    except Exception as exc:
        return api_error(exc)


@app.get("/api/projects/<project_id>/rois/<roi_id>/trace")
def trace(project_id: str, roi_id: str):
    try:
        start = request.args.get("baseline_start", type=float)
        end = request.args.get("baseline_end", type=float)
        baseline = (start, end) if start is not None and end is not None else None
        method = request.args.get("background", "local")
        if method not in {"local", "global"}:
            raise ValueError("Background must be local or global")
        return jsonify(service.get_or_measure_trace(project_id, roi_id, baseline, method))
    except CacheCorruptionError as exc:
        traceback.print_exc()
        return jsonify(
            {
                "error": str(exc),
                "code": "cache_corrupt",
                "repair_url": f"/api/projects/{project_id}/repair-cache",
            }
        ), 409
    except Exception as exc:
        return api_error(exc)


@app.post("/api/projects/<project_id>/axon-profile")
def axon_profile(project_id: str):
    try:
        return jsonify(service.axon_profile(project_id, request.get_json() or {}))
    except IntegrityAcknowledgementRequired as exc:
        traceback.print_exc()
        return jsonify(
            {
                "error": str(exc),
                "code": "integrity_acknowledgement_required",
                "integrity": exc.report,
            }
        ), 409
    except CacheCorruptionError as exc:
        traceback.print_exc()
        return jsonify(
            {
                "error": str(exc),
                "code": "cache_corrupt",
                "repair_url": f"/api/projects/{project_id}/repair-cache",
            }
        ), 409
    except Exception as exc:
        return api_error(exc)


@app.post("/api/projects/<project_id>/stimulation-protocol-preview")
def stimulation_protocol_preview(project_id: str):
    try:
        return jsonify(
            service.stimulation_protocol_preview(project_id, request.get_json() or {})
        )
    except Exception as exc:
        return api_error(exc)


@app.post("/api/projects/<project_id>/integrity-acknowledgement")
def acknowledge_integrity(project_id: str):
    data = request.get_json(silent=True) or {}
    try:
        return jsonify(
            service.acknowledge_integrity_warning(project_id, data.get("protocol"))
        )
    except Exception as exc:
        return api_error(exc)


@app.post("/api/projects/<project_id>/repair-cache")
def repair_cache(project_id: str):
    try:
        return jsonify(service.repair_project_cache(project_id))
    except Exception as exc:
        return api_error(exc, 500)


@app.post("/api/projects/<project_id>/export")
def export(project_id: str):
    try:
        from oir_pipeline.exports import build_export

        data = request.get_json(silent=True) or {}
        service.require_integrity_acknowledgement(project_id, data.get("protocol"))
        path = build_export(
            service,
            project_id,
            data.get("protocol"),
            data.get("axon_profile"),
        )
        return jsonify(
            {
                "download_url": f"/api/projects/{project_id}/download",
                "filename": path.name,
            }
        )
    except IntegrityAcknowledgementRequired as exc:
        traceback.print_exc()
        return jsonify(
            {
                "error": str(exc),
                "code": "integrity_acknowledgement_required",
                "integrity": exc.report,
            }
        ), 409
    except Exception as exc:
        return api_error(exc, 500)


@app.get("/api/projects/<project_id>/download")
def download(project_id: str):
    try:
        from oir_pipeline.exports import build_export

        project_data = service.db.get_project(project_id)
        source_stem = Path(project_data["source_path"]).stem
        path = Path(project_data["project_dir"]) / f"{source_stem}_results.zip"
        if not path.exists():
            path = build_export(service, project_id)
        return send_file(path, as_attachment=True, download_name=path.name)
    except Exception as exc:
        return api_error(exc, 404)


@app.post("/api/presentations")
def create_combined_presentation():
    try:
        from oir_pipeline.exports import build_combined_presentation

        path, slide_count, skipped_count = build_combined_presentation(service)
        return jsonify(
            {
                "download_url": "/api/presentations/download",
                "filename": path.name,
                "slide_count": slide_count,
                "skipped_count": skipped_count,
            }
        )
    except Exception as exc:
        return api_error(exc, 500)


@app.get("/api/presentations/download")
def download_combined_presentation():
    try:
        from oir_pipeline.exports import build_combined_presentation

        path = service.config.instance_dir / "all_experiments_summary.pptx"
        if not path.exists():
            path, _slide_count, _skipped_count = build_combined_presentation(service)
        return send_file(path, as_attachment=True, download_name=path.name)
    except Exception as exc:
        return api_error(exc, 404)


@app.get("/api/calibration")
def calibration():
    return jsonify(service.calibration_manifest())


if __name__ == "__main__":
    app.run(debug=True, port=5055, use_reloader=False)
