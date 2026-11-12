import unittest
from unittest.mock import Mock

from oir_pipeline.service import PipelineService


class ChannelImportTests(unittest.TestCase):
    def test_two_channels_preserve_independent_projects_and_timing_options(self):
        service = object.__new__(PipelineService)
        first = {"project": {"id": "c1", "metadata": {"channels": 2}}}
        second = {"project": {"id": "c2"}, "recording": {"channels": 2}}
        service.create_project = Mock(side_effect=[first, second])
        options = {"z_index": 1, "frame_interval_s": 0.5, "timing_source": "verified"}
        self.assertEqual(service.create_channel_projects("movie.oir", "Test", **options), [first, second])
        self.assertEqual(service.create_project.call_args_list[0].kwargs, {"channel": 0, **options})
        self.assertEqual(service.create_project.call_args_list[1].kwargs, {"channel": 1, **options})
        self.assertEqual(service.create_project.call_args_list[1].args[1], "Test · Channel 2")

    def test_single_channel_recording_only_imports_once(self):
        service = object.__new__(PipelineService)
        first = {"project": {"id": "c1", "metadata": {"channels": 1}}}
        service.create_project = Mock(return_value=first)
        self.assertEqual(service.create_channel_projects("movie.oir"), [first])
        service.create_project.assert_called_once_with("movie.oir", "movie · Channel 1", channel=0)

    def test_second_channel_failure_is_reported(self):
        service = object.__new__(PipelineService)
        service.create_project = Mock(side_effect=[
            {"project": {"metadata": {"channels": 2}}}, ValueError("Unreadable channel"),
        ])
        with self.assertRaisesRegex(ValueError, "Unreadable channel"):
            service.create_channel_projects("movie.oir")
