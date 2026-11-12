"""Cached axon segment measurements, selectable segments, and spatial figures."""
import hashlib
import io
import json
import os
import tempfile
from pathlib import Path
import numpy as np
from .dynamics import event_dynamics, number
from .axon_spatial import spatial_slope_rows
from .db import json_safe_numbers


def _profile(service, pid, payload):
    project = service.db.get_project(pid)
    recording = service.db.get_recording(pid)
    if not recording.get('pixel_size_um') or recording['pixel_size_um'] <= 0:
        raise ValueError('Verify pixel size before measuring distance in µm.')
    integrity = service.require_integrity_acknowledgement(pid)
    signature = dict(version=1, parameters=payload, recording=recording,
                     events=service.db.list_events(pid), rois=service.db.list_rois(pid),
                     integrity=integrity, timing_source=project['metadata'].get('timing_source'),
                     movie_mtime=Path(project['project_dir'], 'movie.zarr').stat().st_mtime_ns)
    key = hashlib.sha256(json.dumps(signature, sort_keys=True, allow_nan=False).encode()).hexdigest()
    folder = Path(project['project_dir']) / 'spatial_cache'; folder.mkdir(exist_ok=True)
    path = folder / (key + '.json')
    if path.exists():
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            pass
    profile = service.axon_profile(pid, payload)
    with tempfile.NamedTemporaryFile(mode='w', dir=folder, suffix='.tmp', delete=False) as stream:
        temporary = Path(stream.name)
        json.dump(json_safe_numbers(profile), stream, allow_nan=False)
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return profile


def build_spatial(service, result):
    options = result['options']
    selected = {}
    for rid in options['roi_ids']:
        if rid.startswith('csv:'):
            raise ValueError('Spatial dynamics needs drawn axon paths and pixel calibration from movie projects.')
        roi = service.db.get_roi(rid)
        if roi['class_name'] != 'axon':
            raise ValueError('Select axon ROIs to include spatial dynamics.')
        selected.setdefault(roi['project_id'], []).append(rid)
    spacing = float(options.get('spatial_spacing_um', 5))
    diameter = float(options.get('spatial_diameter_um', 1))
    if not np.isfinite([spacing, diameter]).all() or min(spacing, diameter) <= 0:
        raise ValueError('Axon spacing and circular ROI diameter must be positive finite µm.')
    segments, records = [], {}
    for pid, ids in selected.items():
        project, recording = service.db.get_project(pid), service.db.get_recording(pid)
        events = sorted(service.db.list_events(pid), key=lambda e: float(e['start_s']))
        if not events:
            raise ValueError('Review stimulation events before calculating spatial event dynamics.')
        offset = events[0]['start_s'] if options.get('alignment') == 'stimulus' else recording['timestamps_s'][0]
        baseline = (float(options['baseline_start'])+offset, float(options['baseline_end'])+offset)
        payload = dict(axon_roi_ids=ids, spacing_um=spacing, diameter_um=diameter,
                       max_segments=500,
                       distance_zero=options.get('spatial_origin', 'start'),
                       baseline_start_s=baseline[0], baseline_end_s=baseline[1])
        profile = _profile(service, pid, payload)
        records[pid] = dict(name=project['name'], pixel_size_um=recording['pixel_size_um'],
                            parameters=profile['parameters'], potentially_invalid=profile.get('potentially_invalid', False))
        if len(profile['rois']) > 500:
            raise ValueError('More than 500 axon segments in one recording. Increase spacing or select fewer axons.')
        event_indices = range(len(events)) if options.get('cycle_mode') in {'average','separate'} else [0]
        for item in profile['rois']:
            trace = item['trace']
            segment_id = pid + ':' + item['id']
            rows = []
            for index in event_indices:
                event = events[index]
                start = float(options['response_start']) if options.get('alignment') == 'stimulus' else max(0, float(options['response_start'])+offset-event['start_s'])
                end = float(options['response_end']) if options.get('alignment') == 'stimulus' else float(options['response_end'])+offset-event['start_s']
                if end <= start:
                    continue
                row = event_dynamics(trace['time_s'], trace['dff'], baseline, event, start, end,
                                     float(options.get('min_r2', .7)), events[index+1]['start_s'] if index+1 < len(events) else None,
                                     trace.get('raw'), trace.get('corrected'))
                row.update(roi_id=segment_id, roi=item['label'], recording_id=pid, recording=project['name'],
                           axon_id=pid+':'+item['axon_id'], axon_label=item['axon_label'],
                           distance_um=item['distance_um'], cycle=index+1)
                row['f0'] = number(trace.get('f0'))
                rows.append(row)
            segments.append(dict(id=segment_id, recording_id=pid, recording=project['name'],
                                 axon_id=pid+':'+item['axon_id'], axon_label=item['axon_label'],
                                 label=item['label'], distance_um=item['distance_um'], geometry=item['geometry'], dynamics=rows))
    excluded = set(options.get('excluded_spatial_segment_ids', []))
    spatial = dict(segments=segments, recordings=records, origin=options.get('spatial_origin','start'))
    return select_segments(spatial, [s['id'] for s in segments if s['id'] not in excluded])


