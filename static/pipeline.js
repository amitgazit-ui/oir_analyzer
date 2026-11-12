const state = {
  projectId: null,
  project: null,
  recording: null,
  events: [],
  rois: [],
  selectedId: null,
  tool: "select",
  image: null,
  view: { scale: 1, x: 0, y: 0 },
  drawing: null,
  dragging: null,
  undo: [],
  redo: [],
  layouts: [],
  savedAnalysis: {projects: [], roi_ids: [], count: 0},
  lastTraceRoiId: null,
  axonProfile: null,
  protocolPreview: null,
  integrity: null
};

const $ = id => document.getElementById(id);
function setText(id,text){
  const element=$(id);
  if(element)element.textContent=text;
}
function setHtml(id,html){
  const element=$(id);
  if(element)element.innerHTML=html;
}
function showElement(id){
  const element=$(id);
  if(element)element.classList.remove("hidden");
}
function hideElement(id){
  const element=$(id);
  if(element)element.classList.add("hidden");
}
const canvas = $("roi-canvas");
const ctx = canvas.getContext("2d");
const traceCanvas = $("trace-canvas");
const traceCtx = traceCanvas.getContext("2d");
const axonRawCanvas = $("axon-raw-canvas");
const axonRawCtx = axonRawCanvas.getContext("2d");
const axonDffCanvas = $("axon-dff-canvas");
const axonDffCtx = axonDffCanvas.getContext("2d");
const presentationClasses = new Set(["soma","axon","stim"]);
const displayClasses = new Set(["soma","axon","stim","background"]);
const colors = { soma:"#E41A1C", axon:"#377EB8", stim:"#984EA3", background:"#4D4D4D", unknown:"#756BB1" };
const roiColor = roi => roi?.color || colors[roi?.class_name] || colors.unknown;

function setStatus(text, busy=false) {
  const pill=$("status-pill");
  if(!pill)return;
  pill.textContent = text;
  pill.style.opacity = busy ? ".72" : "1";
}
function showError(message) {
  setText("error-box",message);
  showElement("error-box");
  setStatus("Error");
}
function clearError() { hideElement("error-box"); }
async function api(url, options={}) {
  const response = await fetch(url, {
    headers: { "Content-Type":"application/json", ...(options.headers || {}) },
    ...options
  });
  const data = response.headers.get("content-type")?.includes("json") ? await response.json() : null;
  if (!response.ok) {
    const error=new Error(data?.error || `Request failed (${response.status})`);
    error.data=data;error.status=response.status;
    throw error;
  }
  return data;
}

const recordingBrowser = { files: [], roots: [], root: null, folder: "" };

async function loadFiles() {
  const data = await api("/api/files");
  recordingBrowser.files = data.files;
  recordingBrowser.roots = data.roots;
  $("browse-recordings").disabled = false;
  $("create-btn").disabled = !$("file-select").value;
  renderRecordingBrowser();
}

function renderRecordingBrowser() {
  const browser = recordingBrowser;
  const list = $("recording-entries");
  list.replaceChildren();
  const crumbs = $("recording-breadcrumbs");
  crumbs.replaceChildren();
  const navigate = (root, folder="") => {
    browser.root=root; browser.folder=folder;
    $("recording-search").value="";
    renderRecordingBrowser();
  };
  const button = (parent, label, action, className="") => {
    const element=document.createElement("button");
    element.type="button"; element.textContent=label; element.className=className;
    element.addEventListener("click",action); parent.append(element);
  };
  const locations = $("recording-locations");
  locations.replaceChildren();
  for (const root of browser.roots) {
    button(locations,"📁 " + root.split("/").pop().trim(),()=>navigate(root),"button secondary");
  }
  button(crumbs,"Locations",()=>navigate(null));
  if (browser.root) {
    button(crumbs,browser.root.split("/").pop().trim(),()=>navigate(browser.root));
    const parts=browser.folder.split("/").filter(Boolean);
    parts.forEach((part,index)=>button(crumbs,part,()=>navigate(browser.root,parts.slice(0,index+1).join("/"))));
  }
  const query=$("recording-search").value.trim().toLowerCase();
  if (!browser.root) {
    for (const root of browser.roots) {
      if (query && !root.toLowerCase().includes(query)) continue;
      button(list,"📁 " + root,()=>navigate(root),"recording-entry");
    }
  } else {
    const prefix=browser.root.replace(/\/$/,"") + "/" + (browser.folder ? browser.folder+"/" : "");
    const files=browser.files.filter(file=>file.path.startsWith(prefix));
    const folders=new Set();
    for (const file of files) {
      const relative=file.path.slice(prefix.length);
      if (query) {
        if (!relative.toLowerCase().includes(query)) continue;
      } else if (relative.includes("/")) {
        folders.add(relative.split("/")[0]); continue;
      }
      if (!query && relative.includes("/")) continue;
      button(list,"▤ " + relative + " · " + formatBytes(file.size_bytes),()=>{
        $("file-select").value=file.path;
        $("selected-recording").textContent=file.name;
        $("selected-recording").title=file.path;
        $("create-btn").disabled=false;
        $("recording-browser").close();
      },"recording-entry");
    }
    // Keep folders above recordings, with alphabetical order in each group.
    for (const folder of [...folders].sort().reverse()) {
      const before=list.firstChild;
      button(list,"📁 " + folder,()=>navigate(browser.root,[browser.folder,folder].filter(Boolean).join("/")),"recording-entry");
      list.insertBefore(list.lastChild,before);
    }
  }
  if (!list.children.length) list.textContent="No matching recordings. Connect your drive and click Refresh if needed.";
}

