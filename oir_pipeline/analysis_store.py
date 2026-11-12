"""Durable named comparisons and one-download result packages."""
import io
import json
import re
import uuid
import zipfile
from .db import utc_now


def list_analyses(service):
    with service.db.connect() as conn:
        return [dict(r) for r in conn.execute('SELECT id, name, updated_at FROM saved_comparisons ORDER BY updated_at DESC')]


def load_analysis(service, identifier):
    with service.db.connect() as conn:
        row = conn.execute('SELECT * FROM saved_comparisons WHERE id = ?', (identifier,)).fetchone()
    if row is None:
        raise ValueError('Saved analysis not found.')
    return dict(id=row['id'], name=row['name'], updated_at=row['updated_at'], result=json.loads(row['result_json']))


def save_analysis(service, name, result, identifier=None):
    name = str(name or '').strip()
    if not name or len(name) > 200:
        raise ValueError('Give this analysis a name (up to 200 characters).')
    if identifier:
        previous = load_analysis(service, identifier)
        from .experiments import GROUP_FIELDS
        def groups(value):
            return {tuple(p.get(k, '').casefold() for k in GROUP_FIELDS) for p in value.get('profiles', {}).values()}
        if groups(previous['result']) != groups(result):
            raise ValueError('This saved analysis belongs to a different experiment group. Start a new named analysis to keep both groups.')
    identifier = identifier or uuid.uuid4().hex
    stored = dict(result)
    stored.pop('snapshot_id', None)
    with service.db.connect() as conn:
        conn.execute('INSERT INTO saved_comparisons VALUES (?, ?, ?, ?) '
                     'ON CONFLICT(id) DO UPDATE SET name=excluded.name, result_json=excluded.result_json, updated_at=excluded.updated_at',
                     (identifier, name, json.dumps(stored, allow_nan=False), utc_now()))
    return load_analysis(service, identifier)


def result_package(analyses):
    from .dashboard import plot, csv_export
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('READ_ME.txt', 'These are saved group results, not separate per-imaging exports.\n'
                         'Each folder contains all selected ROIs, group means and SEM, and analysis settings.\n'
                         'Reopen the named analysis in the dashboard to add recordings, Compare, then Save/update.\n'
                         'Saved results are snapshots. They change only when you recalculate and save.\n'
                         'Keep the application project and instance/oir_pipeline folder to retain recordings and saved analyses.\n')
        for index, analysis in enumerate(analyses, 1):
            folder = f"{index:02d}_" + (re.sub(r'[^\w -]', '_', analysis['name']).strip()[:100] or 'analysis')
            result = analysis['result']
            for view in ('sem', 'mean', 'rois'):
                view_result = dict(result, options=dict(result['options'], view=view))
                archive.writestr(f'{folder}/{view}.png', plot(view_result))
            archive.writestr(f'{folder}/all_selected_ROIs_and_summary.csv', csv_export(result))
            if result.get('dynamics_rows'):
                from .dynamics import csv_rows, DYNAMICS_FIELDS, SUMMARY_FIELDS, plot_summary
                archive.writestr(f'{folder}/ROI_dynamics.csv', csv_rows(result['dynamics_rows'], DYNAMICS_FIELDS))
                archive.writestr(f'{folder}/dynamics_summary.csv', csv_rows(result['dynamics_summary'], SUMMARY_FIELDS))
                archive.writestr(f'{folder}/dynamics_summary.png', plot_summary(result))
            if result.get('spatial'):
                from .dynamics import csv_rows, DYNAMICS_FIELDS
                from .spatial_review import plot_spatial
                spatial = result['spatial']
                archive.writestr(f'{folder}/axon_segment_dynamics.csv', csv_rows(spatial['rows'], DYNAMICS_FIELDS))
                slope_fields = ('axon_id','axon_label','cycle','metric','slope','intercept','R2','n_segments_used','regression_status')
                archive.writestr(f'{folder}/axon_spatial_slopes.csv', csv_rows(spatial['slopes'], slope_fields))
                for axon_index, aid in enumerate(dict.fromkeys(r['axon_id'] for r in spatial['rows']), 1):
                    archive.writestr(f'{folder}/axon_{axon_index}_spatial.png', plot_spatial(spatial, aid))
            archive.writestr(f'{folder}/analysis_and_settings.json', json.dumps(analysis, indent=2, allow_nan=False))
    return stream.getvalue()
