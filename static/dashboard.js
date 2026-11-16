const $ = id => document.getElementById(id);
let currentOptions = null, imageUrl = null;
let nativePreviewTimer=null, nativePreviewSequence=0, nativePreviewUrl=null;
const hiddenPreviewRois=new Set();
let comparisonPlotSequence=0;
async function request(url, options) {
  const response = await fetch(url, options);
  if (!response.ok) {let data={};try{data=await response.json();}catch{} throw Error(data.error || `Request failed (${response.status}). Try a smaller upload or reload the dashboard.`);}
  return response;
}
const post = options => ({method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(options)});
function table(target, rows, columns) {
  const table = document.createElement('table'), head = table.createTHead().insertRow();
  columns.forEach(([key,label]) => {const th=document.createElement('th');th.textContent=label;head.append(th);});
  const body=table.createTBody(); rows.forEach(row => {const tr=body.insertRow();columns.forEach(([key])=>{tr.insertCell().textContent=typeof row[key]==='number'?Number(row[key].toPrecision(6)):row[key];});});
  $(target).replaceChildren(table);
}
let catalogProjects = [], labelTarget = null;
const labelFields = ['experiment_type','condition','sensor','protocol','culture','well','fov'];
const groupKey = p => JSON.stringify(['experiment_type','condition','sensor','protocol'].map(k=>(p.profile?.[k]||'').toLowerCase()));
function selectedInputs(){return [...$('catalog').querySelectorAll('input[type=checkbox]:checked')].filter(e=>(!$('group-filter').value||e.closest('.project').dataset.group===$('group-filter').value)&&!e.parentElement.hidden&&!e.disabled);}
function selectedRecordings(){return [...new Set(selectedInputs().map(e=>e.closest('.project').dataset.id))];}
function countSelection(){ try{localStorage.setItem('oir-dashboard-rois',JSON.stringify([...$('catalog').querySelectorAll('input:checked')].map(e=>e.value)));}catch{} $('selection-count').textContent=`${selectedInputs().length} ROIs in ${selectedRecordings().length} recordings selected` + (selectedInputs().some(e=>e.closest('.project').hidden)?' (includes selected recordings hidden by search)':''); scheduleNativePreview(); }
function filterCatalog(){
  for(const section of $('catalog').querySelectorAll('.project')){
    section.hidden=!section.dataset.search.includes($('search').value.toLowerCase())||Boolean($('group-filter').value&&section.dataset.group!==$('group-filter').value);
    for(const label of section.querySelectorAll('.roi-choice'))label.hidden=Boolean($('structure-filter').value&&label.dataset.structure!==$('structure-filter').value);
  }
  countSelection();
}
function editLabels(project){
  labelTarget=project?.id||null;
  $('label-target').textContent=project?`Editing ${project.name}. Blank fields clear labels on this recording.`:'Applies to recordings with selected ROIs. Blank fields leave existing labels unchanged.';
  for(const key of labelFields)$('label-'+key).value=project?.profile?.[key]||'';
  $('label-editor').open=true;
}
async function initialize() {
  $('group-filter').disabled=true;
  $('group-status').textContent='Loading saved recordings and experiment labels… If this takes a while, check that the project folder is downloaded from iCloud.';
  $('retry-catalog').hidden=true;
  try {
    const data = await (await request('/api/dashboard/catalog')).json();catalogProjects=data.projects;
    let saved=[];try{saved=JSON.parse(localStorage.getItem('oir-dashboard-rois')||'[]');}catch{}
    const checked=new Set($('catalog').querySelector('input')?[...$('catalog').querySelectorAll('input:checked')].map(e=>e.value):saved);
    const previousGroup=$('group-filter').value, previousStructure=$('structure-filter').value;
    $('group-filter').replaceChildren(new Option('All groups (choose one to compare)',''));
    $('structure-filter').replaceChildren(new Option('All structures',''));
    const groups=new Map(), structures=new Set();
    for(const p of data.projects){groups.set(groupKey(p),['experiment_type','condition','sensor','protocol'].map(k=>p.profile?.[k]||'Unlabelled').join(' · '));for(const r of p.rois)structures.add(r.class_name);}
    for(const [key,label] of groups)$('group-filter').add(new Option(label,key));
    for(const name of structures)$('structure-filter').add(new Option(name,name));
    if([...$('group-filter').options].some(o=>o.value===previousGroup))$('group-filter').value=previousGroup;
    if(structures.has(previousStructure))$('structure-filter').value=previousStructure;
    $('catalog').replaceChildren();
    data.projects.forEach(p=>{
      const section=document.createElement('details');section.className='project';section.open=true;section.dataset.id=p.id;section.dataset.group=groupKey(p);section.dataset.search=`${p.name} ${p.source} ${Object.values(p.profile||{}).join(' ')}`.toLowerCase();
      const summary=document.createElement('summary');summary.textContent=p.name;summary.title=p.source;section.append(summary);
      const info=document.createElement('p');info.className='microcopy';info.textContent=[p.profile?.experiment_type||'Needs experiment labels',p.profile?.condition,p.profile?.culture?`Culture ${p.profile.culture} / ${p.profile.well||'unknown well'}`:'Culture / well unknown'].filter(Boolean).join(' · ');section.append(info);
      if(p.notes){const notes=document.createElement('details'),title=document.createElement('summary'),body=document.createElement('p');title.textContent='Recording notes';body.textContent=p.notes;body.style.whiteSpace='pre-wrap';notes.append(title,body);section.append(notes);}
      p.rois.forEach(r=>{const label=document.createElement('label'), input=document.createElement('input');label.className='roi-choice';label.dataset.structure=r.class_name;input.type='checkbox';input.value=r.id;input.disabled=Boolean(p.unavailable_reason);input.checked=!input.disabled&&checked.has(r.id);input.onchange=countSelection;label.append(input, document.createTextNode(`${r.label} · ${r.class_name}`));section.append(label);});
      if(p.unavailable_reason){const note=document.createElement('p');note.className='roi-unavailable';note.textContent=p.unavailable_reason;section.append(note);}
      const actions=document.createElement('div');actions.className='roi-selection-actions';
      for(const [text,select] of [['All ROIs',true],['Clear ROIs',false]]){
        const button=document.createElement('button');button.type='button';button.className='button secondary';button.textContent=text;button.disabled=Boolean(p.unavailable_reason);
        button.setAttribute('aria-label',`${text} in ${p.name}`);
        button.onclick=()=>{for(const input of section.querySelectorAll('input[type=checkbox]:not(:disabled)'))if(!input.parentElement.hidden)input.checked=select;countSelection();};actions.append(button);
      }
      const edit=document.createElement('button');edit.type='button';edit.className='button secondary';edit.textContent='Labels';edit.onclick=()=>editLabels(p);actions.append(edit);
      if(!p.id.startsWith('csv:')){const link=document.createElement('a');link.className='button secondary';link.textContent='Review movie';link.href='/?project='+encodeURIComponent(p.id);actions.append(link);}
      summary.after(actions);$('catalog').append(section);
    });
    $('group-filter').disabled=false;
    $('group-status').textContent=`${groups.size} experiment groups from ${data.projects.length} recordings`;
    filterCatalog();
    // Keep restored selections visible; never switch to an unrelated imported group.
    if(!previousGroup && checked.size){const selected=data.projects.filter(p=>p.rois.some(r=>checked.has(r.id)));const keys=new Set(selected.map(groupKey));if(keys.size===1){$('group-filter').value=[...keys][0];filterCatalog();}}
    if (!$('catalog').children.length) $('catalog').textContent='Import a CSV, or import a movie in the analysis page.';
  } catch(error) {
    $('group-status').textContent='Experiment groups could not load: '+error.message;
    $('catalog').textContent='The saved-recording catalog is unavailable. Check that the project folder is downloaded, then reload experiment groups.';
    $('retry-catalog').hidden=false;
    $('message').textContent=error.message;
  }
}
$('retry-catalog').onclick=initialize;
$('search').oninput=filterCatalog;$('structure-filter').onchange=filterCatalog;
$('group-filter').onchange=()=>{
  filterCatalog();const project=catalogProjects.find(p=>groupKey(p)===$('group-filter').value);
  if(project){
    const members=catalogProjects.filter(p=>groupKey(p)===$('group-filter').value);
    const structures=[...new Set(members.flatMap(p=>p.rois.map(r=>r.class_name)))];
    if(!$('structure-filter').value||!structures.includes($('structure-filter').value))$('structure-filter').value=structures.includes('soma')?'soma':structures[0]||'';
    const imported=members.every(p=>p.id.startsWith('csv:'));
    $('alignment').value=imported?'start':'stimulus';$('alignment').onchange();
    $('cycle-mode').value=imported?'single':project.profile?.experiment_type==='pacmn'?'separate':'single';
    $('averaging-unit').value=members.every(p=>p.profile?.culture&&p.profile?.well)?'culture':'recording';
    filterCatalog();

  }
};
$('bulk-labels').onclick=()=>editLabels(null);
$('save-labels').onclick=async()=>{
  $('save-labels').disabled=true;
  try{
    const profile={};for(const key of labelFields){const value=$('label-'+key).value.trim();if(labelTarget||value)profile[key]=value;}
    const ids=labelTarget?[labelTarget]:selectedRecordings();
    const result=await(await request('/api/dashboard/profiles',post({recording_ids:ids,profile}))).json();
    await initialize();const updated=catalogProjects.find(p=>ids.includes(p.id));
    if(updated){$('group-filter').value=groupKey(updated);$('search').value='';filterCatalog();}
    $('message').textContent=`Labels saved for ${result.updated} recordings. Review comparison settings and click Compare.`;
  }catch(error){$('message').textContent=error.message;}finally{$('save-labels').disabled=false;}
};
for(const [id,selected] of [['select-all-rois',true],['clear-all-rois',false]]){
  $(id).onclick=()=>{for(const section of $('catalog').querySelectorAll('.project')){if(section.hidden)continue;for(const input of section.querySelectorAll('input[type=checkbox]:not(:disabled)'))if(!input.parentElement.hidden)input.checked=selected;}countSelection();};
}
$('alignment').onchange=()=>{if($('alignment').value==='stimulus'){$('baseline_start').value=-10;$('baseline_end').value=0;$('response_start').value=0;}else{$('baseline_start').value=0;$('baseline_end').value=10;$('response_start').value=10;$('cycle-mode').value='single';}};
$('compare').onclick=async()=>{
  const members=catalogProjects.filter(p=>selectedRecordings().includes(p.id));
  if(!members.length){$('message').textContent='Select at least one ROI in the current group and structure.';return;}
  if(members.some(p=>['experiment_type','condition','sensor','protocol'].some(k=>!p.profile?.[k]))){editLabels(null);$('message').textContent='Your recordings are selected. Fill in experiment type, condition, sensor and protocol under Label recordings together, then save labels before comparing.';return;}
  if($('averaging-unit').value==='culture' && members.some(p=>!p.profile?.culture||!p.profile?.well)){$('message').textContent='Culture averaging requires culture and well IDs. Choose Recordings under Average and calculate SEM across, or add those labels.';return;}
  $('compare').disabled=true;$('result').hidden=true;$('message').textContent='Measuring selected ROIs once and preparing all three graphs…';
  const options={roi_ids:selectedInputs().map(e=>e.value), alignment:$('alignment').value,cycle_mode:$('cycle-mode').value,averaging_unit:$('averaging-unit').value,strict_group:true};
  for(const key of ['baseline_start','baseline_end','response_start','response_end']) options[key]=$(key).value===''?null:Number($(key).value);
  options.min_r2=Number($('min_r2').value);options.include_spatial=$('include-spatial').checked;options.spatial_origin=$('spatial-origin').value;
  for(const key of ['spatial_spacing_um','spatial_diameter_um'])options[key]=Number($(key).value);
  try {
    const data=await(await request('/api/dashboard/compare',post(options))).json();
    await displayComparison(data);
  }catch(error){$('message').textContent=error.message;}finally{$('compare').disabled=false;}
};
async function displayComparison(data){
    const hidden=data.options?.hidden_roi_ids||[];
    currentOptions={snapshot_id:data.snapshot_id,hidden_roi_ids:hidden};
    const blob=await(await request('/api/dashboard/export/png',post(currentOptions))).blob();
    if(imageUrl) URL.revokeObjectURL(imageUrl);imageUrl=URL.createObjectURL(blob);$('plot').src=imageUrl;
    currentOptions={snapshot_id:data.snapshot_id,hidden_roi_ids:hidden};
    curveControls('result-curve-controls',data.roi_traces.map(t=>({id:t.id,name:t.name})),new Set(hidden),async excluded=>{
      currentOptions.hidden_roi_ids=[...excluded];const sequence=++comparisonPlotSequence;
      $('curve-status').textContent='Updating ROI curves…';
      try{const blob=await(await request('/api/dashboard/export/png',post(currentOptions))).blob();if(sequence!==comparisonPlotSequence)return;if(imageUrl)URL.revokeObjectURL(imageUrl);imageUrl=URL.createObjectURL(blob);$('plot').src=imageUrl;$('curve-status').textContent=`${data.roi_traces.length-excluded.size} of ${data.roi_traces.length} ROI curves shown. Mean and SEM still use all analysed ROIs.`;}catch(error){$('curve-status').textContent=error.message;}
    });
    $('curve-status').textContent='Untick a curve to hide it. Mean and SEM still use all analysed ROIs; to exclude an ROI from calculations, untick it on the left and Compare again.';
    $('message').textContent=`${data.roi_count} ROIs · ${data.recording_count} recordings · n = ${data.n} ${data.unit}`+(data.cycles?` · ${data.cycles.length} separate cycles`:data.averaged_cycle_count?` · ${data.averaged_cycle_count} cycles averaged within ROI`:'');
    $('warnings').textContent=data.warnings.join(' ');$('method').textContent=data.method;
    $('window').textContent=`Measured response window: ${data.response_actual[0].toFixed(2)} to ${data.response_actual[1].toFixed(2)} s (shared sampled points).`;
    const metrics=data.cycles?data.cycles.flatMap((c,i)=>c.metrics.map(m=>({...m,cycle:i+1}))):data.metrics;
    table('metrics',metrics,[...(data.cycles?[['cycle','Cycle']]:[]),['experiment','Recording'],['roi_count','ROIs'],['peak_dff','Peak ΔF/F'],['peak_time_s','Peak time (s)'],['mean_dff','Mean ΔF/F'],['auc_dff_s','AUC (ΔF/F·s)']]);
    table('audit',data.audit,[['experiment','Recording'],['roi','ROI'],['f0','F₀'],['baseline_frames','Baseline frames'],['baseline_mean_dff','Baseline mean ΔF/F'],['normalization','Calculation']]);
    displayDynamics(data);
    $('result').hidden=false;
    $('save-analysis').disabled=false;
}
document.querySelectorAll('[data-export]').forEach(button=>button.onclick=async()=>{
  button.disabled=true;
  try{const kind=button.dataset.export,blob=await(await request(`/api/dashboard/export/${kind}`,post({...currentOptions,view:$('graph-view').value,name:$('analysis-name').value}))).blob();const url=URL.createObjectURL(blob),a=document.createElement('a');a.href=url;a.download=`experiment_comparison_${$('graph-view').value}.${kind}`;document.body.append(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(url),60000);}catch(error){$('message').textContent=error.message;}finally{button.disabled=false;}
});
initialize().then(loadSavedAnalyses);

