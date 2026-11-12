"""Import explicitly labelled calculated ΔF/F CSVs, preserving source values."""
import argparse
import hashlib
import json
import re
import sys
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oir_pipeline.config import PipelineConfig
from oir_pipeline.csv_import import build_import, read_table


def mapping(headers):
    normalize=lambda h: re.sub(r'[^a-z0-9]', '', h.lower())
    time=next((h for h in headers if normalize(h) in {'times','timeseconds','timesecond','timesec'}),None)
    columns=[h for h in headers if (h.lower().startswith('dff_') or 'deltafoverf0' in normalize(h))
             and not re.match(r'dff_(stim|background)',h.lower())]
    return time,columns


def run(source, app_root):
    config=PipelineConfig.from_environment(app_root)
    directory=config.instance_dir/'csv_imports';directory.mkdir(parents=True,exist_ok=True)
    report=[];seen={}; trace_sets=[]
    paths=sorted(p for p in source.rglob('*') if p.suffix.lower()=='.csv')
    for path in paths:
        rel=path.relative_to(source).as_posix(); entry={'source':str(path),'relative_path':rel}
        report.append(entry)
        if path.name in {'traces.csv','raw_traces_wide.csv','roi_metadata.csv','axon_distance_profiles.csv'}:
            entry.update(status='companion',reason='Companion table retained in source; calculated wide traces used once per export.')
            continue
        try:
            content=path.read_bytes(); digest=hashlib.sha256(content).hexdigest()
            entry['sha256']=digest
            if digest in seen:
                entry.update(status='duplicate',duplicate_of=seen[digest]);continue
            headers,rows=read_table(content)
            tc,columns=mapping(headers)
            if not tc or not columns:
                entry.update(status='needs_review',reason='No explicitly labelled calculated ΔF/F columns with time in seconds. No timing or value mapping guessed.');continue
            options=dict(name=rel.removesuffix('.csv').removesuffix('/dff_traces_wide'),kind='dff',time_column=tc,time_unit='seconds',value_columns=columns)
            result=build_import(content,path.name,options)
            fingerprints={hashlib.sha256(json.dumps([t['time_s'],t['values']]).encode()).hexdigest() for t in result['traces']}
            duplicate=next((other for values,other in trace_sets if fingerprints <= values),None)
            if duplicate:
                entry.update(status='duplicate',duplicate_of=duplicate,reason='All numerical traces already present with identical timestamps and values.');continue
            for t in result['traces']:
                match=re.match(r'dff_(soma|axon|neurite|synapse)\d',t['label'].lower())
                t['class_name']=match.group(1) if match else 'unclassified'
            result.update(source=str(path),source_sha256=digest,import_review='Experiment group and stimulation timing need review; original calculated ΔF/F preserved.')
            dest=directory/(result['id']+'.json')
            if dest.exists():
                existing=json.loads(dest.read_text())
                if existing.get('traces')!=result['traces']:
                    raise ValueError('Existing import differs; review before replacing.')
                status='already_imported'
            else:
                temporary=dest.with_suffix('.tmp');temporary.write_text(json.dumps(result,allow_nan=False));temporary.replace(dest);status='imported'
            entry.update(status=status,id=result['id'],recording=result['name'],roi_count=len(result['traces']),structures=dict(Counter(t['class_name'] for t in result['traces'])),frames=len(result['traces'][0]['time_s']),start_s=result['traces'][0]['time_s'][0],end_s=result['traces'][0]['time_s'][-1])
            seen[digest]=rel;trace_sets.append((fingerprints,rel))
        except (ValueError,UnicodeError) as exc:
            entry.update(status='needs_review',reason=str(exc))
        print(entry['status'],rel,flush=True)
    manifest=config.instance_dir/'import_review'/'legacy_csv_import.json';manifest.parent.mkdir(exist_ok=True)
    manifest.write_text(json.dumps({'source_folder':str(source),'files':report},indent=2))
    print('SUMMARY',dict(Counter(x['status'] for x in report)),flush=True)
    return report

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('source',type=Path);parser.add_argument('--app-root',type=Path,default=Path(__file__).resolve().parents[1]);args=parser.parse_args()
    run(args.source,args.app_root)
