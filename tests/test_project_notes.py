import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from oir_pipeline.db import Database


class ProjectNotesTests(unittest.TestCase):
    def test_reopen_update_and_clear_preserve_metadata(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'notes.sqlite'
            db=Database(path)
            pid=db.create_project('old',Path('source.oir'),Path(folder))
            db.update_project(pid,metadata_json=json.dumps({'frame_interval_s':1.08}))
            db.save_project_details(pid,'Dopamine 20 µM','First line\nSecond line: ΔF/F')
            reopened=Database(path).get_project(pid)
            self.assertEqual(reopened['name'],'Dopamine 20 µM')
            self.assertEqual(reopened['metadata']['experiment_notes'],'First line\nSecond line: ΔF/F')
            self.assertEqual(reopened['metadata']['frame_interval_s'],1.08)
            db.save_project_details(pid,'Renamed','')
            self.assertEqual(db.get_project(pid)['metadata']['experiment_notes'],'')

    def test_validation_and_route(self):
        import app_pipeline
        with tempfile.TemporaryDirectory() as folder:
            db=Database(Path(folder)/'notes.sqlite')
            pid=db.create_project('old',Path('source.oir'),Path(folder))
            with patch.object(app_pipeline,'service',SimpleNamespace(db=db)):
                client=app_pipeline.app.test_client()
                response=client.post(f'/api/projects/{pid}/details',json={'name':'New name','notes':'My notes'})
                self.assertEqual(response.status_code,200)
                self.assertEqual(response.json['project']['metadata']['experiment_notes'],'My notes')
                self.assertEqual(client.post(f'/api/projects/{pid}/details',json={'name':'','notes':'bad'}).status_code,400)
                self.assertEqual(db.get_project(pid)['name'],'New name')
                self.assertEqual(client.post('/api/projects/unknown/details',json={'name':'Name','notes':''}).status_code,400)
