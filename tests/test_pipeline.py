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
from oir_pipeline.axon_spatial import (
    decay_fit_usable,
    spatial_slope_rows,
)
from oir_pipeline.colors import HIGH_CONTRAST_COLORS, PRESENTATION_CLASSES
from oir_pipeline.config import PipelineConfig, _resolve_data_root
from oir_pipeline.db import Database
from oir_pipeline.exports import (
    ROI_METRIC_HEADERS,
    build_aggregate_export,
    build_combined_presentation,
    build_export,
)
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
from oir_pipeline.integrity import movie_integrity_report, trace_integrity_report
from oir_pipeline.kinetics import (
    KineticsParameters,
    StimulationProtocol,
    analyze_kinetics,
    analyze_protocol_kinetics,
    protocol_cycles,
)
from oir_pipeline.processing import (
    DetectionParameters,
    detect_structures,
    suppress_overlapping_axons,
)
from oir_pipeline.service import (
    BackgroundRoiError,
    CacheCorruptionError,
    IntegrityAcknowledgementRequired,
    PipelineService,
)
from oir_pipeline.synthetic import generate_synthetic_movie
from oir_pipeline.traces import trace_metrics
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
    def test_protocol_cycles_default_frames(self):
        protocol = StimulationProtocol()
        cycles = protocol_cycles(200, protocol)
        self.assertEqual(len(cycles), 4)
        self.assertEqual(protocol.cycle_frames, 50)
        self.assertEqual(protocol.required_frames, 200)
        self.assertEqual(cycles[0]["baseline_start_frame"], 0)
        self.assertEqual(cycles[0]["baseline_end_frame"], 9)
        self.assertEqual(cycles[0]["stimulation_start_frame"], 10)
        self.assertEqual(cycles[0]["stimulation_after_frame"], 9)
        self.assertEqual(cycles[0]["stimulation_before_frame"], 10)
        self.assertEqual(cycles[0]["fit_start_frame"], 10)
        self.assertEqual(cycles[0]["response_end_frame"], 49)
        self.assertEqual(cycles[1]["cycle_start_frame"], 50)
        self.assertEqual(cycles[3]["baseline_start_frame"], 150)
        self.assertEqual(cycles[3]["baseline_end_frame"], 159)
        self.assertEqual(cycles[3]["post_start_frame"], 160)
        self.assertEqual(cycles[3]["response_end_frame"], 199)
        self.assertTrue(cycles[3]["complete"])

    def test_protocol_kinetics_recomputes_cycle_local_dff(self):
        protocol = StimulationProtocol(cycles=4)
        frames = protocol.cycles * protocol.cycle_frames
        time = np.arange(frames, dtype=float)
        corrected = np.ones(frames) * 100
        expected_peaks = []
        for cycle in protocol_cycles(frames, protocol):
            baseline = 100 + cycle["cycle_number"] * 25
            corrected[
                cycle["baseline_start_frame"]: cycle["baseline_end_frame"] + 1
            ] = baseline
            corrected[cycle["post_start_frame"]: cycle["cycle_end_frame"] + 1] = baseline
            peak_frame = cycle["fit_start_frame"] + 4
            corrected[peak_frame: cycle["cycle_end_frame"] + 1] += (
                40 * np.exp(-np.arange(cycle["cycle_end_frame"] - peak_frame + 1) / 8)
            )
            expected_peaks.append(40 / baseline)

        rows = analyze_protocol_kinetics(
            time,
            corrected,
            protocol,
            KineticsParameters(response_window_s=40, min_r2=0, smoothing_frames=1),
        )

        self.assertEqual(len(rows), 4)
        for index, row in enumerate(rows):
            self.assertEqual(row["cycle_number"], index + 1)
            self.assertAlmostEqual(row["baseline_corrected"], 100 + (index + 1) * 25)
            self.assertAlmostEqual(row["peak_dff"], expected_peaks[index], delta=0.02)
            self.assertGreaterEqual(row["peak_frame"], row["fit_start_frame"])
            self.assertLessEqual(row["peak_frame"], row["response_end_frame"])

    def test_protocol_excludes_stimulation_frame_from_fit(self):
        protocol = StimulationProtocol(cycles=1, exclude_stim_frame_from_fitting=True)
        frames = protocol.cycle_frames
        time = np.arange(frames, dtype=float)
        corrected = np.ones(frames) * 100
        corrected[protocol.pre_stim_frames] = 150

        row = analyze_protocol_kinetics(
            time,
            corrected,
            protocol,
            KineticsParameters(response_window_s=40, min_r2=0, smoothing_frames=1),
        )[0]

        self.assertEqual(row["fit_start_frame"], 10)
        self.assertEqual(row["peak_frame"], 10)

    def test_protocol_rejects_unrealistically_large_tau(self):
        protocol = StimulationProtocol(cycles=1)
        frames = protocol.cycle_frames
        time = np.arange(frames, dtype=float)
        corrected = np.ones(frames) * 100
        peak_frame = protocol.pre_stim_frames + 8
        response = np.arange(peak_frame, frames)
        corrected[peak_frame:] = 100 + np.exp(-(response - peak_frame) / 1000)
        corrected[protocol.pre_stim_frames:peak_frame] = np.linspace(
            100, 100.9, peak_frame - protocol.pre_stim_frames
        )

        row = analyze_protocol_kinetics(
            time,
            corrected,
            protocol,
            KineticsParameters(response_window_s=40, min_r2=0, smoothing_frames=1),
        )[0]

        self.assertEqual(row["decay_fit_status"], "Tau too large")
        self.assertFalse(np.isfinite(row["tau_decay_s"]))

    def test_protocol_t_half_values_are_derived_from_valid_tau(self):
        protocol = StimulationProtocol(cycles=1)
        time = np.arange(protocol.cycle_frames, dtype=float)
        corrected = np.ones(protocol.cycle_frames) * 100
        for frame in range(10, 20):
            corrected[frame] = 100 + 50 * (1 - np.exp(-(frame - 10) / 3))
        peak_frame = 19
        for frame in range(20, protocol.cycle_frames):
            corrected[frame] = 100 + (
                corrected[peak_frame] - 100
            ) * np.exp(-(frame - peak_frame) / 7)

        row = analyze_protocol_kinetics(
            time,
            corrected,
            protocol,
            KineticsParameters(response_window_s=40, min_r2=0, smoothing_frames=1),
        )[0]

        self.assertEqual(row["rise_fit_status"], "Valid")
        self.assertEqual(row["decay_fit_status"], "Valid")
        self.assertAlmostEqual(
            row["rise_t_half_s"],
            row["tau_rise_s"] * np.log(2),
            places=6,
        )
        self.assertAlmostEqual(
            row["decay_t_half_s"],
            row["tau_decay_s"] * np.log(2),
            places=6,
        )

    def test_protocol_t_half_blank_for_unusable_fit(self):
        protocol = StimulationProtocol(cycles=1)
        time = np.arange(protocol.cycle_frames, dtype=float)
        corrected = np.ones(protocol.cycle_frames) * 100
        corrected[protocol.pre_stim_frames] = 150

        row = analyze_protocol_kinetics(
            time,
            corrected,
            protocol,
            KineticsParameters(response_window_s=40, min_r2=0, smoothing_frames=1),
        )[0]

        self.assertEqual(row["fit_status"], "Peak at window end")
        self.assertFalse(np.isfinite(row["rise_t_half_s"]))
        self.assertFalse(np.isfinite(row["decay_t_half_s"]))

    def test_trace_metrics_t_half_is_derived_from_decay_tau(self):
        time = np.arange(20, dtype=float)
        dff = np.zeros(20, dtype=float)
        dff[5:] = np.exp(-(time[5:] - 5) / 4)
        corrected = 100 + dff

        metrics = trace_metrics(time, corrected, dff, (0, 3), [{"start_s": 4, "response_window_s": 16}])

        self.assertTrue(np.isfinite(metrics["tau_decay_s"]))
        self.assertAlmostEqual(
            metrics["t_half_s"],
            metrics["tau_decay_s"] * np.log(2),
            places=6,
        )

    def test_spatial_slopes_report_peak_and_time_to_peak_regression_r2(self):
        rows = [
            {
                "axon_id": "axon-a",
                "axon_label": "Axon A",
                "cycle": 1,
                "distance_um": 0.0,
                "peak_dff": 1.0,
                "time_to_peak_s": 2.0,
            },
            {
                "axon_id": "axon-a",
                "axon_label": "Axon A",
                "cycle": 1,
                "distance_um": 10.0,
                "peak_dff": 2.0,
                "time_to_peak_s": 4.0,
            },
            {
                "axon_id": "axon-a",
                "axon_label": "Axon A",
                "cycle": 1,
                "distance_um": 20.0,
                "peak_dff": 3.0,
                "time_to_peak_s": 6.0,
            },
        ]

        slopes = spatial_slope_rows(rows)
        by_metric = {row["metric"]: row for row in slopes}

        self.assertAlmostEqual(by_metric["Peak_dFF"]["slope"], 0.1)
        self.assertAlmostEqual(by_metric["Time_to_peak_s"]["slope"], 0.2)
        self.assertAlmostEqual(by_metric["Peak_dFF"]["R2"], 1.0)
        self.assertEqual(set(by_metric), {"Peak_dFF", "Time_to_peak_s"})

    def test_decay_fit_usable_requires_valid_status_r2_and_tau(self):
        self.assertTrue(
            decay_fit_usable(
                {"decay_fit_status": "Valid", "decay_r2": 0.7, "tau_decay_s": 3.0}
            )
        )
        for status in ("Low R²", "Tau too large", "Peak at window end", "Invalid amplitude"):
            self.assertFalse(
                decay_fit_usable(
                    {"decay_fit_status": status, "decay_r2": 0.95, "tau_decay_s": 3.0}
                )
            )
        self.assertFalse(
            decay_fit_usable(
                {"decay_fit_status": "Valid", "decay_r2": 0.69, "tau_decay_s": 3.0}
            )
        )
        self.assertFalse(
            decay_fit_usable(
                {"decay_fit_status": "Valid", "decay_r2": 0.95, "tau_decay_s": np.nan}
            )
        )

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
            KineticsParameters(response_window_s=40, min_r2=0.5, smoothing_frames=1),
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
            KineticsParameters(response_window_s=40, min_r2=0.0, smoothing_frames=1),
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
            KineticsParameters(response_window_s=40, min_r2=0.0, smoothing_frames=3),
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
            KineticsParameters(response_window_s=40, min_r2=0.99, smoothing_frames=1),
        )[0]

        self.assertIn(
            row["fit_status"],
            {"Low R²", "Not enough points", "Peak at window end", "Invalid amplitude"},
        )


