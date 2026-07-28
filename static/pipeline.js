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
  lastTraceRoiId: null
};

const $ = id => document.getElementById(id);
const canvas = $("roi-canvas");
const ctx = canvas.getContext("2d");
const traceCanvas = $("trace-canvas");
const traceCtx = traceCanvas.getContext("2d");
const presentationClasses = new Set(["soma","axon","stim"]);
const displayClasses = new Set(["soma","axon","stim","background"]);
const colors = { soma:"#E41A1C", axon:"#377EB8", stim:"#984EA3", background:"#4D4D4D", unknown:"#756BB1" };
const roiColor = roi => roi?.color || colors[roi?.class_name] || colors.unknown;

function setStatus(text, busy=false) {
  $("status-pill").textContent = text;
  $("status-pill").style.opacity = busy ? ".72" : "1";
}
function showError(message) {
  $("error-box").textContent = message;
  $("error-box").classList.remove("hidden");
  setStatus("Error");
}
function clearError() { $("error-box").classList.add("hidden"); }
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

async function loadFiles() {
  const data = await api("/api/files");
  const folders = new Map();
  for (const file of data.files) {
    const folder = file.relative_folder && file.relative_folder !== "."
      ? file.relative_folder
      : file.folder;
    if (!folders.has(folder)) folders.set(folder, []);
    folders.get(folder).push(file);
  }
  $("file-select").innerHTML = data.files.length
    ? Array.from(folders.entries()).map(([folder, files]) =>
        `<optgroup label="${escapeHtml(folder)}">` +
        files.map(file => {
          const kind = file.is_lsm_stack ? "image stack" : "metadata/helper";
          return `<option value="${escapeHtml(file.path)}">${escapeHtml(file.name)} · ${kind} · ${formatBytes(file.size_bytes)}</option>`;
        }).join("") +
        `</optgroup>`
      ).join("")
    : `<option value="" disabled>No recordings found</option>`;
  $("create-btn").disabled = !data.files.length;
  if (!data.files.length) {
    throw new Error(`No recordings found under ${data.roots.join(", ")}`);
  }
}
async function loadProjects() {
  const data=await api("/api/projects");
  $("project-select").innerHTML=data.projects.map(project=>
    `<option value="${project.id}">${escapeHtml(project.name)} · ${escapeHtml(project.status)} · ${escapeHtml(project.id)}</option>`
  ).join("");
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
  const projectId=$("project-select").value;if(!projectId)return;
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

async function createProject(synthetic=false) {
  clearError(); setStatus(synthetic ? "Generating synthetic movie" : "Importing OIR", true);
  $("create-btn").disabled = true; $("synthetic-btn").disabled = true;
  const sourcePath=$("file-select").value;
  const originalLabel=$("create-btn").textContent;
  const started=Date.now();
  let importTimer=null;
  if(!synthetic){
    const projects=await loadProjects();
    const existing=projects.find(project=>
      project.source_path===sourcePath && ["ready","review"].includes(project.status)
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
      $("project-summary").classList.remove("hidden");
      $("project-summary").textContent="This recording is already importing. Please wait for it to finish before clicking Import again.";
      setStatus("Already importing",true);
      $("create-btn").disabled=false; $("synthetic-btn").disabled=false;
      return;
    }
    $("project-summary").classList.remove("hidden");
    $("project-summary").textContent="Reading the OIR directly from disk. Large recordings can take a minute; keep this page open.";
    importTimer=setInterval(()=>{
      const seconds=Math.floor((Date.now()-started)/1000);
      $("create-btn").textContent=`Importing… ${seconds}s`;
      setStatus(`Importing OIR · ${seconds}s`,true);
    },1000);
  }
  try {
    const payload = synthetic
      ? await api("/api/projects/synthetic", { method:"POST", body:JSON.stringify({seed:7}) })
      : await api("/api/projects", {
          method:"POST",
          body:JSON.stringify({
            source_path:sourcePath,
            name:$("project-name").value || null,
            channel:Number($("channel").value),
            z_index:Number($("z-index").value)
          })
        });
    await loadProject(payload);
    await loadProjects();
  } catch (error) {
    const projects=await loadProjects();
    const recovered=projects.find(project=>
      project.source_path===sourcePath && ["ready","review"].includes(project.status)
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
  state.project = payload.project; state.projectId = payload.project.id;
  state.recording = payload.recording; state.events = payload.events || []; state.rois = payload.rois || [];
  state.selectedId = null; state.undo = []; state.redo = [];
  const learnedThreshold=Number(state.project.parameters?.high_confidence ?? .72);
  $("confidence-filter").value=learnedThreshold;
  $("confidence-value").textContent=learnedThreshold.toFixed(2);
  const detectionComplete=state.project.status==="review" && state.rois.some(roi=>presentationClasses.has(roi.class_name));
  $("analyze-btn").disabled=detectionComplete;
  $("analyze-btn").textContent=detectionComplete?"Detection complete":"Detect structures";
  $("workspace").classList.remove("hidden"); $("export-btn").disabled = false;
  $("repair-cache-btn").classList.add("hidden");
  $("project-summary").classList.remove("hidden");
  $("project-summary").textContent = `${state.project.name} · ${state.recording.frames} frames · ${state.recording.width}×${state.recording.height} · ${state.recording.pixel_size_um.toFixed(4)} µm/pixel · Next: click Detect structures in the Review panel below.`;
  $("viewer-meta").textContent = `${state.recording.frames} frames · ${state.recording.dtype || state.project.metadata.dtype}`;
  $("layout-name").value=`${state.project.name} ROI layout`;
  $("save-layout-btn").disabled=false;
  $("apply-layout-btn").disabled=!state.layouts.length;
  const baselineEnd = state.events.length ? state.events[0].start_s :
    state.recording.timestamps_s[Math.max(1, Math.floor(state.recording.frames * .2))];
  $("baseline-start").value = state.recording.timestamps_s[0].toFixed(3);
  $("baseline-end").value = Number(baselineEnd).toFixed(3);
  $("stimulus-start").value = state.events.length ? Number(state.events[0].start_s).toFixed(3) : "";
  state.image = new Image();
  state.image.onload = () => { resizeCanvas(); resetView(); render(); };
  state.image.src = `/api/projects/${state.projectId}/preview.png?${Date.now()}`;
  updateRoiList(); updateSelectionControls(); loadSavedAnalysis(false); setStatus(state.project.status);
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
    (uncertain || roi.confidence >= threshold)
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
    snapshot(); state.rois.push(roi); selectRoi(roi.id); updateRoiList(); render();
  } catch(error){showError(error.message);}
}
function selectRoi(id) {
  state.selectedId=id; const roi=state.rois.find(r=>r.id===id);
  state.lastTraceRoiId=null;
  $("roi-class").value=roi?.class_name||"soma"; $("roi-label").value=roi?.label||"";
  updateSelectionControls(); updateSaveAnalysisButton(); updateRoiList(); render();
  if (roi) loadTrace();
}
function updateSelectionControls() {
  const enabled=Boolean(state.selectedId);
  for (const id of ["accept-btn","reject-btn","save-roi-btn","delete-btn"]) $(id).disabled=!enabled;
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
    <span class="confidence">${roi.confidence.toFixed(2)}</span>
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
    state.rois[state.rois.findIndex(r=>r.id===roi.id)]=updated; selectRoi(updated.id);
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
    state.rois[state.rois.findIndex(r=>r.id===roi.id)]=updated; updateRoiList();
    await loadSavedAnalysis(false);
  } catch(error){showError(error.message);}
}

async function loadTrace() {
  if(!state.selectedId)return; setStatus("Calculating trace",true);
  state.lastTraceRoiId=null; updateSaveAnalysisButton();
  try {
    const params=new URLSearchParams({baseline_start:$("baseline-start").value,baseline_end:$("baseline-end").value});
    const response=await api(`/api/projects/${state.projectId}/rois/${state.selectedId}/trace?${params}`);
    state.lastTraceRoiId=state.selectedId;
    drawTrace(response.data); setStatus("Review");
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
  if(!finiteY.length){$("trace-stats").textContent="No finite trace values are available for this ROI.";return;}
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
  $("trace-stats").textContent=`F₀ ${Number(data.f0).toFixed(3)} · Area ${data.area_px} px · ΔF ${Number.isFinite(rawAmp)?rawAmp.toFixed(3):"n/a"} · ΔF/F amp ${Number.isFinite(dffAmp)?dffAmp.toFixed(4):"n/a"} · t½ ${Number.isFinite(half)?half.toFixed(3)+" s":"n/a"} · tau ${Number.isFinite(tau)?tau.toFixed(3)+" s":"n/a"}`;
}

async function loadSavedAnalysis(showStatus=true){
  const list=$("saved-analysis-list");
  if(!list)return;
  if(showStatus)setStatus("Loading saved ROIs",true);
  try{
    state.savedAnalysis=await api("/api/saved-analysis");
    $("saved-count").textContent=state.savedAnalysis.count||0;
    $("mean-sem-btn").disabled=!(state.savedAnalysis.count>0);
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
async function exportSavedMeanSem(){
  const button=$("mean-sem-btn"), original=button.textContent;
  try{
    clearError();button.disabled=true;button.textContent="Building...";
    setStatus("Building aggregate workbook",true);
    const result=await api("/api/aggregate/export",{method:"POST",body:"{}"});
    const link=document.createElement("a");
    link.href=`${result.download_url}?download=${Date.now()}`;
    link.download=result.filename||"saved_roi_mean_sem.xlsx";
    document.body.appendChild(link);link.click();link.remove();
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
$("trace-refresh").addEventListener("click",loadTrace);
$("repair-cache-btn").addEventListener("click",repairCachedMovie);
$("event-save").addEventListener("click",async()=>{
  if(!state.projectId)return;
  const start=Number($("stimulus-start").value);
  try{
    const payload=await api(`/api/projects/${state.projectId}/events`,{method:"POST",body:JSON.stringify({events:Number.isFinite(start)?[{label:"Stimulus",start_s:start,end_s:null}]:[]})});
    state.events=payload.events;$("baseline-end").value=Number.isFinite(start)?start.toFixed(3):$("baseline-end").value;render();if(state.selectedId)loadTrace();
  }catch(error){showError(error.message);}
});
$("undo-btn").addEventListener("click",()=>restoreHistory(state.undo,state.redo));
$("redo-btn").addEventListener("click",()=>restoreHistory(state.redo,state.undo));
$("export-btn").addEventListener("click",async()=>{
  const button=$("export-btn"), originalText=button.textContent;
  try{
    clearError();button.disabled=true;button.textContent="Building export...";
    setStatus("Calculating accepted ROI traces",true);
    const result=await api(`/api/projects/${state.projectId}/export`,{method:"POST",body:"{}"});
    const link=document.createElement("a");
    link.href=`${result.download_url}?download=${Date.now()}`;
    link.download=result.filename||"fluorescence_results.zip";
    document.body.appendChild(link);link.click();link.remove();
    setStatus("Export downloaded");
  }catch(error){showError(error.message);}
  finally{button.disabled=false;button.textContent=originalText;}
});
window.addEventListener("resize",()=>{resizeCanvas();render();});
Promise.all([loadFiles(),loadProjects(),loadLayouts(),loadSavedAnalysis(false)]).catch(error=>showError(error.message));