def select_segments(spatial, ids):
    ids = list(dict.fromkeys(ids)); known = {s['id'] for s in spatial['segments']}
    if not set(ids) <= known:
        raise ValueError('Unknown axon segment in this saved analysis.')
    rows = [row for s in spatial['segments'] if s['id'] in ids for row in s['dynamics']]
    slopes = spatial_slope_rows(rows)
    return dict(spatial, selected_segment_ids=ids, rows=rows, slopes=slopes)


def plot_spatial(spatial, axon_id=None, cycle=None, fmt='png', metric='time_to_peak_s'):
    from matplotlib.figure import Figure
    from matplotlib import colormaps
    metrics = {'time_to_peak_s':'Time to peak (s)', 'tau_decay_s':'Valid decay τ (s)',
               'decay_t_half_s':'Valid decay t½ (s)', 'tau_rise_s':'Valid rise τ (s)', 'auc_dff_s':'AUC (ΔF/F · s)'}
    if metric not in metrics:
        raise ValueError('Unknown spatial dynamics metric.')
    rows = [r for r in spatial['rows'] if (axon_id is None or r['axon_id'] == axon_id) and (cycle is None or r['cycle'] == int(cycle))]
    groups = sorted({(r['axon_id'], r['cycle']) for r in rows})
    if not groups:
        raise ValueError('Select at least one axon segment with a reviewed event.')
    fig = Figure(figsize=(14, 3.7*len(groups)), layout='constrained')
    axes = fig.subplots(len(groups), 3, squeeze=False)
    for axrow, (aid, event) in zip(axes, groups):
        segments = sorted([r for r in rows if r['axon_id'] == aid and r['cycle'] == event], key=lambda r:r['distance_um'])
        finite = [abs(v) for r in segments for v in r['trace']['values'] if v is not None and np.isfinite(v)]
        spacing = max(finite or [.1])*1.2 or .1
        distances = [r['distance_um'] for r in segments]
        lo, hi = min(distances), max(distances)
        for index, row in enumerate(segments):
            color = colormaps['viridis']((row['distance_um']-lo)/max(hi-lo,1))
            values = [v+index*spacing if v is not None else np.nan for v in row['trace']['values']]
            axrow[0].plot(row['trace']['time_s'], values, color=color, lw=1)
        ticks = np.arange(0,len(segments),max(1,int(np.ceil(len(segments)/12))))
        axrow[0].set_yticks(ticks*spacing, [f'{distances[i]:g}' for i in ticks], fontsize=7)
        axrow[0].axvline(0,color='#b78137',ls=':',lw=1)
        axrow[0].set(xlabel='Time from activation (s)', ylabel='Position along axon (µm); traces offset', title='Native traces, same amplitude scale')
        for ax, key, title, ylabel in [(axrow[1],'peak_dff','Response versus distance','Peak ΔF/F'),(axrow[2],metric,'Dynamics versus distance',metrics[metric])]:
            points = [(r['distance_um'], r[key]) for r in segments if number(r.get(key)) is not None]
            if points:
                ax.plot(*zip(*points), marker='o', ms=4, lw=.8, color='#268378')
            fit = next((s for s in spatial['slopes'] if s['axon_id']==aid and s['cycle']==event and s['metric']==('Peak_dFF' if key=='peak_dff' else 'Time_to_peak_s')), None) if key in {'peak_dff','time_to_peak_s'} else None
            if not points:
                ax.text(.5,.5,'No usable measurements',transform=ax.transAxes,ha='center')
            if fit and fit['regression_status'] == 'Valid':
                x = np.array([lo,hi]); ax.plot(x,fit['slope']*x+fit['intercept'],ls='--',color='#9471ad',lw=1)
                ax.text(.03,.97,f"Slope {fit['slope']:.3g}; R² {fit['R2']:.2f}; {fit['n_segments_used']} segments",transform=ax.transAxes,va='top',fontsize=8)
            ax.set(xlabel='Distance along drawn path (µm)',ylabel=ylabel,title=title)
        for ax in axrow:
            ax.spines[['top','right']].set_visible(False)
        axrow[0].text(0,1.18,f"{segments[0]['recording']} / {segments[0]['axon_label']}, cycle {event}", transform=axrow[0].transAxes,fontsize=10,fontweight='bold')
    stream=io.BytesIO(); fig.savefig(stream,format=fmt,dpi=170); return stream.getvalue()
