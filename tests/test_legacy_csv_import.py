import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from oir_pipeline.config import PipelineConfig
from oir_pipeline.csv_import import imported_catalog, load_trace

spec=importlib.util.spec_from_file_location('legacy_import',Path(__file__).resolve().parents[1]/'scripts/import_legacy_csv.py')
legacy=importlib.util.module_from_spec(spec);spec.loader.exec_module(legacy)

class LegacyImportTests(unittest.TestCase):
    def test_preserves_values_deduplicates_and_reopens(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);source=root/'source';source.mkdir();app=root/'app'
            content='frame,time_s,dff_soma1,dff_axon1,dff_stim1\n0,0,-0.1,0.2,2\n1,1,0.4,0.7,3\n'
            (source/'a.csv').write_text(content);(source/'b.csv').write_text(content)
            (source/'raw.csv').write_text('frame,Mean1\n0,10\n1,20\n')
            report=legacy.run(source,app)
            self.assertEqual([x['status'] for x in report],['imported','duplicate','needs_review'])
            service=SimpleNamespace(config=PipelineConfig.from_environment(app))
            catalog=imported_catalog(service)
            self.assertEqual(len(catalog),1)
            self.assertEqual([r['class_name'] for r in catalog[0]['rois']],['soma','axon'])
            data,trace=load_trace(service,catalog[0]['rois'][0]['id'])
            self.assertEqual(trace['values'],[-.1,.4]);self.assertEqual(trace['time_s'],[0.,1.])
            self.assertIsNone(data['stimulus_s'])
            self.assertEqual((source/'a.csv').read_text(),content)
            second=legacy.run(source,app)
            self.assertEqual(second[0]['status'],'already_imported')
            self.assertEqual(len(imported_catalog(service)),1)