function csvSelect(id, headers, selected, emptyLabel) {
  const select=$(id);select.replaceChildren();
  if(emptyLabel)select.add(new Option(emptyLabel,''));
  for(const h of headers)select.add(new Option(h,h));
  select.value=selected || '';
}
async function previewImport(resetSheet=false){
  $('csv-settings').hidden=true;$('csv-status').textContent='Reading spreadsheet…';
  const file=activeImportFile();if(!file){$('csv-status').textContent='Choose an XLSX or CSV file.';return;}
  try{
    const form=importForm();
    if(!resetSheet){form.append('sheet',$('xlsx-sheet').value);form.append('header_row',$('xlsx-header').value);}
    const data=await(await request('/api/dashboard/csv/preview',{method:'POST',body:form})).json();
    $('xlsx-options').hidden=!(data.sheets?.length);
    csvSelect('xlsx-sheet',data.sheets||[],data.sheet,null);
    if(data.table_error)throw Error(data.table_error);
    $('csv-name').value=file.name.replace(/\.(xlsx|csv|tsv)$/i,'')+(data.sheet ? ` — ${data.sheet}` : '');
    $('csv-kind').value=data.suggested.kind;
    csvSelect('csv-time',data.headers,data.suggested.time_column,'No time column — use sampling interval');
    csvSelect('csv-roi',data.headers,data.suggested.roi_column,'Wide format — one column per ROI');
    csvSelect('csv-background',data.headers,'','None');
    $('csv-no-background').checked=false;$('csv-time-series').checked=false;
    $('csv-interval').value='';$('csv-stimulus').value='';$('csv-time-unit').value='seconds';
    $('csv-values').replaceChildren();
    for(const h of data.headers){const label=document.createElement('label'),input=document.createElement('input');input.type='checkbox';input.value=h;input.checked=data.suggested.value_columns.includes(h);label.append(input,document.createTextNode(h));$('csv-values').append(label);}
    const rows=data.preview.map(r=>Object.fromEntries(data.headers.map((h,i)=>[h,r[i]])));
    table('csv-preview',rows,data.headers.map(h=>[h,h]));
    $('csv-status').textContent=`${data.row_count} data rows. Review the suggested columns before saving.`;
    $('csv-settings').hidden=false;
  }catch(error){$('csv-status').textContent=error.message;}
}
$('csv-file').onchange=()=>{uploadQueue=null;$('upload-queue').hidden=true;$('xlsx-header').value=1;previewImport(true);};
$('xlsx-sheet').onchange=()=>previewImport();
$('xlsx-preview').onclick=()=>previewImport();
$('csv-save').onclick=async()=>{
  if(!$('csv-time-series').checked){$('csv-status').textContent='Confirm that rows are time points before importing.';return;}
  $('csv-save').disabled=true;
  try{
    const options={sheet:$('xlsx-sheet').value,header_row:Number($('xlsx-header').value),name:$('csv-name').value,kind:$('csv-kind').value,time_column:$('csv-time').value,time_unit:$('csv-time-unit').value,interval_s:$('csv-interval').value,roi_column:$('csv-roi').value,background_column:$('csv-background').value,no_background:$('csv-no-background').checked,stimulus_s:$('csv-stimulus').value,value_columns:[...$('csv-values').querySelectorAll('input:checked')].map(e=>e.value)};
    const form=importForm();form.append('options',JSON.stringify(options));
    const result=await(await request('/api/dashboard/csv/import',{method:'POST',body:form})).json();
    await initialize();
    $('group-filter').value='';$('structure-filter').value='';$('search').value='';
    for(const input of $('catalog').querySelectorAll('input'))input.checked=input.value.startsWith(`csv:${result.id}:`);
    filterCatalog();
    countSelection();
    $('csv-status').textContent=`Saved ${result.name}: ${result.trace_count} traces. Selected in the experiment list. Review labels and response windows before Compare.`;
    if(uploadQueue){const option=$('upload-entry').selectedOptions[0];option.textContent='✓ Saved — '+activeImportFile().name;$('bundle-status').textContent=`Saved ${result.name}. Choose the next table to review, or skip companion tables you do not need.`;}
  }catch(error){$('csv-status').textContent=error.message;}finally{$('csv-save').disabled=false;}
};

