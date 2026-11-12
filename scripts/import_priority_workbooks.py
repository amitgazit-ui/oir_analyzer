"""Import explicit calculated trace sheets from selected legacy experiment folders."""
import hashlib
import io
import math
import json
import re
import sys
import zipfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from openpyxl import load_workbook
from oir_pipeline.config import PipelineConfig
from oir_pipeline.csv_import import build_import

FOLDERS=['26.07.26','27:07:26','28:07:26','23.08.26','Pink Flamindo with Dopamine: control','08:09:26']

def prepare(path,root):
    rel=str(path.relative_to(root));results=[]
    if path.suffix.lower()=='.zip':
        with zipfile.ZipFile(path) as archive:
            entries=[(i.filename,archive.read(i)) for i in archive.infolist() if i.filename.lower().endswith('.xlsx') and not Path(i.filename).name.startswith(('~$','._')) and '__MACOSX' not in i.filename and i.file_size<128*1024*1024]
    else:entries=[('',path.read_bytes())]
    for member,content in entries:
        origin=rel+('::'+member if member else '')
        item={'source':origin,'folder':Path(rel).parts[0]};results.append(item)
        try:
            w=load_workbook(io.BytesIO(content),read_only=True,data_only=True)
            try:
                if 'dF_F' not in w.sheetnames:
                    item.update(status='needs_review',reason='No standard dF_F trace sheet; summary or custom layout needs mapping.',sheets=w.sheetnames);continue
                rows=list(w['dF_F'].values)
                if len(rows)<3:raise ValueError('Trace sheet has fewer than two time points.')
                headers=[str(v) if v is not None else '' for v in rows[0]]
                if 'time_s' not in headers:raise ValueError('No explicit time_s column.')
                columns=[h for h in headers if h.startswith('dff_') and not re.match(r'dff_(stim|background)',h)]
                if not columns:raise ValueError('No explicit signal ΔF/F columns.')
                rows=[rows[0]]+[r for r in rows[1:] if any(v is not None for v in r)]
                excluded=[]
                for column in list(columns):
                    index=headers.index(column)
                    if any(not isinstance(r[index],(int,float)) or not math.isfinite(r[index]) for r in rows[1:]):
                        columns.remove(column);excluded.append(column)
                if not columns:raise ValueError('All signal ROI columns contain missing or non-finite values; no values filled or truncated.')
                item['excluded_roi_columns']=excluded

                options=dict(name=rel.split('/')[0]+'/'+Path(member or rel).stem.removesuffix('_fluorescence_results'),kind='dff',time_column='time_s',time_unit='seconds',sheet='dF_F',value_columns=columns)
                # Use extracted typed values as a CSV intermediate, preserving their numeric values.
                import csv
                stream=io.StringIO();writer=csv.writer(stream)
                writer.writerow(headers)
                for row in rows[1:]:
                    if any(v is not None for v in row):writer.writerow(['' if v is None else v for v in row])
                extracted=stream.getvalue().encode()
                data=build_import(extracted,Path(member or rel).name+'.csv',options)
                qc={str(r[0]):r[1] for r in w['QC'].values if len(r)>1 and r[0]} if 'QC' in w else {}
                trace_map={r[1]:{'label':r[3],'class_name':r[4],'source_roi_id':r[2]} for r in list(w['Trace Map'].values)[1:] if len(r)>4 and r[1]} if 'Trace Map' in w else {}
                for trace in data['traces']:
                    info=trace_map.get(trace['label'],{})
                    match=re.match(r'dff_(soma|axon|neurite|synapse)\d',trace['label'])
                    trace['class_name']=info.get('class_name') or (match.group(1) if match else 'unclassified')
                    trace['source_roi_id']=info.get('source_roi_id')
                    trace['source_label']=info.get('label')
                data.update(excluded_roi_columns=excluded,format='XLSX',source=str(root/path.relative_to(root))+('::'+member if member else ''),source_workbook_sha256=hashlib.sha256(content).hexdigest(),original_recording=qc.get('Source'),source_qc=qc,import_review='Group, export version, and stimulation timing need review. Original calculated ΔF/F preserved.')
                if excluded:data['import_review']+=' Excluded ROI columns with missing values: '+', '.join(excluded)
                item.update(status='prepared',data=data,content_signature=hashlib.sha256(json.dumps(sorted((t['class_name'],t['time_s'],t['values']) for t in data['traces']),sort_keys=True).encode()).hexdigest())
            finally:w.close()
        except Exception as exc:item.update(status='needs_review',reason=str(exc))
    if not entries:results.append({'source':rel,'folder':Path(rel).parts[0],'status':'needs_review','reason':'Archive has no readable XLSX workbook.'})
    return results


