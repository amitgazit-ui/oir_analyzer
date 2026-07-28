from __future__ import annotations

import tempfile
import unittest
import zipfile
import json
from pathlib import Path
from unittest.mock import patch

import numpy as np
from numcodecs import Blosc
from openpyxl import load_workbook
from pptx import Presentation as PowerPointPresentation

from oir_pipeline.calibration import compare_vendor_trace, mask_metrics
from oir_pipeline.colors import HIGH_CONTRAST_COLORS, PRESENTATION_CLASSES
from oir_pipeline.config import PipelineConfig, _resolve_data_root
from oir_pipeline.db import Database
from oir_pipeline.exports import build_aggregate_export, build_combined_presentation, build_export
from oir_pipeline.exports import _finite_mean, _finite_median, _finite_peak_index
from oir_pipeline.geometry import (
    geometry_to_mask,
    ordered_skeleton_points,
    split_polyline,
)
from oir_pipeline.ingest import (
    _matching_lsm_recording,
    _quantity_seconds,
    _unsupported_recording_message,
)
from oir_pipeline.kinetics import KineticsParameters, analyze_kinetics
from oir_pipeline.processing import (
    DetectionParameters,
    detect_structures,
    suppress_overlapping_axons,
)
from oir_pipeline.service import BackgroundRoiError, CacheCorruptionError, PipelineService
from oir_pipeline.synthetic import generate_synthetic_movie
from oir_pipeline.zarr_compat import zarr


class GeometryTests(unittest.TestCase):
    def test_skeleton_ordering_returns_one_continuous_line(self):
        mask = np.zeros((30, 30), dtype=bool)
        mask[15, 3:27] = True
        mask[8:16, 15] = True
        points = np.asarray(ordered_skeleton_points(mask))
        steps = np.linalg.norm(np.diff(points, axis=0), axis=1)
        self.assertTrue(np.all(steps <= np.sqrt(2) + 1e-6))
        self.assertGreater(np.linalg.norm(points[-1] - points[0]), 20)

    def test_overlapping_axon_suppression_keeps_crossings(self):
        duplicate = [
            {
                "confidence": 0.9,
                "geometry": {
                    "type": "polyline",
                    "points": [[10, 20], [80, 20]],
                    "width_um": 1,
                },
            },
            {
                "confidence": 0.8,
                "geometry": {
                    "type": "polyline",
                    "points": [[12, 21], [75, 21]],
                    "width_um": 1,
                },
            },
        ]
        crossing = {
            "confidence": 0.7,
            "geometry": {
                "type": "polyline",
                "points": [[45, 5], [45, 60]],
                "width_um": 1,
            },
        }
        kept = suppress_overlapping_axons(
            duplicate + [crossing],
            (100, 100),
            pixel_size_um=0.2,
            overlap_fraction=0.65,
            tolerance_um=0.9,
        )
        self.assertEqual(len(kept), 2)
        self.assertEqual(kept[0]["confidence"], 0.9)
        self.assertEqual(kept[1]["confidence"], 0.7)

    def test_soma_hint_excludes_axon_detection(self):
        with tempfile.TemporaryDirectory() as directory:
            store_path = Path(directory) / "movie.zarr"
            root = zarr.open_group(str(store_path), mode="w")
            image = np.zeros((80, 80), dtype=np.float32)
            image[35:45, 10:70] = 100
            root.create_dataset("mean_raw", data=image)
            root.create_dataset("std_raw", data=image)
            parameters = DetectionParameters(
                soma_diameter_um=(20, 30),
                axon_min_length_um=3,
            )
            without_hint = detect_structures(str(store_path), 0.5, parameters)
            with_hint = detect_structures(
                str(store_path),
                0.5,
                parameters,
                soma_hint_geometries=[
                    {
                        "type": "ellipse",
                        "center": [40, 40],
                        "radii": [34, 12],
                        "rotation": 0,
                    }
                ],
            )
            self.assertGreaterEqual(
                sum(item["class_name"] == "axon" for item in without_hint), 1
            )
            self.assertEqual(
                sum(item["class_name"] == "axon" for item in with_hint), 0
            )

    def test_ellipse_rasterization(self):
        mask = geometry_to_mask(
            {
                "type": "ellipse",
                "center": [20, 20],
                "radii": [8, 5],
                "rotation": 0,
            },
            (50, 50),
        )
        self.assertGreater(mask.sum(), 100)
        self.assertTrue(mask[20, 20])

    def test_split_polyline(self):
        segments = split_polyline([[0, 0], [25, 0]], 10)
        self.assertEqual(len(segments), 3)
        self.assertAlmostEqual(segments[0][-1][0], 10)
        self.assertAlmostEqual(segments[1][-1][0], 20)


