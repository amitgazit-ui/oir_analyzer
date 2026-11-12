import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app_pipeline import app
from oir_pipeline.exports import _measure_presentation_traces


class ExportBaselineTests(unittest.TestCase):
    def test_export_forwards_entered_zero_start_without_prior_trace(self):
        with patch('app_pipeline.service') as service, patch('oir_pipeline.exports.build_export', return_value=Path('results.zip')) as build:
            response = app.test_client().post('/api/projects/example/export', json={'baseline_start_s': '0', 'baseline_end_s': '10'})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(build.call_args.kwargs['baseline'], (0.0, 10.0))

    def test_incomplete_or_invalid_baseline_stops_before_movie_scan(self):
        for start, end in [('', '10'), ('0', ''), ('10', '0'), ('nan', '10')]:
            with patch('app_pipeline.service') as service, patch('oir_pipeline.exports.build_export') as build:
                response = app.test_client().post('/api/projects/example/export', json={'baseline_start_s': start, 'baseline_end_s': end})
                self.assertIn('baseline', response.get_json()['error'].lower())
                service.require_integrity_acknowledgement.assert_not_called()
                build.assert_not_called()

    def test_every_exported_roi_receives_selected_baseline(self):
        service = Mock()
        service.get_or_measure_traces.return_value = [{'data': {'raw': [1, 2]}}, {'data': {'raw': [3, 4]}}]
        traces = _measure_presentation_traces(service, 'project', [{'id': 'a'}, {'id': 'b'}], baseline=(0, 10))
        service.get_or_measure_traces.assert_called_once_with('project', ['a', 'b'], baseline=(0, 10))
        self.assertEqual([roi['id'] for roi, _data in traces], ['a', 'b'])
        self.assertEqual(traces[1][1], {'raw': [3, 4]})
