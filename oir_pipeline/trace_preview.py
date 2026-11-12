"""Immediate native-sample preview of already calculated imported ΔF/F."""
import io
from matplotlib.figure import Figure
from .csv_import import load_trace


def plot_imported_traces(service, roi_ids):
    ids=list(dict.fromkeys(roi_ids))
    if not ids:
        raise ValueError('Select at least one imported ROI to preview.')
    if len(ids)>1000:
        raise ValueError('Select at most 1,000 ROIs for a trace preview.')
    figure=Figure(figsize=(11,4.5),layout='constrained');axis=figure.subplots()
    recordings={};count=0
    for rid in ids:
        if not isinstance(rid,str) or not rid.startswith('csv:'):
            raise ValueError('This preview uses imported traces. Use Compare for movie ROI measurements.')
        data,trace=load_trace(service,rid)
        if data['kind'] not in {'dff','percent'}:
            raise ValueError('Preview needs calculated ΔF/F. Set the fluorescence baseline and use Compare for raw imports.')
        pid=data['id']
        first=pid not in recordings
        index=recordings.setdefault(pid,len(recordings))
        axis.plot(trace['time_s'],trace['values'],lw=.8,alpha=.65,color=f'C{index%10}',label=data['name'] if first and index<12 else None)
        count+=1
    axis.axhline(0,color='gray',lw=.5)
    axis.set(xlabel='Original recording time (s)',ylabel='Saved ΔF/F₀',title=f'{count} selected ROI traces · {len(recordings)} recordings · no stimulation alignment')
    if len(recordings)<=12:axis.legend(fontsize=7,loc='best')
    axis.spines[['top','right']].set_visible(False)
    stream=io.BytesIO();figure.savefig(stream,format='png',dpi=140);return stream.getvalue()