let activeAnalysisId=null;
async function loadSavedAnalyses(){
  try{
    const data=await(await request('/api/dashboard/analyses')).json();
    $('saved-analysis').replaceChildren(new Option('Choose a saved analysis',''));
    $('export-saved').disabled=!data.analyses.length;
    $('export-saved-help').textContent=data.analyses.length?'Downloads saved group analyses. Use the preview download buttons below for selected traces.':'No saved analyses yet. You can download the selected trace preview below without saving an analysis.';
    for(const a of data.analyses)$('saved-analysis').add(new Option(`${a.name} · ${a.updated_at.slice(0,10)}`,a.id));
    if(activeAnalysisId)$('saved-analysis').value=activeAnalysisId;
  }catch(error){$('saved-status').textContent=error.message;}
}
$('new-analysis').onclick=()=>{
  activeAnalysisId=null;$('analysis-name').value='';$('saved-analysis').value='';
  $('saved-status').textContent='New analysis. Choose its recordings and ROIs, Compare, enter a name, then Save.';
};
$('save-analysis').onclick=async()=>{
  if(!currentOptions)return;
  $('save-analysis').disabled=true;
  try{
    const analysis=await(await request('/api/dashboard/analyses',post({...currentOptions,name:$('analysis-name').value,id:activeAnalysisId}))).json();
    activeAnalysisId=analysis.id;await loadSavedAnalyses();
    $('saved-status').textContent=`Saved ${analysis.name}. You can close the program and reopen this analysis later. To add data, select more recordings, Compare, then Save/update.`;
  }catch(error){$('saved-status').textContent=error.message;}finally{$('save-analysis').disabled=false;}
};
$('load-analysis').onclick=async()=>{
  const id=$('saved-analysis').value;if(!id)return;
  $('load-analysis').disabled=true;
  try{
    const analysis=await(await request('/api/dashboard/analyses/'+encodeURIComponent(id))).json();
    activeAnalysisId=analysis.id;$('analysis-name').value=analysis.name;
    // Include newly imported recordings in the organiser before restoring selections.
    await initialize();const options=analysis.result.options;
    const selected=new Set(options.roi_ids||[]);
    for(const input of $('catalog').querySelectorAll('input[type=checkbox]'))input.checked=!input.disabled&&selected.has(input.value);
    const project=catalogProjects.find(p=>p.rois.some(r=>selected.has(r.id)));
    $('group-filter').value=project?groupKey(project):'';
    const structures=new Set(catalogProjects.flatMap(p=>p.rois.filter(r=>selected.has(r.id)).map(r=>r.class_name)));
    $('structure-filter').value=structures.size===1?[...structures][0]:'';
    for(const key of ['baseline_start','baseline_end','response_start','response_end'])$(key).value=options[key]??'';
    $('alignment').value=options.alignment||'start';$('cycle-mode').value=options.cycle_mode||'single';$('averaging-unit').value=options.averaging_unit||'recording';
    $('include-spatial').checked=Boolean(options.include_spatial);$('spatial-origin').value=options.spatial_origin||'start';
    for(const key of ['min_r2','spatial_spacing_um','spatial_diameter_um'])if(options[key]!=null)$(key).value=options[key];
    filterCatalog();await displayComparison(analysis.result);
    const missing=[...selected].filter(id=>!catalogProjects.some(p=>p.rois.some(r=>r.id===id)));
    $('saved-status').textContent=`Opened saved result from ${analysis.updated_at}. Add or remove ROIs, Compare, then Save/update.`+(missing.length?` ${missing.length} saved ROIs are no longer in the current catalog; saved figures remain available.`:'');
  }catch(error){$('saved-status').textContent=error.message;}finally{$('load-analysis').disabled=false;}
};
$('export-saved').onclick=async()=>{
  const button=$('export-saved');button.disabled=true;$('saved-status').textContent='Building one package from saved group results…';
  try{
    const blob=await(await request('/api/dashboard/analyses-package',post({}))).blob();
    const url=URL.createObjectURL(blob),a=document.createElement('a');a.href=url;a.download='saved_experiment_groups.zip';document.body.append(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(url),60000);
    $('saved-status').textContent='Package ready. Saved analyses remain available for adding future recordings.';
  }catch(error){$('saved-status').textContent=error.message;}finally{button.disabled=false;}
};