def run(root,app_root):
    paths=sorted(p for folder in FOLDERS for p in (root/folder).rglob('*') if p.suffix.lower() in {'.xlsx','.zip'} and not p.name.startswith(('~$','._')))
    results=[]
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures={pool.submit(prepare,p,root):p for p in paths}
        for future in as_completed(futures):
            path=futures[future]
            try:items=future.result();results.extend(items)
            except Exception as exc:results.append({'source':str(path.relative_to(root)),'folder':path.relative_to(root).parts[0],'status':'needs_review','reason':str(exc)})
            print('READ',str(path.relative_to(root)),flush=True)
    config=PipelineConfig.from_environment(app_root);directory=config.instance_dir/'csv_imports';directory.mkdir(exist_ok=True,parents=True)
    seen={};report=[]
    # Prefer extracted workbooks over the same data inside an archive.
    for item in sorted(results,key=lambda i:('::' in i['source'],i['source'])):
        if item['status']=='prepared':
            data=item.pop('data');signature=item['content_signature']
            if signature in seen:item.update(status='duplicate',duplicate_of=seen[signature])
            else:
                seen[signature]=item['source'];dest=directory/(data['id']+'.json')
                if dest.exists():
                    existing=json.loads(dest.read_text())
                    if existing['traces']!=data['traces']:raise ValueError('Existing import changed; review required: '+str(dest))
                    item['status']='already_imported'
                else:
                    tmp=dest.with_suffix('.tmp');tmp.write_text(json.dumps(data,allow_nan=False));tmp.replace(dest);item['status']='imported'
                item.update(id=data['id'],name=data['name'],roi_count=len(data['traces']),frames=len(data['traces'][0]['time_s']),structures=dict(Counter(t['class_name'] for t in data['traces'])),original_recording=data.get('original_recording'))
        report.append(item)
    annotate_versions(report, directory)
    target=config.instance_dir/'import_review'/'priority_workbook_import.json';target.parent.mkdir(exist_ok=True);target.write_text(json.dumps(report,indent=2))
    for folder in FOLDERS:
        rows=[r for r in report if r['folder']==folder];print('SUMMARY',folder,dict(Counter(r['status'] for r in rows)),sum(r.get('roi_count',0) for r in rows),flush=True)
    originals={}
    for r in report:
        if r.get('original_recording'):originals.setdefault(r['original_recording'],[]).append(r['source'])
    print('POSSIBLE VERSIONS',sum(len(v)>1 for v in originals.values()),flush=True)
    return report

def annotate_versions(report, directory):
    by_recording={}
    for row in report:
        if row.get('id') and row.get('original_recording'):
            by_recording.setdefault(row['original_recording'],[]).append(row)
    for original,versions in by_recording.items():
        for row in versions:
            path=directory/(row['id']+'.json');data=json.loads(path.read_text())
            data['related_export_ids']=[r['id'] for r in versions if r['id']!=row['id']]
            if len(versions)>1:
                suffix=' [export '+row['id'][:6]+']'
                if not data['name'].endswith(suffix):data['name']+=suffix
                data['import_review']='Multiple exports refer to the same original recording. Choose the intended version before averaging. '+data['import_review'] if not data['import_review'].startswith('Multiple exports') else data['import_review']
            data['import_review']+=' Original recording: '+original if ' Original recording: ' not in data['import_review'] else ''
            tmp=path.with_suffix('.tmp');tmp.write_text(json.dumps(data,allow_nan=False));tmp.replace(path)


if __name__=='__main__':run(Path('/Users/amitgazit/Desktop/cAMP/03 Data Analysis'),Path(__file__).resolve().parents[1])
