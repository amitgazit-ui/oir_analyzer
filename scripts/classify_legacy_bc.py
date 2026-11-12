"""Apply the user's B1-B9 and C1-C8 classifications, without inferring treatment timing."""
import sys,re,json,hashlib
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor,as_completed
from collections import Counter
from types import SimpleNamespace
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from import_priority_workbooks import prepare,annotate_versions
from oir_pipeline.config import PipelineConfig
from oir_pipeline.db import Database
from oir_pipeline.experiments import save_profiles,profiles

ROOT=Path('/Users/amitgazit/Desktop/cAMP/03 Data Analysis')

def classify(source):
    try:s=str(Path(source.split('::')[0]).relative_to(ROOT)).lower()
    except ValueError:s=source.lower()
    def label(answer,kind,condition,sensor,protocol=None):
        p=dict(experiment_type=kind,condition=condition,sensor=sensor)
        if protocol:p['protocol']=protocol
        return answer,p
    if s.startswith('11.6/'):
        if re.match(r'11\.6/(exp012_results|exp12)/',s):return label('B2','drug_application','RFlamp2 / 8-Br-cAMP','RFlamp2 / red')
        if re.match(r'11\.6/(03fe2e2c8b79_results|264e82fa1d16_results|703c70b76038_results|d114c40b6997_results(?: 2)?|exp006|exp008_results|exp010|exp11_results|exp11results)/',s):return label('B1','pacmn','RFlamp2 + PACmn','RFlamp2 / red')
    if s.startswith('14.06/'):return label('B3','pacmn','RFlamp2 + PACmn','RFlamp2 / red')
    if s.startswith('18.6/exp007'):return label('B4','drug_application','RFlamp2 + PACmn / 8-Br-cAMP + Phluronic Acid','RFlamp2 / red')
    if s.startswith('18.6/exp009'):return label('B5','pacmn','RFlamp2 + PACmn','RFlamp2 / red','15% activation, wide field')
    if s.startswith('18.6/16.6/exp002'):return label('B6','drug_application','RFlamp2 + PACmn / 8-Br-cAMP, no light activation','RFlamp2 / red')
    if s.startswith('8:7:26/5ea7947dcff0_results'):return label('B7','pacmn','RFlamp2 + PACmn','RFlamp2 / red')
    if s.startswith('23:07/exp004 rflamp stim1'):return label('B8','pacmn','RFlamp2 + PACmn','RFlamp2 / red')
    if s=='25:6/rflamp2hekcells.csv':return label('B9','pacmn','RFlamp2 + PACmn / HEK','RFlamp2 / red')
    if s.startswith('23:07/') and ('fsk roli' in s or 'roli fsk' in s):
        if 'pacmn' in s:return label('C1','drug_application','RFlamp2 + PACmn / FSK + rolipram','RFlamp2 / red')
        sensor='Pink Flamindo' if 'pink' in s else 'RFlamp2'
        return label('C1','drug_application',sensor+' / FSK + rolipram (PACmn status unconfirmed)',sensor+' / red')
    if s.startswith('25:6/pinkf 8br') or s.startswith('pinkf adding 8bromo'):return label('C2','drug_application','Pink Flamindo / 8-Br-cAMP','Pink Flamindo / red')
    if s.startswith('25:6/rflmap 8br'):return label('C2','drug_application','RFlamp2 / 8-Br-cAMP','RFlamp2 / red')
    if s=='pinkf+fsk+8bromo.csv':return label('C2','drug_application','Pink Flamindo / FSK + 8-Br-cAMP','Pink Flamindo / red')
    if s.startswith('14.07.26/'):
        channel='CFP/CFP' if 'cfp:cfp' in s or 'cfp_cfp' in s else 'CFP/YFP'
        return label('C3','fret','CUTie / FRET',channel)
    if s.startswith('20.1.26/'):
        sensor='synaptopHluorin / green' if any(x in s for x in ['phluorin','synapse']) else 'RFlamp2 / red'
        return label('C4','dual_sensor','RFlamp2 + synaptopHluorin (treatment unreviewed)',sensor)
    if s.startswith('gcamp/'):return label('C5','calcium','GCaMP (treatment unreviewed)','GCaMP / green')
    if 'puftmt rflamp heks' in s:return label('C6','other_optogenetic','RFlamp2 + PufTMT3 / HEK','RFlamp2 / red')
    if 'geldon polychrome' in s and 'bipac' in s:return label('C7','other_optogenetic','RFlamp2 + biPAC','RFlamp2 / red')
    if s=='rflamp+ tyrodes.csv':return label('C8','vehicle_control','RFlamp2 / Tyrode control','RFlamp2 / red')
    return None