let dynamicsRows=[];
function displayDynamics(data){
  dynamicsRows=[...(data.dynamics_rows||[]),...(data.spatial?.rows||[])];
  for(const id of ['fit-plot','dynamics-plot','spatial-plot'])$(id).hidden=true;
  table('dynamics-table',data.dynamics_rows||[],[['recording','Recording'],['roi','ROI'],['cycle','Cycle'],['peak_dff','Peak ΔF/F'],['time_to_peak_s','Time to peak (s)'],['tau_rise_s','Rise τ (s)'],['rise_t_half_s','Rise t½ (s)'],['tau_decay_s','Decay τ (s)'],['decay_t_half_s','Decay t½ (s)'],['rise_r2','Rise R²'],['decay_r2','Decay R²'],['rise_fit_status','Rise status'],['decay_fit_status','Decay status']]);
  $('fit-choice').replaceChildren(...dynamicsRows.map((r,i)=>new Option(`${r.recording} / ${r.roi}, cycle ${r.cycle}`,i)));
  $('spatial-panel').hidden=!data.spatial;
  $('segment-choices').replaceChildren();$('spatial-choice').replaceChildren();
  if(data.spatial){
    const selected=new Set(data.spatial.selected_segment_ids);
    for(const segment of data.spatial.segments){const label=document.createElement('label'),input=document.createElement('input');input.type='checkbox';input.value=segment.id;input.checked=selected.has(segment.id);label.append(input,document.createTextNode(`${segment.recording} / ${segment.axon_label}: ${segment.distance_um.toFixed(1)} µm`));$('segment-choices').append(label);}
    const groups=new Map();for(const row of data.spatial.rows)groups.set(JSON.stringify([row.axon_id,row.cycle]),`${row.recording} / ${row.axon_label}, cycle ${row.cycle}`);
    for(const [value,label] of groups)$('spatial-choice').add(new Option(label,value));
  }
}
async function previewDynamics(button,target,endpoint,extra={}){
  button.disabled=true;
  try{const blob=await(await request('/api/dashboard/'+endpoint,post({...currentOptions,...extra}))).blob();const img=$(target);if(img.dataset.url)URL.revokeObjectURL(img.dataset.url);img.dataset.url=URL.createObjectURL(blob);img.src=img.dataset.url;img.hidden=false;}catch(error){$('message').textContent=error.message;}finally{button.disabled=false;}
}
$('show-dynamics').onclick=()=>previewDynamics($('show-dynamics'),'dynamics-plot','dynamics-summary');
$('show-fit').onclick=()=>{const row=dynamicsRows[Number($('fit-choice').value)];if(row)previewDynamics($('show-fit'),'fit-plot','fit-preview',{roi_id:row.roi_id,cycle:row.cycle});};
$('show-spatial').onclick=()=>{if(!$('spatial-choice').value)return;const [axon_id,cycle]=JSON.parse($('spatial-choice').value);previewDynamics($('show-spatial'),'spatial-plot','spatial-preview',{axon_id,cycle,metric:$('spatial-metric').value});};
$('update-segments').onclick=async()=>{
  $('update-segments').disabled=true;
  try{const data=await(await request('/api/dashboard/spatial-selection',post({...currentOptions,segment_ids:[...$('segment-choices').querySelectorAll('input:checked')].map(e=>e.value)}))).json();await displayComparison(data);$('saved-status').textContent='Segment selection updated. Save/update to keep this selection.';}catch(error){$('message').textContent=error.message;}finally{$('update-segments').disabled=false;}
};

