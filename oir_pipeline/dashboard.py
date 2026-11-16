"""Time-aligned comparisons; recordings, rather than individual ROIs, are replicates."""
from __future__ import annotations

import csv
import io
import numpy as np
from matplotlib.figure import Figure
from scipy.integrate import trapezoid
from .csv_import import imported_catalog, load_trace
from .experiments import profiles, validate_group, summarize_units
from .dynamics import event_dynamics, summarize as summarize_dynamics


def catalog(service):
    projects = []
    for project in service.db.list_projects():
        rois = service.db.list_rois(project["id"], include_hidden=False)
        backgrounds = [r for r in rois if r["status"] == "accepted" and r["class_name"] == "background"]
        reason = None
        if not backgrounds:
            reason = "No accepted, visible Background ROI in this saved project. Open this exact project in analysis to check its ROI classification, or import its Excel/CSV traces."
        elif len(backgrounds) > 1:
            reason = "Multiple accepted Background ROIs in this saved project. Keep one background selected for analysis."
        projects.append({"id": project["id"], "name": project["name"], "source": project["source_path"],
                         "unavailable_reason": reason, "notes": project.get("metadata", {}).get("experiment_notes", ""),
                         "rois": [{"id": r["id"], "label": r["label"], "class_name": r["class_name"]}
                                  for r in rois if r["status"] == "accepted" and r["class_name"] != "background"]})
    result = projects + imported_catalog(service)
    labels = profiles(service)
    for project in result:
        project["profile"] = labels.get(project["id"], {})
    return result


def clean(value):
    if isinstance(value, dict):
        return {k: clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean(v) for v in value]
    if isinstance(value, (float, np.floating)) and not np.isfinite(value):
        return None
    return value


def _prefetch_traces(service, ids, options, start, end, measured):
    """Measure all uncached selected ROIs with one movie pass per recording.

    Uses the same cache key the per-ROI loop in _compare uses. Anything
    unusual (missing events, invalid ROI, ...) is left to that loop so users
    get exactly the same validation messages as before.
    """
    if not hasattr(service, "get_or_measure_traces"):
        return
    groups = {}
    for rid in ids:
        if rid.startswith("csv:"):
            continue
        try:
            roi = service.db.get_roi(rid)
            if roi["status"] != "accepted" or not roi["visible"] or roi["class_name"] == "background":
                continue
            pid = roi["project_id"]
            events = sorted(service.db.list_events(pid), key=lambda e: float(e["start_s"]))
            time = service.db.get_recording(pid)["timestamps_s"]
            cycle = int(options.get("cycle_index", 0))
            offset = float(events[cycle]["start_s"]) if options.get("alignment", "start") == "stimulus" else time[0]
            baseline_offset = float(events[0]["start_s"]) if options.get("cycle_mode") in {"separate", "average"} else offset
            baseline = (float(start + baseline_offset), float(end + baseline_offset))
        except Exception:
            continue
        if (rid,) + baseline not in measured:
            groups.setdefault((pid, baseline), []).append(rid)
    for (pid, baseline), roi_ids in groups.items():
        if len(roi_ids) < 2:
            continue
        try:
            traces = service.get_or_measure_traces(pid, roi_ids, baseline)
        except Exception:
            continue
        for rid, trace in zip(roi_ids, traces):
            measured[(rid,) + baseline] = trace["data"]


