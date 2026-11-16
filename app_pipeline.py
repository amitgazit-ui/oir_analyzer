from __future__ import annotations

import traceback
import uuid
from collections import OrderedDict
from threading import Lock
from pathlib import Path

from flask import Response, Flask, jsonify, render_template, request, send_file

from oir_pipeline import PipelineConfig, PipelineService
from oir_pipeline.service import CacheCorruptionError, IntegrityAcknowledgementRequired


app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 32 * 1024 * 1024
app.config["MAX_FORM_PARTS"] = 1000
service = PipelineService(PipelineConfig.from_environment(Path(__file__).parent))
comparison_snapshots = OrderedDict()
comparison_lock = Lock()


def store_comparison(result):
    token = uuid.uuid4().hex
    result = dict(result, snapshot_id=token)
    with comparison_lock:
        comparison_snapshots[token] = result
        while len(comparison_snapshots) > 8:
            comparison_snapshots.popitem(last=False)
    return result


def comparison_result(options):
    from oir_pipeline.dashboard import compare
    token = options.get("snapshot_id")
    if token and token.startswith("saved:"):
        from oir_pipeline.analysis_store import load_analysis
        return load_analysis(service, token.removeprefix("saved:"))["result"]
    if token:
        with comparison_lock:
            result = comparison_snapshots.get(token)
        if result is None:
            raise ValueError("This comparison expired after a restart or newer comparisons. Reopen a saved analysis or press Compare again.")
        return result
    return compare(service, options)


def api_error(exc: Exception, status: int = 400):
    traceback.print_exc()
    return jsonify({"error": str(exc)}), status


@app.get("/")
def index():
    return render_template("pipeline.html")


@app.get("/dashboard")
def dashboard_page():
    return render_template("dashboard.html")


@app.get("/api/dashboard/catalog")
def dashboard_catalog():
    from oir_pipeline.dashboard import catalog
    return jsonify({"projects": catalog(service)})


@app.post("/api/dashboard/csv/preview")
def dashboard_csv_preview():
    from oir_pipeline.csv_import import preview
    try:
        content, filename = dashboard_upload_table()
        return jsonify(preview(content, filename,
                               request.form.get("sheet"), request.form.get("header_row", 1)))
    except Exception as exc:
        return api_error(exc)


@app.post("/api/dashboard/csv/import")
def dashboard_csv_import():
    import json
    from oir_pipeline.csv_import import save_import
    try:
        content, filename = dashboard_upload_table()
        result = save_import(service, content, filename,
                             json.loads(request.form.get("options", "{}")))
        return jsonify({"id": result["id"], "name": result["name"],
                        "trace_count": len(result["traces"])}), 201
    except Exception as exc:
        return api_error(exc)


def dashboard_upload_table():
    if request.form.get('upload_token'):
        from oir_pipeline.upload_bundle import staged_table
        return staged_table(service, request.form['upload_token'], request.form.get('entry_id'))
    upload = request.files.get('file')
    if upload is None:
        raise ValueError('Choose a CSV or XLSX file.')
    return upload.read(), upload.filename or 'experiment.csv'


@app.post('/api/dashboard/uploads')
def dashboard_upload_bundle():
    from oir_pipeline.upload_bundle import stage_bundle, MAX_BYTES
    from werkzeug.exceptions import RequestEntityTooLarge
    request.max_content_length = MAX_BYTES
    try:
        uploads = request.files.getlist('files')
        if not uploads:
            raise ValueError('Choose ZIP files or a folder of exported tables.')
        return jsonify(stage_bundle(service, uploads)), 201
    except RequestEntityTooLarge:
        return jsonify(error='Upload exceeds 256 MB. Choose a smaller folder or ZIP.'), 413
    except Exception as exc:
        return api_error(exc)


@app.post("/api/dashboard/trace-preview")
def dashboard_trace_preview():
    import io
    from oir_pipeline.trace_preview import export_preview
    try:
        options = request.get_json() or {}
        kind = options.get('format', 'png')
        mime = {'png':'image/png','svg':'image/svg+xml','csv':'text/csv','zip':'application/zip'}
        if kind not in mime:
            raise ValueError('Choose PNG, SVG, CSV or ZIP.')
        content = export_preview(service, options.get('roi_ids', []), kind)
        return send_file(io.BytesIO(content), mimetype=mime[kind], as_attachment=bool(options.get('download')),
                         download_name=f'selected_traces.{kind}')
    except Exception as exc:
        return api_error(exc)


@app.post("/api/dashboard/compare")
def dashboard_compare():
    from oir_pipeline.dashboard import compare
    try:
        result = compare(service, request.get_json() or {})
        return jsonify(store_comparison(result))
    except Exception as exc:
        return api_error(exc)


