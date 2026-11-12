import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import numpy as np
from oir_pipeline.csv_import import preview, build_import, save_import, imported_catalog
from oir_pipeline.dashboard import compare


class CsvImportTests(unittest.TestCase):
    def test_imagej_preview(self):
        data=preview(b' ,Mean1,Mean2,AVERAGE,df/f\n1,10,20,15,0\n2,20,30,25,0.5\n')
        self.assertEqual(data['suggested']['value_columns'],['df/f'])
        self.assertEqual(data['suggested']['time_column'],'')
        self.assertEqual(data['headers'][0],'Column 1')

    def test_missing_interval_is_not_invented(self):
        with self.assertRaisesRegex(ValueError,'sampling interval'):
            build_import(b'Mean1\n10\n20\n','old.csv',{'value_columns':['Mean1'],'kind':'corrected'})

    def test_raw_background_and_millisecond_time(self):
        result=build_import(b'time,roi,bg\n0,15,5\n500,25,5\n','old.csv',{'value_columns':['roi'],'kind':'raw','time_column':'time','time_unit':'milliseconds','background_column':'bg'})
        self.assertEqual(result['traces'][0]['values'],[10,20])
        self.assertEqual(result['traces'][0]['time_s'],[0,.5])

    def test_long_form(self):
        result=build_import(b'time_s,roi_id,dff\n0,a,0\n1,a,.2\n0,b,.1\n1,b,.3\n','old.csv',{'value_columns':['dff'],'kind':'dff','time_column':'time_s','roi_column':'roi_id'})
        self.assertEqual(len(result['traces']),2)
        self.assertEqual(result['traces'][1]['values'],[.1,.3])

    def test_semicolon_bom_and_percent(self):
        result=build_import('\ufefftime;df/f\n0;0\n1;20\n'.encode(),'old.csv',{'value_columns':['df/f'],'kind':'percent','time_column':'time'})
        self.assertEqual(result['traces'][0]['values'],[0,.2])

    def test_missing_and_duplicate_time_rejected(self):
        options={'value_columns':['v'],'kind':'corrected','time_column':'t'}
        for content in [b't,v\n0,10\n1,\n',b't,v\n0,10\n0,20\n']:
            with self.assertRaises(ValueError): build_import(content,'old.csv',options)

    def test_persistent_comparison_never_reads_oir(self):
        with tempfile.TemporaryDirectory() as directory:
            service=SimpleNamespace(config=SimpleNamespace(instance_dir=Path(directory)))
            opts={'kind':'dff','time_column':'time','value_columns':['A']}
            first=save_import(service,b'time,A\n0,0\n1,0\n2,1\n3,1\n','one.csv',opts)
            second=save_import(service,b'time,A\n0,0\n1,0\n2,3\n3,3\n','two.csv',opts)
            restarted=SimpleNamespace(config=SimpleNamespace(instance_dir=Path(directory)))
            self.assertEqual(len(imported_catalog(restarted)),2)
            result=compare(restarted,{'roi_ids':[f"csv:{first['id']}:0",f"csv:{second['id']}:0"], 'baseline_start':0,'baseline_end':1,'response_start':2,'response_end':3})
            self.assertEqual(result['mean'],[0,0,2,2])
            self.assertIsNone(result['audit'][0]['f0'])
            self.assertTrue(any('cannot be verified' in w for w in result['warnings']))
            self.assertEqual(save_import(service,b'time,A\n0,0\n1,0\n2,1\n3,1\n','one.csv',opts)['id'],first['id'])

    def test_recalculate_corrected_fluorescence(self):
        with tempfile.TemporaryDirectory() as directory:
            service=SimpleNamespace(config=SimpleNamespace(instance_dir=Path(directory)))
            data=save_import(service,b'F\n10\n10\n20\n30\n','one.csv',{'kind':'corrected','value_columns':['F'],'interval_s':1})
            result=compare(service,{'roi_ids':[f"csv:{data['id']}:0"],'baseline_start':0,'baseline_end':2,'response_start':2,'response_end':3})
            self.assertEqual(result['mean'],[0,0,1,2])
            self.assertEqual(result['audit'][0]['f0'],10)

    def test_upload_endpoints(self):
        import app_pipeline
        with tempfile.TemporaryDirectory() as directory:
            service=SimpleNamespace(config=SimpleNamespace(instance_dir=Path(directory)))
            with patch.object(app_pipeline,'service',service):
                client=app_pipeline.app.test_client()
                content=b'time,dff\n0,0\n1,.5\n'
                response=client.post('/api/dashboard/csv/preview',data={'file':(io.BytesIO(content),'old.csv')})
                self.assertEqual(response.status_code,200)
                response=client.post('/api/dashboard/csv/import',data={'file':(io.BytesIO(content),'old.csv'),'options':'{"time_column":"time","kind":"dff","value_columns":["dff"]}'})
                self.assertEqual(response.status_code,201)

if __name__=='__main__': unittest.main()