function scheduleNativePreview(){
  clearTimeout(nativePreviewTimer);const sequence=++nativePreviewSequence;
  $('native-preview-plot').hidden=true;
  document.querySelectorAll('[data-preview-export]').forEach(b=>b.disabled=true);
  const ids=new Set(selectedInputs().map(e=>e.value));
  const traces=catalogProjects.flatMap(p=>p.rois.filter(r=>ids.has(r.id)).map(r=>({id:r.id,name:p.name+' / '+r.label})));
  curveControls('preview-curve-controls',traces,hiddenPreviewRois,()=>scheduleNativePreview());
  nativePreviewTimer=setTimeout(()=>updateNativePreview(sequence),250);
}
async function updateNativePreview(sequence){
  const ids=visiblePreviewIds(),status=$('native-preview-status');
  if(!ids.length){status.textContent='Select ROIs and tick at least one curve below to display or download traces.';return;}
  status.textContent='Loading saved ROI traces…';
  try{
    const blob=await(await request('/api/dashboard/trace-preview',post({roi_ids:ids}))).blob();
    if(sequence!==nativePreviewSequence)return;
    if(nativePreviewUrl)URL.revokeObjectURL(nativePreviewUrl);
    nativePreviewUrl=URL.createObjectURL(blob);$('native-preview-plot').src=nativePreviewUrl;$('native-preview-plot').hidden=false;
    document.querySelectorAll('[data-preview-export]').forEach(b=>b.disabled=false);
    status.textContent=`Saved traces for your selection are shown below; the graph reports traces that still need Compare. Untick ROIs to update. Preview uses saved ΔF/F at original times and its saved baseline; Compare uses the current settings.`;
  }catch(error){if(sequence===nativePreviewSequence)status.textContent=error.message;}
}