@app.post("/api/dashboard/export/<kind>")
def dashboard_export(kind):
    import io
    import json
    from oir_pipeline.dashboard import compare, plot, csv_export
    try:
        if kind not in {"png", "svg", "csv", "json", "zip"}:
            raise ValueError("Unsupported export format")
        options = request.get_json() or {}
        result = comparison_result(options)
        result = dict(result, options=dict(result["options"], view=options.get("view", "all"),
                                          hidden_roi_ids=options.get('hidden_roi_ids', result['options'].get('hidden_roi_ids', []))))
        if kind == "zip":
            from oir_pipeline.analysis_store import result_package
            content = result_package([{"name": options.get("name") or "Group analysis", "result": result}])
            mime = "application/zip"
        elif kind in {"png", "svg"}:
            content = plot(result, kind)
            mime = "image/png" if kind == "png" else "image/svg+xml"
        else:
            content = (csv_export(result) if kind == "csv" else json.dumps(result, indent=2, allow_nan=False)).encode()
            mime = "text/csv" if kind == "csv" else "application/json"
        return send_file(io.BytesIO(content), mimetype=mime, as_attachment=True,
                         download_name=f"experiment_comparison.{kind}")
    except Exception as exc:
        return api_error(exc)


@app.get("/api/dashboard/analyses")
def dashboard_analyses():
    from oir_pipeline.analysis_store import list_analyses
    return jsonify({"analyses": list_analyses(service)})


@app.post('/api/dashboard/dynamics-summary')
def dashboard_dynamics_summary():
    from oir_pipeline.dynamics import plot_summary
    try:
        result = comparison_result(request.get_json() or {})
        return Response(plot_summary(result), mimetype='image/png')
    except Exception as exc:
        return api_error(exc)


@app.post('/api/dashboard/fit-preview')
def dashboard_fit_preview():
    from oir_pipeline.dynamics import plot_fit
    try:
        options = request.get_json() or {}
        result = comparison_result(options)
        rows = result.get('dynamics_rows', []) + result.get('spatial', {}).get('rows', [])
        row = next((r for r in rows if r['roi_id'] == options.get('roi_id') and r['cycle'] == int(options.get('cycle', 1))), None)
        if row is None:
            raise ValueError('No saved dynamics for that ROI and event. Recalculate the analysis if it predates dynamics support.')
        return Response(plot_fit(row), mimetype='image/png')
    except Exception as exc:
        return api_error(exc)


@app.post('/api/dashboard/spatial-preview')
def dashboard_spatial_preview():
    from oir_pipeline.spatial_review import plot_spatial
    try:
        options = request.get_json() or {}
        result = comparison_result(options)
        if not result.get('spatial'):
            raise ValueError('Enable spatial dynamics when comparing drawn axon ROIs.')
        content = plot_spatial(result['spatial'], options.get('axon_id'), options.get('cycle'), metric=options.get('metric', 'time_to_peak_s'))
        return Response(content, mimetype='image/png')
    except Exception as exc:
        return api_error(exc)


@app.post('/api/dashboard/spatial-selection')
def dashboard_spatial_selection():
    import copy
    from oir_pipeline.spatial_review import select_segments
    try:
        options = request.get_json() or {}
        result = copy.deepcopy(comparison_result(options))
        if not result.get('spatial'):
            raise ValueError('This analysis has no saved spatial measurements.')
        spatial = select_segments(result['spatial'], options.get('segment_ids', []))
        result['spatial'] = spatial
        result['options']['excluded_spatial_segment_ids'] = [s['id'] for s in spatial['segments'] if s['id'] not in spatial['selected_segment_ids']]
        return jsonify(store_comparison(result))
    except Exception as exc:
        return api_error(exc)


@app.get("/api/dashboard/analyses/<identifier>")
def dashboard_load_analysis(identifier):
    from oir_pipeline.analysis_store import load_analysis
    try:
        analysis = load_analysis(service, identifier)
        analysis["result"]["snapshot_id"] = "saved:" + identifier
        return jsonify(analysis)
    except Exception as exc:
        return api_error(exc)


@app.post("/api/dashboard/analyses")
def dashboard_save_analysis():
    from oir_pipeline.analysis_store import save_analysis
    try:
        options = request.get_json() or {}
        if not options.get("snapshot_id"):
            raise ValueError("Compare the selected ROIs before saving.")
        result = comparison_result(options)
        result = dict(result, options=dict(result['options'],
                      hidden_roi_ids=options.get('hidden_roi_ids', result['options'].get('hidden_roi_ids', []))))
        return jsonify(save_analysis(service, options.get("name"), result, options.get("id")))
    except Exception as exc:
        return api_error(exc)