class CalibrationTests(unittest.TestCase):
    def test_data_root_resolves_directory_with_trailing_space(self):
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            actual = parent / "confocal "
            actual.mkdir()
            self.assertEqual(_resolve_data_root(parent / "confocal"), actual.resolve())

    def test_all_nan_export_statistics_are_blank(self):
        values = np.asarray([np.nan, np.nan])
        self.assertIsNone(_finite_mean(values))
        self.assertIsNone(_finite_median(values))
        self.assertIsNone(_finite_peak_index(values))

    def test_trace_json_replaces_non_finite_values_with_null(self):
        with tempfile.TemporaryDirectory() as temporary:
            database = Database(Path(temporary) / "test.sqlite3")
            project_id = database.create_project(
                "test", Path("test.oir"), Path(temporary)
            )
            roi_id = database.add_roi(
                project_id,
                "soma",
                "Soma 1",
                {
                    "type": "ellipse",
                    "center": [10, 10],
                    "radii": [3, 3],
                },
            )
            database.replace_trace(
                roi_id,
                "local",
                0,
                1,
                {"time_s": [0.0], "bleach_corrected": [float("nan")]},
            )
            trace = database.get_trace(roi_id)
            self.assertIsNone(trace["data"]["bleach_corrected"][0])
            json.dumps(trace, allow_nan=False)

    def test_oir_bare_timestamps_are_milliseconds(self):
        self.assertAlmostEqual(
            _quantity_seconds(1374.219, bare_values_are_ms=True),
            1.374219,
        )

    def test_unsupported_oir_message_points_to_lsm_stack(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "exp002 stimulation only.oir"
            source.touch()
            (root / "exp002_0001_LSM.oir").touch()

            message = _unsupported_recording_message(
                source,
                RuntimeError("BioformatsReader does not support the image"),
            )

            self.assertIn("stimulation/metadata-only", message)
            self.assertIn("exp002_0001_LSM.oir", message)

    def test_unsupported_helper_tiff_message_points_to_lsm_stack(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "registered time points.tif"
            source.touch()
            (root / "exp001_0001_LSM.oir").touch()

            message = _unsupported_recording_message(
                source,
                RuntimeError("BioformatsReader does not support the image"),
            )

            self.assertIn("does not look like the main Olympus image recording", message)
            self.assertIn("registered/helper TIFF", message)
            self.assertIn("exp001_0001_LSM.oir", message)

    def test_unsupported_message_prioritizes_matching_experiment_number(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "exp011 hoerchst_0001.oir"
            source.touch()
            for index in range(1, 6):
                (root / f"exp{index:03d}_0001_LSM.oir").touch()
            (root / "exp011_0001_LSM.oir").touch()

            message = _unsupported_recording_message(
                source,
                RuntimeError("BioformatsReader does not support the image"),
            )

            self.assertIn(
                "Try one of the nearby image-stack files: exp011_0001_LSM.oir",
                message,
            )

    def test_matching_lsm_recording_uses_selected_experiment_number(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "exp011 hoerchst_0001.oir"
            source.touch()
            (root / "exp001_0001_LSM.oir").touch()
            matching = root / "exp011_multiple stim on each cell15%_0001_LSM.oir"
            matching.touch()

            self.assertEqual(_matching_lsm_recording(source), matching)

    def test_vendor_comparison(self):
        result = compare_vendor_trace(
            [100, 102, 104],
            [100, 102, 104],
            [0, 0.5, 1],
            [0, 0.5, 1],
        )
        self.assertEqual(result["median_relative_error"], 0)
        self.assertEqual(result["max_timestamp_error_s"], 0)

    def test_mask_metrics(self):
        truth = np.zeros((20, 20), dtype=bool)
        truth[5:15, 5:15] = True
        metrics = mask_metrics(truth, truth)
        self.assertEqual(metrics["dice"], 1)
        self.assertEqual(metrics["precision"], 1)


class KineticsTests(unittest.TestCase):
    def test_nonlinear_rise_and_decay_fit_free_yinf(self):
        time = np.linspace(0, 30, 61)
        dff = np.zeros_like(time)
        stim = 5.0
        peak_time = 11.0
        baseline = 0.1
        peak = 1.25
        yinf = 0.35
        rise = (time >= stim) & (time <= peak_time)
        dff[time < stim] = baseline
        dff[rise] = baseline + (peak - baseline) * (
            1 - np.exp(-(time[rise] - stim) / 1.8)
        )
        dff[rise] *= peak / dff[rise][-1]
        decay = time > peak_time
        dff[decay] = yinf + (peak - yinf) * np.exp(
            -(time[decay] - peak_time) / 5.0
        )

        rows = analyze_kinetics(
            time,
            dff,
            (0, stim),
            [{"label": "Stimulus", "start_s": stim, "end_s": None}],
            KineticsParameters(min_r2=0.5, smoothing_frames=1),
        )

        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["rise_fit_status"], "Valid")
        self.assertEqual(row["decay_fit_status"], "Valid")
        self.assertAlmostEqual(row["decay_yinf"], yinf, delta=0.12)
        self.assertAlmostEqual(
            row["fitted_amplitude"], peak - row["decay_yinf"], places=6
        )
        self.assertGreater(row["tau_rise_s"], 0)
        self.assertGreater(row["tau_decay_s"], 0)
        self.assertTrue(row["rise_fit"]["time_s"])
        self.assertTrue(row["decay_fit"]["time_s"])

    def test_decay_fit_stops_before_next_stimulation(self):
        time = np.linspace(0, 30, 61)
        dff = np.zeros_like(time)
        first = 5.0
        second = 16.0
        peak_time = 8.0
        dff[time < first] = 0.0
        rising = (time >= first) & (time <= peak_time)
        dff[rising] = 1 - np.exp(-(time[rising] - first) / 1.0)
        decaying = (time > peak_time) & (time < second)
        dff[decaying] = 0.2 + 0.8 * np.exp(
            -(time[decaying] - peak_time) / 3.0
        )
        dff[time >= second] = 3.0

        row = analyze_kinetics(
            time,
            dff,
            (0, first),
            [
                {"label": "Stim 1", "start_s": first, "end_s": None},
                {"label": "Stim 2", "start_s": second, "end_s": None},
            ],
            KineticsParameters(min_r2=0.0, smoothing_frames=1),
        )[0]

        self.assertLessEqual(max(row["decay_fit"]["time_s"]), second)
        self.assertLess(row["decay_yinf"], 1.0)

    def test_smoothed_peak_detection_fits_original_trace(self):
        time = np.arange(0, 12, dtype=float)
        dff = np.array([0, 0, 0, 0.2, 0.5, 0.9, 0.88, 0.7, 0.5, 0.3, 0.2, 0.1])
        noisy = dff.copy()
        noisy[4] = 1.3

        row = analyze_kinetics(
            time,
            noisy,
            (0, 2),
            [{"label": "Stimulus", "start_s": 2.0, "end_s": None}],
            KineticsParameters(min_r2=0.0, smoothing_frames=3),
        )[0]

        self.assertEqual(row["peak_frame"], 5)
        self.assertAlmostEqual(row["peak_dff"], noisy[5])

    def test_low_r2_is_reported(self):
        rng = np.random.default_rng(5)
        time = np.linspace(0, 20, 41)
        dff = rng.normal(0, 0.1, size=time.size)
        dff[10] = 1.0

        row = analyze_kinetics(
            time,
            dff,
            (0, 4),
            [{"label": "Stimulus", "start_s": 4.0, "end_s": None}],
            KineticsParameters(min_r2=0.99, smoothing_frames=1),
        )[0]

        self.assertIn(
            row["fit_status"],
            {"Low R²", "Not enough points", "Peak at window end", "Invalid amplitude"},
        )


class SyntheticServiceTests(unittest.TestCase):
    def add_background_roi(self, service: PipelineService, project_id: str) -> dict:
        return service.add_roi(
            project_id,
            {
                "class_name": "background",
                "label": "Background",
                "geometry": {
                    "type": "ellipse",
                    "center": [35, 220],
                    "radii": [12, 12],
                    "rotation": 0,
                },
            },
        )

    def test_available_files_include_folder_labels(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            folder = root / "18.6"
            folder.mkdir()
            recording = folder / "exp011_0001_LSM.oir"
            recording.touch()
            config = PipelineConfig(
                root=root,
                data_roots=(root,),
                java_home=Path(
                    "/Library/Java/JavaVirtualMachines/"
                    "amazon-corretto-11.jdk/Contents/Home"
                ),
            )
            service = PipelineService(config)

            files = service.available_files()

            self.assertEqual(files[0]["name"], recording.name)
            self.assertEqual(files[0]["relative_folder"], "18.6")
            self.assertTrue(files[0]["is_lsm_stack"])

    def test_create_project_rejects_duplicate_active_import(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "exp001.oir"
            source.touch()
            config = PipelineConfig(
                root=root,
                data_roots=(root,),
                java_home=Path(
                    "/Library/Java/JavaVirtualMachines/"
                    "amazon-corretto-11.jdk/Contents/Home"
                ),
            )
            service = PipelineService(config)
            project_id = service.db.create_project("exp001", source, root / "pending")
            service.db.update_project(project_id, status="ingesting")

            with self.assertRaisesRegex(ValueError, "already importing"):
                service.create_project(source)

    def test_legacy_olympus_metadata_rois_are_promoted_when_project_opens(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = PipelineConfig(
                root=root,
                data_roots=(root,),
                java_home=Path(
                    "/Library/Java/JavaVirtualMachines/"
                    "amazon-corretto-11.jdk/Contents/Home"
                ),
            )
            service = PipelineService(config)
            payload = service.create_synthetic_project(seed=8)
            project_id = payload["project"]["id"]
            valid_id = service.db.add_roi(
                project_id,
                "unknown",
                "Metadata 1A",
                {
                    "type": "ellipse",
                    "center": [40, 40],
                    "radii": [8, 8],
                    "rotation": 0,
                },
                confidence=1.0,
                status="pending",
                source="olympus",
            )
            invalid_id = service.db.add_roi(
                project_id,
                "unknown",
                "Outside metadata ROI",
                {
                    "type": "ellipse",
                    "center": [1000, 1000],
                    "radii": [8, 8],
                    "rotation": 0,
                },
                confidence=1.0,
                status="pending",
                source="olympus",
            )

            opened = service.project_payload(project_id)
            by_id = {roi["id"]: roi for roi in opened["rois"]}
            self.assertEqual(by_id[valid_id]["class_name"], "soma")
            self.assertEqual(by_id[valid_id]["status"], "accepted")
            self.assertIn(by_id[valid_id]["color"], HIGH_CONTRAST_COLORS)
            self.assertEqual(by_id[invalid_id]["class_name"], "unknown")
            self.assertEqual(by_id[invalid_id]["status"], "pending")
            self.assertEqual(by_id[invalid_id]["visible"], 0)

    def test_corrupt_cache_can_be_rebuilt_without_losing_rois(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = PipelineConfig(
                root=root,
                data_roots=(root,),
                java_home=Path(
                    "/Library/Java/JavaVirtualMachines/"
                    "amazon-corretto-11.jdk/Contents/Home"
                ),
            )
            service = PipelineService(config)
            payload = service.create_synthetic_project(seed=9)
            project_id = payload["project"]["id"]
            project = service.db.get_project(project_id)
            truth = generate_synthetic_movie(seed=9)
            self.add_background_roi(service, project_id)
            roi = service.add_roi(project_id, truth.rois[0])
            Path(project["source_path"]).touch()
            store_path = Path(project["project_dir"]) / "movie.zarr"
            (store_path / "raw" / "0.0.0").write_bytes(b"corrupt")

            with self.assertRaises(CacheCorruptionError):
                service.get_or_measure_trace(project_id, roi["id"])

            def fake_ingest(
                _source,
                rebuilt_path,
                _config,
                channel=0,
                z_index=0,
                progress=None,
            ):
                rebuilt = zarr.open_group(str(rebuilt_path), mode="w")
                compressor = Blosc(
                    cname="zstd", clevel=5, shuffle=Blosc.BITSHUFFLE
                )
                rebuilt.create_dataset(
                    "raw",
                    data=truth.movie,
                    chunks=(1, 256, 256),
                    compressor=compressor,
                )
                rebuilt.create_dataset(
                    "mean_raw",
                    data=truth.movie.mean(axis=0).astype(np.float32),
                    compressor=compressor,
                )
                rebuilt.create_dataset(
                    "std_raw",
                    data=truth.movie.std(axis=0).astype(np.float32),
                    compressor=compressor,
                )
                if progress:
                    progress(1.0, "Recording cached")
                return {
                    "source_name": Path(_source).name,
                    "frames": int(truth.movie.shape[0]),
                    "height": int(truth.movie.shape[1]),
                    "width": int(truth.movie.shape[2]),
                    "channels": 1,
                    "z_planes": 1,
                    "channel": channel,
                    "z_index": z_index,
                    "pixel_size_um": 0.2,
                    "timestamps_s": truth.timestamps_s.tolist(),
                    "embedded_roi_count": 0,
                    "stimulation_regions": [],
                    "stimulus_events": [],
                    "bioformats_version": "synthetic",
                    "dtype": str(truth.movie.dtype),
                    "embedded_rois": [],
                }

            with patch("oir_pipeline.service.ingest_recording", fake_ingest):
                repaired = service.repair_project_cache(project_id)

            repaired_roi = next(
                item for item in repaired["rois"] if item["id"] == roi["id"]
            )
            self.assertEqual(repaired_roi["geometry"], roi["geometry"])
            trace = service.get_or_measure_trace(project_id, roi["id"])
            self.assertEqual(len(trace["data"]["raw"]), truth.movie.shape[0])

    def test_synthetic_project_trace_and_export_inputs(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = PipelineConfig(
                root=root,
                data_roots=(root,),
                java_home=Path(
                    "/Library/Java/JavaVirtualMachines/"
                    "amazon-corretto-11.jdk/Contents/Home"
                ),
            )
            service = PipelineService(config)
            payload = service.create_synthetic_project(seed=11)
            project_id = payload["project"]["id"]
            truth = generate_synthetic_movie(seed=11)
            self.add_background_roi(service, project_id)
            roi = service.add_roi(project_id, truth.rois[0])
            trace = service.get_or_measure_trace(project_id, roi["id"])
            self.assertEqual(len(trace["data"]["time_s"]), truth.movie.shape[0])
            self.assertTrue(np.isfinite(trace["data"]["dff"]).all())
            self.assertGreater(max(trace["data"]["dff"]), 0.05)
            data = trace["data"]
            times = np.asarray(data["time_s"], dtype=float)
            corrected = np.asarray(data["corrected"], dtype=float)
            baseline = (
                (times >= data["baseline_start_s"])
                & (times <= data["baseline_end_s"])
            )
            expected_f0 = corrected[baseline].mean()
            np.testing.assert_allclose(data["f0"], expected_f0, rtol=1e-6)
            np.testing.assert_allclose(
                np.asarray(data["dff"], dtype=float),
                (corrected - expected_f0) / expected_f0,
                rtol=1e-6,
            )
            self.assertIn("raw_amplitude", data["metrics"])
            self.assertIn("dff_amplitude", data["metrics"])
            self.assertIn("t_half_s", data["metrics"])
            self.assertIn("tau_decay_s", data["metrics"])

            axon = service.add_roi(
                project_id,
                {
                    "class_name": "axon",
                    "label": "Manual axon",
                    "geometry": {
                        "type": "polyline",
                        "points": [[80, 80], [130, 80], [170, 100]],
                        "width_um": 0.8,
                    },
                },
            )
            segment = service.add_roi(
                project_id,
                {
                    "class_name": "axon_segment",
                    "label": "Manual neurite segment",
                    "parent_id": axon["id"],
                    "geometry": {
                        "type": "polyline",
                        "points": [[80, 80], [105, 80]],
                        "width_um": 0.8,
                    },
                },
            )
            stim = service.add_roi(
                project_id,
                {
                    "class_name": "stim",
                    "label": "Stim area",
                    "geometry": {
                        "type": "ellipse",
                        "center": [78, 130],
                        "radii": [8, 8],
                        "rotation": 0,
                    },
                },
            )
            punctum = service.add_roi(
                project_id,
                {
                    "class_name": "punctum",
                    "label": "Not presented",
                    "geometry": {
                        "type": "ellipse",
                        "center": [126, 108],
                        "radii": [5, 5],
                        "rotation": 0,
                    },
                },
            )
            stim_trace = service.get_or_measure_trace(project_id, stim["id"])
            self.assertEqual(
                len(stim_trace["data"]["raw"]), truth.movie.shape[0]
            )
            invalid_roi_id = service.db.add_roi(
                project_id,
                "stim",
                "Outside image",
                {
                    "type": "ellipse",
                    "center": [truth.movie.shape[2] + 50, 20],
                    "radii": [5, 5],
                    "rotation": 0,
                },
                confidence=1.0,
                status="accepted",
                source="legacy",
            )
            archive = build_export(service, project_id)
            self.assertEqual(archive.name, "synthetic_11_results.zip")
            with zipfile.ZipFile(archive) as bundle:
                self.assertEqual(
                    set(bundle.namelist()),
                    {
                        "synthetic_11_fluorescence_results.xlsx",
                        "synthetic_11_roi_overlay.png",
                        "synthetic_11_raw_f_graph.png",
                        "synthetic_11_dff_graph.png",
                    },
                )
                workbook_path = root / "results.xlsx"
                workbook_path.write_bytes(
                    bundle.read("synthetic_11_fluorescence_results.xlsx")
                )
            workbook = load_workbook(workbook_path, read_only=False)
            self.assertIn("Raw Traces", workbook.sheetnames)
            self.assertIn("dF_F", workbook.sheetnames)
            self.assertIn("ROI Metrics", workbook.sheetnames)
            self.assertIn("Axon Distance", workbook.sheetnames)
            self.assertIn("Axon Segment Details", workbook.sheetnames)
            self.assertEqual(len(workbook["Raw Traces"]._charts), 1)
            self.assertEqual(len(workbook["dF_F"]._charts), 1)
            self.assertEqual(len(workbook["Axon Distance"]._charts), 1)
            profile_headers = [
                cell.value for cell in workbook["Axon Distance"][1]
            ]
            self.assertTrue(profile_headers[0].endswith("distance_um"))
            self.assertTrue(profile_headers[1].endswith("peak_dff"))
            raw_headers = [
                cell.value for cell in workbook["Raw Traces"][1]
            ]
            self.assertEqual(raw_headers[:2], ["frame", "time_s"])
            self.assertTrue(raw_headers[2].startswith("raw_soma1__Soma_truth__roi_"))
            self.assertTrue(any(header.startswith("raw_axon1__") for header in raw_headers))
            self.assertTrue(any(header.startswith("raw_stim1__") for header in raw_headers))
            self.assertFalse(any("background" in header for header in raw_headers))
            self.assertFalse(any("neurite" in header for header in raw_headers))
            self.assertFalse(any("synapse" in header for header in raw_headers))
            self.assertIn("Trace Map", workbook.sheetnames)
            trace_map = list(workbook["Trace Map"].values)
            self.assertTrue(any(row[2] == roi["id"] for row in trace_map[1:]))
            exported_ids = {row[2] for row in trace_map[1:]}
            self.assertIn(stim["id"], exported_ids)
            self.assertNotIn(invalid_roi_id, exported_ids)
            self.assertNotIn(segment["id"], exported_ids)
            self.assertNotIn(punctum["id"], exported_ids)
            self.assertTrue(
                all(row[4] in PRESENTATION_CLASSES for row in trace_map[1:])
            )
            roi_by_id = {
                item["id"]: item for item in service.project_payload(project_id)["rois"]
            }
            self.assertTrue(
                all(row[5] == roi_by_id[row[2]]["color"] for row in trace_map[1:])
            )
            presentation_colors = [
                roi_by_id[roi_id]["color"] for roi_id in exported_ids
            ]
            self.assertEqual(
                len(presentation_colors),
                len(set(presentation_colors)),
            )
            self.assertTrue(
                set(presentation_colors).issubset(set(HIGH_CONTRAST_COLORS))
            )
            self.assertGreater(workbook["Axon Distance"].max_row, 1)

            metric_headers = [
                cell.value for cell in workbook["ROI Metrics"][1]
            ]
            self.assertIn("raw_amplitude", metric_headers)
            self.assertIn("dff_amplitude", metric_headers)
            self.assertIn("t_half_s", metric_headers)
            self.assertIn("tau_decay_s", metric_headers)

            with self.assertRaisesRegex(ValueError, "must overlap"):
                service.add_roi(
                    project_id,
                    {
                        "class_name": "stim",
                        "label": "Invalid new ROI",
                        "geometry": {
                            "type": "ellipse",
                            "center": [truth.movie.shape[2] + 50, 20],
                            "radii": [5, 5],
                            "rotation": 0,
                        },
                    },
                )

    def test_trace_requires_exactly_one_background_roi(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            service = PipelineService(
                PipelineConfig(
                    root=root,
                    data_roots=(root,),
                    java_home=Path(
                        "/Library/Java/JavaVirtualMachines/"
                        "amazon-corretto-11.jdk/Contents/Home"
                    ),
                )
            )
            payload = service.create_synthetic_project(seed=13)
            project_id = payload["project"]["id"]
            truth = generate_synthetic_movie(seed=13)
            roi = service.add_roi(project_id, truth.rois[0])
            with self.assertRaises(BackgroundRoiError):
                service.get_or_measure_trace(project_id, roi["id"])
            self.add_background_roi(service, project_id)
            second = self.add_background_roi(service, project_id)
            with self.assertRaises(BackgroundRoiError):
                service.get_or_measure_trace(project_id, roi["id"])
            service.update_roi(second["id"], {"visible": 0})
            trace = service.get_or_measure_trace(project_id, roi["id"])
            self.assertIn("manual_background", trace["data"])

    def test_aggregate_export_selected_rois_mean_sem_and_graphs(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            service = PipelineService(
                PipelineConfig(
                    root=root,
                    data_roots=(root,),
                    java_home=Path(
                        "/Library/Java/JavaVirtualMachines/"
                        "amazon-corretto-11.jdk/Contents/Home"
                    ),
                )
            )
            selected_ids = []
            for seed in (41, 42):
                payload = service.create_synthetic_project(seed=seed)
                project_id = payload["project"]["id"]
                truth = generate_synthetic_movie(seed=seed)
                self.add_background_roi(service, project_id)
                selected_ids.append(service.add_roi(project_id, truth.rois[0])["id"])
            path = build_aggregate_export(service, selected_ids)
            self.assertEqual(path.name, "saved_roi_mean_sem.xlsx")
            workbook = load_workbook(path, read_only=False)
            self.assertIn("Selected ROI Traces", workbook.sheetnames)
            self.assertIn("Mean SEM Raw", workbook.sheetnames)
            self.assertIn("Mean SEM dF_F", workbook.sheetnames)
            self.assertIn("ROI Metrics", workbook.sheetnames)
            self.assertIn("All ROI Graph", workbook.sheetnames)
            self.assertIn("Mean SEM Graph", workbook.sheetnames)
            self.assertEqual(len(workbook["All ROI Graph"]._charts), 1)
            self.assertEqual(len(workbook["Mean SEM Graph"]._charts), 1)
            selected_rows = list(workbook["Selected ROI Traces"].values)
            exported_ids = {row[3] for row in selected_rows[1:]}
            self.assertEqual(exported_ids, set(selected_ids))
            sem_rows = list(workbook["Mean SEM dF_F"].values)
            self.assertEqual(sem_rows[0], ("frame", "mean", "sem", "n"))
            self.assertGreater(sem_rows[1][3], 0)

    def test_saved_analysis_rois_persist_dedupe_validate_and_remove(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            service = PipelineService(
                PipelineConfig(
                    root=root,
                    data_roots=(root,),
                    java_home=Path(
                        "/Library/Java/JavaVirtualMachines/"
                        "amazon-corretto-11.jdk/Contents/Home"
                    ),
                )
            )
            payload = service.create_synthetic_project(seed=51)
            project_id = payload["project"]["id"]
            truth = generate_synthetic_movie(seed=51)
            background = self.add_background_roi(service, project_id)
            roi = service.add_roi(project_id, truth.rois[0])
            punctum = service.add_roi(project_id, truth.rois[2])

            with self.assertRaisesRegex(ValueError, "Soma, Axon, or Stim"):
                service.save_analysis_roi(background["id"])
            with self.assertRaisesRegex(ValueError, "Soma, Axon, or Stim"):
                service.save_analysis_roi(punctum["id"])

            first = service.save_analysis_roi(roi["id"])
            second = service.save_analysis_roi(roi["id"])
            self.assertEqual(first["count"], 1)
            self.assertEqual(second["count"], 1)
            self.assertEqual(second["roi_ids"], [roi["id"]])
            self.assertEqual(second["projects"][0]["project"]["source_name"], "synthetic_51.oir")

            aggregate = build_aggregate_export(service, service.db.saved_analysis_roi_ids())
            rows = list(load_workbook(aggregate)["Selected ROI Traces"].values)
            exported_ids = {row[3] for row in rows[1:]}
            self.assertEqual(exported_ids, {roi["id"]})

            removed = service.remove_analysis_roi(roi["id"])
            self.assertEqual(removed["count"], 0)

    def test_saved_analysis_entries_are_removed_when_roi_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            service = PipelineService(
                PipelineConfig(
                    root=root,
                    data_roots=(root,),
                    java_home=Path(
                        "/Library/Java/JavaVirtualMachines/"
                        "amazon-corretto-11.jdk/Contents/Home"
                    ),
                )
            )
            payload = service.create_synthetic_project(seed=52)
            project_id = payload["project"]["id"]
            truth = generate_synthetic_movie(seed=52)
            self.add_background_roi(service, project_id)
            roi = service.add_roi(project_id, truth.rois[0])
            service.save_analysis_roi(roi["id"])
            service.update_roi(roi["id"], {"status": "rejected"})
            self.assertEqual(service.saved_analysis_payload()["count"], 0)

    def test_combined_presentation_has_one_slide_per_project(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = PipelineConfig(
                root=root,
                data_roots=(root,),
                java_home=Path(
                    "/Library/Java/JavaVirtualMachines/"
                    "amazon-corretto-11.jdk/Contents/Home"
                ),
            )
            service = PipelineService(config)
            for seed in (31, 32):
                payload = service.create_synthetic_project(seed=seed)
                truth = generate_synthetic_movie(seed=seed)
                self.add_background_roi(service, payload["project"]["id"])
                service.add_roi(payload["project"]["id"], truth.rois[0])

            path, slide_count, skipped_count = build_combined_presentation(service)
            presentation = PowerPointPresentation(path)
            self.assertEqual(slide_count, 2)
            self.assertEqual(skipped_count, 0)
            self.assertEqual(len(presentation.slides), 2)

    def test_roi_layout_scales_and_preserves_colors(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = PipelineConfig(
                root=root,
                data_roots=(root,),
                java_home=Path(
                    "/Library/Java/JavaVirtualMachines/"
                    "amazon-corretto-11.jdk/Contents/Home"
                ),
            )
            service = PipelineService(config)
            source = service.create_synthetic_project(seed=21)
            source_id = source["project"]["id"]
            soma = service.add_roi(
                source_id,
                {
                    "class_name": "soma",
                    "label": "Reusable soma",
                    "geometry": {
                        "type": "ellipse",
                        "center": [64, 96],
                        "radii": [20, 12],
                        "rotation": 0,
                    },
                },
            )
            layout = service.save_roi_layout(source_id, "Same field")

            target = service.create_synthetic_project(seed=22)
            target_id = target["project"]["id"]
            with service.db.connect() as conn:
                conn.execute(
                    "UPDATE recordings SET width = 512, height = 512 WHERE project_id = ?",
                    (target_id,),
                )
            applied = service.apply_roi_layout(target_id, layout["id"])
            copied = next(
                roi
                for roi in applied["rois"]
                if roi["source"] == "layout" and roi["label"] == "Reusable soma"
            )
            self.assertEqual(copied["geometry"]["center"], [128.0, 192.0])
            self.assertEqual(copied["geometry"]["radii"], [40.0, 24.0])
            self.assertEqual(copied["color"], soma["color"])
            self.assertEqual(copied["status"], "accepted")


if __name__ == "__main__":
    unittest.main()