$("browse-recordings").addEventListener("click",()=>{
  recordingBrowser.root=null;
  recordingBrowser.folder="";
  $("recording-search").value="";
  $("recording-browser").showModal();
  renderRecordingBrowser();
});
$("close-recording-browser").addEventListener("click",()=>$("recording-browser").close());
$("recording-search").addEventListener("input",renderRecordingBrowser);
$("refresh-recordings").addEventListener("click",async()=>{
  const button=$("refresh-recordings"); button.disabled=true;
  try { await loadFiles(); } catch(error) { showError(error.message); }
  finally { button.disabled=false; }
});
async function loadProjects() {
  const data=await api("/api/projects");
  const select=$("project-select");
  if(select){
    select.innerHTML=data.projects.length
      ? data.projects.map(project=>
          `<option value="${project.id}">${escapeHtml(project.name)} · ${escapeHtml(project.status)} · ${escapeHtml(project.id)}</option>`
        ).join("")
      : `<option value="">No existing projects</option>`;
  }
  return data.projects;
}
async function loadLayouts() {
  const data=await api("/api/roi-layouts");
  state.layouts=data.layouts || [];
  $("layout-select").innerHTML=state.layouts.length
    ? state.layouts.map(layout=>`<option value="${layout.id}">${escapeHtml(layout.name)} · ${layout.width}×${layout.height}</option>`).join("")
    : `<option value="">No saved layouts</option>`;
  $("apply-layout-btn").disabled=!state.projectId || !state.layouts.length;
  return state.layouts;
}
async function openExistingProject(){
  const projectId=$("project-select")?.value;
  if(!projectId){setStatus("No existing project");return;}
  clearError();setStatus("Loading project",true);
  try{await loadProject(await api(`/api/projects/${projectId}`));}
  catch(error){showError(error.message);}
}
function formatBytes(value) {
  const units = ["B","KB","MB","GB"]; let index = 0; let size = value;
  while (size >= 1024 && index < units.length-1) { size /= 1024; index++; }
  return `${size.toFixed(index > 1 ? 1 : 0)} ${units[index]}`;
}
function escapeHtml(text) {
  return String(text).replace(/[&<>"']/g, char => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char]));
}
function integritySummary(report){
  if(!report?.suspicious)return "";
  const parts=(report.warnings||[]).map(warning=>{
    const details=warning.details||{};
    if(warning.code==="frame_count_mismatch" || warning.code==="trace_frame_count_mismatch"){
      return `expected frames: ${details.expected_frames}; detected frames: ${details.detected_frames}`;
    }
    if(warning.code==="systematic_pairwise_duplication"){
      return `${details.duplicated_pair_count} duplicated even/odd frame pairs`;
    }
    if(warning.code==="repeated_cycle_sized_block"){
      const block=(details.blocks||[])[0];
      return block ? `cycle-sized block ${block.first_block} repeats block ${block.second_block}` : warning.message;
    }
    if(warning.code==="trace_pairwise_duplication"){
      return "systematic repeated pairs in the extracted trace";
    }
    return warning.message || warning.code;
  });
  return parts.filter(Boolean).join(" · ");
}
function renderIntegrityWarning(){
  const box=$("integrity-warning");
  const report=state.integrity;
  if(!box || !report?.suspicious){
    if(box)box.classList.add("hidden");
    return;
  }
  const status=report.acknowledged ? "Acknowledged" : "Acknowledgement required before axon traces or export";
  box.classList.remove("hidden");
  box.innerHTML=`<strong>Data-integrity warning</strong>
    <p>${escapeHtml(report.message)}</p>
    <p><b>Expected frames:</b> ${escapeHtml(report.expected_frames)} · <b>Detected frames:</b> ${escapeHtml(report.detected_frames)} · <b>Status:</b> ${escapeHtml(status)}</p>
    <p>${escapeHtml(integritySummary(report))}</p>
    ${report.acknowledged ? "" : `<button id="integrity-ack-btn" class="button danger">Acknowledge and continue</button>`}`;
  const button=$("integrity-ack-btn");
  if(button)button.addEventListener("click",acknowledgeIntegrityWarning);
}
async function acknowledgeIntegrityWarning(){
  if(!state.projectId)return;
  const button=$("integrity-ack-btn"), original=button?.textContent;
  try{
    clearError();
    if(button){button.disabled=true;button.textContent="Acknowledging...";}
    state.integrity=await api(`/api/projects/${state.projectId}/integrity-acknowledgement`,{
      method:"POST",
      body:JSON.stringify({protocol:protocolPayload()})
    });
    if(state.protocolPreview)state.protocolPreview.integrity=state.integrity;
    renderIntegrityWarning();
    setStatus("Integrity warning acknowledged");
  }catch(error){showError(error.message);}
  finally{
    if(button){button.disabled=false;button.textContent=original;}
  }
}
async function handleIntegrityRequired(error){
  if(error.data?.code!=="integrity_acknowledgement_required")return false;
  state.integrity=error.data.integrity;
  renderIntegrityWarning();
  showError("Acknowledge the data-integrity warning before running time-dependent analysis or export.");
  return true;
}
function triggerDownload(result, fallbackName){
  const url=new URL(`${result.download_url}?download=${Date.now()}`, window.location.origin);
  const filename=result.filename || fallbackName;
  const link=document.createElement("a");
  link.href=url.toString();
  link.download=filename;
  link.rel="noopener";
  document.body.appendChild(link);
  link.click();
  link.remove();
  showElement("project-summary");
  setHtml("project-summary",`Download ready: <a href="${escapeHtml(url.toString())}" download="${escapeHtml(filename)}">${escapeHtml(filename)}</a>`);
}

async function followImport(projectId){
  showElement("project-summary");
  let failures=0;
  for(;;){
    let project;
    try{
      const data=await api("/api/projects",{signal:AbortSignal.timeout(15000)});
      project=data.projects.find(item=>item.id===projectId);
      failures=0;
    }catch(error){
      failures++;
      if(failures>=3)throw new Error("Lost contact with the app. Reopen it, then click Import to reconnect.");
      setStatus("Reconnecting to import…",true);
      await new Promise(resolve=>setTimeout(resolve,3000));
      continue;
    }
    if(!project)throw new Error("The importing project could not be found.");
    if(["ready","review"].includes(project.status)){
      await loadProject(await api(`/api/projects/${projectId}`));
      await loadProjects();
      $("project-select").value=projectId;
      setStatus("Import completed");
      return;
    }
    if(project.status!=="ingesting")throw new Error(project.error || "Import stopped. Please try importing again.");
    const minutes=Math.max(0,Math.floor((Date.now()-Date.parse(project.created_at))/60000));
    $("project-summary").textContent=`Importing ${project.name} · ${minutes} minutes elapsed. Connected to the ongoing import; the recording will open automatically when ready.`;
    $("create-btn").textContent="Following import…";
    setStatus(`Importing · ${minutes} min elapsed`,true);
    await new Promise(resolve=>setTimeout(resolve,3000));
  }
}

async function createProject(synthetic=false) {
  clearError(); setStatus(synthetic ? "Generating synthetic movie" : "Importing OIR", true);
  $("create-btn").disabled = true; $("synthetic-btn").disabled = true;
  const sourcePath=$("file-select").value;
  const selectedChannel=$("channel").value;
  const matchesImport=project=>{
    if(project.source_path!==sourcePath || selectedChannel==="both")return false;
    let metadata=project.metadata || {};
    try { if(project.metadata_json)metadata=JSON.parse(project.metadata_json); } catch { return false; }
    return Number(metadata.channel??0)===Number(selectedChannel) && Number(metadata.z_index??0)===Number($("z-index").value);
  };
  const originalLabel=$("create-btn").textContent;
  const started=Date.now();
  let importTimer=null;
  try {
    if(!synthetic){
      const projects=await loadProjects();
      const existing=projects.find(project=>
        matchesImport(project) && ["ready","review"].includes(project.status)
      );
      if(existing){
        $("project-select").value=existing.id;
        await openExistingProject();
        setStatus("Loaded existing import");
        $("create-btn").disabled=false; $("synthetic-btn").disabled=false;
        return;
      }
      const importing=projects.find(project=>
        project.source_path===sourcePath && project.status==="ingesting"
      );
      if(importing){
        throw new Error("This recording is already importing. Wait for it to finish, then import the selected channel(s).");
      }
      $("project-summary").classList.remove("hidden");
      $("project-summary").textContent="Reading the OIR directly from disk. Large recordings can take tens of minutes; keep this page open.";
      importTimer=setInterval(()=>{
        const seconds=Math.floor((Date.now()-started)/1000);
        $("create-btn").textContent=`Importing… ${seconds}s`;
        setStatus(`Importing OIR · ${seconds}s`,true);
      },1000);
    }
    const payload = synthetic
      ? await api("/api/projects/synthetic", { method:"POST", body:JSON.stringify({seed:7}) })
      : await api("/api/projects", {
          method:"POST",
          body:JSON.stringify({
            source_path:sourcePath,
            name:$("project-name").value || null,
            channel:selectedChannel==="both" ? "both" : Number(selectedChannel),
            z_index:Number($("z-index").value),
            frame_interval_s:$("import-interval").value ? Number($("import-interval").value) : null,
            timing_source:$("import-timing-source").value
          })
        });
    $("import-interval").value=""; $("import-timing-source").value="";
    await loadProject(payload);
    await loadProjects();
    if(payload.channel_projects){
      $("project-select").value=payload.project.id;
      setStatus(`Imported ${payload.channel_projects.length} channel project(s). Select a channel under Existing project to analyze it.`);
    }
  } catch (error) {
    const projects=await loadProjects().catch(()=>[]);
    const recovered=projects.find(project=>
      matchesImport(project) && ["ready","review"].includes(project.status)
    );
    if(recovered){
      $("project-select").value=recovered.id;
      await openExistingProject();
      setStatus("Import completed");
    }else{
      showError(error.message);
    }
  } finally {
    if(importTimer)clearInterval(importTimer);
    $("create-btn").textContent=originalLabel;
    $("create-btn").disabled = false; $("synthetic-btn").disabled = false;
  }
}

async function loadProject(payload) {
  if (!payload?.recording) {
    if (payload?.project?.status === "ingesting") {
      await followImport(payload.project.id);
      return;
    }
    throw new Error(payload?.project?.error || "This project has no imported recording. Import the recording before opening it.");
  }
  state.project = payload.project; state.projectId = payload.project.id;
  $('experiment-details').classList.remove('hidden');
  $('experiment-name').value=state.project.name;
  $('experiment-notes').value=state.project.metadata.experiment_notes||'';
  $('experiment-details-status').textContent='Saved with this recording. Edit here, then click Save name and notes.';
  state.recording = payload.recording; state.events = payload.events || []; state.rois = payload.rois || [];
  state.selectedId = null; state.undo = []; state.redo = []; state.reviewCandidate=null;
  state.axonProfile = null; state.protocolPreview = null;
  state.integrity = payload.integrity || null;
  const learnedThreshold=Number(state.project.parameters?.high_confidence ?? .72);
  $("confidence-filter").value=learnedThreshold;
  $("confidence-value").textContent=learnedThreshold.toFixed(2);
  const detectionComplete=state.project.status==="review" && state.rois.some(roi=>presentationClasses.has(roi.class_name));
  $("analyze-btn").disabled=detectionComplete;
  $("analyze-btn").textContent=detectionComplete?"Detection complete":"Detect structures";
  $("workspace").classList.remove("hidden"); $("export-btn").disabled = false;
  $("repair-cache-btn").classList.add("hidden");
  $("project-summary").classList.remove("hidden");
  $("project-summary").textContent = `${state.project.name} · ${state.recording.frames} frames · ${state.recording.width}×${state.recording.height} · ${(state.recording.pixel_size_um || 1).toFixed(4)} µm/pixel · Next: click Detect structures in the Review panel below.`;
  $("viewer-meta").textContent = `${state.recording.frames} frames · ${state.recording.dtype || state.project.metadata.dtype}`;
  $("layout-name").value=`${state.project.name} ROI layout`;
  $("save-layout-btn").disabled=false;
  $("apply-layout-btn").disabled=!state.layouts.length;
  const baseline = state.project.metadata.analysis_baseline_s || [];
  $("baseline-start").value = baseline[0] ?? "";
  $("baseline-end").value = baseline[1] ?? "";
  $("stimulus-start").value = state.events.map(e=>[e.start_s,e.duration_ms ?? "",e.response_window_s ?? ""].join(",")).join("\n");
  $("frame-interval").value = state.project.metadata.frame_interval_s ?? "";
  $("timing-source").value = state.project.metadata.timing_source ?? "";
  $("movie-frame").max=state.recording.frames-1;
  state.image = new Image();
  state.image.onload = () => { resizeCanvas(); resetView(); render(); };
  state.image.src = `/api/projects/${state.projectId}/preview.png?${Date.now()}`;
  updateRoiList(); updateSelectionControls(); loadSavedAnalysis(false); setStatus(state.project.status);
  updateAxonProfileControls();
  renderIntegrityWarning();
  refreshProtocolPreview();
  renderAcquisitionReview();
}

async function analyze() {
  if (!state.projectId) return;
  clearError(); setStatus("Registering and detecting", true); $("analyze-btn").disabled = true;
  try {
    const payload = await api(`/api/projects/${state.projectId}/analyze`, {method:"POST", body:"{}"});
    await loadProject(payload);
    setStatus(`Review ${state.rois.length} ROIs`);
  } catch (error) { showError(error.message); }
  finally {
    const complete=state.project?.status==="review" && state.rois.some(roi=>presentationClasses.has(roi.class_name));
    $("analyze-btn").disabled=complete;
    $("analyze-btn").textContent=complete?"Detection complete":"Detect structures";
  }
}

function resizeCanvas() {
  const rect = $("canvas-wrap").getBoundingClientRect();
  const ratio = window.devicePixelRatio || 1;
  canvas.width = Math.round(rect.width * ratio); canvas.height = Math.round(rect.height * ratio);
  canvas.style.width = `${rect.width}px`; canvas.style.height = `${rect.height}px`;
  ctx.setTransform(ratio,0,0,ratio,0,0);
}
function resetView() {
  if (!state.image) return;
  const rect = canvas.getBoundingClientRect();
  state.view.scale = Math.min(rect.width/state.image.width, rect.height/state.image.height);
  state.view.x = (rect.width - state.image.width*state.view.scale)/2;
  state.view.y = (rect.height - state.image.height*state.view.scale)/2;
  render();
}
function screenToImage(x,y) {
  return [(x-state.view.x)/state.view.scale, (y-state.view.y)/state.view.scale];
}
function imageToScreen(point) {
  return [state.view.x + point[0]*state.view.scale, state.view.y + point[1]*state.view.scale];
}

function visibleRois() {
  const threshold = Number($("confidence-filter").value);
  const uncertain = $("show-uncertain").checked;
  return state.rois.filter(roi =>
    displayClasses.has(roi.class_name) &&
    roi.visible &&
    (roi.class_name === "background" || uncertain || roi.confidence >= threshold)
  );
}
function render() {
  const rect = canvas.getBoundingClientRect();
  ctx.clearRect(0,0,rect.width,rect.height);
  if (!state.image) return;
  ctx.save();
  ctx.translate(state.view.x,state.view.y); ctx.scale(state.view.scale,state.view.scale);
  ctx.drawImage(state.image,0,0);
  const rois=visibleRois(), selected=rois.find(roi=>roi.id===state.selectedId);
  for (const roi of rois) {
    if (roi.id !== state.selectedId) {
      drawGeometry(
        roi.geometry,
        roiColor(roi),
        false,
        roi.status,
        selected ? .25 : 1
      );
    }
  }
  if(selected){
    drawGeometry(selected.geometry,roiColor(selected),true,selected.status,1);
    drawSelectedLabel(selected);
  }
  if (state.drawing) drawGeometry(state.drawing.geometry, "#ffffff", true, "drawing");
  drawAxonProfileOverlay();
  ctx.restore();
}
function drawGeometry(g, color, selected=false, status="pending", opacity=1) {
  ctx.save(); ctx.strokeStyle = color; ctx.fillStyle = `${color}2d`;
  ctx.globalAlpha=opacity;
  ctx.lineWidth = (selected ? 5 : 1.5)/state.view.scale;
  if(selected){
    ctx.strokeStyle="#ffffff";ctx.fillStyle=`${color}66`;
    ctx.shadowColor=color;ctx.shadowBlur=14/state.view.scale;
  }
  if (status === "rejected") ctx.globalAlpha = .35;
  if (g.type === "ellipse") {
    ctx.beginPath(); ctx.ellipse(g.center[0],g.center[1],Math.max(1,g.radii[0]),Math.max(1,g.radii[1]),(g.rotation||0)*Math.PI/180,0,Math.PI*2); ctx.fill(); ctx.stroke();
    if (selected) {
      for (const point of [[g.center[0]+g.radii[0],g.center[1]],[g.center[0],g.center[1]+g.radii[1]]]) {
        ctx.beginPath();ctx.arc(point[0],point[1],4/state.view.scale,0,Math.PI*2);ctx.fillStyle=color;ctx.fill();
      }
    }
  } else if (g.type === "polygon" || g.type === "polyline") {
    if (!g.points?.length) { ctx.restore(); return; }
    ctx.beginPath(); ctx.moveTo(...g.points[0]); for (const point of g.points.slice(1)) ctx.lineTo(...point);
    if (g.type === "polygon") { ctx.closePath(); ctx.fill(); }
    if (g.type === "polyline") {
      const physicalWidth=Math.max(2,(g.width_um || .8)/(state.recording?.pixel_size_um || 1));
      ctx.lineWidth=(physicalWidth+(selected?5:0))/state.view.scale;
    }
    ctx.stroke();
    if (selected) for (const point of g.points) { ctx.beginPath(); ctx.arc(point[0],point[1],4/state.view.scale,0,Math.PI*2); ctx.fillStyle=color; ctx.fill(); }
  } else if (g.type === "brush") {
    for (const point of g.points || []) { ctx.beginPath(); ctx.arc(point[0],point[1],g.radius_px||5,0,Math.PI*2); ctx.fill(); }
  }
  ctx.restore();
}
function drawSelectedLabel(roi){
  const center=geometryCenter(roi.geometry), text=`${roi.label} · ${roi.class_name} · ${roi.id}`;
  const fontSize=14/state.view.scale,padding=5/state.view.scale;
  ctx.save();ctx.shadowColor="transparent";ctx.globalAlpha=1;ctx.font=`700 ${fontSize}px system-ui`;
  const width=ctx.measureText(text).width+padding*2,x=center[0]+10/state.view.scale,y=center[1]-10/state.view.scale;
  ctx.fillStyle="rgba(0,0,0,.82)";ctx.fillRect(x,y-fontSize-padding,width,fontSize+padding*2);
  ctx.fillStyle="#ffffff";ctx.fillText(text,x+padding,y);ctx.restore();
}
function drawAxonProfileOverlay(){
  if(!state.axonProfile?.rois?.length)return;
  for(const item of state.axonProfile.rois){
    drawGeometry(item.geometry,item.color || "#f0b429",false,"analysis",.72);
    const center=item.geometry.center;
    if(center){
      ctx.save();
      const text=`${item.axon_label || "Axon"} ${item.roi_number}`;
      ctx.font=`700 ${11/state.view.scale}px system-ui`;
      ctx.textAlign="center";
      ctx.textBaseline="middle";
      ctx.fillStyle="#ffffff";
      ctx.strokeStyle="rgba(0,0,0,.75)";
      ctx.lineWidth=3/state.view.scale;
      ctx.strokeText(text,center[0],center[1]);
      ctx.fillText(text,center[0],center[1]);
      ctx.restore();
    }
  }
}

function geometryCenter(g) {
  if (g.center) return g.center;
  const points = g.points || [[0,0]];
  return [points.reduce((s,p)=>s+p[0],0)/points.length, points.reduce((s,p)=>s+p[1],0)/points.length];
}
function nearestRoi(point) {
  let best=null, bestDistance=Infinity;
  for (const roi of visibleRois()) {
    const center = geometryCenter(roi.geometry);
    const d = Math.hypot(point[0]-center[0], point[1]-center[1]);
    const tolerance = roi.geometry.type === "ellipse" ? Math.max(...roi.geometry.radii)+8 : 18/state.view.scale;
    if (d < tolerance && d < bestDistance) { best=roi; bestDistance=d; }
  }
  return best;
}
function translateGeometry(g, dx, dy) {
  const copy = structuredClone(g);
  if (copy.center) { copy.center[0]+=dx; copy.center[1]+=dy; }
  if (copy.points) copy.points = copy.points.map(([x,y])=>[x+dx,y+dy]);
  return copy;
}
function editHandle(roi, point) {
  if (!roi) return null;
  const tolerance = 10/state.view.scale;
  const geometry = roi.geometry;
  if (["polygon","polyline"].includes(geometry.type)) {
    let best=null, distance=Infinity;
    geometry.points.forEach((vertex,index)=>{
      const candidate=Math.hypot(point[0]-vertex[0],point[1]-vertex[1]);
      if(candidate<tolerance && candidate<distance){best={kind:"vertex",index};distance=candidate;}
    });
    return best;
  }
  if (geometry.type === "ellipse") {
    const handles = [
      [geometry.center[0]+geometry.radii[0],geometry.center[1]],
      [geometry.center[0],geometry.center[1]+geometry.radii[1]]
    ];
    const index=handles.findIndex(handle=>Math.hypot(point[0]-handle[0],point[1]-handle[1])<tolerance);
    return index >= 0 ? {kind:"ellipse-radius",index} : null;
  }
  return null;
}
function snapshot() {
  state.undo.push(structuredClone(state.rois)); if (state.undo.length > 30) state.undo.shift();
  state.redo = []; updateUndoButtons();
}

canvas.addEventListener("pointerdown", event => {
  const rect=canvas.getBoundingClientRect(), screen=[event.clientX-rect.left,event.clientY-rect.top], point=screenToImage(...screen);
  canvas.setPointerCapture(event.pointerId);
  if (state.tool === "pan") { state.dragging={kind:"pan",screen,start:{...state.view}}; return; }
  if (state.tool === "select") {
    const selected=state.rois.find(roi=>roi.id===state.selectedId);
    const handle=editHandle(selected,point);
    const roi=handle ? selected : nearestRoi(point);
    selectRoi(roi?.id || null);
    if (roi) {
      snapshot();
      state.dragging={kind:handle?.kind||"roi",id:roi.id,point,index:handle?.index,geometry:structuredClone(roi.geometry)};
    }
  } else if (state.tool === "ellipse") {
    state.drawing={geometry:{type:"ellipse",center:point,radii:[1,1],rotation:0},start:point};
  } else if (state.tool === "brush") {
    state.drawing={geometry:{type:"brush",points:[point],radius_px:Math.max(3,Math.round(.8/(state.recording?.pixel_size_um||1)))}};
  } else if (["polygon","polyline"].includes(state.tool)) {
    if (!state.drawing) state.drawing={geometry:{type:state.tool,points:[point],...(state.tool==="polyline"?{width_um:.8}:{})}};
    else state.drawing.geometry.points.push(point);
    render();
  }
});
canvas.addEventListener("pointermove", event => {
  const rect=canvas.getBoundingClientRect(), screen=[event.clientX-rect.left,event.clientY-rect.top], point=screenToImage(...screen);
  if (state.dragging?.kind === "pan") {
    state.view.x=state.dragging.start.x+screen[0]-state.dragging.screen[0]; state.view.y=state.dragging.start.y+screen[1]-state.dragging.screen[1]; render();
  } else if (state.dragging?.kind === "roi") {
    const roi=state.rois.find(r=>r.id===state.dragging.id); if (!roi) return;
    roi.geometry=translateGeometry(state.dragging.geometry,point[0]-state.dragging.point[0],point[1]-state.dragging.point[1]); render();
  } else if (state.dragging?.kind === "vertex") {
    const roi=state.rois.find(r=>r.id===state.dragging.id); if (!roi) return;
    roi.geometry.points[state.dragging.index]=point; render();
  } else if (state.dragging?.kind === "ellipse-radius") {
    const roi=state.rois.find(r=>r.id===state.dragging.id); if (!roi) return;
    const center=roi.geometry.center;
    roi.geometry.radii[state.dragging.index]=Math.max(1,Math.abs(point[state.dragging.index]-center[state.dragging.index]));
    render();
  } else if (state.drawing?.geometry.type === "ellipse") {
    state.drawing.geometry.radii=[Math.abs(point[0]-state.drawing.start[0]),Math.abs(point[1]-state.drawing.start[1])]; render();
  } else if (state.drawing?.geometry.type === "brush" && event.buttons) {
    state.drawing.geometry.points.push(point); render();
  }
});
canvas.addEventListener("pointerup", async () => {
  if (["roi","vertex","ellipse-radius"].includes(state.dragging?.kind)) await saveSelected();
  state.dragging=null;
  if (state.drawing && ["ellipse","brush"].includes(state.drawing.geometry.type)) await finishDrawing();
});
canvas.addEventListener("dblclick", async event => {
  if (state.drawing && ["polygon","polyline"].includes(state.drawing.geometry.type)) {
    event.preventDefault(); await finishDrawing();
  }
});
canvas.addEventListener("wheel", event => {
  event.preventDefault(); const rect=canvas.getBoundingClientRect(), sx=event.clientX-rect.left, sy=event.clientY-rect.top;
  const before=screenToImage(sx,sy), factor=event.deltaY<0?1.13:.885;
  state.view.scale=Math.max(.08,Math.min(20,state.view.scale*factor));
  state.view.x=sx-before[0]*state.view.scale; state.view.y=sy-before[1]*state.view.scale; render();
},{passive:false});

async function finishDrawing() {
  const geometry=state.drawing.geometry; state.drawing=null;
  const minimum = geometry.type === "ellipse" ? geometry.radii[0] > 1 && geometry.radii[1] > 1 : (geometry.points?.length || 0) >= 2;
  if (!minimum) { render(); return; }
  try {
    const roi=await api(`/api/projects/${state.projectId}/rois`,{method:"POST",body:JSON.stringify({
      class_name:$("roi-class").value,label:$("roi-label").value||`Manual ${$("roi-class").value}`,geometry,status:"accepted"
    })});
    snapshot();
    if(roi.class_name==='background'&&roi.status==='accepted'){
      for(const other of state.rois)if(other.class_name==='background'&&other.status==='accepted')other.status='pending';
    }
    state.rois.push(roi); selectRoi(roi.id); updateRoiList(); render();renderAcquisitionReview();
  } catch(error){showError(error.message);}
}
function selectRoi(id) {
  state.selectedId=id; const roi=state.rois.find(r=>r.id===id);
  state.lastTraceRoiId=null;
  state.axonProfile=null;
  $("roi-class").value=roi?.class_name||"soma"; $("roi-label").value=roi?.label||"";
  updateSelectionControls(); updateSaveAnalysisButton(); updateAxonProfileControls(); updateRoiList(); render();
  if (roi) loadTrace();
}
function updateSelectionControls() {
  const enabled=Boolean(state.selectedId);
  for (const id of ["accept-btn","reject-btn","save-roi-btn","delete-btn"]) $(id).disabled=!enabled;
}
function acceptedVisibleAxons(){
  return state.rois.filter(roi=>roi.class_name==="axon" && roi.visible && roi.status==="accepted");
}
function updateAxonProfileControls(){
  const axonCount=acceptedVisibleAxons().length;
  const enabled=axonCount>0;
  $("axon-profile-run").disabled=!enabled;
  if(!enabled){
    state.axonProfile=null;
    $("axon-profile-summary").textContent="Accept at least one axon line to generate temporary circular ROI traces.";
    clearAxonProfilePlots();
  }else if(!state.axonProfile){
    $("axon-profile-summary").textContent=`${axonCount} accepted axon line${axonCount===1?"":"s"} ready for temporary circular ROI traces.`;
  }
}

function protocolPayload(){ return null; }

async function refreshProtocolPreview(){
  if(!state.projectId)return;
  try{
    state.protocolPreview=await api(`/api/projects/${state.projectId}/stimulation-protocol-preview`,{
      method:"POST",
      body:JSON.stringify({protocol:protocolPayload()})
    });
    state.integrity=state.protocolPreview.integrity || state.integrity;
    renderIntegrityWarning();
    renderProtocolPreview();
    updateCycleSelect();
  }catch(error){
    $("protocol-preview").textContent=error.message;
  }
}
function frameRange(start,end){
  const oneStart=Number(start)+1, oneEnd=Number(end)+1;
  return oneStart===oneEnd?String(oneStart):`${oneStart}-${oneEnd}`;
}
function stimulationBetween(cycle){
  return `${Number(cycle.stimulation_after_frame)+1} and ${Number(cycle.stimulation_before_frame)+1}`;
}
function renderProtocolPreview(){
  const cycles=state.protocolPreview?.cycles || [];
  $("protocol-preview").innerHTML=cycles.length?`<table>
    <thead><tr><th>Cycle</th><th>Pre frames</th><th>Stim event</th><th>Post/Fit frames</th><th>End</th><th>Status</th></tr></thead>
    <tbody>${cycles.map(c=>`<tr>
      <td>${c.cycle_number}</td>
      <td>${frameRange(c.baseline_start_frame,c.baseline_end_frame)}</td>
      <td>between ${stimulationBetween(c)}</td>
      <td>${frameRange(c.fit_start_frame,c.response_end_frame)}</td>
      <td>${Number(c.cycle_end_frame)+1}</td>
      <td>${c.complete?"ready":"outside recording"}</td>
    </tr>`).join("")}</tbody>
  </table>`:"";
}
function updateCycleSelect(){
  const select=$("axon-cycle-select");
  if(!select)return;
  const cycles=(state.events || []).map((e,i)=>({cycle_number:i+1}));
  const previous=select.value || "1";
  select.innerHTML=cycles.map(c=>`<option value="${c.cycle_number}">Event ${c.cycle_number}</option>`).join("") +
    `<option value="mean">Mean recorded events</option>`;
  select.value=[...select.options].some(option=>option.value===previous)?previous:"1";
}
function selectedRoiIsSaveable(){
  const roi=state.rois.find(r=>r.id===state.selectedId);
  return Boolean(
    roi &&
    roi.id===state.lastTraceRoiId &&
    roi.visible &&
    roi.status==="accepted" &&
    presentationClasses.has(roi.class_name)
  );
}
function updateSaveAnalysisButton(){
  const button=$("save-analysis-btn");
  if(!button)return;
  const selected=state.rois.find(roi=>roi.id===state.selectedId);
  const saved=selected && state.savedAnalysis.roi_ids?.includes(selected.id);
  button.textContent=saved?"Saved for later analysis":"Save for later analysis";
  button.disabled=!selectedRoiIsSaveable() || saved;
}
function updateRoiList() {
  const rois=visibleRois(); $("roi-count").textContent=rois.length;
  $("roi-list").innerHTML=rois.map(roi=>`<div class="roi-item ${roi.id===state.selectedId?"selected":""} ${roi.status}" data-id="${roi.id}">
    <span class="roi-dot" style="background:${roiColor(roi)}"></span>
    <span class="roi-name">${escapeHtml(roi.label)} <small>${escapeHtml(roi.id)}</small></span>
    <span class="confidence">${roi.class_name==="background"&&roi.source==="automatic"?"Review":roi.confidence.toFixed(2)}</span>
    <button class="roi-delete" data-delete-id="${roi.id}" title="Delete ROI" aria-label="Delete ${escapeHtml(roi.label)}">×</button></div>`).join("");
  document.querySelectorAll(".roi-item").forEach(item=>item.addEventListener("click",()=>selectRoi(item.dataset.id)));
  document.querySelectorAll(".roi-delete").forEach(button=>button.addEventListener("click",async event=>{
    event.stopPropagation();await quickDeleteRoi(button.dataset.deleteId);
  }));
  render();
}
async function quickDeleteRoi(id){
  const roi=state.rois.find(item=>item.id===id);if(!roi)return;
  snapshot();
  try{
    const updated=await api(`/api/rois/${id}`,{method:"PATCH",body:JSON.stringify({visible:0})});
    state.rois[state.rois.findIndex(item=>item.id===id)]=updated;
    if(state.selectedId===id)state.selectedId=null;
    updateRoiList();updateSelectionControls();await loadSavedAnalysis(false);
  }catch(error){showError(error.message);}
}
async function patchSelected(changes) {
  const roi=state.rois.find(r=>r.id===state.selectedId); if(!roi)return;
  snapshot();
  try {
    const updated=await api(`/api/rois/${roi.id}`,{method:"PATCH",body:JSON.stringify(changes)});
    state.rois[state.rois.findIndex(r=>r.id===roi.id)]=updated;
    if(updated.class_name==='background'&&updated.status==='accepted'){
      for(const other of state.rois)if(other.id!==updated.id&&other.class_name==='background'&&other.status==='accepted')other.status='pending';
    }
    selectRoi(updated.id);
    updateAxonProfileControls();
    renderAcquisitionReview();
    await loadSavedAnalysis(false);
  } catch(error){showError(error.message);}
}
async function saveSelected() {
  const roi=state.rois.find(r=>r.id===state.selectedId); if(!roi)return;
  try {
    const updated=await api(`/api/rois/${roi.id}`,{method:"PATCH",body:JSON.stringify({
      geometry:roi.geometry,class_name:$("roi-class").value,
      label:$("roi-label").value||roi.label,status:"accepted"
    })});
    state.rois[state.rois.findIndex(r=>r.id===roi.id)]=updated;
    if(updated.class_name==='background'&&updated.status==='accepted'){
      for(const other of state.rois)if(other.id!==updated.id&&other.class_name==='background'&&other.status==='accepted')other.status='pending';
    }
    updateRoiList();
    updateAxonProfileControls();
    renderAcquisitionReview();
    await loadSavedAnalysis(false);
  } catch(error){showError(error.message);}
}

async function loadTrace() {
  if(!state.selectedId)return;
  if(state.rois.find(r=>r.id===state.selectedId)?.class_name==='background'){
    traceCtx.clearRect(0,0,traceCanvas.width,traceCanvas.height);
    $('trace-stats').textContent='Review background placement through movie frames, then Accept. Select a signal ROI to inspect its background-corrected trace.';
    setStatus('Review background');return;
  }
  setStatus("Calculating trace",true);
  state.lastTraceRoiId=null; updateSaveAnalysisButton();
  try {
    const params=new URLSearchParams({baseline_start:$("baseline-start").value,baseline_end:$("baseline-end").value});
    const response=await api(`/api/projects/${state.projectId}/rois/${state.selectedId}/trace?${params}`);
    state.lastTraceRoiId=state.selectedId;
    if(response.data?.integrity?.suspicious){
      state.integrity=response.data.integrity;
      renderIntegrityWarning();
    }
    drawTrace(response.data);
    const baseline=response.data.baseline;
    if(baseline)$("trace-stats").textContent += ` · Baseline [${baseline.start_s_inclusive}, ${baseline.end_s_exclusive}) s: ${baseline.sample_count} samples, frames ${baseline.frame_indices_0[0]}–${baseline.frame_indices_0.at(-1)} (zero-based), actual ${baseline.actual_start_s}–${baseline.actual_end_s} s. ${baseline.warnings.join(" ")} ${response.data.dff_warning || ""}`;
    setStatus("Review");
    updateSaveAnalysisButton();
  } catch(error){
    if(error.data?.code==="cache_corrupt"){
      $("repair-cache-btn").classList.remove("hidden");
    }
    showError(error.message);
    updateSaveAnalysisButton();
  }
}
function drawTrace(data) {
  const rect=traceCanvas.getBoundingClientRect(), ratio=window.devicePixelRatio||1;
  traceCanvas.width=Math.round(rect.width*ratio); traceCanvas.height=Math.round(220*ratio);
  traceCtx.setTransform(ratio,0,0,ratio,0,0); traceCtx.clearRect(0,0,rect.width,220);
  const pad={l:48,r:18,t:18,b:32}, w=rect.width-pad.l-pad.r,h=220-pad.t-pad.b;
  const x=data.time_s, y=data.dff.map(value=>Number.isFinite(value)?value:null);
  const finiteY=y.filter(Number.isFinite);
  if(!finiteY.length){$("trace-stats").textContent=data.dff_warning || "No finite trace values are available for this ROI.";return;}
  const ymin=Math.min(...finiteY), ymax=Math.max(...finiteY), span=Math.max(ymax-ymin,.01);
  traceCtx.strokeStyle="#d8e0df"; traceCtx.lineWidth=1;
  for(let i=0;i<=4;i++){const py=pad.t+h*i/4;traceCtx.beginPath();traceCtx.moveTo(pad.l,py);traceCtx.lineTo(pad.l+w,py);traceCtx.stroke();}
  const selected=state.rois.find(roi=>roi.id===state.selectedId);
  traceCtx.strokeStyle=roiColor(selected);traceCtx.lineWidth=2;traceCtx.beginPath();
  let drawing=false;
  y.forEach((value,index)=>{
    if(!Number.isFinite(value)){drawing=false;return;}
    const px=pad.l+w*(x[index]-x[0])/Math.max(x.at(-1)-x[0],1e-9),py=pad.t+h*(1-(value-ymin)/span);
    drawing?traceCtx.lineTo(px,py):traceCtx.moveTo(px,py);drawing=true;
  });traceCtx.stroke();
  for(const event of state.events){const px=pad.l+w*(event.start_s-x[0])/Math.max(x.at(-1)-x[0],1e-9);traceCtx.strokeStyle="#d68a18";traceCtx.beginPath();traceCtx.moveTo(px,pad.t);traceCtx.lineTo(px,pad.t+h);traceCtx.stroke();}
  traceCtx.fillStyle="#6c7b86";traceCtx.font="11px system-ui";traceCtx.fillText("ΔF/F",6,16);traceCtx.fillText(`${x[0].toFixed(1)} s`,pad.l,214);traceCtx.fillText(`${x.at(-1).toFixed(1)} s`,pad.l+w-32,214);
  const metrics=data.metrics||{};
  const rawAmp=Number(metrics.raw_amplitude), dffAmp=Number(metrics.dff_amplitude), half=Number(metrics.t_half_s), tau=Number(metrics.tau_decay_s);
  const invalid=(data.dff_warning ? ` · ${data.dff_warning}` : "") + (data.potentially_invalid ? " · Kinetics potentially invalid: verify combined movie" : "");
  $("trace-stats").textContent=`F₀ ${Number(data.f0).toFixed(3)} · Area ${data.area_px} px · ΔF ${Number.isFinite(rawAmp)?rawAmp.toFixed(3):"n/a"} · ΔF/F amp ${Number.isFinite(dffAmp)?dffAmp.toFixed(4):"n/a"} · t½ ${Number.isFinite(half)?half.toFixed(3)+" s":"n/a"} · tau ${Number.isFinite(tau)?tau.toFixed(3)+" s":"n/a"}${invalid}`;
}

function clearAxonProfilePlots(){
  for(const [canvas,context,height] of [[axonRawCanvas,axonRawCtx,260],[axonDffCanvas,axonDffCtx,260]]){
    const rect=canvas.getBoundingClientRect(), ratio=window.devicePixelRatio||1;
    canvas.width=Math.round(rect.width*ratio);canvas.height=Math.round(height*ratio);
    context.setTransform(ratio,0,0,ratio,0,0);context.clearRect(0,0,rect.width,height);
  }
}
function axonProfilePayload(){
  return {
    spacing_um:Number($("axon-roi-spacing").value)||5,
    diameter_um:Number($("axon-roi-diameter").value)||1,
    distance_zero:$("axon-distance-zero").value,
    baseline_start_s:$("baseline-start").value === "" ? null : Number($("baseline-start").value),
    baseline_end_s:$("baseline-end").value === "" ? null : Number($("baseline-end").value),
    protocol:protocolPayload()
  };
}
async function runAxonProfile(){
  if(!acceptedVisibleAxons().length)return;
  const button=$("axon-profile-run"), original=button.textContent;
  try{
    clearError();button.disabled=true;button.textContent="Running...";
    setStatus("Calculating axon traces",true);
    const payload=axonProfilePayload();
    state.axonProfile=await api(`/api/projects/${state.projectId}/axon-profile`,{method:"POST",body:JSON.stringify(payload)});
    state.integrity=state.axonProfile.integrity || state.integrity;
    renderIntegrityWarning();
    drawAxonProfile(state.axonProfile);
    render();
    const spacing=Number(state.axonProfile.parameters.spacing_um);
    const diameter=Number(state.axonProfile.parameters.diameter_um);
    const axonCount=state.axonProfile.axons?.length || acceptedVisibleAxons().length;
    $("axon-profile-summary").textContent=`${state.axonProfile.rois.length} temporary circular ROIs across ${axonCount} axon line${axonCount===1?"":"s"} · spacing ${Number.isFinite(spacing)?spacing.toFixed(2):"n/a"} µm · diameter ${Number.isFinite(diameter)?diameter.toFixed(2):"n/a"} µm.`;
    setStatus("Axon traces ready");
  }catch(error){
    if(!(await handleIntegrityRequired(error)))showError(error.message);
  }
  finally{button.textContent=original;updateAxonProfileControls();}
}
function drawAxonProfile(profile){
  drawAxonTracePlot(axonRawCanvas,axonRawCtx,profile,"raw","Raw fluorescence over time","Raw fluorescence",260);
  drawAxonTracePlot(axonDffCanvas,axonDffCtx,profile,"dff","ΔF/F over time","ΔF/F",260);
}
function drawAxonTracePlot(canvas,context,profile,key,title,yLabel,height){
  const rect=canvas.getBoundingClientRect(), ratio=window.devicePixelRatio||1;
  canvas.width=Math.round(rect.width*ratio);canvas.height=Math.round(height*ratio);
  context.setTransform(ratio,0,0,ratio,0,0);context.clearRect(0,0,rect.width,height);
  const rois=profile.rois || [];
  const traces=rois.map(item=>({
    item,
    x:(item.trace?.time_s || []).map(Number),
    y:(item.trace?.[key] || []).map(value=>Number.isFinite(Number(value))?Number(value):null)
  }));
  const xs=traces.flatMap(trace=>trace.x).filter(Number.isFinite);
  const ys=traces.flatMap(trace=>trace.y).filter(Number.isFinite);
  const legendColumns=Math.max(1,Math.min(3,Math.ceil(rois.length/4)));
  const legendRows=Math.ceil(rois.length/legendColumns);
  const legendHeight=rois.length ? 24+legendRows*14 : 18;
  const pad={l:52,r:18,t:22,b:Math.max(54,legendHeight)}, w=rect.width-pad.l-pad.r,h=height-pad.t-pad.b;
  context.strokeStyle="#d8e0df";context.lineWidth=1;
  for(let i=0;i<=4;i++){const py=pad.t+h*i/4;context.beginPath();context.moveTo(pad.l,py);context.lineTo(pad.l+w,py);context.stroke();}
  context.fillStyle="#6c7b86";context.font="11px system-ui";context.fillText(title,pad.l,pad.t-7);context.fillText("Time (s)",pad.l,height-8);
  context.save();context.translate(12,pad.t+h/2);context.rotate(-Math.PI/2);context.fillText(yLabel,0,0);context.restore();
  if(!xs.length || !ys.length)return;
  const xmin=Math.min(...xs),xmax=Math.max(...xs),ymin=Math.min(...ys),ymax=Math.max(...ys);
  const xspan=Math.max(xmax-xmin,1e-9),yspan=Math.max(ymax-ymin,.01);
  for(const trace of traces){
    context.strokeStyle=trace.item.color || "#087f76";context.lineWidth=1.8;context.beginPath();
    let drawing=false;
    trace.y.forEach((value,index)=>{
      if(!Number.isFinite(value)){drawing=false;return;}
      const px=pad.l+w*(trace.x[index]-xmin)/xspan,py=pad.t+h*(1-(value-ymin)/yspan);
      drawing?context.lineTo(px,py):context.moveTo(px,py);drawing=true;
    });
    context.stroke();
  }
  for(const event of state.events){
    const px=pad.l+w*(Number(event.start_s)-xmin)/xspan;
    context.strokeStyle="#d68a18";context.lineWidth=1;context.setLineDash([4,3]);
    context.beginPath();context.moveTo(px,pad.t);context.lineTo(px,pad.t+h);context.stroke();context.setLineDash([]);
  }
  const labels=rois.map(item=>`${item.axon_label || "Axon"} ROI ${item.roi_number}, ${Number(item.distance_um).toFixed(0)} µm`);
  context.font="10px system-ui";
  labels.forEach((label,index)=>{
    const column=index%legendColumns;
    const row=Math.floor(index/legendColumns);
    const x=pad.l+column*Math.max(110,w/legendColumns), y=height-pad.b+24+row*14;
    context.fillStyle=rois[index].color || "#087f76";context.fillRect(x,y-8,9,9);
    context.fillStyle="#56636d";context.fillText(label,x+13,y);
  });
}

async function loadSavedAnalysis(showStatus=true){
  const list=$("saved-analysis-list");
  if(!list)return;
  if(showStatus)setStatus("Loading saved ROIs",true);
  try{
    state.savedAnalysis=await api("/api/saved-analysis");
    setText("saved-count",state.savedAnalysis.count||0);
    $("mean-sem-btn").disabled=!(state.savedAnalysis.count>0);
    if($("clear-analysis-btn"))$("clear-analysis-btn").disabled=!(state.savedAnalysis.count>0);
    list.innerHTML=(state.savedAnalysis.projects||[]).map(project=>{
      const rois=project.rois.map(roi=>`<div class="saved-row">
        <span class="roi-dot" style="background:${escapeHtml(roi.color||roiColor(roi))}"></span>
        <span>${escapeHtml(roi.label)} <small>${escapeHtml(roi.class_name)} · ${escapeHtml(roi.id)}</small></span>
        <button class="saved-remove" data-remove-saved="${escapeHtml(roi.id)}" title="Remove saved ROI" aria-label="Remove ${escapeHtml(roi.label)}">×</button>
      </div>`).join("");
      return `<section class="saved-project">
        <strong>${escapeHtml(project.project.name)}</strong>
        <small>${escapeHtml(project.project.source_name)}</small>
        ${rois}
      </section>`;
    }).join("") || "<em>No saved ROIs yet</em>";
    document.querySelectorAll("[data-remove-saved]").forEach(button=>button.addEventListener("click",()=>removeSavedAnalysisRoi(button.dataset.removeSaved)));
    updateSaveAnalysisButton();
    if(showStatus)setStatus("Review");
  }catch(error){showError(error.message);}
}
async function saveCurrentRoiForAnalysis(){
  if(!state.selectedId)return;
  const button=$("save-analysis-btn"), original=button.textContent;
  try{
    clearError();button.disabled=true;button.textContent="Saving...";
    state.savedAnalysis=await api("/api/saved-analysis",{method:"POST",body:JSON.stringify({roi_id:state.selectedId})});
    await loadSavedAnalysis(false);
    setStatus("Saved ROI for later analysis");
  }catch(error){showError(error.message);}
  finally{button.textContent=original;updateSaveAnalysisButton();}
}
async function removeSavedAnalysisRoi(roiId){
  try{
    clearError();
    state.savedAnalysis=await api(`/api/saved-analysis/${roiId}`,{method:"DELETE"});
    await loadSavedAnalysis(false);
    setStatus("Removed saved ROI");
  }catch(error){showError(error.message);}
}
async function clearSavedAnalysis(){
  const button=$("clear-analysis-btn"), original=button.textContent;
  try{
    clearError();button.disabled=true;button.textContent="Clearing...";
    state.savedAnalysis=await api("/api/saved-analysis",{method:"DELETE"});
    await loadSavedAnalysis(false);
    setStatus("Cleared saved analysis");
  }catch(error){showError(error.message);}
  finally{button.textContent=original;button.disabled=!(state.savedAnalysis?.count>0);}
}
async function exportSavedMeanSem(){
  const button=$("mean-sem-btn"), original=button.textContent;
  try{
    clearError();button.disabled=true;button.textContent="Building...";
    setStatus("Building aggregate workbook",true);
    const result=await api("/api/aggregate/export",{
      method:"POST",
      body:JSON.stringify({
        protocol:protocolPayload(),
        axon_profile:axonProfilePayload()
      })
    });
    triggerDownload(result,"saved_roi_mean_sem.xlsx");
    setStatus("Aggregate downloaded");
  }catch(error){showError(error.message);}
  finally{button.textContent=original;await loadSavedAnalysis(false);}
}

function updateUndoButtons(){ $("undo-btn").disabled=!state.undo.length; $("redo-btn").disabled=!state.redo.length; }
async function repairCachedMovie(){
  if(!state.projectId)return;
  const button=$("repair-cache-btn"), original=button.textContent;
  const selectedId=state.selectedId;
  const started=Date.now();
  const timer=setInterval(()=>{
    const seconds=Math.floor((Date.now()-started)/1000);
    button.textContent=`Repairing... ${seconds}s`;
    setStatus(`Repairing cached movie · ${seconds}s`,true);
  },1000);
  try{
    clearError();button.disabled=true;button.textContent="Repairing...";
    setStatus("Re-reading the original recording",true);
    const payload=await api(`/api/projects/${state.projectId}/repair-cache`,{
      method:"POST",body:"{}"
    });
    await loadProject(payload);
    button.classList.add("hidden");
    if(selectedId && state.rois.some(roi=>roi.id===selectedId))selectRoi(selectedId);
    setStatus("Cached movie repaired");
  }catch(error){showError(error.message);}
  finally{
    clearInterval(timer);button.disabled=false;button.textContent=original;
  }
}
async function saveCurrentLayout(){
  if(!state.projectId)return;
  const button=$("save-layout-btn"), original=button.textContent;
  try{
    clearError();button.disabled=true;button.textContent="Saving...";
    const layout=await api(`/api/projects/${state.projectId}/roi-layouts`,{
      method:"POST",
      body:JSON.stringify({name:$("layout-name").value || null})
    });
    await loadLayouts();
    $("layout-select").value=layout.id;
    setStatus(`Saved ROI layout: ${layout.name}`);
  }catch(error){showError(error.message);}
  finally{button.disabled=false;button.textContent=original;}
}
async function applyCurrentLayout(){
  if(!state.projectId || !$("layout-select").value)return;
  const button=$("apply-layout-btn"), original=button.textContent;
  try{
    clearError();button.disabled=true;button.textContent="Applying...";
    const payload=await api(`/api/projects/${state.projectId}/apply-roi-layout`,{
      method:"POST",
      body:JSON.stringify({layout_id:$("layout-select").value})
    });
    await loadProject(payload);
    setStatus("ROI layout applied");
  }catch(error){showError(error.message);}
  finally{button.disabled=false;button.textContent=original;}
}
async function restoreHistory(from,to){
  if(!from.length)return;
  const current=structuredClone(state.rois), target=from.pop();
  to.push(current);
  setStatus("Saving history",true);
  try{
    const currentById=new Map(current.map(roi=>[roi.id,roi]));
    const targetById=new Map(target.map(roi=>[roi.id,roi]));
    const requests=[];
    for(const roi of target){
      const existing=currentById.get(roi.id);
      if(!existing || JSON.stringify(existing)!==JSON.stringify(roi)){
        requests.push(api(`/api/rois/${roi.id}`,{method:"PATCH",body:JSON.stringify({
          geometry:roi.geometry,class_name:roi.class_name,label:roi.label,
          status:roi.status,visible:roi.visible
        })}));
      }
    }
    for(const roi of current){
      if(!targetById.has(roi.id)){
        requests.push(api(`/api/rois/${roi.id}`,{method:"PATCH",body:JSON.stringify({visible:0})}));
      }
    }
    await Promise.all(requests);
    state.rois=target;
    if(!state.rois.some(roi=>roi.id===state.selectedId))state.selectedId=null;
    updateUndoButtons();updateRoiList();updateSelectionControls();await loadSavedAnalysis(false);setStatus("Review");
    if(state.selectedId)loadTrace();
  }catch(error){
    from.push(target);to.pop();showError(error.message);
  }
}

document.querySelectorAll(".tool").forEach(button=>button.addEventListener("click",()=>{
  document.querySelectorAll(".tool").forEach(item=>item.classList.remove("active"));button.classList.add("active");state.tool=button.dataset.tool;state.drawing=null;render();
}));
$("create-btn").addEventListener("click",()=>createProject(false));
$("synthetic-btn").addEventListener("click",()=>createProject(true));
$("load-project-btn").addEventListener("click",openExistingProject);
$("analyze-btn").addEventListener("click",analyze);
$("reset-view-btn").addEventListener("click",resetView);
$("confidence-filter").addEventListener("input",()=>{$("confidence-value").textContent=Number($("confidence-filter").value).toFixed(2);updateRoiList();});
$("show-uncertain").addEventListener("change",updateRoiList);
$("accept-btn").addEventListener("click",()=>patchSelected({status:"accepted"}));
$("reject-btn").addEventListener("click",()=>patchSelected({status:"rejected"}));
$("delete-btn").addEventListener("click",()=>patchSelected({visible:0}));
$("save-roi-btn").addEventListener("click",saveSelected);
$("save-layout-btn").addEventListener("click",saveCurrentLayout);
$("apply-layout-btn").addEventListener("click",applyCurrentLayout);
$("save-analysis-btn").addEventListener("click",saveCurrentRoiForAnalysis);
$("mean-sem-btn").addEventListener("click",exportSavedMeanSem);
$("clear-analysis-btn")?.addEventListener("click",clearSavedAnalysis);
$("trace-refresh").addEventListener("click",loadTrace);
$("repair-cache-btn").addEventListener("click",repairCachedMovie);
$("axon-profile-run").addEventListener("click",runAxonProfile);
$("axon-cycle-select")?.addEventListener("change",()=>{if(state.axonProfile)drawAxonProfile(state.axonProfile);});
["protocol-cycles","protocol-pre","protocol-stim","protocol-post","protocol-offset","protocol-exclude-stim"].forEach(id=>{
  $(id)?.addEventListener("change",()=>{
    state.axonProfile=null;
    refreshProtocolPreview();
    clearAxonProfilePlots();
  });
});
["axon-roi-spacing","axon-roi-diameter","axon-distance-zero"].forEach(id=>{
  $(id)?.addEventListener("change",()=>{state.axonProfile=null;clearAxonProfilePlots();render();});
});
$("event-save").addEventListener("click",async()=>{
  if(!state.projectId)return;
  try{
    const text = $("stimulus-start").value.trim();
    const events = text ? text.split(/\n/).filter(line=>line.trim()).map(line=>{
      const fields=line.split(",").map(s=>s.trim());
      if(!fields[0] || fields.length>3)throw new Error("Enter start_s, duration_ms, response_window_s per line.");
      const start=Number(fields[0]);
      const previous=state.events.find(e=>e.start_s===start)||(state.reviewCandidate?.start_s===start?state.reviewCandidate:null);
      const event={...(previous||{}),label:previous?.label||"Stimulus",start_s:start,duration_ms:fields[1]?Number(fields[1]):null,response_window_s:fields[2]?Number(fields[2]):null,source:previous?.source||"user entry"};
      delete event.end_s;
      return event;
    }) : [];
    const payload=await api(`/api/projects/${state.projectId}/events`,{method:"POST",body:JSON.stringify({events})});
    state.events=payload.events;state.axonProfile=null;renderAcquisitionReview();render();if(state.selectedId)loadTrace();
  }catch(error){showError(error.message);}
});
$("timing-save").addEventListener("click",async()=>{
  if(!state.projectId)return;
  try{
    clearError();
    setStatus("Saving imaging timing",true);
    const payload=await api(`/api/projects/${state.projectId}/timing`,{method:"POST",body:JSON.stringify({frame_interval_s:Number($("frame-interval").value),source:$("timing-source").value})});
    state.recording=payload.recording;state.project=payload.project;state.events=payload.events;state.axonProfile=null;
    renderAcquisitionReview();
    setStatus(`Imaging timing saved: ${payload.project.metadata.frame_interval_s} s/frame`);
    if(state.selectedId)loadTrace();
  }catch(error){showError(error.message);}
});

$("undo-btn").addEventListener("click",()=>restoreHistory(state.undo,state.redo));
$("redo-btn").addEventListener("click",()=>restoreHistory(state.redo,state.undo));
$("export-btn").addEventListener("click",async()=>{
  const button=$("export-btn"), originalText=button.textContent;
  const started=Date.now();
  const progressTimer=setInterval(()=>{
    button.textContent=`Building export... ${Math.floor((Date.now()-started)/1000)} s`;
  },1000);
  try{
    clearError();button.disabled=true;button.textContent="Building export...";
    setStatus("Calculating accepted ROI traces",true);
    const result=await api(`/api/projects/${state.projectId}/export`,{
      method:"POST",
      body:JSON.stringify({
        baseline_start_s:$("baseline-start").value,
        baseline_end_s:$("baseline-end").value,
        protocol:protocolPayload(),
        axon_profile:acceptedVisibleAxons().length ? axonProfilePayload() : null
      })
    });
    triggerDownload(result,"fluorescence_results.zip");
    setStatus("Export ready");
  }catch(error){
    if(!(await handleIntegrityRequired(error)))showError(error.message);
  }
  finally{clearInterval(progressTimer);button.disabled=false;button.textContent=originalText;}
});
window.addEventListener("resize",()=>{resizeCanvas();render();});
Promise.all([loadFiles(),loadProjects(),loadLayouts(),loadSavedAnalysis(false)]).then(async()=>{
  const project=new URLSearchParams(location.search).get('project');
  if(project)await loadProject(await api(`/api/projects/${encodeURIComponent(project)}`));
}).catch(error=>showError(error.message));

$("movie-frame").addEventListener("input",()=>{
  if(!state.projectId)return;
  const index=Number($("movie-frame").value);
  $("movie-frame-label").textContent=`${index} · ${state.recording.timestamps_s[index]} s`;
  $("viewer-title").textContent="Registered movie frame with ROI overlays";
  state.image.onload=()=>render();
  state.image.src=`/api/projects/${state.projectId}/frames/${index}.png`;
});

function renderAcquisitionReview(){
  if(!state.recording)return;
  const time=state.recording.timestamps_s||[], intervals=time.slice(1).map((t,i)=>t-time[i]).sort((a,b)=>a-b);
  const median=intervals.length?(intervals[Math.floor((intervals.length-1)/2)]+intervals[Math.floor(intervals.length/2)])/2:null;
  const fmt=n=>Number.isFinite(n)?Number(n.toPrecision(5)):'unknown';
  const irregular=intervals.length&&intervals[intervals.length-1]-intervals[0]>median*.01;
  const metadata=state.project.metadata||{}, schedule=metadata.unverified_stimulation_schedule;
  $('acquisition-review').innerHTML=`<strong>Acquisition timing</strong><p>${state.recording.frames} frames · ${fmt(median)} s/frame · ${fmt(median?1/median:null)} frames/s · observed duration ${fmt(time.length?time[time.length-1]-time[0]:null)} s · channel ${Number(state.recording.channel??0)+1}</p>
    <p>Source: ${escapeHtml(metadata.timing_source||'Unverified, enter an interval and source below')}${irregular?' · Irregular sampling: '+fmt(intervals[0])+' to '+fmt(intervals[intervals.length-1])+' s/frame':''}</p>
    <strong>Reviewed stimulation events (${state.events.length})</strong>
    ${state.events.length?`<table><thead><tr><th>Event</th><th>Start (s)</th><th>Frame (1-based / index 0)</th><th>Duration (ms)</th><th>Source</th></tr></thead><tbody>${state.events.map((e,i)=>{
      const index=time.findIndex(t=>t>=e.start_s);
      return `<tr><td>${i+1}: ${escapeHtml(e.label||'Stimulus')}</td><td>${fmt(e.start_s)}</td><td>${index>=0?(index+1)+' / '+index:'After last frame'}</td><td>${escapeHtml(String(e.duration_ms??'Unknown'))}</td><td>${escapeHtml(e.source||'Legacy entry, verify')}</td></tr>`;
    }).join('')}</tbody></table>`:'<p>No reviewed events. Use the event editor below; no stimulation time will be inferred from the fluorescence response.</p>'}
    ${schedule?`<details><summary>Microscope stimulation configuration needs review</summary><p>Saved start frame: ${escapeHtml(String(schedule.start_frame))}; saved stimulation frame count: ${escapeHtml(String(schedule.frame_count))}. This configuration does not establish an external puff time or the number of repeated activations.</p><label>Frame numbering in metadata <select id="metadata-frame-base"><option value="">Choose after checking acquisition</option><option value="0">Zero-based</option><option value="1">One-based</option></select></label><button id="copy-metadata-event" class="button secondary">Copy candidate to event editor</button><p>Review the time, add duration and response window if known, then Save events to confirm.</p></details>`:''}
    <p>Background: ${state.rois.filter(r=>r.class_name==='background'&&r.status==='accepted'&&r.visible).length} approved. Review suggested regions in movie frames and approve exactly one.</p>`;
  $('copy-metadata-event')?.addEventListener('click',()=>{
    const base=$('metadata-frame-base').value;
    if(base===''){showError('Choose the metadata frame numbering first.');return;}
    const index=Number(schedule.start_frame)-Number(base);
    if(!Number.isInteger(index)||index<0||index>=time.length){showError('Metadata candidate is outside this recording.');return;}
    state.reviewCandidate={start_s:time[index],source:'User-confirmed microscope configuration',input_frame_number:Number(schedule.start_frame),input_frame_indexing:base==='0'?'zero-based':'one-based'};
    $('stimulus-start').value=[...new Set([...$('stimulus-start').value.split('\n').filter(s=>s.trim()),String(time[index])])].join('\n');
    $('stimulus-start').focus();setStatus('Candidate copied. Check the event time, then Save events to confirm.');
  });
}
$('suggest-background-btn').addEventListener('click',async()=>{
  if(!state.projectId)return;
  const button=$('suggest-background-btn');button.disabled=true;
  try{
    const payload=await api(`/api/projects/${state.projectId}/background-suggestions`,{method:'POST',body:'{}'});
    state.rois=payload.rois;updateRoiList();renderAcquisitionReview();
    const candidates=state.rois.filter(r=>r.class_name==='background'&&r.status!=='rejected'&&r.visible);
    if(candidates.length){selectRoi(candidates[0].id);setStatus('Review background placement through movie frames. Accept exactly one candidate.');}
    else setStatus('No clear background region found. Draw a background ROI manually.');
  }catch(error){showError(error.message);}finally{button.disabled=false;}
});

for(const id of ['experiment-name','experiment-notes'])$(id).addEventListener('input',()=>{
  $('experiment-details-status').textContent='Unsaved changes. Click Save name and notes.';
});
$('save-experiment-details').onclick=async()=>{
  if(!state.projectId)return;
  const button=$('save-experiment-details');button.disabled=true;
  const projectId=state.projectId;
  try{
    const payload=await api(`/api/projects/${projectId}/details`,{method:'POST',body:JSON.stringify({name:$('experiment-name').value,notes:$('experiment-notes').value})});
    if(state.projectId===projectId){state.project=payload.project;$('experiment-name').value=payload.project.name;$('experiment-details-status').textContent='Name and notes saved. They will appear when you reopen this recording.';}
    await loadProjects();
  }catch(error){$('experiment-details-status').textContent=`Could not save: ${error.message}`;}finally{button.disabled=false;}
};