def _compare(service, options, measured=None):
    ids = list(dict.fromkeys(options.get("roi_ids", [])))
    if not ids:
        raise ValueError("Select at least one accepted ROI.")
    alignment = options.get("alignment", "start")
    if alignment not in {"start", "stimulus"}:
        raise ValueError("Unknown alignment.")
    start, end = float(options.get("baseline_start", 0)), float(options.get("baseline_end", 10))
    if not np.isfinite([start, end]).all() or end <= start:
        raise ValueError("Baseline end must be greater than its start.")
    groups, audits, warnings, dynamics_rows = {}, [], [], []
    labels = profiles(service)
    selected_profiles, provenance = {}, {}
    classes = set()
    recordings = {}
    measured = {} if measured is None else measured
    _prefetch_traces(service, ids, options, start, end, measured)
    for rid in ids:
        imported = rid.startswith("csv:")
        csv_data = csv_trace = None
        if imported:
            csv_data, csv_trace = load_trace(service, rid)
            pid = "csv:" + csv_data["id"]
            project = {"name": csv_data["name"] + " [" + csv_data.get("format", "CSV") + "]"}
            roi = {"label": csv_trace["label"], "class_name": csv_trace.get("class_name", "imported")}
            recording = {"timestamps_s": csv_trace["time_s"]}
            events = ([{"start_s": csv_data["stimulus_s"]}] if csv_data["stimulus_s"] is not None else [])
        else:
            roi = service.db.get_roi(rid)
            if roi["status"] != "accepted" or not roi["visible"] or roi["class_name"] == "background":
                raise ValueError("Only accepted, visible signal ROIs can be compared.")
            pid = roi["project_id"]
            if pid not in recordings:
                recordings[pid] = (service.db.get_project(pid), service.db.get_recording(pid), service.db.list_events(pid))
            project, recording, events = recordings[pid]
        selected_profiles[pid] = labels.get(pid, {})
        provenance[pid] = {"source": csv_data["source"] if imported else project.get("source_path"),
                           "events": events, "timing_source": "Imported table time mapping" if imported else project.get("metadata", {}).get("timing_source"),
                           "timestamps_s": recording["timestamps_s"]}
        classes.add(roi.get("class_name", "imported"))
        validate_group(list(selected_profiles.values()), options.get("strict_group", False))
        if options.get("strict_group") and len(classes) > 1:
            raise ValueError("Choose one ROI structure/channel at a time; soma, axon and imported unclassified traces stay separate.")
        time = np.asarray(recording["timestamps_s"], float)
        if len(time) < 2 or not np.isfinite(time).all() or np.any(np.diff(time) <= 0):
            raise ValueError(f"{project['name']}: timestamps must be finite and increasing.")
        if alignment == "stimulus" and not events:
            raise ValueError(f"{project['name']}: add a stimulation event before aligning to stimulus.")
        events = sorted(events, key=lambda e: float(e["start_s"]))
        cycle = int(options.get("cycle_index", 0))
        if alignment == "stimulus" and cycle >= len(events):
            raise ValueError(f"{project['name']}: cycle {cycle + 1} has no recorded event.")
        offset = float(events[cycle]["start_s"]) if alignment == "stimulus" else time[0]
        baseline_offset = float(events[0]["start_s"]) if options.get("cycle_mode") in {"separate", "average"} else offset
        t = time - offset
        mask = (time >= start + baseline_offset) & (time < end + baseline_offset)
        if options.get("cycle_mode") in {"separate", "average"} and cycle + 1 < len(events):
            if offset + float(options["response_end"]) >= float(events[cycle + 1]["start_s"]):
                raise ValueError(f"{project['name']}: response window reaches the next activation. Shorten response end.")
        already_dff = imported and csv_data["kind"] in {"dff", "percent"}
        if not already_dff and mask.sum() < 2:
            raise ValueError(f"{project['name']}: baseline must contain at least two frames.")
        if imported:
            data = {"corrected": csv_trace["values"]}
        else:
            try:
                key = (rid, float(start + baseline_offset), float(end + baseline_offset))
                if key not in measured:
                    measured[key] = service.get_or_measure_trace(pid, rid, key[1:])["data"]
                data = measured[key]
            except ValueError as exc:
                raise ValueError(f"{project['name']} / {roi['label']}: {exc}") from exc
        if not imported and data.get("dff_valid") is False:
            raise ValueError(data.get("dff_warning") or "Invalid normalization")
        corrected = np.asarray(data["corrected"], float)
        if not np.isfinite(corrected).all():
            raise ValueError(f"{project['name']} / {roi['label']}: non-finite fluorescence; inspect the trace first.")
        if already_dff:
            f0 = None
            y = corrected
            normalization = "Imported ΔF/F; original F₀ unavailable"
            warnings.append(f"{project['name']}: imported ΔF/F used unchanged; baseline controls do not renormalize it and original F₀ cannot be verified.")
        else:
            f0 = float(corrected[mask].mean())
            if f0 <= 0:
                raise ValueError(f"{project['name']} / {roi['label']}: F₀ is {f0:g}; a positive baseline is required.")
            y = (corrected - f0) / f0
            normalization = "Recalculated from fluorescence"
            if imported and csv_data["kind"] == "raw" and not csv_data["options"].get("background_column"):
                warnings.append(f"{project['name']}: ΔF/F calculated from raw fluorescence without background subtraction, as selected at import.")
        audits.append({"experiment": project["name"], "roi": roi["label"], "f0": f0,
                       "roi_id": rid, "recording_id": pid, "roi_revision": roi.get("revision"),
                       "baseline_frames": int(mask.sum()), "baseline_mean_dff": float(y[mask].mean()) if mask.any() else None,
                       "normalization": normalization,
                       "import_settings": csv_data["options"] if imported else None,
                       "source": csv_data["source"] if imported else project.get("source_path")})
        if data.get("potentially_invalid"):
            warnings.append(f"{project['name']}: recording integrity warning; inspect this recording before interpreting results.")
        if not already_dff and events and end + baseline_offset > min(float(e["start_s"]) for e in events):
            warnings.append(f"{project['name']}: baseline overlaps or follows stimulation.")
        group = groups.setdefault(pid, {"name": project["name"], "time": t, "ys": [], "roi_labels": [], "roi_ids": []})
        group["ys"].append(y)
        group["roi_labels"].append(roi["label"])
        group["roi_ids"].append(rid)
        if events:
            event = events[cycle] if alignment == 'stimulus' else events[0]
            event_index = cycle if alignment == 'stimulus' else 0
            absolute_start = float(options.get('response_start', max(0, end))) + offset
            absolute_end = float(options.get('response_end', time[-1]-offset)) + offset
            if absolute_end > float(event['start_s']):
                dynamics = event_dynamics(time, y, (start+baseline_offset, end+baseline_offset), event,
                                          max(0, absolute_start-float(event['start_s'])), absolute_end-float(event['start_s']),
                                          float(options.get('min_r2', .7)),
                                          float(events[event_index+1]['start_s']) if event_index+1 < len(events) else None,
                                          data.get('raw'), corrected)
                dynamics.update(roi_id=rid, roi=roi['label'], recording_id=pid, recording=project['name'], cycle=event_index+1, f0=f0)
                dynamics_rows.append(dynamics)
    lo = max(g["time"][0] for g in groups.values())
    hi = min(g["time"][-1] for g in groups.values())
    step = max(float(np.median(np.diff(g["time"]))) for g in groups.values())
    if options.get("cycle_mode") in {"separate", "average"}:
        lo, hi = max(lo, start), min(hi, float(options["response_end"]))
    if hi <= lo:
        raise ValueError("The selected recordings have no overlapping time range.")
    grid = np.arange(lo, hi + step * 1e-8, step)
    if len(grid) < 2:
        raise ValueError("Not enough shared time points to compare.")
    traces, roi_traces = [], []
    for pid, g in groups.items():
        y = np.interp(grid, g["time"], np.mean(g["ys"], axis=0))
        traces.append({"id": pid, "name": g["name"], "roi_count": len(g["ys"]), "values": y.tolist()})
        for rid, label, values in zip(g["roi_ids"], g["roi_labels"], g["ys"]):
            roi_traces.append({"id": rid, "recording_id": pid, "name": g["name"] + " / " + label,
                               "values": np.interp(grid, g["time"], values).tolist()})
    if not dynamics_rows:
        warnings.append('Event dynamics unavailable: review event timing and response windows. No events are inferred from peaks.')
    return dict(_summarize(grid, traces, roi_traces, audits, warnings, options, selected_profiles), recording_details=provenance,
                dynamics_rows=dynamics_rows,
                dynamics_summary=summarize_dynamics(dynamics_rows, selected_profiles, options.get('averaging_unit', 'recording')),
                dynamics_version=1)


