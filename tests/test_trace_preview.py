import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from oir_pipeline.csv_import import save_import
from oir_pipeline.trace_preview import plot_imported_traces

class TracePreviewTests(unittest.TestCase):
    def test_preview_works_without_events_cultures_or_protocol_and_preserves_trace(self):
        import app_pipeline
        with tempfile.TemporaryDirectory() as directory:
            service=SimpleNamespace(config=SimpleNamespace(instance_dir=Path(directory)))
            data=save_import(service,b'time_s,dff\n5,-.2\n7,.4\n9,.1\n','old.csv',dict(kind='dff',time_column='time_s',value_columns=['dff']))
            rid=f"csv:{data['id']}:0"
            from matplotlib.axes import Axes
            original=Axes.plot;measured=[]
            def capture(axis,*args,**kwargs):
                measured.append(args);return original(axis,*args,**kwargs)
            with patch.object(Axes,'plot',capture):
                png=plot_imported_traces(service,[rid])
            self.assertTrue(png.startswith(b'\x89PNG'))
            self.assertEqual(measured[0][0],[5.,7.,9.])
            self.assertEqual(measured[0][1],[-.2,.4,.1])
            with patch.object(app_pipeline,'service',service):
                response=app_pipeline.app.test_client().post('/api/dashboard/trace-preview',json={'roi_ids':[rid]})
                self.assertEqual(response.status_code,200)
                self.assertEqual(response.mimetype,'image/png')

    def test_raw_import_requires_baseline_and_empty_selection_is_explained(self):
        with tempfile.TemporaryDirectory() as directory:
            service=SimpleNamespace(config=SimpleNamespace(instance_dir=Path(directory)))
            with self.assertRaisesRegex(ValueError,'Select at least one'):plot_imported_traces(service,[])
            data=save_import(service,b'time_s,F\n0,10\n1,20\n','raw.csv',dict(kind='raw',time_column='time_s',value_columns=['F'],no_background=True))
            with self.assertRaisesRegex(ValueError,'baseline'):plot_imported_traces(service,[f"csv:{data['id']}:0"])

class MoviePreviewTests(unittest.TestCase):
    def test_movie_preview_uses_saved_trace_without_reading_movie(self):
        service=SimpleNamespace(db=SimpleNamespace(
            get_roi=lambda rid: dict(project_id='movie',status='accepted',visible=True,class_name='soma'),
            get_project=lambda pid: dict(name='Saved movie'),
            get_trace=lambda rid: dict(data=dict(time_s=[0,1,2],dff=[0,.2,.1],dff_valid=True))))
        self.assertTrue(plot_imported_traces(service,['roi1']).startswith(b'\x89PNG'))

    def test_missing_movie_trace_does_not_hide_available_import(self):
        with tempfile.TemporaryDirectory() as directory:
            service=SimpleNamespace(config=SimpleNamespace(instance_dir=Path(directory)), db=SimpleNamespace(
                get_roi=lambda rid: dict(project_id='movie',status='accepted',visible=True,class_name='soma'),
                get_trace=lambda rid: None))
            data=save_import(service,b'time_s,dff\n0,0\n1,.2\n','old.csv',dict(kind='dff',time_column='time_s',value_columns=['dff']))
            self.assertTrue(plot_imported_traces(service,['movie-roi',f"csv:{data['id']}:0"]).startswith(b'\x89PNG'))
            with self.assertRaisesRegex(ValueError,'No saved'):
                plot_imported_traces(service,['movie-roi'])

class PreviewExportTests(unittest.TestCase):
    def test_download_without_saved_group_and_only_visible_ids(self):
        import app_pipeline
        import io
        import csv
        import zipfile
        with tempfile.TemporaryDirectory() as directory:
            service=SimpleNamespace(config=SimpleNamespace(instance_dir=Path(directory)))
            data=save_import(service,b'time_s,dff_a,dff_b\n0,0,.1\n1,.2,.4\n','old.csv',dict(kind='dff',time_column='time_s',value_columns=['dff_a','dff_b']))
            rid=f"csv:{data['id']}:1"
            with patch.object(app_pipeline,'service',service):
                client=app_pipeline.app.test_client()
                for fmt in ['png','svg','csv','zip']:
                    response=client.post('/api/dashboard/trace-preview',json=dict(roi_ids=[rid],format=fmt,download=True))
                    self.assertEqual(response.status_code,200)
                    self.assertIn('attachment',response.headers['Content-Disposition'])
                    self.assertIn('selected_traces.'+fmt,response.headers['Content-Disposition'])
                    if fmt=='zip':
                        with zipfile.ZipFile(io.BytesIO(response.data)) as archive:
                            rows=list(csv.DictReader(io.StringIO(archive.read('selected_traces.csv').decode())))
                            self.assertEqual({r['roi_id'] for r in rows},{rid})
                            self.assertEqual([float(r['dff']) for r in rows],[.1,.4])
                            self.assertIn('selected_traces.png',archive.namelist())
                self.assertEqual(client.post('/api/dashboard/trace-preview',json=dict(roi_ids=[rid],format='../bad')).status_code,400)
