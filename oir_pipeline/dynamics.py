"""Native-sample event kinetics and hierarchical summaries of ROI measurements."""
import csv
import io
import math
import numpy as np
from scipy.integrate import trapezoid
from .kinetics import _fit_growth, _fit_decay

METRICS = ('peak_dff', 'peak_amplitude', 'time_to_peak_s', 'auc_dff_s',
           'tau_rise_s', 'rise_t_half_s', 'tau_decay_s', 'decay_t_half_s')
FIT_METRICS = {'tau_rise_s', 'rise_t_half_s', 'tau_decay_s', 'decay_t_half_s'}
DYNAMICS_FIELDS = ('recording_id','recording','roi_id','roi','cycle','distance_um','axon_id','axon_label',
                   'stimulus_start_s','baseline_start_s','baseline_end_s','f0',*METRICS,
                   'rise_r2','decay_r2','rise_fit_status','decay_fit_status','fit_status',
                   'baseline_samples','response_samples','sampling_interval_s')
SUMMARY_FIELDS = ('cycle','metric','mean','sem','n','unit','valid_rois','selected_rois','excluded_rois','valid_recordings')


def number(value):
    return float(value) if value is not None and np.isfinite(value) else None


def _review_fit(fit, duration, interval):
    fit = dict(fit)
    tau = number(fit.get('tau_s'))
    if fit.get('status') == 'Valid':
        if tau is None or tau > duration:
            fit['status'] = 'Tau exceeds observed phase'
        elif tau < interval:
            fit['status'] = 'Faster than sampling interval'
    # Keep rejected candidate curves for visual review, never in summaries.
    return fit


def event_dynamics(time, dff, baseline, event, response_start=0, response_end=40,
                   min_r2=.7, next_event_s=None, raw=None, corrected=None):
    time, y = np.asarray(time, float), np.asarray(dff, float)
    if len(time) != len(y) or len(time) < 2 or not np.isfinite(time).all() or np.any(np.diff(time) <= 0):
        raise ValueError('Dynamics requires matching traces and increasing native timestamps.')
    if not np.isfinite([response_start, response_end, min_r2]).all() or response_end <= response_start or not 0 <= min_r2 <= 1:
        raise ValueError('Check the dynamics response window and minimum R² (0 to 1).')
    stimulus = float(event['start_s'])
    pulse_end = float(event.get('end_s') or stimulus + float(event.get('duration_ms') or 0) / 1000)
    lower = max(stimulus, stimulus + response_start, pulse_end)
    upper = stimulus + response_end
    baseline_mask = (time >= baseline[0]) & (time < baseline[1]) & np.isfinite(y)
    mask = (time >= lower) & (time <= upper) & np.isfinite(y)
    if next_event_s is not None:
        mask &= time < next_event_s
    indices = np.flatnonzero(mask)
    row = {k: None for k in METRICS}
    row.update(stimulus_start_s=stimulus, baseline_start_s=float(baseline[0]), baseline_end_s=float(baseline[1]),
               response_start_s=lower, response_end_s=min(upper, next_event_s) if next_event_s is not None else upper,
               rise_r2=None, decay_r2=None, rise_fit_status='Not enough points', decay_fit_status='Not enough points',
               rise_fit={}, decay_fit={}, fit_status='Not enough points', peak_frame=None,
               baseline_samples=int(baseline_mask.sum()), sampling_interval_s=float(np.median(np.diff(time))))
    display = (time >= stimulus - max(baseline[1]-baseline[0], 0)) & (time <= upper)
    if next_event_s is not None:
        display &= time < next_event_s
    row['trace'] = {'time_s': (time[display]-stimulus).tolist(), 'values': [number(v) for v in y[display]]}
    if not len(indices):
        row['fit_status'] = 'No finite response samples'
        return row
    x, values = time[indices], y[indices]
    peak = int(indices[np.argmax(values)])
    row.update(peak_dff=float(y[peak]), peak_frame=peak, peak_time_s=float(time[peak]),
               time_to_peak_s=float(time[peak]-stimulus), response_samples=len(indices),
               auc_dff_s=float(trapezoid(values, x)) if len(indices) > 1 else None)
    baseline_mean = float(y[baseline_mask].mean()) if baseline_mask.any() else None
    if baseline_mean is not None:
        row['peak_amplitude'] = float(y[peak]-baseline_mean)
    status = None
    if baseline_mask.sum() < 2 or baseline[1] > stimulus:
        status = 'Valid pre-stimulus baseline required'
    elif raw is not None and corrected is not None:
        raw, corrected = np.asarray(raw, float), np.asarray(corrected, float)
        if raw[peak] <= np.mean(raw[baseline_mask]) and corrected[peak] > np.mean(corrected[baseline_mask]):
            status = 'Background-driven increase; review required'
            for key in METRICS:
                row[key] = None
    if status is None:
        noise = float(np.std(y[baseline_mask], ddof=1))
        if row['peak_amplitude'] <= max(0, 3 * noise):
            status = 'No increase above 3 baseline SDs'
        elif peak in (int(indices[0]), int(indices[-1])):
            status = 'Peak at response-window boundary'
    if status:
        row.update(fit_status=status, rise_fit_status=status, decay_fit_status=status)
        return row
    for phase, fit_fn in [('rise', _fit_growth), ('decay', _fit_decay)]:
        phase_indices = indices[indices <= peak] if phase == 'rise' else indices[indices >= peak]
        fit = fit_fn(time[phase_indices], y[phase_indices], float(y[peak]), min_r2)
        duration = float(time[phase_indices[-1]]-time[phase_indices[0]])
        fit = _review_fit(fit, duration, row['sampling_interval_s'])
        row[phase+'_fit_status'] = fit['status']
        row[phase+'_r2'] = number(fit.get('r2'))
        if fit.get('fit_time_s'):
            row[phase+'_fit'] = {'time_s': (np.asarray(fit['fit_time_s'])-stimulus).tolist(),
                                'values': fit['fit_values'], 'status': fit['status']}
        if fit['status'] == 'Valid':
            tau = float(fit['tau_s'])
            row['tau_'+phase+'_s'] = tau
            row[phase+'_t_half_s'] = tau * math.log(2)
    row['fit_status'] = 'Valid' if row['rise_fit_status'] == row['decay_fit_status'] == 'Valid' else 'Review phase statuses'
    return row