def _summarize(grid, traces, roi_traces, audits, warnings, options, selected_profiles):
    units, unit = summarize_units(traces, selected_profiles, options.get("averaging_unit", "recording"))
    matrix = np.asarray(units)
    n = len(matrix)
    mean = matrix.mean(axis=0)
    sd = matrix.std(axis=0, ddof=1) if n > 1 else np.full(len(grid), np.nan)
    a = float(options.get("response_start", max(0, float(options.get("baseline_end", 10)))))
    b = float(options.get("response_end", grid[-1]))
    if not np.isfinite([a, b]).all() or b <= a:
        raise ValueError("Response end must be greater than its start.")
    region = (grid >= a) & (grid <= b)
    if region.sum() < 2:
        raise ValueError("Response window must contain at least two shared time points.")
    metrics = []
    for trace in traces:
        y = np.asarray(trace["values"])[region]
        x = grid[region]
        metrics.append({"experiment": trace["name"], "roi_count": trace["roi_count"],
                        "peak_dff": float(y.max()), "peak_time_s": float(x[y.argmax()]),
                        "mean_dff": float(y.mean()), "auc_dff_s": float(trapezoid(y, x))})
    if unit == "recordings":
        warnings.append("Recording-level SEM; culture independence is not established. Repeated recordings from one well are not biological replicates.")
    return clean({"time_s": grid.tolist(), "traces": traces, "roi_traces": roi_traces, "mean": mean.tolist(),
                  "sd": sd.tolist(), "sem": (sd / np.sqrt(n)).tolist(), "n": n,
                  "unit": unit, "recording_count": len(traces), "roi_count": len(roi_traces), "profiles": selected_profiles,
                  "audit": audits, "metrics": metrics, "warnings": sorted(set(warnings)),
                  "options": options, "response_actual": [float(grid[region][0]), float(grid[region][-1])],
                  "method": "ΔF/F = (F − F₀) / F₀; F = corrected fluorescence (manual background for OIR, selected background handling for CSV). Imported ΔF/F is used unchanged. Baseline includes start, excludes end. ROIs averaged within recording; " + ("recordings within well, then wells within culture. Cultures weighted equally." if unit == "cultures" else "recordings weighted equally.") + " Linear interpolation on shared time range at the coarsest median sampling interval. SEM uses n−1; undefined for n=1. Cycle views retain the same pre-first-activation F₀; cycles never increase n."})


