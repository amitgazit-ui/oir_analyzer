"""Benchmark trace measurement and export on a realistically sized synthetic movie.

Usage:
    python scripts/benchmark_export.py [--frames 600] [--size 512] [--rois 20] [--dump out.json]

Builds a throwaway project (512x512, 600 frames, uint16, registered with
sub-pixel shifts, N accepted ROIs + one background), then times:
  1. measuring every ROI trace from scratch, and
  2. building the full export ZIP.
--dump writes all trace arrays so two runs can be compared numerically.
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path

import numpy as np
from numcodecs import Blosc

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from oir_pipeline import PipelineConfig, PipelineService  # noqa: E402
from oir_pipeline.exports import build_export  # noqa: E402
from oir_pipeline.zarr_compat import zarr  # noqa: E402


def build_project(service: PipelineService, frames: int, size: int, n_rois: int) -> str:
    rng = np.random.default_rng(0)
    yy, xx = np.mgrid[0:size, 0:size]
    centers = [(int(rng.integers(40, size - 40)), int(rng.integers(40, size - 40))) for _ in range(n_rois)]
    base = 300 + 40 * np.sin(xx / 37.0) + 30 * np.cos(yy / 23.0)
    movie = np.empty((frames, size, size), dtype=np.uint16)
    times = np.arange(frames) * 0.2
    for t in range(frames):
        signal = base.copy()
        response = 400 * np.exp(-max(0.0, times[t] - 20.0) / 5.0) if times[t] >= 20.0 else 0.0
        for cy, cx in centers:
            signal += (200 + response) * (((yy - cy) ** 2 + (xx - cx) ** 2) < 64)
        movie[t] = np.clip(rng.poisson(signal), 0, 65535)
    shifts = [[float(rng.normal(0, 1.2)), float(rng.normal(0, 1.2))] for _ in range(frames)]

    project_id = service.db.create_project("bench", service.config.instance_dir / "bench.oir",
                                           service.config.projects_dir / "pending")
    project_dir = service._project_dir(project_id)
    project_dir.mkdir(parents=True, exist_ok=True)
    with service.db.connect() as conn:
        conn.execute("UPDATE projects SET project_dir = ? WHERE id = ?", (str(project_dir), project_id))
    root = zarr.open_group(str(project_dir / "movie.zarr"), mode="w")
    comp = Blosc(cname="zstd", clevel=5, shuffle=Blosc.BITSHUFFLE)
    root.create_dataset("raw", data=movie, chunks=(1, size, size), compressor=comp)
    root.create_dataset("mean_raw", data=movie.mean(0).astype(np.float32), compressor=comp)
    root.create_dataset("std_raw", data=movie.std(0).astype(np.float32), compressor=comp)
    metadata = {
        "source_name": "bench.oir", "frames": frames, "height": size, "width": size,
        "channels": 1, "z_planes": 1, "channel": 0, "z_index": 0, "pixel_size_um": 0.2,
        "timestamps_s": times.tolist(), "timing_source": "benchmark", "timing_kind": "synthetic",
        "embedded_roi_count": 0, "stimulation_regions": [], "bioformats_version": "n/a",
        "dtype": "uint16", "shifts": shifts, "analysis_baseline_s": [0, 15],
    }
    service.db.save_recording(project_id, metadata)
    service.db.replace_events(project_id, [{"label": "stim", "start_s": 20.0, "end_s": 20.5,
                                            "response_window_s": 20}])
    service.db.update_project(project_id, metadata_json=json.dumps(metadata),
                              parameters_json=json.dumps(service.parameters.as_dict()), status="ready")
    service.add_roi(project_id, {"class_name": "background", "label": "Background",
                                 "geometry": {"type": "ellipse", "center": [20, 20], "radii": [10, 10], "rotation": 0}})
    for index, (cy, cx) in enumerate(centers):
        service.add_roi(project_id, {"class_name": "soma", "label": f"Soma {index:02d}",
                                     "geometry": {"type": "ellipse", "center": [cx, cy], "radii": [8, 8], "rotation": 0}})
    return project_id


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--frames", type=int, default=600)
    parser.add_argument("--size", type=int, default=512)
    parser.add_argument("--rois", type=int, default=20)
    parser.add_argument("--dump")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        service = PipelineService(PipelineConfig(root=root, data_roots=(root,), java_home=root))
        project_id = build_project(service, args.frames, args.size, args.rois)
        rois = [r for r in service.db.list_rois(project_id) if r["class_name"] != "background"]

        start = time.perf_counter()
        build_export(service, project_id)
        export_cold = time.perf_counter() - start
        traces = {r["label"]: service.get_or_measure_trace(project_id, r["id"])["data"] for r in rois}

        start = time.perf_counter()
        build_export(service, project_id)
        export_warm = time.perf_counter() - start

        print(f"movie {args.frames}x{args.size}x{args.size}, {len(rois)} ROIs")
        print(f"export, traces not cached yet : {export_cold:7.2f} s")
        print(f"export, traces already cached : {export_warm:7.2f} s")
        if args.dump:
            keys = ("raw", "manual_background", "local_background", "global_background", "corrected", "dff")
            Path(args.dump).write_text(json.dumps({label: {k: d[k] for k in keys} | {"f0": d["f0"]}
                                                   for label, d in traces.items()}))


if __name__ == "__main__":
    main()