class IntegrityTests(unittest.TestCase):
    def _write_movie(self, directory: Path, movie: np.ndarray) -> Path:
        store_path = directory / "movie.zarr"
        root = zarr.open_group(str(store_path), mode="w")
        root.create_dataset("raw", data=movie.astype(np.uint16), chunks=(1, 8, 8))
        return store_path

    def test_unique_200_frame_movie_has_no_integrity_warning(self):
        with tempfile.TemporaryDirectory() as temporary:
            movie = np.arange(200, dtype=np.uint16)[:, None, None] + np.arange(
                64, dtype=np.uint16
            ).reshape(1, 8, 8)
            report = movie_integrity_report(
                self._write_movie(Path(temporary), movie),
                StimulationProtocol(),
            )
            self.assertFalse(report["suspicious"])
            self.assertEqual(report["expected_frames"], 200)
            self.assertEqual(report["detected_frames"], 200)
            trace_report = trace_integrity_report(
                np.arange(200, dtype=float),
                {"raw": np.arange(100, 300, dtype=float)},
                StimulationProtocol(),
            )
            self.assertFalse(trace_report["suspicious"])

    def test_systematic_pairwise_duplication_warns_without_modifying_movie(self):
        with tempfile.TemporaryDirectory() as temporary:
            unique = np.arange(100, dtype=np.uint16)[:, None, None] + np.arange(
                64, dtype=np.uint16
            ).reshape(1, 8, 8)
            movie = np.repeat(unique, 2, axis=0)
            report = movie_integrity_report(
                self._write_movie(Path(temporary), movie),
                StimulationProtocol(),
            )
            self.assertTrue(report["suspicious"])
            self.assertIn(
                "systematic_pairwise_duplication",
                {warning["code"] for warning in report["warnings"]},
            )
            self.assertEqual(report["detected_frames"], 200)

    def test_repeated_cycle_sized_block_warns(self):
        with tempfile.TemporaryDirectory() as temporary:
            block = np.arange(50, dtype=np.uint16)[:, None, None] + np.arange(
                64, dtype=np.uint16
            ).reshape(1, 8, 8)
            movie = np.concatenate(
                [block, block.copy(), block + 1000, block + 2000],
                axis=0,
            )
            report = movie_integrity_report(
                self._write_movie(Path(temporary), movie),
                StimulationProtocol(),
            )
            self.assertTrue(report["suspicious"])
            self.assertIn(
                "repeated_cycle_sized_block",
                {warning["code"] for warning in report["warnings"]},
            )

    def test_protocol_frame_count_mismatch_warns_with_expected_and_detected(self):
        with tempfile.TemporaryDirectory() as temporary:
            movie = np.arange(250, dtype=np.uint16)[:, None, None] + np.arange(
                64, dtype=np.uint16
            ).reshape(1, 8, 8)
            report = movie_integrity_report(
                self._write_movie(Path(temporary), movie),
                StimulationProtocol(),
            )
            self.assertTrue(report["suspicious"])
            self.assertEqual(report["expected_frames"], 200)
            self.assertEqual(report["detected_frames"], 250)


