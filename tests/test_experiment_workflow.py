import tempfile
import unittest
import io
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import numpy as np

from oir_pipeline.dashboard import compare, plot, csv_export
from oir_pipeline.db import Database
from oir_pipeline.experiments import profiles, save_profiles
from oir_pipeline.review import background_candidates


class RecordingService:
    def __init__(self):
        self.calls = 0
        self.db = SimpleNamespace(
            get_roi=lambda rid: dict(id=rid, project_id=rid, label=rid, class_name='soma', visible=True, status='accepted'),
            get_project=lambda pid: {'name': pid},
            get_recording=lambda pid: {'timestamps_s': list(range(8))},
            list_events=lambda pid: [{'start_s': 2}, {'start_s': 5}])

    def get_or_measure_trace(self, pid, rid, baseline):
        self.calls += 1
        amplitude = {'a': 1, 'b': 3, 'c': 6, 'd': 10}[pid]
        return {'data': {'corrected': [10,10,10*(1+amplitude),10*(1+amplitude),10,
                                        10*(1+amplitude*2),10*(1+amplitude*2),10]}}


def labels():
    return {pid: dict(experiment_type='pacmn', condition='Pink + PACmn', sensor='Pink / red',
                      protocol='2 activations', culture='A' if pid != 'd' else 'B',
                      well='W2' if pid == 'c' else 'W1') for pid in 'abcd'}