def _compare_cycles(service, options):
    mode = options.get("cycle_mode", "single")
    if mode not in {"single", "separate", "average"}:
        raise ValueError("Unknown cycle mode.")
    if mode == "single":
        return _compare(service, options)
    if options.get("alignment") != "stimulus":
        raise ValueError("Cycle analysis requires stimulation alignment.")
    labels = profiles(service)
    counts = set()
    for rid in options.get("roi_ids", []):
        if rid.startswith("csv:"):
            data, _ = load_trace(service, rid)
            pid, count = "csv:" + data["id"], int(data["stimulus_s"] is not None)
        else:
            pid = service.db.get_roi(rid)["project_id"]
            count = len(service.db.list_events(pid))
        if labels.get(pid, {}).get("experiment_type") != "pacmn":
            raise ValueError("Repeated-cycle analysis is for PACmn recordings. Label these recordings first.")
        counts.add(count)
    if len(counts) != 1 or not counts or 0 in counts:
        raise ValueError("Select PACmn recordings with the same number of reviewed activation events. No cycles are inferred or dropped.")
    measured = {}
    results = [_compare(service, dict(options, cycle_index=i), measured) for i in range(counts.pop())]
    if mode == "separate":
        rows = [row for result in results for row in result['dynamics_rows']]
        return dict(results[0], cycles=results, dynamics_rows=rows,
                    dynamics_summary=summarize_dynamics(rows, results[0]['profiles'], options.get('averaging_unit','recording')))
    lo = max(r["time_s"][0] for r in results)
    hi = min(r["time_s"][-1] for r in results)
    step = max(float(np.median(np.diff(r["time_s"]))) for r in results)
    grid = np.arange(lo, hi + step * 1e-8, step)
    if len(grid) < 2:
        raise ValueError("Cycles have no shared sampled window.")
    def average_traces(key):
        output = []
        for index, trace in enumerate(results[0][key]):
            values = np.mean([np.interp(grid, r["time_s"], r[key][index]["values"]) for r in results], axis=0)
            output.append(dict(trace, values=values.tolist()))
        return output
    result = _summarize(grid, average_traces("traces"), average_traces("roi_traces"), results[0]["audit"],
                        sum((r["warnings"] for r in results), []), options, results[0]["profiles"])
    rows = [row for result in results for row in result['dynamics_rows']]
    return dict(result, averaged_cycle_count=len(results), recording_details=results[0]["recording_details"],
                dynamics_rows=rows, dynamics_version=1,
                dynamics_summary=summarize_dynamics(rows, results[0]['profiles'], options.get('averaging_unit','recording'), True))