let uploadQueue=null;
function activeImportFile(){
  return uploadQueue ? uploadQueue.entries.find(e=>e.id===$('upload-entry').value) : $('csv-file').files[0];
}
function importForm(){
  const form=new FormData();
  if(uploadQueue){form.append('upload_token',uploadQueue.token);form.append('entry_id',$('upload-entry').value);}
  else if($('csv-file').files[0])form.append('file',$('csv-file').files[0]);
  return form;
}
async function uploadBundle(input){
  if(!input.files.length)return;
  $('bundle-status').textContent='Uploading and checking tables…';
  $('bundle-zip').disabled=$('bundle-folder').disabled=true;
  try{
    const form=new FormData();
    for(const file of input.files)form.append('files',file,file.webkitRelativePath||file.name);
    const data=await(await request('/api/dashboard/uploads',{method:'POST',body:form})).json();
    uploadQueue=data;$('upload-entry').replaceChildren(...data.entries.map(e=>new Option(e.name,e.id)));
    $('upload-queue').hidden=false;$('csv-import').open=true;
    $('bundle-status').textContent=`${data.entries.length} tables ready to review; ${data.skipped_count} non-table files skipped. Choose each trace table, review the mapping below and save it. Companion summaries should not be imported as additional recordings.`;
    $('xlsx-header').value=1;await previewImport(true);
  }catch(error){$('bundle-status').textContent=error.message;}
  finally{$('bundle-zip').disabled=$('bundle-folder').disabled=false;input.value='';}
}
$('bundle-zip').onchange=()=>uploadBundle($('bundle-zip'));
$('bundle-folder').onchange=()=>uploadBundle($('bundle-folder'));
$('upload-entry').onchange=()=>{$('xlsx-header').value=1;previewImport(true);};

