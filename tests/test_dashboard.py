import unittest
from types import SimpleNamespace
import numpy as np
from oir_pipeline.dashboard import compare, plot, csv_export, catalog
from oir_pipeline.traces import _finish_trace, default_baseline


class FakeService:
    def __init__(self):
        self.rois = {str(i): {'id': str(i), 'project_id': p, 'label': str(i), 'class_name': 'soma', 'visible': True, 'status': 'accepted'} for i, p in enumerate(['a', 'a', 'b'])}
        self.db = SimpleNamespace(get_roi=lambda r: self.rois[r], get_project=lambda p: {'name': p}, get_recording=lambda p: {'timestamps_s': [0, 1, 2, 3] if p == 'a' else [0, .5, 1, 1.5, 2, 2.5, 3]}, list_events=lambda p: [{'start_s': 2}])
    def get_or_measure_trace(self, p, r, baseline):
        t=np.array(self.db.get_recording(p)['timestamps_s'])
        return {'data': {'corrected': np.where(t < 2, 10., 20. if p == 'a' else 40.).tolist()}}


class DashboardTests(unittest.TestCase):
    def options(self, **kwargs):
        return dict(roi_ids=['0','1','2'], baseline_start=0, baseline_end=2, response_start=2, response_end=3, **kwargs)
    def test_equal_recording_weight_and_time_alignment(self):
        result=compare(FakeService(), self.options())
        self.assertEqual(result['time_s'], [0,1,2,3])
        self.assertEqual(result['mean'], [0,0,2,2])
        self.assertAlmostEqual(result['sem'][2], 1)
        self.assertEqual(result['n'], 2)
        self.assertEqual(result['metrics'][0]['auc_dff_s'], 1)
        self.assertEqual(result['audit'][0]['baseline_frames'], 2)
        self.assertTrue(plot(result).startswith(b'\x89PNG'))
        self.assertIn('mean_dff', csv_export(result))
    def test_single_recording_sem_undefined(self):
        options=self.options();options['roi_ids']=['0']
        self.assertEqual(compare(FakeService(),options)['sem'], [None]*4)
    def test_stimulus_alignment(self):
        options=self.options(alignment='stimulus');options.update(baseline_start=-2,baseline_end=0,response_start=0,response_end=1)
        self.assertEqual(compare(FakeService(),options)['time_s'], [-2,-1,0,1])
    def test_invalid_baseline(self):
        service=FakeService();service.get_or_measure_trace=lambda *args: {'data':{'corrected':[-1]*4}}
        options=self.options();options['roi_ids']=['0']
        with self.assertRaisesRegex(ValueError, 'positive baseline'): compare(service,options)
    def test_normalization_and_invalid_f0(self):
        t=np.arange(4.);bg=np.zeros(4)
        for raw, expected in [(np.array([10.,10.,20.,30.]), [0,0,1,2]), (np.zeros(4), [np.nan]*4), (-np.ones(4),[np.nan]*4)]:
            result=_finish_trace(raw,bg,bg,bg,t,(0,2),[],1)
            np.testing.assert_allclose(result['dff'],expected,equal_nan=True)
    def test_dashboard_routes(self):
        from unittest.mock import patch
        import app_pipeline
        with patch.object(app_pipeline, "service", FakeService()):
            client=app_pipeline.app.test_client()
            self.assertEqual(client.get("/dashboard").status_code, 200)
            response=client.post("/api/dashboard/compare", json=self.options())
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json["n"], 2)
            self.assertEqual(client.post("/api/dashboard/export/svg", json=self.options()).status_code, 200)
            self.assertEqual(client.post("/api/dashboard/compare", json={}).status_code, 400)

    def test_catalog_explains_background_readiness(self):
        signal = {"id": "signal", "label": "Soma", "class_name": "soma", "status": "accepted"}
        background = {"id": "bg", "label": "BG", "class_name": "background", "status": "accepted"}
        rows = {"ready": [signal, background], "missing": [signal],
                "pending": [signal, dict(background, status="pending")],
                "multiple": [signal, background, dict(background, id="bg2")]}
        service = SimpleNamespace(db=SimpleNamespace(
            list_projects=lambda: [{"id": key, "name": key, "source_path": key} for key in rows],
            list_rois=lambda pid, include_hidden: rows[pid]))
        projects = {p["id"]: p for p in catalog(service)}
        self.assertIsNone(projects["ready"]["unavailable_reason"])
        self.assertIn("No accepted", projects["missing"]["unavailable_reason"])
        self.assertIn("No accepted", projects["pending"]["unavailable_reason"])
        self.assertIn("Multiple", projects["multiple"]["unavailable_reason"])
        self.assertEqual(len(projects["ready"]["rois"]), 1)

    def test_default_baseline_excludes_stimulation(self):
        with self.assertRaisesRegex(ValueError, 'explicit baseline'):
            default_baseline(np.arange(5.), [{'start_s':2}])

if __name__=='__main__': unittest.main()

class GraphVisibilityTests(unittest.TestCase):
    def test_hidden_curves_apply_to_all_cycles_without_changing_statistics(self):
        from unittest.mock import patch
        from matplotlib.axes import Axes
        from copy import deepcopy
        result=compare(FakeService(),dict(roi_ids=['0','1','2'],baseline_start=0,baseline_end=2,response_start=2,response_end=3))
        original=deepcopy(result)
        result['options']=dict(result['options'],view='rois',hidden_roi_ids=['0','1'])
        result['cycles']=[deepcopy(original),deepcopy(original)]
        calls=[];plot_original=Axes.plot
        def capture(axis,*args,**kwargs):
            calls.append(args);return plot_original(axis,*args,**kwargs)
        with patch.object(Axes,'plot',capture):
            self.assertTrue(plot(result).startswith(b'\x89PNG'))
        self.assertEqual(len(calls),2)
        self.assertEqual(result['mean'],original['mean'])
        self.assertEqual(result['roi_count'],3)
        self.assertEqual(len(result['roi_traces']),3)