class SyntheticServiceTests(unittest.TestCase):
    def add_background_roi(self, service: PipelineService, project_id: str) -> dict:
        project = service.db.get_project(project_id)
        metadata = dict(project['metadata'], analysis_baseline_s=[0, 2])
        service.db.update_project(project_id, metadata_json=json.dumps(metadata))
        events = service.db.list_events(project_id)
        service.set_events(project_id, [dict(e, response_window_s=20) for e in events])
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

    def test_integrity_acknowledgement_is_required_for_axon_profile(self):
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
            payload = service.create_synthetic_project(seed=21)
            project_id = payload["project"]["id"]
            self.add_background_roi(service, project_id)
            axon = service.add_roi(
                project_id,
                {
                    "class_name": "axon",
                    "label": "Profile axon",
                    "geometry": {
                        "type": "polyline",
                        "points": [[20, 80], [120, 80]],
                        "width_um": 0.8,
                    },
                },
            )

            report = service.integrity_report(project_id)
            self.assertFalse(report["suspicious"])
            self.assertIsNone(report["expected_frames"])
            profile = service.axon_profile(project_id, {"axon_roi_id": axon["id"]})
            self.assertFalse(profile["potentially_invalid"])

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
                    "timing_source": "synthetic fixture",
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

    def test_axon_profile_circular_rois_are_temporary_and_spaced(self):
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
            payload = service.create_synthetic_project(seed=13)
            project_id = payload["project"]["id"]
            self.add_background_roi(service, project_id)
            axon = service.add_roi(
                project_id,
                {
                    "class_name": "axon",
                    "label": "Profile axon",
                    "geometry": {
                        "type": "polyline",
                        "points": [[20, 80], [230, 80]],
                        "width_um": 0.8,
                    },
                },
            )
            before_ids = {roi["id"] for roi in service.db.list_rois(project_id)}
            service.acknowledge_integrity_warning(project_id)

            profile = service.axon_profile(
                project_id,
                {
                    "axon_roi_id": axon["id"],
                    "spacing_um": 5,
                    "diameter_um": 1.2,
                    "baseline_start_s": 0,
                    "baseline_end_s": 2,
                    "protocol": {
                        "cycles": 4,
                        "pre_stim_frames": 10,
                        "stim_frames": 1,
                        "post_stim_frames": 40,
                        "initial_offset_frames": 0,
                        "exclude_stim_frame_from_fitting": True,
                    },
                },
            )

            after_ids = {roi["id"] for roi in service.db.list_rois(project_id)}
            self.assertEqual(before_ids, after_ids)
            self.assertEqual(len(profile["rois"]), 9)
            self.assertEqual([item["roi_number"] for item in profile["rois"]], list(range(1, 10)))
            self.assertEqual([item["label"] for item in profile["rois"][:3]], ["Profile axon ROI 1", "Profile axon ROI 2", "Profile axon ROI 3"])
            self.assertEqual({item["axon_label"] for item in profile["rois"]}, {"Profile axon"})
            self.assertEqual([round(item["distance_um"]) for item in profile["rois"]], [0, 5, 10, 15, 20, 25, 30, 35, 40])
            self.assertTrue(all(item["geometry"]["type"] == "ellipse" for item in profile["rois"]))
            self.assertAlmostEqual(profile["rois"][0]["geometry"]["center"][0], 20)
            self.assertAlmostEqual(profile["rois"][1]["geometry"]["center"][0], 45)
            self.assertIn("raw", profile["rois"][0]["trace"])
            self.assertIn("dff", profile["rois"][0]["trace"])
            self.assertIn("kinetics", profile["rois"][0]["trace"])
            self.assertEqual(len(profile["rois"][0]["trace"]["kinetics"]), 1)

            reversed_profile = service.axon_profile(
                project_id,
                {
                    "axon_roi_id": axon["id"],
                    "spacing_um": 5,
                    "diameter_um": 1.2,
                    "distance_zero": "end",
                    "baseline_start_s": 0,
                    "baseline_end_s": 2,
                },
            )
            self.assertAlmostEqual(reversed_profile["rois"][0]["geometry"]["center"][0], 230)
            self.assertEqual([round(item["distance_um"]) for item in reversed_profile["rois"]], [0, 5, 10, 15, 20, 25, 30, 35, 40])

            service.add_roi(
                project_id,
                {
                    "class_name": "soma",
                    "label": "Soma near distal end",
                    "geometry": {
                        "type": "ellipse",
                        "center": [230, 80],
                        "radii": [8, 8],
                        "rotation": 0,
                    },
                },
            )
            anchored_profile = service.axon_profile(
                project_id,
                {
                    "axon_roi_id": axon["id"],
                    "spacing_um": 5,
                    "diameter_um": 1.2,
                    "baseline_start_s": 0,
                    "baseline_end_s": 2,
                },
            )
            self.assertAlmostEqual(anchored_profile["rois"][0]["geometry"]["center"][0], 230)
            self.assertEqual(
                [round(item["distance_um"]) for item in anchored_profile["rois"]],
                [0, 5, 10, 15, 20, 25, 30, 35, 40],
            )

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
                & (times < data["baseline_end_s"])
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
            self.assertEqual(len(data["kinetics"]), 1)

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
            second_axon = service.add_roi(
                project_id,
                {
                    "class_name": "axon",
                    "label": "Second axon",
                    "geometry": {
                        "type": "polyline",
                        "points": [[40, 170], [90, 170], [130, 190]],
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
            service.acknowledge_integrity_warning(project_id)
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
            self.assertNotIn("Axon Distance", workbook.sheetnames)
            self.assertNotIn("Axon Segment Details", workbook.sheetnames)
            self.assertIn("Kinetics", workbook.sheetnames)
            self.assertNotIn("Axon Profile", workbook.sheetnames)
            self.assertNotIn("Axon Traces", workbook.sheetnames)
            self.assertNotIn("Axon Profile Segments", workbook.sheetnames)
            self.assertNotIn("Axon Profile Heatmap", workbook.sheetnames)
            self.assertNotIn("Axon Profile Plots", workbook.sheetnames)
            self.assertEqual(len(workbook["Raw Traces"]._charts), 1)
            self.assertEqual(len(workbook["dF_F"]._charts), 1)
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

            metric_headers = [
                cell.value for cell in workbook["ROI Metrics"][1]
            ]
            self.assertIn("raw_amplitude", metric_headers)
            self.assertIn("dff_amplitude", metric_headers)
            self.assertIn("t_half_s", metric_headers)
            self.assertIn("tau_decay_s", metric_headers)
            self.assertEqual(metric_headers, ROI_METRIC_HEADERS)
            kinetics_headers = [
                cell.value for cell in workbook["Kinetics"][1]
            ]
            self.assertEqual(
                kinetics_headers,
                [
                    "roi_id",
                    "cycle",
                    "peak_dff",
                    "time_to_peak_s",
                    "tau_rise_s",
                    "rise_t_half_s",
                    "tau_decay_s",
                    "decay_t_half_s",
                    "fit_status",
                ],
            )
            self.assertIn("tau_rise_s", kinetics_headers)
            self.assertGreater(workbook["Kinetics"].max_row, 1)

            axon_archive = build_export(
                service,
                project_id,
                None,
                {
                    "spacing_um": 5,
                    "diameter_um": 1.0,
                    "baseline_start_s": 0,
                    "baseline_end_s": 2,
                    "protocol": StimulationProtocol().as_dict(),
                },
            )
            with zipfile.ZipFile(axon_archive) as bundle:
                bundle_names = bundle.namelist()
                self.assertIn("Axon_Raw_Fluorescence_Traces.png", bundle_names)
                self.assertIn("Axon_DeltaF_over_F_Traces.png", bundle_names)
                self.assertFalse(
                    any(name.endswith("_Axon_Heatmap.png") for name in bundle_names)
                )
                workbook_path.write_bytes(
                    bundle.read("synthetic_11_fluorescence_results.xlsx")
                )
            axon_workbook = load_workbook(workbook_path, read_only=False)
            self.assertIn("Axon Traces", axon_workbook.sheetnames)
            self.assertIn("Manual axon Spatial Kinetics", axon_workbook.sheetnames)
            self.assertIn("Second axon Spatial Kinetics", axon_workbook.sheetnames)
            self.assertIn("Axon Spatial Slopes", axon_workbook.sheetnames)
            self.assertNotIn("Axon Heatmap Data", axon_workbook.sheetnames)
            self.assertNotIn("Axon Spatial Kinetics", axon_workbook.sheetnames)
            axon_headers = [
                cell.value for cell in axon_workbook["Axon Traces"][1]
            ]
            self.assertEqual(axon_headers[:2], ["frame", "time_s"])
            self.assertTrue(any("Manual axon ROI 1 raw (0 µm)" == header for header in axon_headers))
            self.assertTrue(any("Manual axon ROI 1 dF/F (0 µm)" == header for header in axon_headers))
            self.assertTrue(any("Second axon ROI 1 raw (0 µm)" == header for header in axon_headers))
            spatial_sheet = axon_workbook["Manual axon Spatial Kinetics"]
            spatial_headers = [cell.value for cell in spatial_sheet[2]]
            self.assertEqual(
                spatial_headers,
                [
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
                ],
            )
            self.assertGreater(spatial_sheet.max_row, 1)
            self.assertEqual(len(spatial_sheet._charts), 3)
            self.assertEqual(spatial_sheet["A1"].value, "Manual axon")
            self.assertTrue(
                all(
                    str(row[0]).startswith(axon["id"])
                    for row in spatial_sheet.iter_rows(min_row=3, values_only=True)
                )
            )
            first_data_row = [cell.value for cell in spatial_sheet[3]]
            self.assertIsNotNone(first_data_row[1])
            self.assertEqual(first_data_row[1], 0)
            self.assertEqual(first_data_row[2], 1)
            slope_rows = list(axon_workbook["Axon Spatial Slopes"].values)
            self.assertEqual(slope_rows[0], tuple([
                "axon_id",
                "axon_label",
                "cycle",
                "metric",
                "slope",
                "intercept",
                "R2",
                "n_segments_used",
                "regression_status",
            ]))
            self.assertTrue(any(row[3] == "Peak_dFF" for row in slope_rows[1:]))
            self.assertFalse(any(row[3] == "Onset_latency_s" for row in slope_rows[1:]))
            second_spatial_sheet = axon_workbook["Second axon Spatial Kinetics"]
            self.assertEqual(second_spatial_sheet["A1"].value, "Second axon")
            self.assertEqual(len(second_spatial_sheet._charts), 3)
            self.assertTrue(
                all(
                    str(row[0]).startswith(second_axon["id"])
                    for row in second_spatial_sheet.iter_rows(min_row=3, values_only=True)
                )
            )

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

            axon = service.add_roi(
                project_id,
                {
                    "class_name": "axon",
                    "label": "Saved axon",
                    "geometry": {
                        "type": "polyline",
                        "points": [[40, 80], [100, 80]],
                        "width_um": 0.8,
                    },
                },
            )
            saved_with_axon = service.save_analysis_roi(axon["id"])
            self.assertEqual(saved_with_axon["count"], 2)
            service.acknowledge_integrity_warning(
                project_id,
                StimulationProtocol().as_dict(),
            )

            aggregate = build_aggregate_export(
                service,
                service.db.saved_analysis_roi_ids(),
                protocol_payload=StimulationProtocol().as_dict(),
                axon_profile_payload={
                    "spacing_um": 20,
                    "diameter_um": 1,
                    "distance_zero": "start",
                },
            )
            aggregate_workbook = load_workbook(aggregate)
            self.assertIn("Saved Axon Spatial Metrics", aggregate_workbook.sheetnames)
            self.assertIn("Saved Axon Spatial Slopes", aggregate_workbook.sheetnames)
            self.assertIn("Saved Axon Slope Mean SEM", aggregate_workbook.sheetnames)
            rows = list(aggregate_workbook["Selected ROI Traces"].values)
            exported_ids = {row[3] for row in rows[1:]}
            self.assertEqual(exported_ids, {roi["id"], axon["id"]})

            removed = service.remove_analysis_roi(roi["id"])
            self.assertEqual(removed["count"], 1)
            cleared = service.clear_analysis_rois()
            self.assertEqual(cleared["count"], 0)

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