function curveControls(target,traces,excluded,onchange){
  const container=$(target);container.replaceChildren();
  if(!traces.length)return;
  const ids=new Set(traces.map(t=>t.id));
  for(const [label,hide] of [['Show all',false],['Hide all',true]]){
    const button=document.createElement('button');button.type='button';button.className='button secondary';button.textContent=label;
    button.onclick=()=>{for(const id of ids)hide?excluded.add(id):excluded.delete(id);for(const input of container.querySelectorAll('input'))input.checked=!excluded.has(input.value);onchange(new Set([...excluded].filter(id=>ids.has(id))));};container.append(button);
  }
  const choices=document.createElement('div');choices.className='curve-choices';
  for(const trace of traces){const label=document.createElement('label'),input=document.createElement('input');input.type='checkbox';input.value=trace.id;input.checked=!excluded.has(trace.id);input.onchange=()=>{input.checked?excluded.delete(trace.id):excluded.add(trace.id);onchange(new Set([...excluded].filter(id=>ids.has(id))));};label.append(input,document.createTextNode(trace.name));choices.append(label);}
  container.append(choices);
}
function visiblePreviewIds(){return selectedInputs().map(e=>e.value).filter(id=>!hiddenPreviewRois.has(id));}
document.querySelectorAll('[data-preview-export]').forEach(button=>button.onclick=async()=>{
  button.disabled=true;const kind=button.dataset.previewExport;
  $('native-preview-status').textContent='Preparing download…';
  try{
    const blob=await(await request('/api/dashboard/trace-preview',post({roi_ids:visiblePreviewIds(),format:kind,download:true}))).blob();
    const url=URL.createObjectURL(blob),a=document.createElement('a');a.href=url;a.download='selected_traces.'+kind;document.body.append(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(url),60000);
    $('native-preview-status').textContent='Download prepared. Check your browser’s Downloads. Only visible saved curves are included.';
  }catch(error){$('native-preview-status').textContent=error.message;}finally{button.disabled=false;}
});
