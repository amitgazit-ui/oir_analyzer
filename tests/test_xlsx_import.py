import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from openpyxl import Workbook
from oir_pipeline.csv_import import preview, save_import, imported_catalog
from oir_pipeline.dashboard import compare


def workbook_bytes():
    book=Workbook()
    book.active.title='Summary'
    book.active.append(['Experiment summary'])
    sheet=book.create_sheet('Neuron 1')
    sheet.append(['Old experiment'])
    sheet.append(['Frame','Time (s)','Soma corrected','Soma ΔF/F₀','Axon ΔF/F₀'])
    for i, f in enumerate([10,10,20,30]):
        sheet.append([i+1,i,f,(f-10)/10,(f-10)/20])
    sheet=book.create_sheet('Formula without cached value')
    sheet.append(['time_s','dff'])
    sheet.append([0,'=1/2'])
    sheet.append([1,'=1/3'])
    stream=io.BytesIO();book.save(stream)
    return stream.getvalue()


class XlsxImportTests(unittest.TestCase):
    def test_can_select_sheet_when_first_sheet_not_a_table(self):
        data=preview(workbook_bytes(),'old.xlsx')
        self.assertIn('Neuron 1',data['sheets'])
        self.assertIn('table_error',data)

    def test_legacy_unicode_headers_and_header_row(self):
        data=preview(workbook_bytes(),'old.xlsx','Neuron 1',2)
        self.assertEqual(data['suggested']['time_column'],'Time (s)')
        self.assertEqual(data['suggested']['value_columns'],['Soma ΔF/F₀','Axon ΔF/F₀'])
        self.assertEqual(data['row_count'],4)

    def test_save_reopen_compare_without_movie(self):
        with tempfile.TemporaryDirectory() as directory:
            service=SimpleNamespace(config=SimpleNamespace(instance_dir=Path(directory)))
            data=save_import(service,workbook_bytes(),'old.xlsx',{'sheet':'Neuron 1','header_row':2,'kind':'corrected','time_column':'Time (s)','value_columns':['Soma corrected']})
            self.assertEqual(data['format'],'XLSX')
            self.assertIn('[XLSX]',imported_catalog(service)[0]['name'])
            result=compare(service,{'roi_ids':[f"csv:{data['id']}:0"],'baseline_start':0,'baseline_end':2,'response_start':2,'response_end':3})
            self.assertEqual(result['mean'],[0,0,1,2])

    def test_formula_without_cache_is_not_zero(self):
        with tempfile.TemporaryDirectory() as directory:
            service=SimpleNamespace(config=SimpleNamespace(instance_dir=Path(directory)))
            with self.assertRaisesRegex(ValueError,'recalculate'):
                save_import(service,workbook_bytes(),'old.xlsx',{'sheet':'Formula without cached value','kind':'dff','time_column':'time_s','value_columns':['dff']})

    def test_xlsx_preview_endpoint(self):
        import app_pipeline
        client=app_pipeline.app.test_client()
        result=client.post('/api/dashboard/csv/preview',data={'file':(io.BytesIO(workbook_bytes()),'old.xlsx'),'sheet':'Neuron 1','header_row':'2'})
        self.assertEqual(result.status_code,200)
        self.assertEqual(result.json['sheet'],'Neuron 1')

if __name__=='__main__': unittest.main()
