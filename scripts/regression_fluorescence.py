import json, hashlib
from pathlib import Path
from collections import defaultdict
import numpy as np
import openpyxl
from oir_pipeline.traces import _finish_trace
from oir_pipeline.db import json_safe_numbers
out=Path('outputs/fluorescence_regression')
p=Path('/Users/amitgazit/Desktop/cAMP/03 Data Analysis/11.10.26/pinkf+tyrode#4_0001_results 2/pinkf+tyrode#4_0001_fluorescence_results.xlsx')
w=openpyxl.load_workbook(p,data_only=True,read_only=True)
traces=defaultdict(list)
for row in list(w['Long Traces'].values)[1:]: traces[row[0]].append(row)
# Original axon samples retain stable parent/order IDs; no newly selected background.
segment_source = list(w['Axon Traces'].values)
segment_count = (len(segment_source[0])-2)//2
manual_background = np.asarray([r[6] for r in next(iter(traces.values()))])
for column in range(segment_count):
    parent = 'd6b6e1939d73' if column < 26 else 'd3a167326923'
    index = column+1 if column < 26 else column-25
    rid = f'{parent}_sample_{index:03d}'
    label = f'{parent[-4:]} sample {index}'
    for frame, row in enumerate(segment_source[1:]):
        raw = row[column+2]; bg = manual_background[frame]
        traces[rid].append((rid,label,'axon_sample',frame,row[1],raw,bg,None,None,raw-bg,None,None))
summary=[];long=[];comparisons=[];event_rows=[]
for rid,rows in traces.items():
    a=np.asarray([r[4:12] for r in rows],float)
    time,raw,bg,local,glob,old_corrected,old_dff,bleach=a.T
    assert len(time)==1000
    np.testing.assert_allclose(time,np.arange(1000)*1.084482,rtol=0,atol=1e-9)
    np.testing.assert_allclose(old_corrected,raw-bg)
    old_f0=np.mean(old_corrected[:2])
    if rows[0][2] != 'axon_sample':
        np.testing.assert_allclose(old_dff,(old_corrected-old_f0)/abs(old_f0))
    else:
        old_f0=None  # Original axon sample normalization used a different implicit baseline.
    for baseline in [(0,60),(120,180),(180,240),(240,300),(270,300)]:
        r=_finish_trace(raw,bg,local,glob,time,baseline,[dict(label='Tyrode puff',start_s=300,duration_ms=120,response_window_s=30,source='user experiment record')],0)
        bd=r['baseline'];mask=(time>=baseline[0])&(time<baseline[1])
        comparisons.append([rid,rows[0][1],*baseline,bd['sample_count'],bd['frame_indices_0'][0],bd['frame_indices_0'][-1],bd['actual_start_s'],bd['actual_end_s'],r['f0'],r['background_uncertainty']['value'],float(np.polyfit(time[mask],r['corrected'][bd['frame_indices_0'][0]:bd['frame_indices_0'][-1]+1],1)[0]),r['dff_valid'],r['dff_warning']])
    for window in [30,60]:
        r=_finish_trace(raw,bg,local,glob,time,(240,300),[dict(label='Tyrode puff',start_s=300,duration_ms=120,response_window_s=window,source='user experiment record; window exploratory')],0)
        k=r['kinetics'][0]
        event_rows.append([rid,rows[0][1],1,300,120,window,k['onset_latency_s'],k['peak_time_s'],k['time_to_peak_s'],k['peak_dff'],k['fit_status'],k['tau_rise_s'],k['tau_decay_s']])
    summary.append([rid,rows[0][1],rows[0][2],old_f0,r['f0'],r['dff_valid'],r['dff_warning'],float(bg[0]),float(bg[-1]),float(raw[-1]-raw[0]),float((raw-bg)[-1]-(raw-bg)[0])])
    for i,t in enumerate(time):long.append([rid,rows[0][1],i,float(t),raw[i],bg[i],raw[i]-bg[i],r['dff'][i],bool(240<=t<300), 'pre-puff' if t<300 else 'exploratory 0-30 s' if t<330 else 'exploratory 30-60 s' if t<360 else 'later fluctuation; not a recorded event'])
roirows=list(w['ROIs'].values)
settings=[['Movie requested','/Users/amitgazit/Desktop/cAMP/02 Experiments/confocal /11.10.26/pinkf+tyrode#4_0001.oir'],['Workbook source',str(p)],['Workbook SHA256',hashlib.sha256(p.read_bytes()).hexdigest()],['Workbook recorded movie',list(w['QC'].values)[1][1]],['Timing','1.084482 s/frame, verified against all 1000 workbook times; source: user confirmed exported interval. Acquisition verification pending.'],['Frames',1000],['Indexing','zero-based; first sample at 0 s'],['Puff start_s',300],['Puff duration_ms',120],['Pressure reported_MPa',2],['Bath/pipette','Identical Tyrode; user supplied record'],['Baseline','240 <= time_s < 300; candidate only, no detrending'],['Event count',1],['Response windows_s','30 and 60; exploratory sensitivity choices, not biological events'],['Normalization','(raw - selected background - F0) / F0; unavailable for invalid baseline/trace'],['Uncertainty screen','F0 <= 3 x baseline temporal background SD; conservative variability proxy including drift, not calibrated measurement uncertainty'],['Bleaching/detrending','Disabled'],['Background','Original manual ROI preserved; known fluorescent-structure contamination. Reselect before biological interpretation.'],['Interpretation','Corrected fluorescence alone does not establish cAMP signaling.'],['Blank values','Unavailable; see normalization and fit status. Never zero-filled.']]
verification_file = out/'movie_verification.json'
if verification_file.exists():
    verification = json.loads(verification_file.read_text())
    settings[4][1] = verification['timing_source']
    settings += [['Movie SHA256',verification['source_sha256']], ['Source identity verification',verification['source_path_discrepancy']], ['Cached movie frames verified',verification['matched_cached_frames']]]
settings += [['Axon samples','43 original workbook raw sample traces; same original selected manual background; parent/order IDs retained. Old sample F0 not reconstructed.'], ['Onset definition','First sample above baseline dff mean + 3 baseline dff SD; threshold crossing only, not proven biological onset.'], ['Peak detection','Maximum unmodified dff in the explicitly labeled response window; no smoothing.']]
data={'sheets':{'ROI review':[['roi_id','label','class','old_F0','candidate_F0','normalization_available','reason','background_first','background_last','raw_last_minus_first','corrected_last_minus_first']]+summary,'Event measurements':[['roi_id','label','event_number','start_s','duration_ms','exploratory_window_s','onset_latency_s','peak_time_s','time_to_peak_s','peak_dff','status','tau_rise_s','tau_decay_s']]+event_rows,'Baseline comparison':[['roi_id','label','start_s_inclusive','end_s_exclusive','samples','first_frame_0','last_frame_0','first_time_s','last_time_s','F0','background_SD','corrected_slope_units_per_s','normalization_available','reason']]+comparisons,'Settings':[['Setting','Value']]+settings,'Traces':[['roi_id','label','frame_index_0','time_s','raw','selected_background','corrected','dff','in_candidate_baseline','time_region']]+long,'ROI geometry':roirows}}
(out/'regression_data.json').write_text(json.dumps(json_safe_numbers(data)))
print('Recomputed',len(summary),'ROI/sample traces')