def compare(service, options):
    # Validate selection metadata before the potentially expensive movie pass.
    selected, classes = {}, set()
    for rid in dict.fromkeys(options.get('roi_ids', [])):
        if rid.startswith('csv:'):
            data, trace = load_trace(service, rid)
            selected['csv:' + data['id']] = None
            classes.add(trace.get('class_name', data['kind']))
        else:
            roi = service.db.get_roi(rid)
            if roi['status'] != 'accepted' or not roi['visible'] or roi['class_name'] == 'background':
                raise ValueError('Only accepted, visible signal ROIs can be compared.')
            selected[roi['project_id']] = None
            classes.add(roi['class_name'])
    if not selected:
        raise ValueError('Select at least one accepted ROI.')
    labels = profiles(service)
    chosen = [labels.get(pid, {}) for pid in selected]
    validate_group(chosen, options.get('strict_group', False))
    if options.get('strict_group') and len(classes) > 1:
        raise ValueError('Choose one ROI structure/channel at a time; soma, axon and imported unclassified traces stay separate.')
    if options.get('averaging_unit') == 'culture' and any(not p.get('culture') or not p.get('well') for p in chosen):
        raise ValueError('Culture averaging needs culture and well IDs for every selected recording. Use recording summaries for older data.')
    result = _compare_cycles(service, options)
    if options.get('include_spatial'):
        from .spatial_review import build_spatial
        result['spatial'] = build_spatial(service, result)
    return result


def plot(result, fmt="png"):
    rows = result.get("cycles", [result])
    view = result["options"].get("view", "all")
    views = ["sem", "mean", "rois"] if view == "all" else [view]
    if any(v not in {"sem", "mean", "rois"} for v in views):
        raise ValueError("Unknown graph view.")
    fig = Figure(figsize=(5 * len(views), 3.5 * len(rows)), layout="constrained")
    axes = fig.subplots(len(rows), len(views), squeeze=False)
    hidden = set(result['options'].get('hidden_roi_ids', []))
    for index, row in enumerate(rows):
        x, mean = np.asarray(row["time_s"]), np.asarray(row["mean"])
        for ax, graph in zip(axes[index], views):
            if graph == "rois":
                ids = list(dict.fromkeys(t["recording_id"] for t in row["roi_traces"]))
                colors = {pid: f"C{i % 10}" for i, pid in enumerate(ids)}
                seen = set()
                for trace in row["roi_traces"]:
                    if trace['id'] in hidden:
                        continue
                    pid = trace["recording_id"]
                    ax.plot(x, trace["values"], lw=.9, alpha=.65, color=colors[pid],
                            label=next(t["name"] for t in row["traces"] if t["id"] == pid) if pid not in seen else None)
                    seen.add(pid)
                if not seen:
                    ax.text(.5, .5, 'All ROI curves hidden', transform=ax.transAxes, ha='center')
            else:
                ax.plot(x, mean, color="#087f76", lw=2.5, label=f"Mean (n={row['n']} {row['unit']})")
                if graph == "sem" and row["n"] > 1:
                    sem = np.asarray(row["sem"])
                    ax.fill_between(x, mean-sem, mean+sem, color="#087f76", alpha=.18, label="± SEM")
            ax.axhline(0, color="gray", lw=.6)
            if row["options"].get("alignment") == "stimulus":
                ax.axvline(0, color="#b27326", lw=1, ls=":")
            prefix = f"Cycle {index+1}: " if "cycles" in result else (f"Average of {result['averaged_cycle_count']} cycles: " if result.get("averaged_cycle_count") else "")
            ax.set(xlabel="Time from " + ("activation" if row["options"].get("alignment") == "stimulus" else "recording start") + " (s)",
                   ylabel="ΔF/F (fraction)", title=prefix + {"sem": "Mean ± SEM", "mean": "Mean only", "rois": "Individual selected ROIs"}[graph])
            ax.spines[["top", "right"]].set_visible(False)
            if len(row["traces"]) <= 10 or graph != "rois":
                ax.legend(fontsize=7, loc="best")
    stream = io.BytesIO()
    fig.savefig(stream, format=fmt, dpi=220)
    return stream.getvalue()


def csv_export(result):
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["cycle", "time_s", "mean_dff", "sd", "sem", "n", "unit"] + [f"Recording mean | {t['name']} | {t['id']}" for t in result["traces"]] + [f"ROI | {t['name']} | {t['id']}" for t in result["roi_traces"]])
    for cycle, row in enumerate(result.get("cycles", [result]), 1):
        for i, t in enumerate(row["time_s"]):
            cycle_label = cycle if "cycles" in result else (f"average_of_{result['averaged_cycle_count']}" if result.get("averaged_cycle_count") else "whole_recording")
            writer.writerow([cycle_label, t, row["mean"][i], row["sd"][i], row["sem"][i], row["n"], row["unit"]] + [r["values"][i] for r in row["traces"]] + [r["values"][i] for r in row["roi_traces"]])
    return output.getvalue()