def signature(data):
    return hashlib.sha256(json.dumps(sorted((t.get('class_name','unclassified'),t['time_s'],t['values']) for t in data['traces']),sort_keys=True).encode()).hexdigest()


def run():
    config=PipelineConfig.from_environment(Path(__file__).resolve().parents[1]);service=SimpleNamespace(config=config,db=Database(config.database_path));directory=config.instance_dir/'csv_imports'
    existing=[json.loads(p.read_text()) for p in directory.glob('*.json')]
    seen={signature(d):d for d in existing};by_parent={str(Path(d['source']).parent):d for d in existing if d['source'].endswith('dff_traces_wide.csv')}
    paths=sorted(p for p in ROOT.rglob('*') if p.suffix.lower() in {'.xlsx','.zip','.csv'} and not p.name.startswith(('~$','._')) and classify(str(p)))
    report=[];prepared=[]
    with ThreadPoolExecutor(max_workers=8) as pool:
        jobs={pool.submit(prepare,p,ROOT):p for p in paths if p.suffix.lower() in {'.xlsx','.zip'}}
        for future in as_completed(jobs):
            p=jobs[future]
            try:prepared.extend(future.result())
            except Exception as e:report.append(dict(source=str(p),status='needs_review',reason=str(e),answer=classify(str(p))[0]))
            print('READ',p.relative_to(ROOT),flush=True)
    for item in sorted(prepared,key=lambda r:('::' in r['source'],r['source'])):
        result=classify(item['source']);answer,profile=result
        item['answer']=answer;item['profile']=profile
        if item['status']=='prepared':
            data=item.pop('data');sig=signature(data);source=str(ROOT/item['source'].split('::')[0]);other=seen.get(sig) or by_parent.get(str(Path(source).parent))
            if other:item.update(status='existing_or_duplicate',id=other['id'])
            else:
                path=directory/(data['id']+'.json')
                if path.exists():item.update(status='already_imported',id=data['id'])
                else:
                    tmp=path.with_suffix('.tmp');tmp.write_text(json.dumps(data,allow_nan=False));tmp.replace(path);item.update(status='imported',id=data['id'])
                seen[sig]=data;existing.append(data)
        report.append(item)
    # Include sources whose traces were previously imported as CSV.
    for data in existing:
        result=classify(data['source'])
        if result:report.append(dict(source=data['source'],status='available',id=data['id'],answer=result[0],profile=result[1]))
    # Remember classifications even for files that need a trace/timing mapping before import.
    for p in paths:
        if p.suffix.lower()=='.csv' and not any(str(p)==r['source'] for r in report):
            answer,profile=classify(str(p));report.append(dict(source=str(p),answer=answer,profile=profile,status='needs_review',reason='No imported calculated trace with explicit timing; raw values require review.'))
    review=config.instance_dir/'import_review'/'user_group_assignments_B_C.json'
    prior=profiles(service);review.write_text(json.dumps({'previous_profiles':prior,'files':report},indent=2))
    assigned={}
    for r in report:
        if r.get('id'):
            rid='csv:'+r['id']
            if rid in assigned and assigned[rid]!=r['profile']:raise ValueError('Conflicting source classifications: '+rid)
            assigned[rid]=r['profile']
    grouped={}
    for rid,profile in assigned.items():grouped.setdefault(json.dumps(profile,sort_keys=True),[]).append(rid)
    for profile,ids in grouped.items():save_profiles(service,ids,json.loads(profile))
    after=profiles(SimpleNamespace(db=Database(config.database_path)))
    for rid,p in assigned.items():assert all(after[rid][k]==v for k,v in p.items())
    for rid,p in prior.items():
        if rid not in assigned:assert after[rid]==p
    print('ASSIGNED',len(assigned),flush=True)
    print('STATUS',dict(Counter(r['status'] for r in report)),flush=True)
    for answer in ['B'+str(i) for i in range(1,10)]+['C'+str(i) for i in range(1,9)]:
        ids={r['id'] for r in report if r.get('answer')==answer and r.get('id')};print('ANSWER',answer,len(ids),flush=True)
    return report

if __name__=='__main__':run()