class ExperimentWorkflowTests(unittest.TestCase):
    def options(self, **kwargs):
        return dict(roi_ids=list('abcd'), alignment='stimulus', cycle_mode='separate', strict_group=True,
                    baseline_start=-2, baseline_end=0, response_start=0, response_end=1,
                    averaging_unit='culture', **kwargs)

    def test_culture_weighting_and_shared_baseline_cycles(self):
        service = RecordingService()
        with patch('oir_pipeline.dashboard.profiles', return_value=labels()):
            result = compare(service, self.options())
        # A: mean(mean(1,3),6)=4; B:10. Cultures receive equal weight.
        self.assertEqual(result['n'], 2)
        self.assertEqual(result['unit'], 'cultures')
        self.assertEqual(result['mean'][-1], 7)
        self.assertAlmostEqual(result['sem'][-1], 3)
        self.assertEqual(result['cycles'][1]['mean'][-1], 14)
        self.assertEqual(service.calls, 4, 'Cycles must reuse each ROI measurement')
        self.assertEqual(len(result['roi_traces']), 4)
        self.assertIn('cycle,time_s', csv_export(result))

    def test_cycle_average_does_not_inflate_n(self):
        options = self.options(); options['cycle_mode'] = 'average'
        with patch('oir_pipeline.dashboard.profiles', return_value=labels()):
            result = compare(RecordingService(), options)
        self.assertEqual(result['averaged_cycle_count'], 2)
        self.assertEqual(result['n'], 2)
        self.assertEqual(result['mean'][-1], 10.5)
        self.assertEqual(result['sem'][-1], 4.5)
        for view in ('all', 'sem', 'mean', 'rois'):
            result['options']['view'] = view
            self.assertTrue(plot(result, 'svg').startswith(b'<?xml'))

    def test_mixed_groups_rejected(self):
        for field, value in [('experiment_type','light_control'), ('condition','different dose'),
                             ('sensor','other channel'), ('protocol','different pulse')]:
            profiles = labels(); profiles['b'][field] = value
            options = self.options(); options['cycle_mode'] = 'single'
            with patch('oir_pipeline.dashboard.profiles', return_value=profiles):
                with self.assertRaisesRegex(ValueError, 'Different experiment'):
                    compare(RecordingService(), options)

    def test_unknown_culture_requires_explicit_recording_summary(self):
        profiles = labels(); profiles['a']['culture'] = ''
        with patch('oir_pipeline.dashboard.profiles', return_value=profiles):
            with self.assertRaisesRegex(ValueError, 'Culture averaging needs'):
                compare(RecordingService(), self.options())
            options = self.options(); options['averaging_unit'] = 'recording'
            result = compare(RecordingService(), options)
        self.assertEqual(result['n'], 4)
        self.assertEqual(result['mean'][-1], 5)
        self.assertTrue(any('independence' in w for w in result['warnings']))

    def test_missing_cycles_and_overlapping_windows_rejected(self):
        service = RecordingService()
        service.db.list_events = lambda pid: [{'start_s': 2}] if pid == 'a' else [{'start_s':2}, {'start_s':5}]
        with patch('oir_pipeline.dashboard.profiles', return_value=labels()):
            with self.assertRaisesRegex(ValueError, 'same number'):
                compare(service, self.options())
            options = self.options(); options['response_end'] = 4
            with self.assertRaisesRegex(ValueError, 'next activation'):
                compare(RecordingService(), options)

    def test_profile_persistence_and_partial_bulk_updates(self):
        with tempfile.TemporaryDirectory() as folder:
            service = SimpleNamespace(db=Database(Path(folder)/'test.sqlite'))
            with patch('oir_pipeline.dashboard.catalog', return_value=[{'id':'a'}, {'id':'b'}]):
                save_profiles(service, ['a'], dict(culture='A', well='W1'))
                save_profiles(service, ['a','b'], dict(experiment_type='pacmn', condition='control'))
                self.assertEqual(profiles(service)['a']['culture'], 'A')
                self.assertNotIn('culture', profiles(service)['b'])
                with self.assertRaisesRegex(ValueError, 'existing recordings'):
                    save_profiles(service, ['missing'], {})

    def test_background_suggestions_avoid_signal_and_black_borders(self):
        mean = np.full((100,100), 10.); std = np.ones_like(mean)
        mean[:10] = 0; mean[40:60,40:60] = 100
        rois = [dict(class_name='soma', status='accepted', geometry=dict(type='ellipse', center=[50,50], radii=[15,15]))]
        suggestions = background_candidates(mean, std, rois, 1)
        self.assertEqual(len(suggestions), 3)
        from oir_pipeline.geometry import geometry_to_mask
        for geometry in suggestions:
            mask = geometry_to_mask(geometry, mean.shape, 1)
            self.assertTrue((mean[mask] == 10).all())
        self.assertEqual(background_candidates(np.zeros((30,30)), np.zeros((30,30)), [], 1), [])

    def test_exports_reuse_comparison_snapshot(self):
        import app_pipeline
        service = RecordingService()
        options = self.options(); options.update(cycle_mode='single', averaging_unit='recording', strict_group=False)
        with patch.object(app_pipeline, 'service', service):
            client = app_pipeline.app.test_client()
            response = client.post('/api/dashboard/compare', json=options)
            self.assertEqual(response.status_code, 200)
            calls = service.calls
            snapshot = {'snapshot_id': response.json['snapshot_id']}
            self.assertEqual(client.post('/api/dashboard/export/svg', json=snapshot).status_code, 200)
            self.assertEqual(client.post('/api/dashboard/export/json', json=snapshot).status_code, 200)
            self.assertEqual(service.calls, calls)

    def test_named_analysis_survives_restart_and_can_be_extended(self):
        from oir_pipeline.analysis_store import save_analysis, load_analysis, list_analyses, result_package
        options = self.options(); options.update(cycle_mode='single', averaging_unit='recording', strict_group=False)
        result = compare(RecordingService(), options)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'analyses.sqlite'
            service = SimpleNamespace(db=Database(path))
            first = save_analysis(service, 'PACmn group', result)
            restarted = SimpleNamespace(db=Database(path))
            loaded = load_analysis(restarted, first['id'])
            self.assertEqual(loaded['result']['options']['roi_ids'], list('abcd'))
            self.assertEqual(loaded['result']['mean'], result['mean'])
            options['roi_ids'] = ['a','b']
            changed = compare(RecordingService(), options)
            saved = save_analysis(restarted, 'PACmn group', changed, first['id'])
            self.assertEqual(saved['id'], first['id'])
            self.assertEqual(len(list_analyses(restarted)), 1)
            self.assertEqual(saved['result']['roi_count'], 2)
            changed_group = dict(changed, profiles={'a': dict(experiment_type='neuromodulator')})
            with self.assertRaisesRegex(ValueError, 'different experiment group'):
                save_analysis(restarted, 'Wrong group', changed_group, first['id'])
            second = save_analysis(restarted, 'Other separate group', result)
            archive = result_package([saved, second])
            with zipfile.ZipFile(io.BytesIO(archive)) as package:
                self.assertEqual(len([n for n in package.namelist() if n.endswith('.png')]), 8)
                self.assertEqual(len([n for n in package.namelist() if n.endswith('.csv')]), 6)
                self.assertIn('READ_ME.txt', package.namelist())

    def test_saved_analysis_routes_and_one_package_download(self):
        import app_pipeline
        options = self.options(); options.update(cycle_mode='single', averaging_unit='recording', strict_group=False)
        result = compare(RecordingService(), options)
        with tempfile.TemporaryDirectory() as folder:
            service = SimpleNamespace(db=Database(Path(folder)/'test.sqlite'))
            with patch.object(app_pipeline, 'service', service), patch.dict(app_pipeline.comparison_snapshots, {'test-result': result}):
                client = app_pipeline.app.test_client()
                saved = client.post('/api/dashboard/analyses', json={'snapshot_id':'test-result', 'name':'PACmn group'})
                self.assertEqual(saved.status_code, 200)
                identifier = saved.json['id']
                self.assertEqual(len(client.get('/api/dashboard/analyses').json['analyses']), 1)
                loaded = client.get('/api/dashboard/analyses/' + identifier)
                self.assertEqual(loaded.json['result']['snapshot_id'], 'saved:' + identifier)
                self.assertEqual(loaded.json['result']['options']['roi_ids'], list('abcd'))
                response = client.post('/api/dashboard/analyses-package', json={})
                self.assertEqual(response.status_code, 200)
                with zipfile.ZipFile(io.BytesIO(response.data)) as package:
                    self.assertEqual(len([n for n in package.namelist() if n.endswith('.png')]), 4)
                self.assertEqual(client.post('/api/dashboard/export/json', json={'snapshot_id':'saved:' + identifier}).status_code, 200)

    def test_approving_another_background_selects_exactly_one(self):
        from oir_pipeline.service import PipelineService
        with tempfile.TemporaryDirectory() as folder:
            service = PipelineService.__new__(PipelineService)
            service.db = Database(Path(folder)/'test.sqlite')
            pid = service.db.create_project('test', Path(folder)/'test.oir', Path(folder))
            geometry = dict(type='ellipse', center=[10,10], radii=[3,3])
            a = service.db.add_roi(pid, 'background', 'A', geometry, .5, 'pending', 'automatic')
            b = service.db.add_roi(pid, 'background', 'B', geometry, .5, 'pending', 'automatic')
            service.update_roi(a, {'status':'accepted'})
            self.assertEqual(service.background_roi(pid)['id'], a)
            service.update_roi(b, {'status':'accepted'})
            self.assertEqual(service.background_roi(pid)['id'], b)
            self.assertEqual(service.db.get_roi(a)['status'], 'pending')


if __name__ == '__main__':
    unittest.main()
