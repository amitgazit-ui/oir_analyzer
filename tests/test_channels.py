import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from oir_pipeline.config import PipelineConfig
from oir_pipeline.service import PipelineService
from oir_pipeline.zarr_compat import zarr


def fake_metadata(channel, channels):
    return {
        "source_name": "movie.oir", "frames": 4, "height": 8, "width": 8,
        "channels": channels, "z_planes": 1, "channel": channel, "z_index": 0,
        "pixel_size_um": 0.5, "timestamps_s": [0.0, 0.5, 1.0, 1.5],
        "timing_source": "verified", "timing_kind": "verified_interval",
        "embedded_roi_count": 0, "stimulation_regions": [], "stimulus_events": [],
        "bioformats_version": "fake", "dtype": "uint16", "embedded_rois": [],
    }


class ChannelImportTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = directory / "movie.oir"
        self.source.write_bytes(b"")
        self.service = PipelineService(
            PipelineConfig(root=directory, data_roots=(directory,), java_home=directory))
        self.calls = []

    def fake_ingest(self, channel_count, fail=False):
        def ingest(source, store_paths, config, z_index, progress, **options):
            paths = store_paths(channel_count)
            self.calls.append({"channels": list(paths), "z_index": z_index, **options})
            if fail:
                raise ValueError("Unreadable channel")
            for path in paths.values():
                zarr.open_group(str(path), mode="w").create_dataset(
                    "raw", data=np.zeros((4, 8, 8), np.uint16))
            return {channel: fake_metadata(channel, channel_count) for channel in paths}
        return patch("oir_pipeline.service.ingest_channels", ingest)

    def test_two_channels_preserve_independent_projects_and_timing_options(self):
        options = {"z_index": 0, "frame_interval_s": 0.5, "timing_source": "verified"}
        with self.fake_ingest(2):
            projects = self.service.create_channel_projects(self.source, "Test", **options)
        self.assertEqual(len(self.calls), 1, "both channels must come from one read")
        self.assertEqual(self.calls[0], {"channels": [0, 1], **options})
        names = [p["project"]["name"] for p in projects]
        self.assertEqual(names, ["Test · Channel 1", "Test · Channel 2"])
        ids = {p["project"]["id"] for p in projects}
        self.assertEqual(len(ids), 2)
        self.assertEqual([self.service.db.get_recording(i)["channel"] for i in
                          [p["project"]["id"] for p in projects]], [0, 1])

    def test_single_channel_recording_only_imports_once(self):
        with self.fake_ingest(1):
            projects = self.service.create_channel_projects(self.source)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual([p["project"]["name"] for p in projects], ["movie · Channel 1"])

    def test_three_channel_recording_imports_first_two(self):
        with self.fake_ingest(3):
            projects = self.service.create_channel_projects(self.source)
        self.assertEqual(self.calls[0]["channels"], [0, 1])
        self.assertEqual(len(projects), 2)

    def test_single_channel_project_keeps_requested_channel(self):
        with self.fake_ingest(2):
            payload = self.service.create_project(self.source, "Only red", channel=1)
        self.assertEqual(self.calls[0]["channels"], [1])
        self.assertEqual(payload["project"]["name"], "Only red")

    def test_second_channel_failure_is_reported(self):
        with self.fake_ingest(2, fail=True):
            with self.assertRaisesRegex(ValueError, "Unreadable channel"):
                self.service.create_channel_projects(self.source)
        statuses = {p["status"] for p in self.service.db.list_projects()}
        self.assertEqual(statuses, {"failed"})


if __name__ == "__main__":
    unittest.main()