@app.post("/api/dashboard/analyses-package")
def dashboard_analyses_package():
    import io
    from oir_pipeline.analysis_store import list_analyses, load_analysis, result_package
    try:
        identifiers = (request.get_json() or {}).get("analysis_ids")
        if identifiers is None:
            identifiers = [a["id"] for a in list_analyses(service)]
        if not identifiers:
            raise ValueError("Save at least one group analysis first.")
        data = result_package([load_analysis(service, identifier) for identifier in dict.fromkeys(identifiers)])
        return send_file(io.BytesIO(data), mimetype="application/zip", as_attachment=True, download_name="saved_experiment_groups.zip")
    except Exception as exc:
        return api_error(exc)


@app.post("/api/dashboard/profiles")
def dashboard_profiles():
    from oir_pipeline.experiments import save_profiles
    try:
        payload = request.get_json() or {}
        return jsonify(save_profiles(service, payload.get("recording_ids", []), payload.get("profile", {})))
    except Exception as exc:
        return api_error(exc)


@app.get("/api/files")
def files():
    return jsonify(
        {
            "files": service.available_files(),
            "roots": [str(path) for path in service.config.data_roots],
        }
    )


@app.post("/api/projects/<project_id>/background-suggestions")
def background_suggestions(project_id):
    try:
        return jsonify(service.suggest_background(project_id))
    except Exception as exc:
        return api_error(exc)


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


@app.delete("/api/saved-analysis")
def clear_analysis_rois():
    try:
        return jsonify(service.clear_analysis_rois())
    except Exception as exc:
        return api_error(exc)


@app.post("/api/aggregate/export")
def aggregate_export():
    try:
        from oir_pipeline.exports import build_aggregate_export

        data = request.get_json(silent=True) or {}
        roi_ids = data.get("roi_ids") or service.db.saved_analysis_roi_ids()
        path = build_aggregate_export(
            service,
            roi_ids,
            protocol_payload=data.get("protocol"),
            axon_profile_payload=data.get("axon_profile"),
        )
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
        if data.get("channel") == "both":
            payloads = service.create_channel_projects(
                data["source_path"], data.get("name"),
                z_index=int(data.get("z_index", 0)),
                frame_interval_s=data.get("frame_interval_s"),
                timing_source=data.get("timing_source"),
            )
            return jsonify({**payloads[0], "channel_projects": [p["project"] for p in payloads]}), 201
        payload = service.create_project(
            data["source_path"],
            data.get("name"),
            int(data.get("channel", 0)),
            int(data.get("z_index", 0)),
            frame_interval_s=data.get("frame_interval_s"),
            timing_source=data.get("timing_source"),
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


@app.get("/api/projects/<project_id>/frames/<int:frame_index>.png")
def movie_frame(project_id, frame_index):
    from oir_pipeline.render import frame_png
    try:
        project = service.db.get_project(project_id)
        recording = service.db.get_recording(project_id)
        return Response(frame_png(str(Path(project['project_dir']) / 'movie.zarr'), frame_index, recording['shifts']), mimetype='image/png')
    except Exception as exc:
        return api_error(exc)


@app.post("/api/projects/<project_id>/details")
def save_project_details(project_id):
    try:
        data = request.get_json() or {}
        project = service.db.save_project_details(project_id, data.get("name"), data.get("notes"))
        return jsonify({"project": project})
    except Exception as exc:
        return api_error(exc)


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


@app.post("/api/projects/<project_id>/timing")
def update_timing(project_id):
    try:
        return jsonify(service.set_timing(project_id, request.get_json() or {}))
    except Exception as exc:
        return api_error(exc)


@app.get("/api/projects/<project_id>/rois/<roi_id>/trace")
def trace(project_id: str, roi_id: str):
    try:
        start = request.args.get("baseline_start", type=float)
        end = request.args.get("baseline_end", type=float)
        baseline = (start, end) if start is not None and end is not None else None
        method = request.args.get("background", "manual")
        if method != "manual":
            raise ValueError("Background must be manual; local/global estimates are diagnostic only")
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
        baseline = None
        if "baseline_start_s" in data or "baseline_end_s" in data:
            import math
            try:
                baseline = (float(data["baseline_start_s"]), float(data["baseline_end_s"]))
            except (KeyError, TypeError, ValueError):
                raise ValueError("Enter both baseline start and exclusive end in seconds.")
            if not all(map(math.isfinite, baseline)) or baseline[0] >= baseline[1]:
                raise ValueError("Baseline requires finite start < exclusive end, in seconds.")
        service.require_integrity_acknowledgement(project_id, data.get("protocol"))
        path = build_export(
            service,
            project_id,
            data.get("protocol"),
            data.get("axon_profile"),
            baseline=baseline,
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
