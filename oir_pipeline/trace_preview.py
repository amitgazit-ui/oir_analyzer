"""Immediate native-sample preview of already calculated imported ΔF/F."""
import io
from matplotlib.figure import Figure
from .csv_import import load_trace


def saved_preview_traces(service, roi_ids):
    ids=list(dict.fromkeys(roi_ids))
    if not ids:
        raise ValueError('Select at least one imported ROI to preview.')
    if len(ids)>1000:
        raise ValueError('Select at most 1,000 ROIs for a trace preview.')
    traces=[];missing=0
    for rid in ids:
        if not isinstance(rid,str):
            raise ValueError('Invalid ROI ID.')
        if rid.startswith('csv:'):
            data,trace=load_trace(service,rid)
            if data['kind'] not in {'dff','percent'}:
                missing+=1
                continue
        else:
            roi=service.db.get_roi(rid)
            if roi['status'] != 'accepted' or not roi['visible'] or roi['class_name'] == 'background':
                raise ValueError('Only accepted, visible signal ROIs can be previewed.')
            saved=service.db.get_trace(rid)
            values=(saved or {}).get('data', {})
            if not values.get('dff') or values.get('dff_valid') is False:
                missing+=1
                continue
            data={'id':roi['project_id'], 'name':service.db.get_project(roi['project_id'])['name']}
            trace={'time_s':values['time_s'], 'values':values['dff'], 'label':roi.get('label',rid)}
        traces.append(dict(id=rid, recording_id=data['id'], recording=data['name'], label=trace['label'], time_s=trace['time_s'], values=trace['values']))
    if not traces:
        raise ValueError('No saved ΔF/F traces for this selection. Review experiment labels and baseline, then use Compare to calculate movie or raw-import traces.')
    return traces, missing


def plot_imported_traces(service, roi_ids, fmt='png'):
    traces, missing=saved_preview_traces(service, roi_ids)
    return plot_saved_traces(traces, missing, fmt)


def plot_saved_traces(traces, missing=0, fmt='png'):
    if fmt not in {'png','svg'}:
        raise ValueError('Choose PNG or SVG.')
    figure=Figure(figsize=(11,4.5),layout='constrained');axis=figure.subplots()
    recordings={};count=len(traces)
    for trace in traces:
        pid=trace['recording_id'];first=pid not in recordings
        index=recordings.setdefault(pid,len(recordings))
        axis.plot(trace['time_s'],trace['values'],lw=.8,alpha=.65,color=f'C{index%10}',label=trace['recording'] if first and index<12 else None)
    axis.axhline(0,color='gray',lw=.5)
    axis.set(xlabel='Original recording time (s)',ylabel='Saved ΔF/F₀',title=f'{count} saved ROI traces · {len(recordings)} recordings · no stimulation alignment' + (f' · {missing} need Compare' if missing else ''))
    if len(recordings)<=12:axis.legend(fontsize=7,loc='best')
    axis.spines[['top','right']].set_visible(False)
    stream=io.BytesIO();figure.savefig(stream,format=fmt,dpi=140);return stream.getvalue()


def export_preview(service, roi_ids, fmt):
    import csv
    import json
    import zipfile
    traces, missing = saved_preview_traces(service, roi_ids)
    if fmt in {'png','svg'}:
        return plot_saved_traces(traces, missing, fmt)
    output=io.StringIO();writer=csv.writer(output)
    writer.writerow(['recording_id','recording','roi_id','roi','time_s','dff'])
    for trace in traces:
        for time,value in zip(trace['time_s'],trace['values']):
            writer.writerow([trace['recording_id'],trace['recording'],trace['id'],trace['label'],time,value])
    if fmt=='csv':
        return output.getvalue().encode('utf-8')
    if fmt!='zip':
        raise ValueError('Choose PNG, SVG, CSV or ZIP.')
    stream=io.BytesIO()
    with zipfile.ZipFile(stream,'w',zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('selected_traces.png',plot_saved_traces(traces,missing))
        archive.writestr('selected_traces.svg',plot_saved_traces(traces,missing,'svg'))
        archive.writestr('selected_traces.csv',output.getvalue())
        archive.writestr('preview_settings.json',json.dumps(dict(roi_ids=roi_ids,missing_trace_count=missing,alignment='original recording time',normalization='saved ΔF/F, saved baseline; no recalculation'),indent=2))
    return stream.getvalue()
