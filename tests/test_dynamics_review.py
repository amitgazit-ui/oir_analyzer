import unittest
import numpy as np
from oir_pipeline.dynamics import event_dynamics, summarize, plot_fit
from oir_pipeline.spatial_review import select_segments, plot_spatial

class DynamicsReviewTests(unittest.TestCase):
    def response(self):
        t=np.arange(0,61,.2)
        y=np.where(t<10,0,np.where(t<=20,1-np.exp(-(t-10)/2),(1-np.exp(-5))*np.exp(-(t-20)/5)))
        return event_dynamics(t,y,(0,10),{'start_s':10},0,45)

    def test_known_kinetics_and_fit_plot(self):
        row=self.response()
        self.assertEqual(row['rise_fit_status'],'Valid')
        self.assertEqual(row['decay_fit_status'],'Valid')
        self.assertAlmostEqual(row['tau_rise_s'],2,delta=.15)
        self.assertAlmostEqual(row['tau_decay_s'],5,delta=.15)
        self.assertTrue(plot_fit(row).startswith(b'\x89PNG'))

    def test_flat_response_has_no_fit(self):
        row=event_dynamics(np.arange(60),np.zeros(60),(0,10),{'start_s':10})
        self.assertIsNone(row['tau_decay_s'])
        self.assertIn('No increase',row['fit_status'])

    def test_spatial_selection_and_plot(self):
        segments=[]
        for i in range(3):
            row=dict(self.response(),recording_id='p',recording='Movie',roi_id=str(i),roi=str(i),cycle=1,axon_id='a',axon_label='Axon',distance_um=i*5)
            segments.append(dict(id=str(i),dynamics=[row]))
        spatial=select_segments({'segments':segments},['0','2'])
        self.assertEqual(len(spatial['rows']),2)
        self.assertTrue(plot_spatial(spatial).startswith(b'\x89PNG'))
        with self.assertRaises(ValueError):select_segments(spatial,['unknown'])

    def test_invalid_fits_excluded_from_summary(self):
        rows=[dict(self.response(),recording_id='p',roi_id='a',cycle=1),dict(self.response(),recording_id='q',roi_id='b',cycle=1,tau_decay_s=None)]
        summary=summarize(rows,{},'recording')
        decay=next(r for r in summary if r['metric']=='tau_decay_s')
        self.assertEqual(decay['n'],1)
        self.assertIsNone(decay['sem'])
        self.assertEqual(decay['excluded_rois'],1)