def summarize(rows, profiles, unit='recording', average_cycles=False):
    """Summarize measurements, not fits to a group-mean curve."""
    if unit not in {'culture', 'recording'}:
        raise ValueError('Unknown dynamics averaging unit.')
    cycles = sorted({r['cycle'] for r in rows})
    output = []
    for cycle in (['average'] if average_cycles else cycles):
        candidates = rows if average_cycles else [r for r in rows if r['cycle'] == cycle]
        for metric in METRICS:
            by_roi = {}
            for row in candidates:
                by_roi.setdefault((row['recording_id'], row['roi_id']), []).append(row.get(metric))
            by_recording, valid_rois = {}, 0
            for (pid, _rid), values in by_roi.items():
                # An average across cycles requires a usable value for every cycle.
                if (average_cycles and len(values) != len(cycles)) or any(number(v) is None for v in values):
                    continue
                by_recording.setdefault(pid, []).append(float(np.mean(values)))
                valid_rois += 1
            recordings = {pid: float(np.mean(values)) for pid, values in by_recording.items()}
            if unit == 'culture':
                wells = {}
                for pid, value in recordings.items():
                    p = profiles[pid]
                    if not p.get('culture') or not p.get('well'):
                        raise ValueError('Culture dynamics summaries need culture and well IDs.')
                    wells.setdefault((p['culture'], p['well']), []).append(value)
                cultures = {}
                for (culture, _well), values in wells.items():
                    cultures.setdefault(culture, []).append(float(np.mean(values)))
                units = [float(np.mean(values)) for values in cultures.values()]
            else:
                units = list(recordings.values())
            n = len(units)
            output.append(dict(cycle=cycle, metric=metric, mean=float(np.mean(units)) if n else None,
                               sem=float(np.std(units, ddof=1)/np.sqrt(n)) if n > 1 else None,
                               n=n, unit='cultures' if unit == 'culture' else 'recordings',
                               valid_rois=valid_rois, selected_rois=len(by_roi),
                               valid_recordings=len(recordings), excluded_rois=len(by_roi)-valid_rois,
                               unit_values=units))
    return output


def csv_rows(rows, fields):
    stream = io.StringIO()
    writer = csv.DictWriter(stream, fieldnames=fields, extrasaction='ignore')
    writer.writeheader(); writer.writerows(rows)
    return stream.getvalue()


def plot_fit(row, fmt='png'):
    from matplotlib.figure import Figure
    fig = Figure(figsize=(9,4), layout='constrained'); ax = fig.subplots()
    ax.plot(row['trace']['time_s'], row['trace']['values'], color='#465563', lw=1, marker='.', ms=3, label='Native ΔF/F')
    for phase, color in [('rise','#31867c'), ('decay','#9961b0')]:
        fit = row.get(phase+'_fit', {})
        if fit.get('time_s'):
            ax.plot(fit['time_s'], fit['values'], color=color, lw=2,
                    ls='-' if row[phase+'_fit_status'] == 'Valid' else '--', label=phase+': '+row[phase+'_fit_status'])
    ax.axvline(0, color='#bb8338', ls=':'); ax.axhline(0, color='gray', lw=.5)
    ax.set(xlabel='Time from activation (s)', ylabel='ΔF/F', title=f"{row.get('recording', '')} / {row.get('roi', '')}, cycle {row.get('cycle', '')}")
    ax.legend(fontsize=8); ax.spines[['top','right']].set_visible(False)
    stream=io.BytesIO(); fig.savefig(stream,format=fmt,dpi=180); return stream.getvalue()


def plot_summary(result, fmt='png'):
    from matplotlib.figure import Figure
    summary = result.get('dynamics_summary', [])
    fig=Figure(figsize=(14,7),layout='constrained'); axes=fig.subplots(2,4).flat
    for ax, metric in zip(axes, METRICS):
        rows=[r for r in summary if r['metric']==metric]
        for i,row in enumerate(rows):
            values=row['unit_values']
            ax.scatter(i+np.linspace(-.09,.09,len(values)) if len(values)>1 else [i]*len(values),values,s=15,color='#8762a2',alpha=.6)
            if row['mean'] is not None:
                ax.errorbar(i,row['mean'],yerr=row['sem'],fmt='o',color='#087f76',capsize=3)
            ax.text(i,.98,f"n={row['n']}",transform=ax.get_xaxis_transform(),ha='center',va='top',fontsize=8)
        ax.set_xticks(range(len(rows)),[str(r['cycle']) for r in rows])
        ax.set(title=metric.replace('_',' '),xlabel='Activation cycle')
        ax.spines[['top','right']].set_visible(False)
    fig.suptitle('ROI-derived dynamics; dots are averaging units, bars are mean ± SEM')
    stream=io.BytesIO();fig.savefig(stream,format=fmt,dpi=170);return stream.getvalue()
