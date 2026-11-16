import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, Mock
from werkzeug.datastructures import FileStorage
from oir_pipeline.upload_bundle import stage_bundle, staged_table
from oir_pipeline.dashboard import compare


class BundleUploadTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.service = SimpleNamespace(config=SimpleNamespace(instance_dir=Path(self.directory.name)))
        self.content = b'time_s,dff\n0,0\n1,.2\n2,.5\n'

    def archive(self, files):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, 'w') as archive:
            for name, content in files.items():
                archive.writestr(name, content)
        return stream.getvalue()

    def test_zip_to_review_to_import_preserves_data(self):
        import app_pipeline
        content = self.archive({'experiment/traces.csv': self.content, 'plot.png': b'image', '__MACOSX/._traces.csv': b'metadata'})
        with patch.object(app_pipeline, 'service', self.service):
            client = app_pipeline.app.test_client()
            response = client.post('/api/dashboard/uploads', data={'files': (io.BytesIO(content), 'results.zip')})
            self.assertEqual(response.status_code, 201)
            queue = response.json
            self.assertEqual(len(queue['entries']), 1)
            self.assertEqual(queue['skipped_count'], 1)
            form = {'upload_token': queue['token'], 'entry_id': queue['entries'][0]['id']}
            preview = client.post('/api/dashboard/csv/preview', data=form)
            self.assertEqual(preview.status_code, 200)
            self.assertEqual(preview.json['suggested']['value_columns'], ['dff'])
            result = client.post('/api/dashboard/csv/import', data=dict(form, options=json.dumps({'kind':'dff','time_column':'time_s','value_columns':['dff']})))
            self.assertEqual(result.status_code, 201)
            stored = json.loads((Path(self.directory.name)/'csv_imports'/(result.json['id']+'.json')).read_text())
            self.assertEqual(stored['traces'][0]['values'], [0,.2,.5])
            self.assertEqual(stored['traces'][0]['time_s'], [0,1,2])

    def test_folder_keeps_distinct_paths_and_xlsx_review(self):
        from openpyxl import Workbook
        stream=io.BytesIO(); book=Workbook();book.active.append(['time_s','dff']);book.active.append([0,0]);book.active.append([1,.4]);book.save(stream)
        queue=stage_bundle(self.service, [FileStorage(io.BytesIO(self.content),filename='root/a/traces.csv'), FileStorage(io.BytesIO(stream.getvalue()),filename='root/b/results.xlsx')])
        self.assertEqual([e['name'] for e in queue['entries']], ['root/a/traces.csv','root/b/results.xlsx'])
        from oir_pipeline.csv_import import preview
        content,name=staged_table(self.service,queue['token'],'1')
        self.assertEqual(preview(content,name)['suggested']['value_columns'], ['dff'])

    def test_unsafe_paths_invalid_archives_and_empty_upload(self):
        for files in [{'../escape.csv':self.content}, {'/absolute.csv':self.content}]:
            with self.assertRaisesRegex(ValueError,'unsafe'):
                stage_bundle(self.service,[FileStorage(io.BytesIO(self.archive(files)),filename='x.zip')])
        with self.assertRaisesRegex(ValueError,'Cannot read ZIP'):
            stage_bundle(self.service,[FileStorage(io.BytesIO(b'bad zip'),filename='bad.zip')])
        with self.assertRaisesRegex(ValueError,'No CSV'):
            stage_bundle(self.service,[FileStorage(io.BytesIO(b'image'),filename='root/image.png')])
        with self.assertRaisesRegex(ValueError,'Invalid upload'):
            staged_table(self.service,'../escape','0')
        self.assertEqual(list((Path(self.directory.name)/'upload_queue').iterdir()), [])

    def test_archive_limits_are_checked_before_reading(self):
        with patch('oir_pipeline.upload_bundle.MAX_BYTES', 10):
            with self.assertRaises(ValueError):
                stage_bundle(self.service,[FileStorage(io.BytesIO(self.archive({'x.csv':self.content})),filename='x.zip')])

    def test_metadata_errors_do_not_measure_movies(self):
        service=SimpleNamespace(db=SimpleNamespace(get_roi=lambda rid:dict(project_id='p',status='accepted',visible=True,class_name='soma')),get_or_measure_traces=Mock(side_effect=AssertionError('should not measure')))
        with self.assertRaisesRegex(ValueError,'Label experiment'):
            compare(service,dict(roi_ids=['a','b'],strict_group=True))
        service.get_or_measure_traces.assert_not_called()
        labels={'p':dict(experiment_type='pacmn',condition='test',sensor='pink',protocol='single')}
        with patch('oir_pipeline.dashboard.profiles',return_value=labels):
            with self.assertRaisesRegex(ValueError,'Culture averaging'):
                compare(service,dict(roi_ids=['a','b'],strict_group=True,averaging_unit='culture'))
        service.get_or_measure_traces.assert_not_called()
