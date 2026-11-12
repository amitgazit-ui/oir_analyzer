import unittest
import numpy as np
from oir_pipeline.timing import normalize_events, verified_timing, validate_timestamps
from oir_pipeline.traces import _finish_trace, default_baseline
from oir_pipeline.kinetics import analyze_kinetics, analyze_protocol_kinetics

class ExperimentTimingTests(unittest.TestCase):
    def finish(self, raw, bg, time=None, baseline=(0, 10), events=None):
        raw=np.asarray(raw,float); bg=np.asarray(bg,float)
        time=np.arange(len(raw)) if time is None else time
        return _finish_trace(raw,bg,bg,bg,np.asarray(time),baseline,events,10)

    def test_seconds_events_do_not_move_when_interval_changes(self):
        e=[dict(start_s=300,duration_ms=120)]
        first=normalize_events(e,verified_timing(1000,1.084482,'export confirmed by user')['timestamps_s'])
        second=normalize_events(first,verified_timing(1000,2,'another acquisition')['timestamps_s'])
        self.assertEqual(first[0]['first_frame_at_or_after_index_0'],277)
        self.assertEqual(second[0]['first_frame_at_or_after_index_0'],150)
        self.assertEqual(second[0]['start_s'],300)
        self.assertAlmostEqual(second[0]['end_s'],300.12)

    def test_irregular_frames_and_explicit_index_origin(self):
        t=[0,.2,.7,1.8]
        e=normalize_events([dict(frame_number=3,frame_indexing='one-based')],t)
        self.assertEqual(e[0]['start_s'],.7)
        self.assertEqual(normalize_events(e,[0,1,2,3])[0]['start_s'],.7)
        with self.assertRaises(ValueError): normalize_events([dict(frame_number=1)],t)
        with self.assertRaises(ValueError): validate_timestamps([0,1,1])
        with self.assertRaises(ValueError): verified_timing(10,1,'')

    def test_half_open_baseline_and_actual_samples(self):
        t=np.arange(1000)*1.084482
        r=self.finish(np.ones(1000)*100,np.ones(1000)*10,t,(240,300))
        self.assertEqual(r['baseline']['frame_indices_0'],list(range(222,277)))
        self.assertEqual(r['baseline']['sample_count'],55)
        r=self.finish([10,10,100,100],[0]*4,[0,1,2,3],(0,2))
        self.assertEqual(r['f0'],10)
        self.assertIn('Short baseline',r['baseline']['warnings'][0])
        with self.assertRaises(ValueError): default_baseline(np.arange(10),[])

    def test_negative_zero_and_uncertain_baselines(self):
        for raw,bg in [(np.ones(20)*5,np.ones(20)*10), (np.ones(20)*10,np.ones(20)*10),
                       (np.ones(20)*10.001,10+np.sin(np.arange(20))*.01)]:
            r=self.finish(raw,bg,events=[dict(start_s=10,response_window_s=5)])
            self.assertFalse(r['dff_valid'])
            self.assertTrue(np.isnan(r['dff']).all())
            self.assertTrue(np.isnan(r['kinetics'][0]['peak_dff']))

    def test_missing_events_and_windows_do_not_invent_metrics(self):
        r=self.finish([100]*20,[10]*20)
        self.assertEqual(r['kinetics'],[])
        self.assertIsNone(r['metrics']['peak_frame'])
        self.assertEqual(analyze_protocol_kinetics(np.arange(20),[100]*20),[])
        r=self.finish([100]*20,[10]*20,events=[dict(start_s=10)])
        self.assertEqual(r['kinetics'][0]['fit_status'],'Response window required')

    def test_late_peak_excluded(self):
        raw=np.ones(100)*100;raw[22]=120;raw[80]=200
        r=self.finish(raw,np.ones(100)*10,events=[dict(start_s=20,response_window_s=10)])
        self.assertEqual(len(r['kinetics']),1)
        self.assertLess(r['kinetics'][0]['peak_time_s'],30)
        self.assertEqual(r['metrics']['peak_frame'],22)

    def test_post_stimulus_baseline_unavailable(self):
        r=self.finish([100]*20,[10]*20,events=[dict(start_s=5,response_window_s=10)])
        self.assertFalse(r['dff_valid'])

    def test_falling_background_with_constant_or_falling_raw(self):
        for raw in (np.ones(40)*100,100-np.arange(40)*.1):
            bg=30-np.arange(40)*.5
            r=self.finish(raw,bg,events=[dict(start_s=15,response_window_s=10)])
            self.assertGreater(r['corrected'][-1],r['corrected'][0])
            self.assertLessEqual(r['raw'][-1],r['raw'][0])
            self.assertTrue(np.isnan(r['bleach_corrected']).all())
            self.assertEqual(r['kinetics'][0]['fit_status'],'Background-driven increase; review required')

if __name__=='__main__': unittest.main()

class AcquisitionTests(unittest.TestCase):
    def test_declared_units_and_frame_order(self):
        from types import SimpleNamespace as O
        from oir_pipeline.ingest import acquisition_timing
        p=O(planes=[O(the_t=i,the_c=0,the_z=0,delta_t=t,delta_t_unit='ms') for i,t in [(2,2300),(0,0),(1,500)]])
        time,source,kind=acquisition_timing(p,3)
        self.assertEqual(time,[0,.5,2.3000000000000003])
        self.assertEqual(kind,'acquisition_timestamps')
        with self.assertRaises(ValueError): acquisition_timing(O(planes=[]),3)
        self.assertEqual(acquisition_timing(O(planes=[]),3,frame_interval_s=2,timing_source='verified log')[0],[0,2,4])

    def test_persisted_events_preserve_duration_and_frame_conversion(self):
        import tempfile
        from pathlib import Path
        from oir_pipeline.db import Database
        with tempfile.TemporaryDirectory() as tmp:
            db=Database(Path(tmp)/'test.db')
            pid=db.create_project('test',Path(tmp)/'a.oir',Path(tmp))
            events=normalize_events([dict(frame_number=2,frame_indexing='one-based',duration_ms=120,response_window_s=30)], [0,.7,2])
            db.replace_events(pid,events)
            event=db.list_events(pid)[0]
            self.assertEqual(event['duration_ms'],120)
            self.assertEqual(event['start_s'],.7)
            self.assertEqual(event['response_window_s'],30)
            self.assertEqual(normalize_events([event],[0,1,2])[0]['start_s'],.7)
