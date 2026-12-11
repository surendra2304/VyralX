import json
import logging
import shutil
from pathlib import Path
from datetime import datetime, timezone
from uuid import uuid4

from fastapi import Depends, FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.config import get_settings
from app.database import Base, engine, get_db
from app.media_store import (
    DOWNLOAD,
    bootstrap_media_schema,
    media_warehouse_status,
    record_media_file,
)
from app.migrations import run_additive_migrations
from app.models import AgentTask, Asset, ContentPack, PublishJob, RenderJob, Source, VideoMetric, VideoProject, utcnow
from app.schemas import (
    AgentTaskCancelRequest,
    AgentTaskRequest,
    ContentGenerationRequest,
    DiscoveryRequest,
    DistributionPackageRequest,
    PexelsImportRequest,
    PexelsSearchRequest,
    PublishApprovalRequest,
    PublishRequest,
    PublishResolutionRequest,
    RenderRequest,
    RepeatUseReviewRequest,
    SourceCreate,
    StrategyEvaluationRequest,
    ThumbnailRequest,
    UniverseTaskEnvelope,
    VideoProjectCreateRequest,
    VideoProjectRetryRequest,
    ViralHooksRequest,
)
from app.security import require_api_key
from app.services.probe import probe_media
from app.services.discovery import discover_youtube_videos
from app.services.trends import rank_candidates
from app.services.content import generate_content_pack
from app.services.thumbnail import extract_thumbnail
from app.services.youtube_analytics import fetch_video_metrics
from app.services.peers import configured_peers, peer_health
from app.services.project_pipeline import sync_project_memory
from app.services.youtube import clear_upload_session_checkpoint, clear_upload_success_checkpoint
from app.services.pexels import import_video_file, search_videos
from app.services.rights import append_stock_attribution, find_repeat_use_blockers, is_project_scene_publishable, source_is_publishable, verified_render_sources
from app.services.viral_predictor import router as viral_predictor_router
from app.services.channel_growth_strategy import router as channel_growth_strategy_router
from app.services.full_pipeline_engine import router as full_pipeline_router
from app.services.visual_content_synthesis import router as synthesis_router
from app.services.personalized_recommendation import router as recommendation_router
from app.services.multilingual_content_translator import router as translator_router
from app.services.video_analytics_dashboard import router as analytics_router
from app.services.content_calendar_manager import router as calendar_router
from app.services.creator_monetization_engine import router as monetization_router
from app.services.audience_growth_predictor import router as growth_router
from app.services.creator_collaboration_manager import router as collab_router
from app.services.diagram_service import router as diagram_router

settings = get_settings()
settings.prepare_directories()
Base.metadata.create_all(bind=engine)
run_additive_migrations(engine)
bootstrap_media_schema()
logging.basicConfig(level=settings.log_level)
log = logging.getLogger("vyralx")

app = FastAPI(title="VyralX", version="0.2.0",
              description="Video discovery, editing, and YouTube publishing agent")


def _queue_worker_should_start(cfg) -> bool:
    """Decide whether this process consumes VyralX's durable queues.

    TASK-VYR-002: the task APIs (POST /api/v1/tasks, POST /v1/task/execute)
    persist AgentTask/VideoProject/RenderJob/PublishJob rows for
    app.worker to execute, but no deployed unit runs app.worker — the only
    consumer was the viral autopilot script's drain phase (every ~5h, and
    only after it produced a video), so API-submitted tasks sat "queued"
    indefinitely. The always-on app process is the one place the consumer
    can live without new units. Auto mode (queue_worker_enabled=None)
    starts it only in production, so test/dev imports never spawn it;
    QUEUE_WORKER_ENABLED forces the decision either way.
    """
    if cfg.queue_worker_enabled is not None:
        return bool(cfg.queue_worker_enabled)
    return cfg.app_env.lower() in ("production", "prod")


_queue_worker_started = False


@app.on_event("startup")
def _start_queue_worker() -> None:
    global _queue_worker_started
    if _queue_worker_started or not _queue_worker_should_start(settings):
        return
    _queue_worker_started = True
    import threading
    import time

    def _loop() -> None:
        try:
            from app.worker import run_once
        except Exception:
            log.exception("Queue worker could not import app.worker; tasks will not be consumed by this process")
            return
        while True:
            try:
                worked = run_once()
            except Exception:
                log.exception("Queue worker iteration failed; continuing")
                worked = False
            if not worked:
                time.sleep(max(0.5, settings.worker_poll_seconds))

    threading.Thread(target=_loop, name="vyralx-queue-worker", daemon=True).start()
    log.info("In-process queue worker started (durable task queues will be consumed)")


@app.get("/health")
def health():
    # TASK-OBS-003: label this for what it is — process liveness, the fleet
    # convention every other agent's /health already follows. Dependency
    # truth lives in /ready (database, ffmpeg, worker, media warehouse).
    return {
        "status": "ok",
        "service": "vyralx",
        "version": app.version,
        "evidence_class": "process_liveness",
        "observed_at": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/ready")
def ready():
    database_ok = False
    try:
        with engine.connect() as connection:
            connection.execute(select(1))
        database_ok = True
    except Exception:
        log.exception("Readiness database check failed")
    ffmpeg_ok = shutil.which(settings.ffmpeg_bin) is not None
    worker_ok = not settings.worker_required
    worker_status = "not_required"
    if settings.worker_required:
        heartbeat_path = settings.data_dir / "worker-heartbeat.json"
        try:
            heartbeat = json.loads(heartbeat_path.read_text(encoding="utf-8"))
            updated = datetime.fromisoformat(heartbeat["updated_at"])
            if updated.tzinfo is None:
                updated = updated.replace(tzinfo=timezone.utc)
            age = max(0.0, (datetime.now(timezone.utc) - updated.astimezone(timezone.utc)).total_seconds())
            worker_ok = age <= settings.worker_heartbeat_timeout_seconds and heartbeat.get("state") != "stopped"
            worker_status = "healthy" if worker_ok else "stale"
        except (OSError, ValueError, KeyError, TypeError):
            worker_status = "missing"
    media_receipt = media_warehouse_status()
    media_ok = (
        not media_receipt["configured"]
        or (media_receipt["connected"] and bool(media_receipt["tables_found"]))
    )
    ready_state = database_ok and ffmpeg_ok and worker_ok and media_ok
    response = {
        "status": "ready" if ready_state else "degraded",
        "database": "connected" if database_ok else "unavailable",
        "database_backend": getattr(settings, "database_backend", "unconfigured"),
        "media_database": media_receipt,
        "ffmpeg": ffmpeg_ok,
        "worker": worker_status,
    }
    return JSONResponse(content=response, status_code=200 if ready_state else 503)


@app.get("/", response_class=HTMLResponse)
def dashboard():
    return HTMLResponse("""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>VyralX Control Room</title><style>
:root{color-scheme:dark;font-family:Inter,ui-sans-serif,system-ui,sans-serif;background:#070b12;color:#edf2ff;--panel:#101827;--line:#26354b;--muted:#9daec9;--accent:#8be0b1}
*{box-sizing:border-box}body{max-width:1440px;margin:0 auto;padding:24px}header{display:flex;justify-content:space-between;align-items:center;gap:20px;flex-wrap:wrap;border-bottom:1px solid var(--line);padding-bottom:20px}
h1{font-size:2rem;margin:0}h2{font-size:1.05rem;margin:0 0 14px}h3{font-size:.95rem;margin:0 0 10px;color:#cbd7ef}p{color:var(--muted);line-height:1.5}.sub{color:var(--muted);font-size:.88rem}.pill{border:1px solid var(--line);border-radius:999px;padding:8px 12px;color:var(--accent);font-size:.86rem}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(290px,1fr));gap:14px;margin:18px 0}.card{min-width:0;background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:18px}.span{grid-column:1/-1}
label{display:block;color:#cbd7ef;font-size:.84rem;margin:10px 0 6px}input,select,textarea{width:100%;padding:10px 11px;background:#080e18;border:1px solid #34445e;border-radius:8px;color:#edf2ff;font:inherit}textarea{min-height:95px;resize:vertical}input[type=checkbox]{width:auto}button{background:var(--accent);color:#07150d;border:0;border-radius:8px;padding:10px 13px;font-weight:750;cursor:pointer;margin-top:10px}button.secondary{background:#23354e;color:#e4edff}button.warn{background:#f2c477;color:#221703}button:disabled{opacity:.5;cursor:wait}.actions{display:flex;gap:8px;flex-wrap:wrap;align-items:center}.row2{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}.output{min-height:50px;max-height:340px;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere;background:#070c14;border:1px solid var(--line);padding:12px;border-radius:9px;color:#b7f1ce;font:12px/1.5 ui-monospace,SFMono-Regular,Consolas,monospace}.notice{font-size:.82rem;color:#f0cb86}.stat{font-size:1.65rem;color:var(--accent);font-weight:800}.tablewrap{overflow-x:auto}table{width:100%;border-collapse:collapse;font-size:.87rem}td,th{text-align:left;padding:9px;border-bottom:1px solid var(--line);vertical-align:top}th{color:#bdcbe2}
@media(max-width:620px){body{padding:12px}.row2{grid-template-columns:1fr}h1{font-size:1.6rem}.card{padding:14px}}
</style></head><body>
<header><div><h1>VyralX <span style="color:var(--accent)">/ Control Room</span></h1><p>Discover, script, produce, review, publish and measure.</p></div><span class="pill" id="health">Checking service...</span></header>
<section class="card" style="margin-top:16px"><h2>Service access</h2><div class="row2"><div><label for="apiKey">API key (kept only in this browser tab session)</label><input id="apiKey" type="password" autocomplete="off" placeholder="Required outside development mode"></div><div><label>&nbsp;</label><div class="actions"><button onclick="saveKey()">Use key</button><button class="secondary" onclick="refreshAll()">Refresh dashboard</button><button class="secondary" onclick="checkIntegrations(this)">Check integrations</button><button class="secondary" onclick="clearKey()">Clear key</button></div></div></div><p class="sub">The dashboard does not embed secrets in HTML. Do not use development mode on a public endpoint.</p><pre class="output" id="statusOut">Loading status...</pre><pre class="output" id="integrationOut">Integration configuration has not been checked.</pre></section>
<div class="grid">
<section class="card span" id="projectBuilder"><h2>Automatic topic-to-video project</h2><p>One request queues original script generation through Inference, licensed Pexels scene selection/import, subtitle generation, matched background music, FFmpeg montage, thumbnail, and a completed render ready for manual review.</p><div class="row2"><div><label for="projectTopic">Topic</label><input id="projectTopic" value="How wind turbines generate electricity" maxlength="500"></div><div><label for="projectFormat">Format</label><select id="projectFormat"><option value="shorts">Shorts (9:16)</option><option value="long">Long form (16:9)</option></select></div></div><div class="row2"><div><label for="projectDuration">Target duration (seconds)</label><input id="projectDuration" type="number" value="45" min="15" max="600"></div><div><label for="projectScenes">Stock scenes</label><select id="projectScenes"><option value="2">2 scenes</option><option value="3">3 scenes</option><option value="4" selected>4 scenes</option></select></div></div><div class="row2"><div><label for="projectAudience">Audience</label><input id="projectAudience" value="general audience" maxlength="200"></div><div><label for="projectTone">Tone</label><input id="projectTone" value="clear, energetic and factual" maxlength="200"></div></div><p class="notice">Every VyralX video uses subtitles only, with matched background music and no narration.</p><label><input id="projectLicense" type="checkbox"> I have reviewed the Pexels Content License and confirm the intended use is permitted.</label><label><input id="projectRepeatUse" type="checkbox"> I separately confirmed that the license permits using these clips in future VyralX videos, subject to its restrictions.</label><div class="actions"><button onclick="createVideoProject(this)">Create full video project</button><button class="secondary" onclick="loadProjects(this)">Refresh project jobs</button></div><p class="notice">This workflow searches and imports licensed stock clips; it does not download or reuse unrelated creators' YouTube/Instagram/TikTok videos.</p><div id="projectList"></div></section>
<section class="card"><h2>1. YouTube discovery</h2><label for="ytQuery">Topic or keyword</label><input id="ytQuery" value="AI productivity" maxlength="200"><div class="row2"><div><label>Sort</label><select id="ytOrder"><option value="viewCount">Views</option><option value="date">Newest</option><option value="relevance">Relevance</option><option value="rating">Rating</option></select></div><div><label>Results</label><select id="ytCount"><option>5</option><option selected>10</option><option>15</option><option>25</option></select></div></div><button onclick="discoverYouTube(this)">Find videos</button><p class="sub">Metadata only. Discovery does not grant permission to download or repost.</p></section>
<section class="card"><h2>2. Pexels stock footage</h2><label for="pxQuery">Search stock clips</label><input id="pxQuery" value="technology workspace" maxlength="200"><div class="row2"><div><label>Orientation</label><select id="pxOrientation"><option value="portrait">Portrait</option><option value="landscape">Landscape</option><option value="square">Square</option></select></div><div><label>Results</label><select id="pxCount"><option>5</option><option selected>10</option><option>20</option><option>25</option></select></div></div><button onclick="discoverPexels(this)">Search licensed stock</button><p class="sub">Review Pexels terms and the source details before import.</p></section>
<section class="card"><h2>3. Create original script</h2><label for="topic">Video topic</label><input id="topic" value="How solar panels work" maxlength="500"><div class="row2"><div><label>Format</label><select id="format"><option value="shorts">Shorts (vertical)</option><option value="long">Long form (landscape)</option></select></div><div><label>Target seconds</label><input id="duration" type="number" value="45" min="15" max="1800"></div></div><label for="audience">Audience</label><input id="audience" value="general audience" maxlength="200"><label for="tone">Tone</label><input id="tone" value="clear, energetic and factual" maxlength="200"><button onclick="generateContent(this)">Generate content pack</button><p class="sub">Uses the real Inference task API. Output requires editor and fact-check review.</p></section>
<section class="card"><h2>4. Register a permitted source</h2><label>Title</label><input id="sourceTitle" placeholder="Source title" maxlength="300"><label>Source URL or permission record</label><input id="sourceUrl" placeholder="https://..." maxlength="2048"><div class="row2"><div><label>Platform</label><select id="sourcePlatform"><option value="manual">Manual / owned</option><option value="pexels">Pexels</option><option value="youtube">YouTube</option><option value="other">Other</option></select></div><div><label>Creator / owner</label><input id="sourceCreator" placeholder="Creator or owner" maxlength="300"></div></div><label>License name</label><input id="licenseName" placeholder="Owned / written permission / Pexels Content License" maxlength="200"><label>Permission evidence URL or reference</label><input id="permissionRef" placeholder="Link to the license or permission evidence" maxlength="2048"><label>Notes</label><textarea id="sourceNotes" placeholder="Record restrictions, attribution and reuse scope"></textarea><label><input id="rightsConfirm" type="checkbox"> I reviewed the rights evidence and confirm this intended use is permitted.</label><label><input id="sourceRepeatUseAllowed" type="checkbox"> I separately reviewed the evidence and confirmed that this source may be reused in multiple VyralX videos.</label><label>Evidence-backed repeat-use review notes</label><textarea id="sourceRepeatUseNotes" maxlength="1000" placeholder="Required when repeat use is allowed: record the license clause or written permission scope"></textarea><button onclick="createSource(this)">Register source</button><p class="notice">First use requires verified rights evidence. Repeat use remains disabled unless its specific scope is reviewed.</p><hr style="border-color:var(--line);margin:16px 0"><h3>Review repeat-use permission for an existing source</h3><label>Existing source ID</label><input id="repeatSourceId" type="number" min="1" placeholder="Source ID from the sources list"><label><input id="reviewRepeatUseAllowed" type="checkbox"> Evidence explicitly permits repeat use</label><label>Review note</label><textarea id="reviewRepeatUseNotes" maxlength="1000" placeholder="Explain the license terms or permission evidence reviewed (at least 10 characters)"></textarea><button class="secondary" onclick="reviewSourceRepeatUse(this)">Save repeat-use review</button><p class="sub">Reviewing permission changes policy metadata only; it does not alter or grant the underlying rights.</p></section>
<section class="card"><h2>5. Import local media</h2><label>Video file</label><input id="mediaFile" type="file" accept=".mp4,.mov,.mkv,.webm,.m4v,video/*"><label>Asset title</label><input id="assetTitle" placeholder="Asset title" maxlength="300"><label>Verified source ID</label><input id="assetSourceId" type="number" min="1" placeholder="Source ID (required for render rights gate)"><button onclick="uploadAsset(this)">Upload and inspect</button><p class="sub">Media size limit is configured by MAX_UPLOAD_MB. The upload is probed by FFprobe.</p></section>
<section class="card"><h2>6. Import Pexels stock</h2><label>Pexels video ID</label><input id="pexelsVideoId" type="number" min="1" placeholder="Copy from search results"><label>Video file ID</label><input id="pexelsFileId" type="number" min="1" placeholder="Choose a returned MP4 file ID"><label>Asset title (optional)</label><input id="pexelsTitle" placeholder="Stock clip title" maxlength="300"><label><input id="pexelsConfirm" type="checkbox"> I reviewed the Pexels Content License for this use.</label><label><input id="pexelsRepeatUse" type="checkbox"> I separately confirmed that the license permits reuse of this clip in future VyralX videos, subject to its restrictions.</label><button onclick="importPexels(this)">Import reviewed stock clip</button></section>
<section class="card"><h2>7. Render video</h2><label>Asset ID</label><input id="renderAssetId" type="number" min="1" placeholder="Asset ID with verified source rights"><div class="row2"><div><label>Preset</label><select id="renderPreset"><option value="shorts">Shorts 9:16</option><option value="long">Landscape 16:9</option><option value="square">Square 1:1</option></select></div><div><label>Fit</label><select id="fitMode"><option value="pad">Pad</option><option value="crop">Crop</option></select></div></div><div class="row2"><div><label>Trim start (sec)</label><input id="trimStart" type="number" min="0" value="0"></div><div><label>Trim end (optional, sec)</label><input id="trimEnd" type="number" min="0" placeholder="End of source"></div></div><label>Subtitle cues (JSON array, optional)</label><textarea id="subtitleJson" placeholder='[{"start_seconds":0,"end_seconds":2.5,"text":"Opening caption"}]'></textarea><p class="sub">Renders are subtitle-only; background music is added on automatic projects.</p><button onclick="queueRender(this)">Queue render</button><p class="sub">Runs in the background. Poll the render jobs below for progress.</p></section>
<section class="card" id="publishCard"><h2>8. Publish review</h2><label>Asset ID</label><input id="publishAssetId" type="number" min="1" placeholder="Source asset ID"><label>Completed render job ID</label><input id="publishRenderId" type="number" min="1" placeholder="Completed render ID"><label>YouTube title</label><input id="publishTitle" maxlength="100" placeholder="Video title"><label>Description</label><textarea id="publishDescription" maxlength="5000" placeholder="Video description and attribution"></textarea><label>Tags (comma separated)</label><input id="publishTags" placeholder="ai, technology, education"><div class="row2"><div><label>Privacy</label><select id="privacy"><option value="private">Private</option><option value="unlisted">Unlisted</option><option value="public">Public</option></select></div><div><label>Schedule (optional)</label><input id="publishAt" type="datetime-local"></div></div><label><input id="publishRights" type="checkbox"> I verified rights and reviewed this rendered video and metadata.</label><button onclick="requestPublish(this)">Create review request</button><button class="secondary" onclick="refreshJobs(this)">Refresh jobs</button><p class="notice">The final upload requires API-side approval, a valid OAuth token and publishing enabled.</p></section>
<section class="card"><h2>9. Subtitle-only video policy</h2><p class="sub">Every VyralX video uses on-screen subtitles only, with matched background music. Voiceover and narration are disabled.</p><label>Render job ID for thumbnail</label><input id="thumbJobId" type="number" min="1" placeholder="Completed render ID"><label>Thumbnail timestamp (sec)</label><input id="thumbTime" type="number" min="0" value="1"><button onclick="createThumbnail(this)">Create thumbnail</button></section>
<section class="card"><h2>10. YouTube performance</h2><p class="sub">Read public view, like and comment counters for VyralX-uploaded videos.</p><button onclick="refreshAnalytics(this)">Refresh YouTube metrics</button><button class="secondary" onclick="loadAnalytics(this)">Load stored metrics</button></section>
</div>
<section class="card"><h2>Job & catalog snapshot</h2><div class="actions"><button class="secondary" onclick="loadSourcesAssets(this)">Sources and assets</button><button class="secondary" onclick="refreshJobs(this)">Render and publish jobs</button><button class="secondary" onclick="loadContent(this)">Content packs</button><button class="secondary" onclick="loadAnalytics(this)">Analytics</button><button class="secondary" onclick="loadManifest(this)">Agent manifest</button><button class="secondary" onclick="loadTasks(this)">FRIDAY tasks</button></div><pre class="output" id="actionOut">Choose an operation. Responses will appear here.</pre><div id="jobTables"></div></section>
<script>
const $=id=>document.getElementById(id);
function key(){return sessionStorage.getItem('vyralxKey')||''}
function saveKey(){sessionStorage.setItem('vyralxKey',$('apiKey').value.trim());refreshAll()}
function clearKey(){sessionStorage.removeItem('vyralxKey');$('apiKey').value='';refreshAll()}
async function api(path,opts={}){
  const headers=new Headers(opts.headers||{});
  if(key())headers.set('X-API-Key',key());
  let body=opts.body;
  if(body&&typeof body==='object'&&!(body instanceof FormData)){headers.set('Content-Type','application/json');body=JSON.stringify(body)}
  const response=await fetch(path,{...opts,headers,body});
  const type=response.headers.get('content-type')||'';
  let data=type.includes('application/json')?await response.json():await response.text();
  if(!response.ok){const message=data&&data.detail?data.detail:JSON.stringify(data);throw new Error(response.status+' '+message)}
  return data;
}
function show(data){$('actionOut').textContent=typeof data==='string'?data:JSON.stringify(data,null,2)}
function asInt(id){const v=Number($(id).value);if(!Number.isInteger(v)||v<=0)throw new Error(id+' must be a positive integer');return v}
async function run(button,fn){try{if(button)button.disabled=true;const r=await fn();show(r);return r}catch(e){show({error:String(e)});return {error:String(e)}}finally{if(button)button.disabled=false}}
async function checkIntegrations(button){
 return run(button,async()=>{
  const result=await api('/api/integrations');
  $('integrationOut').textContent=JSON.stringify(result,null,2);
  return result;
 });
}

async function createVideoProject(button){
 return run(button,async()=>{
  if(!$('projectLicense').checked)throw new Error('Review Pexels licensing and explicitly confirm before starting a project.');
  return api('/api/projects',{method:'POST',body:{
   topic:$('projectTopic').value,video_format:$('projectFormat').value,
   target_seconds:Number($('projectDuration').value),scene_count:Number($('projectScenes').value),
   audience:$('projectAudience').value,tone:$('projectTone').value,
   confirm_pexels_license:true,confirm_pexels_repeat_use:$('projectRepeatUse').checked,use_voiceover:false
  }});
 });
}
async function downloadAuthenticated(path,filename){
 const headers=new Headers();if(key())headers.set('X-API-Key',key());
 const response=await fetch(path,{headers});
 if(!response.ok)throw new Error(response.status+' '+(await response.text()));
 const blob=await response.blob();const url=URL.createObjectURL(blob);
 const link=document.createElement('a');link.href=url;link.download=filename;document.body.appendChild(link);link.click();link.remove();
 setTimeout(()=>URL.revokeObjectURL(url),30000);
}
async function loadProjects(button){
 return run(button,async()=>{
  const data=await api('/api/projects');const root=$('projectList');root.replaceChildren();
  for(const project of data.items){
   const card=document.createElement('div');card.className='card';card.style.marginTop='12px';card.style.background='#0a111c';
   const heading=document.createElement('h3');heading.textContent=project.topic+' — '+String(project.status).toUpperCase();card.appendChild(heading);
   const details=document.createElement('p');details.className='sub';details.textContent='Project #'+project.project_id+' · '+project.video_format+' · '+project.target_seconds+'s · '+(project.asset_ids||[]).length+' scene assets · attempt '+project.attempts;card.appendChild(details);
   const preview=project.content_preview||{};
   const research=document.createElement('p');research.className='sub';research.textContent='IntelX enrichment: '+String(preview.intelx_status||preview.research_status||'not_reported').replaceAll('_',' ').toUpperCase()+(preview.research_report_ids&&preview.research_report_ids.length?' · reports '+preview.research_report_ids.join(', '):'');card.appendChild(research);
   const qa=preview.production_qa||{};
   if(Array.isArray(qa.checks)&&qa.checks.length){
    const qaDetails=document.createElement('details');
    const qaSummary=document.createElement('summary');
    qaSummary.textContent='Production QA: '+String(qa.status||'not_available').replaceAll('_',' ').toUpperCase()+' · '+String(qa.passed_count||0)+' passed · '+String(qa.warning_count||0)+' warnings';
    qaDetails.appendChild(qaSummary);
    const qaNote=document.createElement('p');qaNote.className='notice';
    qaNote.textContent='This report is a technical review aid, not publish approval. Review the rendered video, subtitle timing, background music, facts, and rights before publishing.';
    qaDetails.appendChild(qaNote);
    const qaList=document.createElement('ul');
    for(const check of qa.checks){
     const item=document.createElement('li');
     item.textContent=String(check.label||check.id||'Check')+' — '+String(check.status||'unknown').toUpperCase()+': '+String(check.message||'');
     qaList.appendChild(item);
    }
    qaDetails.appendChild(qaList);card.appendChild(qaDetails);
   }
   const sceneSources=Array.isArray(project.scene_sources)?project.scene_sources:[];
   if(sceneSources.length){
    const rightsDetails=document.createElement('details');
    const rightsSummary=document.createElement('summary');
    const passed=sceneSources.filter(scene=>scene.rights_evidence_check==='passed').length;
    rightsSummary.textContent='Scene provenance review ('+passed+'/'+sceneSources.length+' metadata checks passed)';
    rightsDetails.appendChild(rightsSummary);
    const rightsNote=document.createElement('p');rightsNote.className='notice';
    rightsNote.textContent='Automated checks validate source-record shape and official Pexels URLs; they do not determine whether your specific use is legally permitted. Review the license and intended-use scope for every scene.';
    rightsDetails.appendChild(rightsNote);
    const sourceList=document.createElement('ul');
    for(const scene of sceneSources){
     const item=document.createElement('li');
     item.textContent='#'+scene.asset_id+' · '+(scene.title||'Untitled scene')+' · '+(scene.creator||'Creator not recorded')+' · '+(scene.rights_evidence_check==='passed'?'METADATA CHECK PASSED':'REVIEW REQUIRED')+' · '+(scene.license_name||'License missing')+' · source: '+(scene.source_url||'missing')+' · evidence: '+(scene.permission_reference||'missing');
     item.style.overflowWrap='anywhere';sourceList.appendChild(item);
    }
    rightsDetails.appendChild(sourceList);card.appendChild(rightsDetails);
   }
   const memoryContext=document.createElement('p');memoryContext.className='sub';memoryContext.textContent='Memora context: '+String(preview.memora_context_status||'disabled').toUpperCase()+(preview.memora_context_ids&&preview.memora_context_ids.length?' · memories '+preview.memora_context_ids.join(', '):'');card.appendChild(memoryContext);
   const memoryWrite=document.createElement('p');memoryWrite.className='sub';memoryWrite.textContent='Memora completion memory: '+String(project.memora_memory_status||'disabled').toUpperCase()+(project.memora_memory_id?' · receipt '+project.memora_memory_id:'');card.appendChild(memoryWrite);
   if(preview.hook){const hook=document.createElement('p');hook.textContent='Hook: '+preview.hook;card.appendChild(hook)}
   if(preview.title_options&&preview.title_options.length){const titles=document.createElement('p');titles.className='sub';titles.textContent='Title options: '+preview.title_options.join(' | ');card.appendChild(titles)}
   if(preview.script){const scriptDetails=document.createElement('details');const summary=document.createElement('summary');summary.textContent='Review generated script and scene plan';scriptDetails.appendChild(summary);const script=document.createElement('p');script.textContent=preview.script;script.style.whiteSpace='pre-wrap';scriptDetails.appendChild(script);if(preview.scene_plan&&preview.scene_plan.length){const scenes=document.createElement('ul');for(const scene of preview.scene_plan){const item=document.createElement('li');item.textContent=String(scene.timecode||'')+' — '+String(scene.visual||'')+' — '+String(scene.on_screen_text||'');scenes.appendChild(item)}scriptDetails.appendChild(scenes)}card.appendChild(scriptDetails)}
   if(preview.fact_check_notes&&preview.fact_check_notes.length){const notes=document.createElement('details');const summary=document.createElement('summary');summary.textContent='Fact-check notes (review before publishing)';notes.appendChild(summary);const list=document.createElement('ul');for(const note of preview.fact_check_notes){const item=document.createElement('li');item.textContent=note;list.appendChild(item)}notes.appendChild(list);card.appendChild(notes)}
   if(project.error){const err=document.createElement('p');err.className='notice';err.textContent=project.error;card.appendChild(err)}
   const actions=document.createElement('div');actions.className='actions';
   if(project.status==='completed'&&project.render_job_id){
    if(project.memora_write_enabled&&project.memora_memory_status!=='stored'){
     const memory=document.createElement('button');memory.className='secondary';memory.textContent='Retry private Memora sync';
     memory.onclick=async()=>{memory.disabled=true;try{show(await api('/api/projects/'+project.project_id+'/sync-memory',{method:'POST'}));await loadProjects()}catch(e){show({error:String(e)})}finally{memory.disabled=false}};actions.appendChild(memory);
    }
    const download=document.createElement('button');download.textContent='Download MP4';
    download.onclick=async()=>{download.disabled=true;try{await downloadAuthenticated(project.render_download_path,'vyralx-project-'+project.project_id+'.mp4')}catch(e){show({error:String(e)})}finally{download.disabled=false}};actions.appendChild(download);
    if(project.captions_download_path){const captions=document.createElement('button');captions.className='secondary';captions.textContent='Download captions (SRT)';captions.onclick=async()=>{captions.disabled=true;try{await downloadAuthenticated(project.captions_download_path,'vyralx-project-'+project.project_id+'.srt')}catch(e){show({error:String(e)})}finally{captions.disabled=false}};actions.appendChild(captions);}
   if(project.thumbnail_path){const thumb=document.createElement('button');thumb.className='secondary';thumb.textContent='Preview thumbnail';
     thumb.onclick=async()=>{try{const headers=new Headers();if(key())headers.set('X-API-Key',key());const response=await fetch(project.thumbnail_path,{headers});if(!response.ok)throw new Error(response.status+' '+await response.text());const url=URL.createObjectURL(await response.blob());const img=document.createElement('img');img.src=url;img.alt='Generated video thumbnail';img.style.width='100%';img.style.maxWidth='480px';img.style.display='block';img.style.marginTop='12px';img.style.borderRadius='10px';const old=card.querySelector('img');if(old){URL.revokeObjectURL(old.src);old.remove()}card.appendChild(img)}catch(e){show({error:String(e)})}};actions.appendChild(thumb);
    }
    const prep=document.createElement('button');prep.className='secondary';prep.textContent='Prepare publish review';
    prep.onclick=()=>{$('publishAssetId').value=project.primary_asset_id||'';$('publishRenderId').value=project.render_job_id||'';const preview=project.content_preview||{};$('publishTitle').value=((preview.title_options||[])[0]||project.topic||'').slice(0,100);$('publishDescription').value=preview.description||'';$('publishTags').value=(preview.tags||[]).join(', ');$('publishRights').checked=false;$('publishCard').scrollIntoView({behavior:'smooth',block:'start'})};actions.appendChild(prep);
   }else if(project.status==='failed'&&project.attempts<3){
    const retry=document.createElement('button');retry.className='warn';retry.textContent='Retry project';
    retry.onclick=async()=>{retry.disabled=true;try{show(await api('/api/projects/'+project.project_id+'/retry',{method:'POST',body:{reason:'operator_retry'}}));await loadProjects()}catch(e){show({error:String(e)})}finally{retry.disabled=false}};actions.appendChild(retry);
   }
   card.appendChild(actions);root.appendChild(card);
  }
  return {count:data.count,projects:data.items.map(p=>({id:p.project_id,status:p.status,render_job_id:p.render_job_id}))};
 });
}
async function discoverYouTube(button){return run(button,async()=>api('/api/discover',{method:'POST',body:{query:$('ytQuery').value,max_results:Number($('ytCount').value),order:$('ytOrder').value}}))}
async function discoverPexels(button){return run(button,async()=>api('/api/discover/pexels',{method:'POST',body:{query:$('pxQuery').value,max_results:Number($('pxCount').value),orientation:$('pxOrientation').value}}))}
async function generateContent(button){return run(button,async()=>api('/api/content/generate',{method:'POST',body:{topic:$('topic').value,video_format:$('format').value,target_seconds:Number($('duration').value),audience:$('audience').value,tone:$('tone').value}}))}
async function createSource(button){return run(button,async()=>{
 if(!$('rightsConfirm').checked)throw new Error('Review rights evidence and confirm it before registration');
 if(!$('licenseName').value.trim()||!$('permissionRef').value.trim())throw new Error('A license name and permission evidence reference are required');
 if($('sourceRepeatUseAllowed').checked && $('sourceRepeatUseNotes').value.trim().length<10)throw new Error('Repeat-use permission requires evidence-backed notes of at least 10 characters');
 return api('/api/sources',{method:'POST',body:{title:$('sourceTitle').value||'Untitled source',source_url:$('sourceUrl').value,platform:$('sourcePlatform').value,creator:$('sourceCreator').value,license_name:$('licenseName').value,permission_reference:$('permissionRef').value,rights_verified:true,status:'licensed',notes:$('sourceNotes').value,repeat_use_allowed:$('sourceRepeatUseAllowed').checked,repeat_use_review_notes:$('sourceRepeatUseNotes').value}});
})}
async function reviewSourceRepeatUse(button){return run(button,async()=>{
 const sourceId=asInt('repeatSourceId');
 const reviewNotes=$('reviewRepeatUseNotes').value.trim();
 if(reviewNotes.length<10)throw new Error('Enter an evidence-backed review note of at least 10 characters');
 return api('/api/sources/'+sourceId+'/repeat-use-review',{method:'POST',body:{repeat_use_allowed:$('reviewRepeatUseAllowed').checked,review_notes:reviewNotes}});
})}
async function uploadAsset(button){return run(button,async()=>{
 const file=$('mediaFile').files[0];if(!file)throw new Error('Select a video file');
 const src=$('assetSourceId').value.trim();if(!src)throw new Error('A verified source ID is required');
 const q=new URLSearchParams({title:$('assetTitle').value||file.name,source_id:src});
 const form=new FormData();form.append('file',file);
 return api('/api/assets/upload?'+q.toString(),{method:'POST',body:form});
})}
async function importPexels(button){return run(button,async()=>{
 if(!$('pexelsConfirm').checked)throw new Error('Confirm you reviewed the license');
 return api('/api/assets/import/pexels',{method:'POST',body:{video_id:asInt('pexelsVideoId'),video_file_id:asInt('pexelsFileId'),title:$('pexelsTitle').value,confirm_license:true,confirm_repeat_use:$('pexelsRepeatUse').checked}});
})}
async function queueRender(button){return run(button,async()=>{
 const body={asset_id:asInt('renderAssetId'),preset:$('renderPreset').value,fit_mode:$('fitMode').value,trim_start_seconds:Number($('trimStart').value||0)};
 if($('trimEnd').value.trim())body.trim_end_seconds=Number($('trimEnd').value);
 if($('voicePackId').value.trim())throw new Error('Content-pack voiceovers are disabled; VyralX videos are subtitle-only.');
 if($('subtitleJson').value.trim())body.subtitle_segments=JSON.parse($('subtitleJson').value);
 return api('/api/render',{method:'POST',body});
})}
async function requestPublish(button){return run(button,async()=>{
 if(!$('publishRights').checked)throw new Error('Review the media and metadata and confirm rights');
 const body={asset_id:asInt('publishAssetId'),render_job_id:asInt('publishRenderId'),title:$('publishTitle').value,description:$('publishDescription').value,tags:$('publishTags').value.split(',').map(x=>x.trim()).filter(Boolean),privacy_status:$('privacy').value,confirm_rights:true};
 if($('publishAt').value){body.scheduled_at=new Date($('publishAt').value).toISOString();body.privacy_status='private'}
 const result=await api('/api/publish',{method:'POST',body});
 await refreshJobs();
 return result;
})}
async function createThumbnail(button){return run(button,async()=>api('/api/thumbnails',{method:'POST',body:{render_job_id:asInt('thumbJobId'),timestamp_seconds:Number($('thumbTime').value||0)}}))}
async function refreshAnalytics(button){return run(button,async()=>api('/api/analytics/refresh',{method:'POST'}))}
async function loadAnalytics(button){return run(button,async()=>api('/api/analytics'))}
async function loadSourcesAssets(button){return run(button,async()=>({sources:await api('/api/sources'),assets:await api('/api/assets')}))}
async function loadContent(button){return run(button,async()=>api('/api/content'))}
async function loadManifest(button){return run(button,async()=>api('/api/agent/manifest'))}
async function loadTasks(button){return run(button,async()=>api('/api/v1/tasks'))}
async function refreshJobs(button){
 const doRefresh=async()=>{
  const result={renders:await api('/api/render'),publishes:await api('/api/publish')};
  const root=$('jobTables');root.replaceChildren();
  const renders=document.createElement('pre');renders.className='output';renders.textContent='RENDER JOBS\\n'+JSON.stringify(result.renders,null,2);root.appendChild(renders);
  const publishSummary=result.publishes.map(job=>({id:job.id,asset_id:job.asset_id,render_job_id:job.render_job_id,title:job.title,tags:job.tags,privacy_status:job.privacy_status,scheduled_at:job.scheduled_at,status:job.status,attempts:job.attempts,youtube_video_id:job.youtube_video_id,error:job.error,description_characters:String(job.description||'').length,created_at:job.created_at,approved_at:job.approved_at,completed_at:job.completed_at}));
  const pubs=document.createElement('pre');pubs.className='output';pubs.textContent='PUBLISH JOBS\\n'+JSON.stringify(publishSummary,null,2);root.appendChild(pubs);
  const pending=result.publishes.filter(j=>j.status==='pending_approval');
  for(const job of pending){
    const card=document.createElement('div');card.className='card';card.style.marginTop='12px';card.style.background='#0a111c';
    const heading=document.createElement('h3');heading.textContent='Pending approval #'+job.id+' — '+String(job.title||'Untitled');card.appendChild(heading);
    const meta=document.createElement('p');meta.className='sub';meta.textContent='Render #'+job.render_job_id+' · '+String(job.privacy_status||'private')+' · '+(job.scheduled_at?'Scheduled '+job.scheduled_at:'Not scheduled');card.appendChild(meta);
    const descriptionDetails=document.createElement('details');
    const descriptionSummary=document.createElement('summary');descriptionSummary.textContent='Review final description and stock attributions';descriptionDetails.appendChild(descriptionSummary);
    const description=document.createElement('pre');description.className='output';description.textContent=String(job.description||'(No description supplied)');descriptionDetails.appendChild(description);card.appendChild(descriptionDetails);
    const tags=document.createElement('p');tags.className='sub';tags.textContent='Tags: '+(Array.isArray(job.tags)&&job.tags.length?job.tags.join(', '):'(none)');card.appendChild(tags);
    const qa=job.production_qa&&typeof job.production_qa==='object'?job.production_qa:null;
    let qaOpened=!qa;
    if(qa){
      const qaDetails=document.createElement('details');
      const qaSummary=document.createElement('summary');
      const warningCount=Number(qa.warning_count||0);
      qaSummary.textContent='Review production QA — '+warningCount+' warning(s), '+String(qa.status||'status unavailable');
      qaDetails.appendChild(qaSummary);
      const qaReport=document.createElement('pre');qaReport.className='output';qaReport.textContent=JSON.stringify(qa,null,2);qaDetails.appendChild(qaReport);
      qaDetails.addEventListener('toggle',()=>{if(qaDetails.open){qaOpened=true;updateReviewAvailability()}});
      card.appendChild(qaDetails);
      if(warningCount>0){const qaWarning=document.createElement('p');qaWarning.className='notice';qaWarning.textContent='This project has QA warnings. Review the report and rendered MP4 before approving.';card.appendChild(qaWarning)}
    }
    if(job.error){const warning=document.createElement('p');warning.className='notice';warning.textContent='Review required: '+job.error;card.appendChild(warning)}
    const renderDownload=document.createElement('button');renderDownload.className='secondary';renderDownload.textContent='Download MP4 for review';
    renderDownload.onclick=async()=>{renderDownload.disabled=true;try{await downloadAuthenticated('/api/render/'+job.render_job_id+'/download','vyralx-publish-review-'+job.id+'.mp4')}catch(e){show({error:String(e)})}finally{renderDownload.disabled=false}};
    card.appendChild(renderDownload);
    const acknowledgement=document.createElement('label');
    const check=document.createElement('input');check.type='checkbox';check.disabled=true;
    acknowledgement.appendChild(check);acknowledgement.appendChild(document.createTextNode(' I reviewed the final render, title, description and creator credits, privacy, tags, rights, and production QA (if available).'));
    card.appendChild(acknowledgement);
    const btn=document.createElement('button');btn.className='warn';btn.textContent='Approve upload job '+job.id;btn.disabled=true;
    let descriptionOpened=false;
    const updateReviewAvailability=()=>{
      const detailsReviewed=descriptionOpened&&qaOpened;
      check.disabled=!detailsReviewed;
      if(!detailsReviewed)check.checked=false;
      btn.disabled=!detailsReviewed||!check.checked;
    };
    descriptionDetails.addEventListener('toggle',()=>{if(descriptionDetails.open){descriptionOpened=true;updateReviewAvailability()}});
    check.addEventListener('change',()=>{btn.disabled=!(check.checked&&descriptionOpened&&qaOpened)});
    btn.onclick=async()=>{if(!check.checked||!descriptionOpened||!qaOpened)return;if(!confirm('Approve publish job '+job.id+' for render '+job.render_job_id+'? Upload only proceeds if YouTube is enabled.'))return;btn.disabled=true;try{show(await api('/api/publish/'+job.id+'/execute',{method:'POST',body:{confirm_review:true}}));await refreshJobs()}catch(e){show({error:String(e)});await refreshJobs()}finally{btn.disabled=!(check.checked&&descriptionOpened&&qaOpened)}};
    card.appendChild(btn);root.appendChild(card);
  }
  return {render_count:result.renders.length,publish_count:result.publishes.length,pending_approval:pending.length};
 };
 if(button)return run(button,doRefresh);
 try{show(await doRefresh())}catch(e){show({error:String(e)})}
}
async function refreshAll(){
 try{const r=await fetch('/ready');const d=await r.json();$('health').textContent=d.status; $('statusOut').textContent=JSON.stringify(d,null,2)}
 catch(e){$('health').textContent='API unavailable';$('statusOut').textContent=String(e)}
}
if(key())$('apiKey').value=key();
refreshAll();
</script></body></html>""")

def _project_summary(project: VideoProject, db: Session | None = None) -> dict:
    try:
        asset_ids = json.loads(project.asset_ids_json or "[]")
    except ValueError:
        asset_ids = []
    content_preview = {}
    if db is not None and project.content_pack_id:
        content_record = db.get(ContentPack, project.content_pack_id)
        if content_record is not None:
            try:
                pack = json.loads(content_record.pack_json or "{}")
            except ValueError:
                pack = {}
            content_preview = {
                "hook": str(pack.get("hook") or "")[:1000],
                "script": str(pack.get("script") or "")[:12000],
                "scene_plan": pack.get("scene_plan", [])[:8] if isinstance(pack.get("scene_plan"), list) else [],
                "title_options": [str(value)[:100] for value in pack.get("title_options", [])[:8]],
                "description": str(pack.get("description") or "")[:4500],
                "tags": [str(value)[:100] for value in pack.get("tags", [])[:30]],
                "fact_check_notes": [str(value)[:500] for value in pack.get("fact_check_notes", [])[:20]],
                "research_status": str(pack.get("research_status") or "not_available"),
                "intelx_status": str(pack.get("intelx_status") or "not_reported"),
                "memora_context_status": str(pack.get("memora_context_status") or "disabled"),
                "memora_context_ids": [str(item.get("id"))[:120] for item in pack.get("memora_private_context", []) if isinstance(item, dict) and item.get("id")][:5],
                "research_report_ids": [
                    str(item.get("report_id"))[:120]
                    for item in pack.get("intelx_research_context", [])
                    if isinstance(item, dict) and item.get("report_id")
                ][:5],
                "production_qa": pack.get("production_qa", {}) if isinstance(pack.get("production_qa"), dict) else {},
                "requires_editor_review": bool(pack.get("requires_editor_review", True)),
            }
    captions_file = settings.data_dir / "subtitles" / f"project-{project.id}-attempt-{project.attempts}.srt"
    captions_download_path = (
        f"/api/projects/{project.id}/captions"
        if project.status == "completed" and captions_file.is_file()
        else None
    )
    ass_captions_file = settings.data_dir / "subtitles" / f"project-{project.id}-attempt-{project.attempts}.ass"
    ass_captions_download_path = (
        f"/api/projects/{project.id}/captions.ass"
        if project.status == "completed" and ass_captions_file.is_file()
        else None
    )
    scene_sources = []
    if db is not None:
        for raw_asset_id in asset_ids[:4]:
            try:
                asset_id = int(raw_asset_id)
            except (TypeError, ValueError):
                continue
            asset = db.get(Asset, asset_id)
            source = db.get(Source, asset.source_id) if asset and asset.source_id else None
            asset_available = bool(asset and Path(asset.file_path).is_file())
            check_passed = bool(asset_available and is_project_scene_publishable(asset, source))
            scene_sources.append({
                "asset_id": asset_id,
                "title": str(asset.title or "")[:300] if asset else "Missing asset",
                "creator": str(source.creator or "")[:300] if source else "",
                "platform": str(source.platform or "")[:80] if source else "",
                "source_url": str(source.source_url or "")[:2048] if source else "",
                "license_name": str(source.license_name or "")[:200] if source else "",
                "permission_reference": str(source.permission_reference or "")[:2048] if source else "",
                "asset_available": asset_available,
                "rights_evidence_check": "passed" if check_passed else "review_required",
            })
    return {
        "project_id": project.id, "project_key": project.project_key, "topic": project.topic,
        "review_required": bool(project.review_required),
        "content_preview": content_preview,
        "auto_discover_trend": project.auto_discover_trend, "trend_query": project.trend_query,
        "trend_max_results": project.trend_max_results, "trend_source_video_id": project.trend_source_video_id,
        "trend_source_url": project.trend_source_url, "trend_score": project.trend_score,
        "video_format": project.video_format, "target_seconds": project.target_seconds,
        "audience": project.audience, "tone": project.tone, "scene_count": project.scene_count,
        "use_voiceover": project.use_voiceover, "status": project.status,
        "content_pack_id": project.content_pack_id, "asset_ids": asset_ids,
        "primary_asset_id": project.primary_asset_id, "render_job_id": project.render_job_id,
        "scene_sources": scene_sources,
        "memora_memory_id": project.memora_memory_id or None,
        "memora_memory_status": project.memora_memory_status,
        "memora_write_enabled": settings.memora_write_enabled,
        "memora_read_enabled": settings.memora_read_enabled,
        "thumbnail_path": f"/api/projects/{project.id}/thumbnail" if project.thumbnail_path and Path(project.thumbnail_path).is_file() else None,
        "captions_download_path": captions_download_path,
        "ass_captions_download_path": ass_captions_download_path,
        "render_download_path": f"/api/render/{project.render_job_id}/download" if project.render_job_id else None,
        "error": project.error or None, "attempts": project.attempts,
        "created_at": project.created_at.isoformat() if project.created_at else None,
        "started_at": project.started_at.isoformat() if project.started_at else None,
        "updated_at": project.updated_at.isoformat() if project.updated_at else None,
        "completed_at": project.completed_at.isoformat() if project.completed_at else None,
    }


@app.get("/api/integrations", dependencies=[Depends(require_api_key)])
def integration_configuration():
    """Report configuration presence only; this endpoint never exposes credential values."""
    peers = configured_peers()
    oauth_client_present = settings.youtube_client_secrets_file.is_file()
    oauth_token_present = settings.youtube_token_file.is_file()
    return {
        "status": "configuration_only_not_live_connectivity",
        "providers": {
            "inference": {"configured": bool(settings.inference_url and settings.inference_api_key)},
            "pexels": {"configured": bool(settings.pexels_api_key)},
            "youtube_data_api": {"configured": bool(settings.youtube_data_api_key)},
            "youtube_upload": {
                "enabled": settings.youtube_upload_enabled,
                "oauth_client_file_present": oauth_client_present,
                "token_file_present": oauth_token_present,
                "configured": bool(settings.youtube_upload_enabled and oauth_client_present and oauth_token_present),
            },
            "tts": {
                "provider": settings.tts_provider,
                "configured": bool(shutil.which(settings.espeak_bin)) if settings.tts_provider == "espeak" else bool(settings.inference_tts_url and (settings.inference_tts_api_key or settings.inference_api_key) and settings.inference_tts_model),
            },
            "intelx": {"configured": "intelx" in peers},
            "memora": {
                "peer_configured": "memora" in peers,
                "read_enabled": settings.memora_read_enabled,
                "write_enabled": settings.memora_write_enabled,
            },
            "sentinel": {"peer_configured": "sentinel" in peers, "required_for_publish": settings.sentinel_required_for_publish},
            "stratex": {"peer_configured": "stratex" in peers},
            "forge": {"peer_configured": "forge" in peers},
            "cortex": {"peer_configured": "cortex" in peers},
            "futuris": {"peer_configured": "futuris" in peers},
            "echo": {
                "peer_configured": "echo" in peers,
                "notifications_enabled": getattr(settings, "echo_notifications_enabled", False),
            },
            "mediax": {
                "peer_configured": "mediax" in peers,
                "registry_enabled": getattr(settings, "mediax_registry_enabled", False),
            },
            "datax": {
                "peer_configured": "datax" in peers,
                "telemetry_enabled": getattr(settings, "datax_telemetry_enabled", False),
            },
            "gatekeeper": {
                "peer_configured": "gatekeeper" in peers,
            },
            "worker": {"required": settings.worker_required, "live_status_endpoint": "/ready"},
            "media_tools": {"ffmpeg": bool(shutil.which(settings.ffmpeg_bin)), "ffprobe": bool(shutil.which(settings.ffprobe_bin))},
        },
        "note": "Presence checks do not prove provider connectivity, credentials validity, quota, or live upload permissions.",
    }


@app.get("/api/peers", dependencies=[Depends(require_api_key)])
def list_peers():
    """Report configuration and live health across all FRIDAY Universe peer agents."""
    universe_peers = [
        "friday",
        "inference",
        "memora",
        "stratex",
        "forge",
        "cortex",
        "sentinel",
        "intelx",
        "futuris",
        "echo",
        "mediax",
        "datax",
        "gatekeeper",
    ]
    configured = configured_peers()
    results = {peer_name: peer_health(peer_name) for peer_name in universe_peers}
    return {
        "status": "ok",
        "total_peers": len(universe_peers),
        "configured_count": len(configured),
        "peers": results,
    }


@app.post("/api/content/hooks", dependencies=[Depends(require_api_key)])
def generate_hooks_route(payload: ViralHooksRequest):
    """Generate 5 psychological hook archetypes scored for retention."""
    from app.services.hooks import generate_viral_hooks, select_optimal_hook

    hooks = generate_viral_hooks(payload.topic, audience=payload.audience)
    optimal = select_optimal_hook(hooks)
    return {"topic": payload.topic, "optimal_hook": optimal, "candidate_hooks": hooks}


@app.post("/api/content/strategy", dependencies=[Depends(require_api_key)])
def evaluate_strategy_route(payload: StrategyEvaluationRequest):
    """Evaluate topic positioning via Stratex or local heuristic strategy."""
    from app.services.stratex import evaluate_topic_strategy, score_content_pillars

    res = evaluate_topic_strategy(
        payload.topic,
        audience=payload.audience,
        tone=payload.tone,
        pillars=payload.pillars,
    )
    pillar_scores = score_content_pillars(payload.topic, payload.pillars)
    return {**res, "pillar_scores": pillar_scores}


@app.post("/api/content/coherence", dependencies=[Depends(require_api_key)])
def check_coherence_route(payload: dict):
    """Check script narrative structure, hook presence, rhythm and CTA via Cortex."""
    script = str(payload.get("script") or "").strip()
    if not script:
        raise HTTPException(422, "script must not be blank")
    from app.services.cortex import extract_semantic_entities, verify_script_coherence

    coherence = verify_script_coherence(script)
    entities = extract_semantic_entities(script)
    return {**coherence, "semantic_context": entities}


@app.post("/api/projects/{project_id}/distribution", dependencies=[Depends(require_api_key)])
def build_project_distribution(project_id: int, payload: DistributionPackageRequest, db: Session = Depends(get_db)):
    """Generate multi-platform distribution package (YouTube, Instagram Reels, TikTok)."""
    project = db.get(VideoProject, project_id)
    if project is None or project.status != "completed":
        raise HTTPException(404, "Completed project not found")
    render = db.get(RenderJob, project.render_job_id) if project.render_job_id else None
    if render is None or not Path(render.output_path).is_file():
        raise HTTPException(404, "Completed render output is missing")

    from app.services.distribution import generate_distribution_package
    from app.services.hooks import generate_viral_hooks, select_optimal_hook

    content = db.get(ContentPack, project.content_pack_id) if project.content_pack_id else None
    pack = json.loads(content.pack_json) if content and content.pack_json else {}
    title = str(pack.get("title") or project.topic)
    description = str(pack.get("description") or pack.get("script") or "")

    hook = payload.hook_text
    if not hook:
        hooks = generate_viral_hooks(project.topic, audience=project.audience)
        hook = select_optimal_hook(hooks)["hook_text"]

    from app.services.sentinel import compute_provenance_hash
    prov_hash = ""
    try:
        prov_hash = compute_provenance_hash(render.output_path)
    except Exception:
        pass

    manifest_path = generate_distribution_package(
        project_key=project.project_key,
        title=title,
        description=description,
        tags=list(pack.get("tags") or []),
        hook_text=hook,
        output_dir=settings.render_dir,
        is_short=(project.video_format == "shorts"),
        niche=payload.niche,
        video_path=render.output_path,
        provenance_sha256=prov_hash,
    )
    return {
        "status": "generated",
        "project_id": project.id,
        "manifest_path": str(manifest_path),
        "manifest": json.loads(manifest_path.read_text(encoding="utf-8")),
    }


@app.get("/api/projects/{project_id}/distribution", dependencies=[Depends(require_api_key)])
def get_project_distribution(project_id: int, db: Session = Depends(get_db)):
    """Get the multi-platform social distribution package manifest."""
    project = db.get(VideoProject, project_id)
    if project is None or project.status != "completed":
        raise HTTPException(404, "Completed project not found")
    manifest_file = settings.render_dir / f"{project.project_key}-distribution-manifest.json"
    if not manifest_file.is_file():
        raise HTTPException(404, "Distribution package has not been generated for this project")
    return json.loads(manifest_file.read_text(encoding="utf-8"))


@app.post("/api/projects/{project_id}/audit", dependencies=[Depends(require_api_key)])
def audit_project_route(project_id: int, db: Session = Depends(get_db)):
    """Dispatch project render and quality signals to Sentinel (POST /v1/security/audit) with cryptographic provenance hash."""
    project = db.get(VideoProject, project_id)
    if project is None or project.status != "completed":
        raise HTTPException(404, "Completed project not found")
    render = db.get(RenderJob, project.render_job_id) if project.render_job_id else None
    if render is None or not Path(render.output_path).is_file():
        raise HTTPException(404, "Completed render output is missing")

    from app.services.sentinel import compute_provenance_hash, verify_render_publish_policy
    from app.services.rights import verified_render_sources

    content = db.get(ContentPack, project.content_pack_id) if project.content_pack_id else None
    pack = json.loads(content.pack_json) if content and content.pack_json else {}
    title = str(pack.get("title") or project.topic)
    description = str(pack.get("description") or pack.get("script") or "")

    try:
        render_sources = verified_render_sources(render, db)
    except Exception:
        render_sources = []

    provenance_hash = compute_provenance_hash(render.output_path)

    try:
        audit_result = verify_render_publish_policy(
            job_id=project.id,
            asset_id=project.primary_asset_id or render.asset_id,
            render_job_id=render.id,
            title=title,
            description=description,
            privacy_status="private",
            scheduled_at="",
            operator_review_acknowledged=True,
            rights_verified=bool(project.confirm_pexels_license),
            render_path=render.output_path,
            render_sources=render_sources,
        )
    except Exception as exc:
        raise HTTPException(422, f"Sentinel security audit failed: {exc}") from exc

    return {
        "status": "audited",
        "project_id": project.id,
        "project_key": project.project_key,
        "provenance_sha256": provenance_hash,
        "sentinel_audit": audit_result,
    }


@app.post("/api/analytics/sync", dependencies=[Depends(require_api_key)])
def sync_analytics_route(payload: dict | None = None, db: Session = Depends(get_db)):
    """Sync performance metrics from YouTube Data API and dispatch feedback to Memora."""
    from app.services.youtube_analytics import record_feedback_to_memora, sync_video_metrics_batch

    vids = (payload or {}).get("video_ids")
    if not vids:
        # Default to all published jobs with youtube video id
        published = db.scalars(
            select(PublishJob.youtube_video_id)
            .where(PublishJob.youtube_video_id != "")
            .order_by(PublishJob.id.desc())
            .limit(50)
        ).all()
        vids = list(dict.fromkeys(published))

    if not vids:
        return {"status": "skipped", "reason": "no_published_videos"}

    sync_result = sync_video_metrics_batch(db, vids)
    feedback_results = []
    for item in sync_result.get("metrics", []):
        res = record_feedback_to_memora(
            project_id=0,
            youtube_video_id=item["youtube_video_id"],
            title=item.get("title", ""),
            stats=item,
        )
        feedback_results.append(res)

    return {
        "status": "synced",
        "synced_count": sync_result.get("synced_count", 0),
        "feedback_dispatched": len(feedback_results),
        "metrics": sync_result.get("metrics", []),
    }


@app.get("/api/analytics/summary", dependencies=[Depends(require_api_key)])
def analytics_summary_route(db: Session = Depends(get_db)):
    """Aggregate channel performance, engagement cohorts, and top video metrics."""
    from app.services.youtube_analytics import calculate_engagement_rate, classify_performance_tier

    metrics = db.scalars(select(VideoMetric).order_by(VideoMetric.view_count.desc()).limit(100)).all()
    total_views = sum(m.view_count for m in metrics)
    total_likes = sum(m.like_count for m in metrics)
    total_comments = sum(m.comment_count for m in metrics)

    cohorts = {"breakout": 0, "strong": 0, "healthy": 0, "underperforming": 0}
    for m in metrics:
        tier = classify_performance_tier(m.view_count, m.like_count, m.comment_count)
        cohorts[tier] = cohorts.get(tier, 0) + 1

    avg_engagement = calculate_engagement_rate(total_views, total_likes, total_comments)

    titles = {
        job.youtube_video_id: job.title
        for job in db.scalars(
            select(PublishJob).where(
                PublishJob.youtube_video_id.in_([m.youtube_video_id for m in metrics])
            )
        ).all()
    }

    def _performer(m: VideoMetric) -> dict:
        return {
            "youtube_video_id": m.youtube_video_id,
            "publish_job_id": m.publish_job_id,
            "title": titles.get(m.youtube_video_id, ""),
            "view_count": m.view_count,
            "like_count": m.like_count,
            "comment_count": m.comment_count,
            "engagement_rate": calculate_engagement_rate(m.view_count, m.like_count, m.comment_count),
            "performance_tier": classify_performance_tier(m.view_count, m.like_count, m.comment_count),
        }

    # metrics is already ordered by views desc: head = top, tail = bottom.
    return {
        "total_videos_tracked": len(metrics),
        "total_views": total_views,
        "total_likes": total_likes,
        "total_comments": total_comments,
        "aggregate_engagement_rate": avg_engagement,
        "cohorts": cohorts,
        "top_performers": [_performer(m) for m in metrics[:5]],
        "bottom_performers": [_performer(m) for m in reversed(metrics[5:][-5:])],
    }


@app.post("/api/audio/synthesize-ambient", dependencies=[Depends(require_api_key)])
def synthesize_ambient_route(payload: dict):
    """Synthesize a harmonic ambient BGM audio stem on-demand."""
    from app.services.audio_mixer import synthesize_ambient_pad_bgm
    from uuid import uuid4

    dur = float(payload.get("duration_seconds") or 15.0)
    mood = str(payload.get("mood") or "ambient_explainer")
    stem_name = f"ambient_{mood}_{uuid4().hex[:8]}.aac"
    out_path = settings.data_dir / "music" / stem_name

    synthesize_ambient_pad_bgm(out_path, duration_seconds=dur, mood=mood)
    return {
        "status": "synthesized",
        "mood": mood,
        "duration_seconds": dur,
        "file_path": str(out_path),
        "file_name": stem_name,
    }


@app.post("/api/projects", status_code=202, dependencies=[Depends(require_api_key)])
def create_video_project(payload: VideoProjectCreateRequest, db: Session = Depends(get_db)):
    if not payload.confirm_pexels_license:
        raise HTTPException(403, "Review https://www.pexels.com/license/ and confirm the license")
    if payload.auto_discover_trend and not settings.youtube_data_api_key:
        raise HTTPException(422, "Automatic trend discovery requires YOUTUBE_DATA_API_KEY")
    existing = db.scalar(select(VideoProject).where(VideoProject.project_key == payload.project_key))
    if existing is not None:
        same = (payload.auto_discover_trend and existing.auto_discover_trend and existing.trend_query == payload.trend_query.strip()) or (not payload.auto_discover_trend and not existing.auto_discover_trend and existing.topic == payload.topic.strip())
        same = same and existing.trend_max_results == payload.trend_max_results and existing.video_format == payload.video_format and existing.target_seconds == payload.target_seconds and existing.scene_count == payload.scene_count and existing.audience == payload.audience and existing.tone == payload.tone and existing.confirm_pexels_license == payload.confirm_pexels_license and existing.confirm_pexels_repeat_use == payload.confirm_pexels_repeat_use and existing.use_voiceover == payload.use_voiceover and existing.review_required == payload.review_required
        if not same:
            raise HTTPException(409, "project_key already exists with different settings")
        return {**_project_summary(existing, db), "idempotent_replay": True}
    project = VideoProject(project_key=payload.project_key, topic=payload.topic.strip(), auto_discover_trend=payload.auto_discover_trend, trend_query=payload.trend_query.strip(), trend_max_results=payload.trend_max_results, video_format=payload.video_format, target_seconds=payload.target_seconds, audience=payload.audience, tone=payload.tone, scene_count=payload.scene_count, confirm_pexels_license=True, confirm_pexels_repeat_use=payload.confirm_pexels_repeat_use, use_voiceover=payload.use_voiceover, review_required=payload.review_required, status="queued")
    db.add(project)
    db.commit()
    db.refresh(project)
    return {**_project_summary(project, db), "idempotent_replay": False}


@app.get("/api/projects", dependencies=[Depends(require_api_key)])
def list_video_projects(db: Session = Depends(get_db), limit: int = 30):
    projects = db.scalars(select(VideoProject).order_by(VideoProject.id.desc()).limit(max(1, min(limit, 100)))).all()
    return {"count": len(projects), "items": [_project_summary(p, db) for p in projects]}


@app.get("/api/projects/{project_id}", dependencies=[Depends(require_api_key)])
def get_video_project(project_id: int, db: Session = Depends(get_db)):
    project = db.get(VideoProject, project_id)
    if project is None:
        raise HTTPException(404, "Video project not found")
    return _project_summary(project, db)


@app.post("/api/projects/{project_id}/retry", dependencies=[Depends(require_api_key)])
def retry_video_project(project_id: int, payload: VideoProjectRetryRequest, db: Session = Depends(get_db)):
    project = db.get(VideoProject, project_id)
    if project is None:
        raise HTTPException(404, "Video project not found")
    if project.status != "failed":
        raise HTTPException(409, "Only failed projects can be retried")
    if project.attempts >= settings.worker_max_attempts:
        raise HTTPException(409, "Configured project retry limit has been reached")
    project.status = "queued"
    project.error = ""
    project.started_at = None
    project.completed_at = None
    project.render_job_id = None
    project.thumbnail_path = ""
    project.updated_at = utcnow()
    db.commit()
    db.refresh(project)
    return _project_summary(project, db)


@app.post("/api/projects/{project_id}/sync-memory", dependencies=[Depends(require_api_key)])
def sync_video_project_memory(project_id: int, db: Session = Depends(get_db)):
    project = db.get(VideoProject, project_id)
    if project is None:
        raise HTTPException(404, "Video project not found")
    if project.status != "completed":
        raise HTTPException(409, "Only completed projects can be written to Memora")
    result = sync_project_memory(project_id, db)
    db.refresh(project)
    return {**_project_summary(project, db), "memora_sync": result}


@app.get("/api/projects/{project_id}/thumbnail", dependencies=[Depends(require_api_key)])
def download_project_thumbnail(project_id: int, db: Session = Depends(get_db)):
    project = db.get(VideoProject, project_id)
    if project is None or not project.thumbnail_path:
        raise HTTPException(404, "Project thumbnail not found")
    path = Path(project.thumbnail_path).resolve()
    if settings.render_dir.resolve() not in path.parents or not path.is_file():
        raise HTTPException(404, "Project thumbnail is unavailable")
    return FileResponse(path, media_type="image/jpeg", filename=f"{project.project_key}-thumbnail.jpg")


@app.get("/api/projects/{project_id}/captions", dependencies=[Depends(require_api_key)])
def download_project_captions(project_id: int, db: Session = Depends(get_db)):
    project = db.get(VideoProject, project_id)
    if project is None or project.status != "completed":
        raise HTTPException(404, "Project captions not found")
    path = (
        settings.data_dir / "subtitles"
        / f"project-{project.id}-attempt-{project.attempts}.srt"
    ).resolve()
    captions_root = (settings.data_dir / "subtitles").resolve()
    if captions_root not in path.parents or not path.is_file():
        raise HTTPException(404, "Project captions are unavailable")
    return FileResponse(
        path,
        media_type="application/x-subrip",
        filename=f"{project.project_key}-captions.srt",
    )


@app.get("/api/projects/{project_id}/captions.ass", dependencies=[Depends(require_api_key)])
def download_project_ass_captions(project_id: int, db: Session = Depends(get_db)):
    project = db.get(VideoProject, project_id)
    if project is None or project.status != "completed":
        raise HTTPException(404, "Project captions not found")
    path = (
        settings.data_dir / "subtitles"
        / f"project-{project.id}-attempt-{project.attempts}.ass"
    ).resolve()
    captions_root = (settings.data_dir / "subtitles").resolve()
    if captions_root not in path.parents or not path.is_file():
        raise HTTPException(404, "Project ASS captions are unavailable")
    return FileResponse(
        path,
        media_type="text/x-ssa; charset=utf-8",
        filename=f"{project.project_key}-captions.ass",
    )


@app.post("/api/discover", dependencies=[Depends(require_api_key)])
def discover(payload: DiscoveryRequest):
    query = payload.query.strip()
    if not query:
        raise HTTPException(422, "query must not be blank")
    try:
        items = discover_youtube_videos(query, payload.max_results, payload.order)
    except Exception as exc:
        log.error("YouTube discovery failed (error_type=%s)", type(exc).__name__)
        raise HTTPException(502, "YouTube discovery failed; check server logs and provider configuration") from None
    # Results are leads only: no media is downloaded and rights remain unverified.
    ranked = rank_candidates(items)
    return {"query": query, "count": len(ranked), "items": ranked, "score_note": "heuristic ranking; discovery is not permission"}


@app.post("/api/sources", dependencies=[Depends(require_api_key)])
def create_source(payload: SourceCreate, db: Session = Depends(get_db)):
    source = Source(**payload.model_dump())
    if source.repeat_use_allowed:
        if not source_is_publishable(source):
            raise HTTPException(422, "Repeat-use permission requires verified license/permission evidence")
        source.repeat_use_reviewed_at = utcnow()
    db.add(source)
    db.commit()
    db.refresh(source)
    return {"id": source.id, "status": source.status, "rights_verified": source.rights_verified}


@app.get("/api/sources", dependencies=[Depends(require_api_key)])
def list_sources(db: Session = Depends(get_db)):
    rows = db.scalars(select(Source).order_by(Source.id.desc()).limit(200)).all()
    return [{"id": s.id, "title": s.title, "source_url": s.source_url, "platform": s.platform,
             "creator": s.creator, "license_name": s.license_name,
             "permission_reference": s.permission_reference, "rights_verified": s.rights_verified,
             "repeat_use_allowed": s.repeat_use_allowed,
             "repeat_use_reviewed_at": s.repeat_use_reviewed_at,
             "repeat_use_review_notes": s.repeat_use_review_notes,
             "status": s.status, "notes": s.notes}
            for s in rows]


@app.post("/api/sources/{source_id}/repeat-use-review", dependencies=[Depends(require_api_key)])
def review_source_repeat_use(
    source_id: int,
    payload: RepeatUseReviewRequest,
    db: Session = Depends(get_db),
):
    source = db.get(Source, source_id)
    if source is None:
        raise HTTPException(404, "Source not found")
    if payload.repeat_use_allowed and not source_is_publishable(source):
        raise HTTPException(409, "Repeat-use permission requires an existing verified license/permission record")
    source.repeat_use_allowed = payload.repeat_use_allowed
    source.repeat_use_reviewed_at = utcnow()
    source.repeat_use_review_notes = payload.review_notes
    db.commit()
    db.refresh(source)
    return {
        "source_id": source.id,
        "repeat_use_allowed": source.repeat_use_allowed,
        "repeat_use_reviewed_at": source.repeat_use_reviewed_at,
        "repeat_use_review_notes": source.repeat_use_review_notes,
    }


@app.post("/api/assets/upload", dependencies=[Depends(require_api_key)])
async def upload_asset(file: UploadFile = File(...), title: str = "Untitled asset",
                       source_id: int | None = None, db: Session = Depends(get_db)):
    allowed = {".mp4", ".mov", ".mkv", ".webm", ".m4v"}
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in allowed:
        raise HTTPException(415, "Unsupported media extension")
    source = db.get(Source, source_id) if source_id else None
    if source_id and source is None:
        raise HTTPException(404, "Source not found")
    if source and not source_is_publishable(source):
        raise HTTPException(403, "Source rights are not verified with a license or permission reference")
    destination = (settings.media_dir / (uuid4().hex + suffix)).resolve()
    if settings.media_dir.resolve() not in destination.parents:
        raise HTTPException(400, "Invalid media path")
    max_bytes = settings.max_upload_mb * 1024 * 1024
    size = 0
    try:
        with destination.open("wb") as target:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > max_bytes:
                    raise HTTPException(413, "Upload exceeds MAX_UPLOAD_MB")
                target.write(chunk)
    except Exception:
        destination.unlink(missing_ok=True)
        raise
    finally:
        await file.close()
    try:
        meta = await run_in_threadpool(probe_media, destination)
    except Exception as exc:
        destination.unlink(missing_ok=True)
        log.error("Media probe failed (error_type=%s)", type(exc).__name__)
        raise HTTPException(422, "Media probe failed; upload a valid video file") from None
    if meta["width"] <= 0 or meta["height"] <= 0 or meta["duration_seconds"] <= 0:
        destination.unlink(missing_ok=True)
        raise HTTPException(422, "Uploaded file must contain a readable video stream with positive duration")
    asset = Asset(
        source_id=source_id,
        title=title[:300],
        file_path=str(destination),
        rights_verified=bool(source and source_is_publishable(source)),
        duration_seconds=float(meta.get("duration_seconds") or 0.0),
        width=int(meta.get("width") or 0),
        height=int(meta.get("height") or 0),
    )
    db.add(asset)
    db.commit()
    db.refresh(asset)
    record_media_file(
        DOWNLOAD,
        destination,
        source_ref=f"asset:{asset.id}",
        mime_type=f"video/{suffix.lstrip('.')}",
        duration_seconds=asset.duration_seconds,
        width=asset.width,
        height=asset.height,
    )
    return {"id": asset.id, "title": asset.title, **meta, "rights_verified": asset.rights_verified}


@app.get("/api/assets", dependencies=[Depends(require_api_key)])
def list_assets(db: Session = Depends(get_db)):
    rows = db.scalars(select(Asset).order_by(Asset.id.desc()).limit(200)).all()
    return [{"id": a.id, "title": a.title, "duration_seconds": a.duration_seconds,
             "width": a.width, "height": a.height, "rights_verified": a.rights_verified}
            for a in rows]


@app.post("/api/render", status_code=202, dependencies=[Depends(require_api_key)])
def create_render(payload: RenderRequest, db: Session = Depends(get_db)):
    asset = db.get(Asset, payload.asset_id)
    if asset is None:
        raise HTTPException(404, "Asset not found")
    source = db.get(Source, asset.source_id) if asset.source_id else None
    if not asset.rights_verified or not source_is_publishable(source):
        raise HTTPException(403, "Asset requires a verified license or permission record")
    if asset.duration_seconds <= 0:
        raise HTTPException(422, "Asset duration could not be verified by FFprobe")
    clip_end = payload.trim_end_seconds if payload.trim_end_seconds is not None else asset.duration_seconds
    if clip_end > asset.duration_seconds + 0.05:
        raise HTTPException(422, "trim_end_seconds exceeds the source media duration")
    clip_length = clip_end - payload.trim_start_seconds
    if clip_length <= 0:
        raise HTTPException(422, "Trim range has no positive duration")
    if clip_length > settings.max_render_seconds:
        raise HTTPException(422, "Requested render exceeds MAX_RENDER_SECONDS")
    for segment in payload.subtitle_segments:
        if segment.end_seconds > clip_length:
            raise HTTPException(422, "Subtitle times must fit inside the trimmed clip")
    options = payload.model_dump(mode="json", exclude={"asset_id", "preset", "content_pack_id"})
    if payload.content_pack_id is not None:
        raise HTTPException(410, "VyralX renders are subtitle-only; content-pack voiceovers are disabled")
    job = RenderJob(
        asset_id=asset.id,
        preset=payload.preset,
        status="queued",
        options_json=json.dumps(options, ensure_ascii=False),
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    return {
        "job_id": job.id,
        "status": job.status,
        "message": "Queued for the VyralX worker; poll GET /api/render for status",
    }


@app.get("/api/render/{job_id}/download", dependencies=[Depends(require_api_key)])
def download_render(job_id: int, db: Session = Depends(get_db)):
    job = db.get(RenderJob, job_id)
    if job is None or job.status != "completed" or not job.output_path:
        raise HTTPException(404, "Completed render is unavailable")
    path = Path(job.output_path).resolve()
    if settings.render_dir.resolve() not in path.parents or not path.is_file():
        raise HTTPException(404, "Rendered video file is unavailable")
    return FileResponse(path, media_type="video/mp4", filename=f"vyralx-render-{job.id}.mp4")

@app.get("/api/render", dependencies=[Depends(require_api_key)])
def list_renders(db: Session = Depends(get_db)):
    rows = db.scalars(select(RenderJob).order_by(RenderJob.id.desc()).limit(100)).all()
    return [{"id": j.id, "asset_id": j.asset_id, "preset": j.preset, "status": j.status,
             "output_path": j.output_path, "attempts": j.attempts, "error": j.error,
             "created_at": j.created_at, "started_at": j.started_at,
             "completed_at": j.completed_at} for j in rows]


@app.post("/api/publish", dependencies=[Depends(require_api_key)])
def queue_publish(payload: PublishRequest, db: Session = Depends(get_db)):
    asset = db.get(Asset, payload.asset_id)
    if asset is None:
        raise HTTPException(404, "Asset not found")
    if not payload.confirm_rights or not asset.rights_verified:
        raise HTTPException(403, "Explicit rights confirmation and a verified source record are required")
    render = db.get(RenderJob, payload.render_job_id)
    if (
        render is None
        or render.asset_id != asset.id
        or render.status != "completed"
        or not Path(render.output_path).is_file()
    ):
        raise HTTPException(409, "Select a completed render belonging to this asset")
    privacy_status = payload.privacy_status or settings.youtube_default_privacy
    if payload.scheduled_at and privacy_status != "private":
        raise HTTPException(422, "Scheduled YouTube videos must use private privacy with publishAt")
    scheduled_at = payload.scheduled_at.isoformat().replace("+00:00", "Z") if payload.scheduled_at else ""
    source = db.get(Source, asset.source_id) if asset.source_id else None
    if not source_is_publishable(source):
        raise HTTPException(403, "Current source record does not contain verified rights evidence")
    try:
        render_sources = verified_render_sources(render, db)
    except ValueError as exc:
        raise HTTPException(403, str(exc)) from None
    blockers = find_repeat_use_blockers(render_sources, db)
    if blockers:
        blocked_ids = ", ".join(str(item["source_id"]) for item in blockers)
        raise HTTPException(
            409,
            "Repeat-use permission is not currently approved for previously published source ID(s): "
            + blocked_ids + ". Review the source evidence and explicitly record the repeat-use decision first.",
        )
    publish_description = append_stock_attribution(payload.description, render_sources)
    job = PublishJob(asset_id=asset.id, render_job_id=render.id, title=payload.title,
                     description=publish_description, tags_json=json.dumps(payload.tags[:30]),
                     privacy_status=privacy_status, scheduled_at=scheduled_at, status="pending_approval")
    db.add(job)
    db.commit()
    db.refresh(job)
    return {"job_id": job.id, "status": job.status,
            "note": "Pending operator approval; call the execute endpoint only after reviewing the render and metadata"}


@app.post("/api/publish/{job_id}/execute", status_code=202, dependencies=[Depends(require_api_key)])
def execute_publish(
    job_id: int,
    payload: PublishApprovalRequest,
    db: Session = Depends(get_db),
):
    """Approve a reviewed upload; the separate worker performs the network operation."""
    if not payload.confirm_review:
        raise HTTPException(422, "Explicit review acknowledgment is required before publishing")
    job = db.get(PublishJob, job_id)
    if job is None:
        raise HTTPException(404, "Publish job not found")
    if job.status == "queued":
        return {"job_id": job.id, "status": job.status, "message": "Already queued for the worker"}
    if job.status != "pending_approval":
        raise HTTPException(409, f"Job cannot be approved from status {job.status}")
    if not settings.youtube_upload_enabled:
        raise HTTPException(503, "YouTube publishing is disabled; enable it only after OAuth verification")
    asset = db.get(Asset, job.asset_id)
    render = db.get(RenderJob, job.render_job_id)
    source = db.get(Source, asset.source_id) if asset and asset.source_id else None
    if (
        asset is None or render is None or render.asset_id != asset.id
        or render.status != "completed" or not Path(render.output_path).is_file()
    ):
        raise HTTPException(409, "The selected completed render is missing")
    if not asset.rights_verified or not source_is_publishable(source):
        raise HTTPException(403, "Current source record does not contain verified rights evidence")
    try:
        current_sources = verified_render_sources(render, db)
        refreshed_description = append_stock_attribution(job.description, current_sources)
    except ValueError as exc:
        raise HTTPException(403, str(exc)) from None
    if refreshed_description != job.description:
        job.description = refreshed_description
        job.error = "Stock attribution changed since request creation; review the refreshed description before approval."
        job.updated_at = utcnow()
        db.commit()
        raise HTTPException(
            409,
            "Stock attribution changed since request creation. Review the refreshed description and approve again.",
        )
    result = db.execute(
        update(PublishJob)
        .where(PublishJob.id == job.id, PublishJob.status == "pending_approval")
        .values(status="queued", approved_at=utcnow(), updated_at=utcnow(),
                error="", completed_at=None, started_at=None)
    )
    db.commit()
    if result.rowcount != 1:
        raise HTTPException(409, "Publish job status changed; refresh before approving")
    return {
        "job_id": job.id,
        "status": "queued",
        "message": "Approved; the VyralX worker will upload it if YouTube publishing is enabled",
    }


def _publish_job_summary(job: PublishJob, db: Session):
    try:
        tags = json.loads(job.tags_json or "[]")
    except (TypeError, ValueError):
        tags = []
    if not isinstance(tags, list):
        tags = []
    production_qa = None
    render = db.get(RenderJob, job.render_job_id)
    if render is not None and render.project_id is not None:
        project = db.get(VideoProject, render.project_id)
        content_pack = db.get(ContentPack, project.content_pack_id) if project and project.content_pack_id else None
        if content_pack is not None:
            try:
                pack = json.loads(content_pack.pack_json or "{}")
            except (TypeError, ValueError):
                pack = {}
            if isinstance(pack, dict) and isinstance(pack.get("production_qa"), dict):
                production_qa = pack["production_qa"]
    return {
        "id": job.id,
        "asset_id": job.asset_id,
        "render_job_id": job.render_job_id,
        "title": job.title,
        "description": str(job.description or ""),
        "tags": tags,
        "production_qa": production_qa,
        "privacy_status": job.privacy_status,
        "scheduled_at": job.scheduled_at,
        "status": job.status,
        "attempts": job.attempts,
        "youtube_video_id": job.youtube_video_id,
        "error": job.error,
        "created_at": job.created_at,
        "approved_at": job.approved_at,
        "completed_at": job.completed_at,
    }


@app.get("/api/publish", dependencies=[Depends(require_api_key)])
def list_publish_jobs(db: Session = Depends(get_db)):
    rows = db.scalars(select(PublishJob).order_by(PublishJob.id.desc()).limit(100)).all()
    return [_publish_job_summary(job, db) for job in rows]


@app.post("/api/content/generate", dependencies=[Depends(require_api_key)])
def create_content_pack(payload: ContentGenerationRequest, db: Session = Depends(get_db)):
    """Generate original, editable scripts and a scene plan using the Inference gateway."""
    try:
        pack = generate_content_pack(
            payload.topic,
            video_format=payload.video_format,
            audience=payload.audience,
            tone=payload.tone,
            target_seconds=payload.target_seconds,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except Exception as exc:
        log.error("Content generation failed (error_type=%s)", type(exc).__name__)
        raise HTTPException(502, "Content generation failed; check Inference configuration and logs") from None
    record = ContentPack(
        topic=payload.topic.strip(),
        video_format=payload.video_format,
        status="generated",
        pack_json=json.dumps(pack, ensure_ascii=False),
        provider_model=str(pack.get("provider_model", ""))[:200],
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    return {"id": record.id, "status": record.status, "content_pack": pack}


@app.get("/api/content", dependencies=[Depends(require_api_key)])
def list_content_packs(db: Session = Depends(get_db)):
    rows = db.scalars(select(ContentPack).order_by(ContentPack.id.desc()).limit(100)).all()
    return [
        {"id": row.id, "topic": row.topic, "format": row.video_format,
         "status": row.status, "provider_model": row.provider_model,
         "voiceover_status": row.voiceover_status,
         "content_pack": json.loads(row.pack_json), "created_at": row.created_at}
        for row in rows
    ]


@app.get("/api/agent/manifest", dependencies=[Depends(require_api_key)])
def agent_manifest():
    """Machine-readable VyralX capability and peer contract for FRIDAY."""
    peers = configured_peers()
    return {
        "name": "VyralX",
        "service_id": "vyralx",
        "version": app.version,
        "role": "video_discovery_production_and_youtube_distribution",
        "health_url": "/health",
        "readiness_url": "/ready",
        "integration_status_url": "/api/integrations",
        "authentication": {"schemes": ["Bearer", "X-API-Key"]},
        "project_review_contract": {"version": 1, "persistent_review_required": True,
                                    "blocks_autonomous_publish": True},
        "capabilities": [
            {"id": "universe.task.execute", "method": "POST", "path": "/v1/task/execute"},
            {"id": "universe.task.status", "method": "GET", "path": "/v1/task/{task_id}"},
            {"id": "task.submit", "method": "POST", "path": "/api/v1/tasks"},
            {"id": "task.status", "method": "GET", "path": "/api/v1/tasks/{task_id}"},
            {"id": "discover.youtube", "method": "POST", "path": "/api/discover"},
            {"id": "discover.pexels", "method": "POST", "path": "/api/discover/pexels"},
            {"id": "asset.import.pexels", "method": "POST", "path": "/api/assets/import/pexels"},
            {"id": "content.generate", "method": "POST", "path": "/api/content/generate"},
            {"id": "project.create", "method": "POST", "path": "/api/projects"},
            {"id": "project.status", "method": "GET", "path": "/api/projects/{project_id}"},
            {"id": "project.retry", "method": "POST", "path": "/api/projects/{project_id}/retry"},
            {"id": "project.memory.sync", "method": "POST", "path": "/api/projects/{project_id}/sync-memory"},
            {"id": "project.thumbnail", "method": "GET", "path": "/api/projects/{project_id}/thumbnail"},
            {"id": "render.download", "method": "GET", "path": "/api/render/{job_id}/download"},
            {"id": "thumbnail.create", "method": "POST", "path": "/api/thumbnails"},
            {"id": "youtube.analytics.refresh", "method": "POST", "path": "/api/analytics/refresh"},
            {"id": "source.register", "method": "POST", "path": "/api/sources"},
            {"id": "source.repeat_use.review", "method": "POST", "path": "/api/sources/{source_id}/repeat-use-review"},
            {"id": "asset.import", "method": "POST", "path": "/api/assets/upload"},
            {"id": "video.render", "method": "POST", "path": "/api/render", "asynchronous": True},
            {"id": "video.publish.request", "method": "POST", "path": "/api/publish"},
            {"id": "video.publish.approve", "method": "POST", "path": "/api/publish/{job_id}/execute"},
            {"id": "video.job.retry", "method": "POST", "path": "/api/jobs/{kind}/{job_id}/retry"},
            {"id": "video.publish.resolve_uncertain", "method": "POST", "path": "/api/jobs/publish/{job_id}/resolve"},
            {"id": "mesh.peers", "method": "GET", "path": "/api/peers"},
            {"id": "project.captions.ass", "method": "GET", "path": "/api/projects/{project_id}/captions.ass"},
            {"id": "content.hooks", "method": "POST", "path": "/api/content/hooks"},
            {"id": "content.strategy", "method": "POST", "path": "/api/content/strategy"},
            {"id": "content.coherence", "method": "POST", "path": "/api/content/coherence"},
            {"id": "project.distribution.build", "method": "POST", "path": "/api/projects/{project_id}/distribution"},
            {"id": "project.distribution.get", "method": "GET", "path": "/api/projects/{project_id}/distribution"},
            {"id": "project.security.audit", "method": "POST", "path": "/api/projects/{project_id}/audit"},
            {"id": "analytics.sync", "method": "POST", "path": "/api/analytics/sync"},
            {"id": "analytics.summary", "method": "GET", "path": "/api/analytics/summary"},
            {"id": "audio.ambient.synthesize", "method": "POST", "path": "/api/audio/synthesize-ambient"},
        ],
        "peer_contract": "HTTP JSON authenticated using X-API-Key; paths must be confirmed for each peer",
        "configured_peers": sorted(peers.keys()),
        "publishing_enabled": settings.youtube_upload_enabled,
        "privacy_default": settings.youtube_default_privacy,
        "rights_gate_required": True,
        "sentinel_policy_required_for_publish": settings.sentinel_required_for_publish,
    }


@app.get("/api/agents/health", dependencies=[Depends(require_api_key)])
def agent_health():
    return {
        name: peer_health(name)
        for name in (
            "friday",
            "inference",
            "memora",
            "stratex",
            "forge",
            "cortex",
            "sentinel",
            "intelx",
            "futuris",
            "echo",
            "mediax",
            "datax",
            "gatekeeper",
        )
    }


@app.post("/api/jobs/render/{job_id}/retry", status_code=202, dependencies=[Depends(require_api_key)])
def retry_render_job(job_id: int, db: Session = Depends(get_db)):
    job = db.get(RenderJob, job_id)
    if job is None:
        raise HTTPException(404, "Render job not found")
    if job.status != "failed":
        raise HTTPException(409, "Only failed render jobs can be retried")
    if job.attempts >= settings.worker_max_attempts:
        raise HTTPException(409, "Retry limit reached; inspect the stored error before resetting attempts")
    db.execute(
        update(RenderJob).where(RenderJob.id == job.id, RenderJob.status == "failed")
        .values(status="queued", error="", output_path="", updated_at=utcnow(), completed_at=None)
    )
    db.commit()
    return {"job_id": job.id, "status": "queued"}


@app.post("/api/jobs/publish/{job_id}/retry", status_code=202, dependencies=[Depends(require_api_key)])
def retry_publish_job(job_id: int, db: Session = Depends(get_db)):
    job = db.get(PublishJob, job_id)
    if job is None:
        raise HTTPException(404, "Publish job not found")
    if job.status != "failed":
        raise HTTPException(409, "Only failed publish jobs can be retried")
    if job.attempts >= settings.worker_max_attempts:
        raise HTTPException(409, "Retry limit reached; inspect the stored error before resetting attempts")
    db.execute(
        update(PublishJob).where(PublishJob.id == job.id, PublishJob.status == "failed")
        .values(status="pending_approval", error="", updated_at=utcnow(),
                completed_at=None, approved_at=None)
    )
    db.commit()
    return {"job_id": job.id, "status": "pending_approval",
            "message": "Review the job and approve it again before an external upload"}



@app.post("/api/discover/unsplash", dependencies=[Depends(require_api_key)])
def discover_unsplash_route(payload: dict):
    """Search Unsplash for high-resolution photographs matching video topics."""
    query = str(payload.get("query") or "").strip()
    if not query:
        raise HTTPException(422, "query must not be blank")
    orientation = str(payload.get("orientation") or "portrait").strip()
    per_page = int(payload.get("per_page", 10))
    from app.services.unsplash import search_photos
    try:
        results = search_photos(query, orientation=orientation, per_page=per_page)
        return {"query": query, "count": len(results), "items": results}
    except Exception as exc:
        log.warning("Unsplash search failed: %s", exc)
        raise HTTPException(
            502,
            "Unsplash photo search is temporarily unavailable; try again later or check provider configuration.",
        ) from None


@app.post("/api/assets/import/unsplash", status_code=201, dependencies=[Depends(require_api_key)])
def import_unsplash_route(payload: dict, db: Session = Depends(get_db)):
    """Download an authorized Unsplash photo and register verified source and asset records."""
    photo_id = str(payload.get("photo_id") or "").strip()
    download_url = str(payload.get("download_url") or "").strip()
    if not photo_id or not download_url:
        raise HTTPException(422, "photo_id and download_url are required")
    from app.services.unsplash import import_photo
    try:
        imported = import_photo(
            photo_id,
            download_url,
            title=str(payload.get("title") or f"Unsplash photo {photo_id}"),
            creator=str(payload.get("creator") or ""),
            creator_url=str(payload.get("creator_url") or ""),
        )
    except Exception as exc:
        raise HTTPException(422, f"Unsplash import failed: {exc}") from exc

    source = Source(
        title=imported["title"],
        source_url=imported["source_url"],
        platform="unsplash",
        creator=imported["creator"],
        license_name="Unsplash License",
        permission_reference="https://unsplash.com/license",
        rights_verified=True,
        repeat_use_allowed=bool(payload.get("repeat_use_allowed", False)),
        status="licensed",
    )
    db.add(source)
    db.flush()

    asset = Asset(
        source_id=source.id,
        title=imported["title"],
        file_path=imported["file_path"],
        duration_seconds=0.0,
        width=imported["width"],
        height=imported["height"],
        rights_verified=True,
    )
    db.add(asset)
    db.commit()
    db.refresh(asset)
    record_media_file(
        DOWNLOAD,
        imported["file_path"],
        source_ref=f"unsplash:{source.id}",
        mime_type="image/jpeg",
        width=int(imported["width"] or 0),
        height=int(imported["height"] or 0),
    )
    return {"asset_id": asset.id, "source_id": source.id, "status": "imported", "asset": {"title": asset.title, "path": asset.file_path}}


@app.post("/api/discover/pexels", dependencies=[Depends(require_api_key)])
def discover_pexels(payload: PexelsSearchRequest):
    """Search official Pexels stock footage; candidates remain unverified until import confirmation."""
    try:
        items = search_videos(
            payload.query,
            max_results=payload.max_results,
            orientation=payload.orientation,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except Exception as exc:
        log.error("Pexels discovery failed (error_type=%s)", type(exc).__name__)
        raise HTTPException(502, "Pexels discovery failed; check PEXELS_API_KEY and provider status") from None
    return {
        "provider": "Pexels",
        "query": payload.query,
        "count": len(items),
        "items": items,
        "attribution": "Credit the photographer where possible: https://www.pexels.com/",
        "license_url": "https://www.pexels.com/license/",
    }


@app.post("/api/assets/import/pexels", status_code=201, dependencies=[Depends(require_api_key)])
def import_pexels_asset(payload: PexelsImportRequest, db: Session = Depends(get_db)):
    """Import from Pexels after the operator explicitly confirms license review."""
    if not payload.confirm_license:
        raise HTTPException(
            403,
            "Review https://www.pexels.com/license/ and set confirm_license=true to import this stock clip",
        )
    destination = None
    try:
        imported = import_video_file(
            payload.video_id,
            payload.video_file_id,
            title=payload.title or f"Pexels video {payload.video_id}",
            max_bytes=min(settings.max_upload_mb, settings.max_stock_clip_mb) * 1024 * 1024,
        )
        destination = Path(imported["file_path"])
        source_url = imported["source_url"]
        source = Source(
            title=imported["title"],
            source_url=source_url,
            platform="pexels",
            creator=imported["creator"],
            license_name="Pexels Content License",
            permission_reference="https://www.pexels.com/license/",
            rights_verified=True,
            repeat_use_allowed=payload.confirm_repeat_use,
            repeat_use_reviewed_at=utcnow() if payload.confirm_repeat_use else None,
            repeat_use_review_notes=(
                "Operator confirmed repeat use is allowed by the reviewed Pexels license."
                if payload.confirm_repeat_use else ""
            ),
            status="licensed",
            notes=(
                "Imported via official Pexels API after explicit operator confirmation of the "
                "Pexels license. Credit the creator when possible. Review provider terms for "
                "limitations before publishing."
            ),
        )
        db.add(source)
        db.flush()
        meta = imported["metadata"]
        asset = Asset(
            source_id=source.id,
            title=imported["title"],
            file_path=str(destination),
            rights_verified=True,
            duration_seconds=float(meta.get("duration_seconds") or 0.0),
            width=int(meta.get("width") or 0),
            height=int(meta.get("height") or 0),
        )
        db.add(asset)
        db.commit()
        db.refresh(asset)
        record_media_file(
            DOWNLOAD,
            destination,
            source_ref=f"pexels:{source.id}",
            mime_type="video/mp4",
            duration_seconds=asset.duration_seconds,
            width=asset.width,
            height=asset.height,
        )
        return {
            "asset_id": asset.id,
            "source_id": source.id,
            "title": asset.title,
            "metadata": imported["metadata"],
            "rights_verified": True,
            "creator": imported["creator"],
            "creator_url": imported["creator_url"],
            "source_url": source_url,
            "license_url": "https://www.pexels.com/license/",
            "attribution_notice": "Credit the photographer where possible.",
        }
    except ValueError as exc:
        db.rollback()
        if destination:
            destination.unlink(missing_ok=True)
        raise HTTPException(422, str(exc)) from None
    except Exception as exc:
        db.rollback()
        if destination:
            destination.unlink(missing_ok=True)
        log.error("Pexels import failed (error_type=%s)", type(exc).__name__)
        raise HTTPException(502, "Pexels import failed; check provider configuration and logs") from None

@app.post("/api/content/{content_id}/voiceover", status_code=202, dependencies=[Depends(require_api_key)])
def generate_content_voiceover(content_id: int, db: Session = Depends(get_db)):
    """Retired endpoint retained to return an explicit policy response."""
    record = db.get(ContentPack, content_id)
    if record is None:
        raise HTTPException(404, "Content pack not found")
    raise HTTPException(410, "VyralX renders are subtitle-only; voiceover and narration are disabled")


@app.post("/api/thumbnails", status_code=201, dependencies=[Depends(require_api_key)])
def create_thumbnail(payload: ThumbnailRequest, db: Session = Depends(get_db)):
    job = db.get(RenderJob, payload.render_job_id)
    if job is None:
        raise HTTPException(404, "Render job not found")
    if job.status != "completed" or not job.output_path or not Path(job.output_path).is_file():
        raise HTTPException(409, "Thumbnail extraction requires a completed render")
    try:
        metadata = probe_media(job.output_path)
        duration = float(metadata.get("duration_seconds") or 0)
        if duration <= 0 or payload.timestamp_seconds >= duration:
            raise HTTPException(422, "timestamp_seconds must be earlier than the rendered video duration")
        thumbnail_path = settings.render_dir / ("thumbnail-job-" + str(job.id) + ".jpg")
        extract_thumbnail(job.output_path, thumbnail_path, payload.timestamp_seconds)
    except HTTPException:
        raise
    except Exception as exc:
        log.error("Thumbnail extraction failed (error_type=%s)", type(exc).__name__)
        raise HTTPException(502, "Thumbnail extraction failed; check FFmpeg and logs") from None
    return {
        "render_job_id": job.id,
        "path": "/api/thumbnails/" + str(job.id),
        "download_name": "vyralx-thumbnail-" + str(job.id) + ".jpg",
    }


@app.get("/api/thumbnails/{job_id}", dependencies=[Depends(require_api_key)])
def get_thumbnail(job_id: int):
    path = settings.render_dir / ("thumbnail-job-" + str(job_id) + ".jpg")
    if not path.is_file():
        raise HTTPException(404, "Thumbnail not found; create it with POST /api/thumbnails")
    return FileResponse(path, media_type="image/jpeg", filename="vyralx-thumbnail-" + str(job_id) + ".jpg")


@app.post("/api/analytics/refresh", dependencies=[Depends(require_api_key)])
def refresh_analytics(db: Session = Depends(get_db)):
    """Pull view/like/comment snapshots for VyralX-published videos via YouTube Data API."""
    if not settings.youtube_analytics_enabled:
        raise HTTPException(503, "Analytics is disabled; set YOUTUBE_ANALYTICS_ENABLED=true after configuration")
    jobs = db.scalars(
        select(PublishJob).where(PublishJob.status == "uploaded", PublishJob.youtube_video_id != "")
        .order_by(PublishJob.id.desc()).limit(200)
    ).all()
    by_video = {job.youtube_video_id: job for job in jobs}
    try:
        metrics = fetch_video_metrics(list(by_video))
    except Exception as exc:
        log.error("YouTube analytics refresh failed (error_type=%s)", type(exc).__name__)
        raise HTTPException(502, "Analytics refresh failed; check YouTube Data API configuration and logs") from None
    snapshots = []
    for metric in metrics:
        job = by_video.get(metric["youtube_video_id"])
        if job is None:
            continue
        record = VideoMetric(
            publish_job_id=job.id,
            youtube_video_id=metric["youtube_video_id"],
            view_count=metric["view_count"],
            like_count=metric["like_count"],
            comment_count=metric["comment_count"],
        )
        db.add(record)
        snapshots.append({
            **metric,
            "publish_job_id": job.id,
            "engagements": metric["like_count"] + metric["comment_count"],
            "engagement_per_view": round(
                (metric["like_count"] + metric["comment_count"]) / max(1, metric["view_count"]), 6
            ),
        })
    db.commit()
    return {"snapshots_saved": len(snapshots), "items": snapshots}


@app.get("/api/analytics", dependencies=[Depends(require_api_key)])
def list_analytics(db: Session = Depends(get_db)):
    rows = db.scalars(select(VideoMetric).order_by(VideoMetric.id.desc()).limit(500)).all()
    return [
        {
            "publish_job_id": row.publish_job_id,
            "youtube_video_id": row.youtube_video_id,
            "view_count": row.view_count,
            "like_count": row.like_count,
            "comment_count": row.comment_count,
            "engagements": row.like_count + row.comment_count,
            "engagement_per_view": round(
                (row.like_count + row.comment_count) / max(1, row.view_count), 6
            ),
            "fetched_at": row.fetched_at,
        }
        for row in rows
    ]

 
@app.post("/api/jobs/publish/{job_id}/resolve", dependencies=[Depends(require_api_key)])
def resolve_uncertain_publish(
    job_id: int,
    payload: PublishResolutionRequest,
    db: Session = Depends(get_db),
):
    """Reconcile a worker crash that occurred during a remote upload."""
    job = db.get(PublishJob, job_id)
    if job is None:
        raise HTTPException(404, "Publish job not found")
    if job.status != "uncertain":
        raise HTTPException(409, "Only uncertain uploads can be resolved")
    if payload.decision == "uploaded":
        job.status = "uploaded"
        job.youtube_video_id = payload.youtube_video_id.strip()
        job.error = ""
        job.completed_at = utcnow()
        job.updated_at = utcnow()
        db.commit()
        clear_upload_success_checkpoint(job.id)
        clear_upload_session_checkpoint(job.id)
        return {
            "job_id": job.id,
            "status": job.status,
            "youtube_video_id": job.youtube_video_id,
            "message": "Upload reconciled; metrics can be refreshed later",
        }
    # The operator has confirmed the remote upload did not create a video.
    # Require another explicit approval before the worker performs a new upload.
    job.status = "pending_approval"
    job.error = ""
    job.youtube_video_id = ""
    job.approved_at = None
    job.completed_at = None
    job.updated_at = utcnow()
    db.commit()
    clear_upload_success_checkpoint(job.id)
    clear_upload_session_checkpoint(job.id)
    return {
        "job_id": job.id,
        "status": job.status,
        "message": "Reconciled as not uploaded; review and approve again to retry",
    }


def _agent_task_summary(task: AgentTask) -> dict:
    return {
        "task_id": task.task_id,
        "task_type": task.task_type,
        "correlation_id": task.correlation_id,
        "status": task.status,
        "attempts": task.attempts,
        "error": task.error,
        "created_at": task.created_at,
        "started_at": task.started_at,
        "updated_at": task.updated_at,
        "completed_at": task.completed_at,
    }


def _friday_state(internal_state: str) -> str:
    return {
        "queued": "PENDING",
        "pending_approval": "PENDING",
        "running": "RUNNING",
        "uploading": "RUNNING",
        "resumable": "RUNNING",
        "completed": "SUCCESS",
        "uploaded": "SUCCESS",
        "failed": "ERROR",
        "uncertain": "DEGRADED",
        "cancelled": "CANCELLED",
    }.get(internal_state, "PENDING")


def _redact_authorization_context(value):
    """Keep useful authorization facts while never persisting credential-like values."""
    sensitive_markers = ("token", "secret", "password", "api_key", "apikey", "credential", "private_key", "cookie")
    if isinstance(value, dict):
        cleaned = {}
        for key, child in value.items():
            name = str(key)
            if any(marker in name.lower() for marker in sensitive_markers):
                cleaned[name] = "[REDACTED]"
            else:
                cleaned[name] = _redact_authorization_context(child)
        return cleaned
    if isinstance(value, list):
        return [_redact_authorization_context(item) for item in value[:100]]
    if isinstance(value, str):
        return value[:2000]
    if value is None or isinstance(value, (int, float, bool)):
        return value
    return str(value)[:2000]


def _friday_result(task: AgentTask) -> dict:
    status = _friday_state(task.status)
    result_data = {}
    if task.result_json:
        try:
            parsed = json.loads(task.result_json)
            if isinstance(parsed, dict):
                result_data = parsed
        except ValueError:
            result_data = {}
    start = task.started_at
    end = task.completed_at or task.updated_at
    execution_time_ms = 0
    if start and end:
        if start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        execution_time_ms = max(0, int((end - start).total_seconds() * 1000))
    receipt = None
    if status == "SUCCESS":
        receipt = {
            "requested_action": task.action or task.objective or task.task_type,
            "target": task.target_agent or "vyralx",
            "authorization_decision": "AUTHORIZED",
            "execution_timestamp": (task.completed_at or utcnow()).isoformat(),
            "result": result_data,
            "verification_evidence": {
                "evidence_type": "persisted_agent_task_result",
                "task_row_id": task.id,
                "task_type": task.task_type,
                "final_status": status,
                "completed_at": (task.completed_at or utcnow()).isoformat(),
            },
            "failure_reason": None,
        }
    summary = (
        f"VyralX completed {task.task_type}."
        if status == "SUCCESS"
        else f"VyralX task {task.task_type} is {status.lower()}."
    )
    return {
        "task_id": task.task_id,
        "target_agent": task.target_agent or "vyralx",
        "status": status,
        "final_state": status,
        "result": result_data,
        "summary": summary,
        "error": task.error or None,
        "execution_time_ms": execution_time_ms,
        "created_at": task.created_at.isoformat() if task.created_at else None,
        "started_at": task.started_at.isoformat() if task.started_at else None,
        "completed_at": task.completed_at.isoformat() if task.completed_at else None,
        "receipt": receipt,
        "trace_id": task.trace_id,
        "parent_task_id": task.parent_task_id or None,
        "request_id": task.request_id or None,
        "correlation_id": task.correlation_id,
        "action": task.action,
        "objective": task.objective,
        "capability": task.capability,
        "actor": task.actor,
        "requested_mode": task.requested_mode,
        "progress": 1.0 if status in {"SUCCESS", "ERROR", "CANCELLED", "DEGRADED"} else 0.0,
    }


_TASK_ACTION_ALIASES = {
    "discover.youtube": "discover.youtube",
    "vyralx.discover.youtube": "discover.youtube",
    "youtube.discover": "discover.youtube",
    "discover.pexels": "discover.pexels",
    "vyralx.discover.pexels": "discover.pexels",
    "pexels.discover": "discover.pexels",
    "content.generate": "content.generate",
    "vyralx.content.generate": "content.generate",
    "video.content.generate": "content.generate",
    "project.create": "project.create",
    "vyralx.project.create": "project.create",
    "video.project.create": "project.create",
    "render.create": "render.create",
    "vyralx.render.create": "render.create",
    "video.render": "render.create",
    "publish.request": "publish.request",
    "project.audit": "project.audit",
    "vyralx.project.audit": "project.audit",
    "security.audit": "project.audit",
    "vyralx.publish.request": "publish.request",
    "youtube.publish.request": "publish.request",
}


@app.post("/v1/task/execute", status_code=202, dependencies=[Depends(require_api_key)])
def execute_friday_universe_task(
    envelope: UniverseTaskEnvelope,
    db: Session = Depends(get_db),
):
    """Implement FRIDAY's canonical POST /v1/task/execute task-envelope contract."""
    action_norm = (envelope.action or "").strip().lower()
    if action_norm in ("status", "health", "ping", "report"):
        # A status probe is not a video job. Answering it from the allowlist path
        # would either reject it as an unknown action or queue phantom work, so it
        # is served here with a receipt that names the queue it actually observed.
        queued = db.scalar(select(func.count()).select_from(AgentTask)) or 0
        return JSONResponse(
            status_code=200,
            content={
                "task_id": envelope.task_id,
                "target_agent": "vyralx",
                "status": "SUCCESS",
                "result": {"queued_tasks": int(queued), "endpoint": "/v1/task/execute"},
                "summary": f"VyralX is accepting tasks; {int(queued)} task(s) recorded.",
                "execution_time_ms": 0,
                "receipt": {
                    "requested_action": action_norm,
                    "target": "vyralx",
                    "authorization_decision": "AUTHORIZED",
                    "execution_timestamp": datetime.now(timezone.utc).isoformat(),
                    "result": {"queued_tasks": int(queued)},
                    "verification_evidence": {
                        "source": "vyralx.v1.task.execute",
                        "task_id": envelope.task_id,
                        "queued_tasks": int(queued),
                    },
                    "failure_reason": None,
                },
            },
        )
    if envelope.requested_mode == "sync":
        raise HTTPException(422, "VyralX's durable task endpoint is asynchronous; use requested_mode='async' or 'background'")
    target = envelope.target_agent.strip().lower()
    if target != "vyralx":
        raise HTTPException(422, "target_agent must identify VyralX")
    candidates = [
        envelope.task_type or "",
        envelope.action,
        envelope.capability,
    ]
    resolved_type = next(
        (_TASK_ACTION_ALIASES[item.strip().lower()] for item in candidates
         if item and item.strip().lower() in _TASK_ACTION_ALIASES),
        None,
    )
    if action_norm in {"content.voiceover", "vyralx.content.voiceover"}:
        raise HTTPException(410, "VyralX renders are subtitle-only; voiceover and narration are disabled")
    if resolved_type is None:
        raise HTTPException(
            422,
            "Unsupported VyralX task action/capability; use the allowlisted names in GET /api/agent/manifest",
        )
    task_input = envelope.inputs if envelope.inputs else envelope.payload
    if resolved_type == "project.create":
        try:
            project_request = VideoProjectCreateRequest.model_validate(task_input)
        except Exception as exc:
            from pydantic import ValidationError
            if isinstance(exc, ValidationError):
                raise HTTPException(422, detail=exc.errors()) from None
            raise
        if not project_request.confirm_pexels_license:
            raise HTTPException(403, "Review the Pexels license and explicitly confirm before queuing a video project")
        if project_request.auto_discover_trend and not settings.youtube_data_api_key:
            raise HTTPException(422, "Automatic trend discovery requires YOUTUBE_DATA_API_KEY")
    normalized_input = json.dumps(task_input, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    idem_key = envelope.idempotency_key.strip() if envelope.idempotency_key else f"taskid:{envelope.task_id}"
    stored_action = envelope.action or envelope.objective
    if not stored_action.strip():
        raise HTTPException(422, "action or objective must identify the requested VyralX operation")
    existing = db.scalar(select(AgentTask).where(AgentTask.task_id == envelope.task_id))
    if existing is None:
        existing = db.scalar(select(AgentTask).where(AgentTask.idempotency_key == idem_key))
    if existing is not None:
        if (
            existing.task_type != resolved_type
            or existing.input_json != normalized_input
            or existing.action != stored_action
            or existing.idempotency_key != idem_key
            or existing.target_agent != "vyralx"
        ):
            raise HTTPException(409, "task_id/idempotency_key already exists with different action, target, or input")
        return JSONResponse(
            status_code=202,
            content={
                **_friday_result(existing),
                "status_url": "/v1/task/" + existing.task_id,
                "idempotent_replay": True,
            },
        )

    trace_id = envelope.trace_id or envelope.correlation_id or envelope.task_id
    request_id = envelope.request_id or envelope.correlation_id or envelope.task_id
    authorization_context = _redact_authorization_context(envelope.authorization_context)
    task = AgentTask(
        task_id=envelope.task_id,
        idempotency_key=idem_key,
        task_type=resolved_type,
        input_json=normalized_input,
        authorization_context_json=json.dumps(authorization_context, ensure_ascii=False),
        correlation_id=envelope.correlation_id or trace_id,
        trace_id=trace_id,
        parent_task_id=envelope.parent_task_id or "",
        request_id=request_id,
        actor=envelope.actor,
        capability=envelope.capability,
        objective=envelope.objective,
        trust_level=envelope.trust_level,
        deadline=envelope.deadline or "",
        requested_mode=envelope.requested_mode,
        priority=envelope.priority,
        source_agent=envelope.source_agent,
        target_agent="vyralx",
        action=stored_action,
        status="queued",
    )
    try:
        db.add(task)
        db.commit()
        db.refresh(task)
    except Exception:
        db.rollback()
        existing = db.scalar(select(AgentTask).where(AgentTask.idempotency_key == idem_key))
        if existing is None:
            raise HTTPException(500, "Could not persist VyralX task") from None
        if (
            existing.task_type != resolved_type
            or existing.input_json != normalized_input
            or existing.action != stored_action
            or existing.idempotency_key != idem_key
            or existing.target_agent != "vyralx"
        ):
            raise HTTPException(409, "idempotency_key was concurrently reused with different action, target, or input") from None
        task = existing
    return JSONResponse(
        status_code=202,
        content={
            **_friday_result(task),
            "status_url": "/v1/task/" + task.task_id,
            "idempotent_replay": False,
        },
    )


@app.get("/v1/task/{task_id}", dependencies=[Depends(require_api_key)])
def get_friday_universe_task(task_id: str, db: Session = Depends(get_db)):
    """Return a canonical FRIDAY TaskResult with a verifiable receipt after completion."""
    task = db.scalar(select(AgentTask).where(AgentTask.task_id == task_id))
    if task is None:
        raise HTTPException(404, "VyralX task not found")
    return _friday_result(task)


@app.get("/v1/task/status/{task_id}", dependencies=[Depends(require_api_key)])
def get_friday_universe_task_status(task_id: str, db: Session = Depends(get_db)):
    """Compatibility status route for callers that separate status polling from task IDs."""
    return get_friday_universe_task(task_id, db)


@app.post("/api/v1/tasks", status_code=202, dependencies=[Depends(require_api_key)])
def submit_agent_task(payload: AgentTaskRequest, db: Session = Depends(get_db)):
    """FRIDAY-compatible durable task envelope with idempotent caller-supplied task_id."""
    normalized_input = json.dumps(payload.input, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    existing = db.scalar(select(AgentTask).where(AgentTask.task_id == payload.task_id))
    if existing is not None:
        if existing.task_type != payload.task_type or existing.input_json != normalized_input:
            raise HTTPException(409, "task_id already exists with a different task type or input")
        return {
            **_agent_task_summary(existing),
            "status_url": "/api/v1/tasks/" + existing.task_id,
            "idempotent_replay": True,
        }

    try:
        # Reject malformed task inputs before putting them in the persistent queue.
        if payload.task_type == "discover.youtube":
            DiscoveryRequest.model_validate(payload.input)
        elif payload.task_type == "discover.pexels":
            PexelsSearchRequest.model_validate(payload.input)
        elif payload.task_type == "content.generate":
            ContentGenerationRequest.model_validate(payload.input)
        elif payload.task_type == "project.create":
            VideoProjectCreateRequest.model_validate(payload.input)
        elif payload.task_type == "render.create":
            RenderRequest.model_validate(payload.input)
        elif payload.task_type == "publish.request":
            PublishRequest.model_validate(payload.input)
    except Exception as exc:
        from pydantic import ValidationError
        if isinstance(exc, ValidationError):
            raise HTTPException(422, detail=exc.errors()) from None
        raise

    task = AgentTask(
        task_id=payload.task_id,
        task_type=payload.task_type,
        input_json=normalized_input,
        correlation_id=payload.correlation_id,
        status="queued",
    )
    db.add(task)
    try:
        db.commit()
    except Exception:
        db.rollback()
        existing = db.scalar(select(AgentTask).where(AgentTask.task_id == payload.task_id))
        if existing is None:
            raise HTTPException(500, "Could not persist agent task") from None
        if existing.task_type != payload.task_type or existing.input_json != normalized_input:
            raise HTTPException(409, "task_id concurrently created with different input") from None
        task = existing
    db.refresh(task)
    return {
        **_agent_task_summary(task),
        "status_url": "/api/v1/tasks/" + task.task_id,
        "idempotent_replay": False,
    }


@app.get("/api/v1/tasks/{task_id}", dependencies=[Depends(require_api_key)])
def get_agent_task(task_id: str, db: Session = Depends(get_db)):
    task = db.scalar(select(AgentTask).where(AgentTask.task_id == task_id))
    if task is None:
        raise HTTPException(404, "Agent task not found")
    return {
        **_agent_task_summary(task),
        "result": json.loads(task.result_json or "{}") if task.result_json else {},
    }


@app.get("/api/v1/tasks", dependencies=[Depends(require_api_key)])
def list_agent_tasks(db: Session = Depends(get_db), limit: int = 50):
    limit = max(1, min(limit, 100))
    rows = db.scalars(select(AgentTask).order_by(AgentTask.id.desc()).limit(limit)).all()
    return {"count": len(rows), "items": [_agent_task_summary(task) for task in rows]}


@app.post("/api/v1/tasks/{task_id}/cancel", dependencies=[Depends(require_api_key)])
def cancel_agent_task(
    task_id: str,
    payload: AgentTaskCancelRequest,
    db: Session = Depends(get_db),
):
    task = db.scalar(select(AgentTask).where(AgentTask.task_id == task_id))
    if task is None:
        raise HTTPException(404, "Agent task not found")
    if task.status != "queued":
        raise HTTPException(409, "Only queued tasks can be cancelled")
    result = db.execute(
        update(AgentTask)
        .where(AgentTask.id == task.id, AgentTask.status == "queued")
        .values(status="cancelled", error=payload.reason, updated_at=utcnow(), completed_at=utcnow())
    )
    db.commit()
    if result.rowcount != 1:
        raise HTTPException(409, "Task state changed; refresh before cancelling")
    db.refresh(task)
    return _agent_task_summary(task)


# --- Autonomous Channel Orchestrator Integration ---

@app.post("/api/orchestrator/plan", dependencies=[Depends(require_api_key)])
async def create_weekly_plan():
    """Generate a weekly content plan using the autonomous orchestrator."""
    from app.services.autonomous_orchestrator import autonomous_orchestrator
    try:
        plan = await autonomous_orchestrator.generate_weekly_plan()
        return {
            "status": "PLANNED",
            "week_start": plan.week_start.isoformat(),
            "videos_scheduled": len(plan.ideas),
            "ideas": [
                {"topic": i.topic, "confidence": i.confidence, "source": i.source}
                for i in plan.ideas
            ],
        }
    except Exception as exc:
        raise HTTPException(500, f"Plan generation failed: {exc}")


@app.post("/api/orchestrator/produce", dependencies=[Depends(require_api_key)])
async def produce_video_autonomous(topic: str = "...", angle: str = "..."):
    """Produce a video autonomously from a topic and angle."""
    from app.services.autonomous_orchestrator import autonomous_orchestrator, ContentIdea
    try:
        idea = ContentIdea(topic=topic, angle=angle, confidence=0.7, source="manual")
        result = await autonomous_orchestrator.produce_video(idea)
        return result
    except Exception as exc:
        raise HTTPException(500, f"Video production failed: {exc}")


@app.get("/api/orchestrator/analytics", dependencies=[Depends(require_api_key)])
async def get_channel_analytics():
    """Get channel performance analytics and self-improvement insights."""
    from app.services.autonomous_orchestrator import autonomous_orchestrator
    try:
        metrics = await autonomous_orchestrator.analyze_performance()
        insights = await autonomous_orchestrator.self_improve()
        return {
            "metrics": {
                "total_views": metrics.total_views,
                "avg_retention": metrics.avg_retention,
                "avg_ctr": metrics.avg_ctr,
                "engagement_rate": metrics.engagement_rate,
                "top_video": metrics.top_video_title,
                "top_video_views": metrics.top_video_views,
            },
            "insights": insights,
        }
    except Exception as exc:
        raise HTTPException(500, f"Analytics failed: {exc}")


@app.post("/api/orchestrator/start", dependencies=[Depends(require_api_key)])
async def start_autonomous_loop():
    """Start the autonomous channel management loop."""
    from app.services.autonomous_orchestrator import autonomous_orchestrator
    import asyncio
    try:
        task = asyncio.create_task(autonomous_orchestrator.run_autonomous_loop())
        return {"status": "STARTED", "message": "Autonomous channel orchestrator started"}
    except Exception as exc:
        raise HTTPException(500, f"Failed to start autonomous loop: {exc}")


@app.post("/api/orchestrator/stop", dependencies=[Depends(require_api_key)])
async def stop_autonomous_loop():
    """Stop the autonomous channel management loop."""
    from app.services.autonomous_orchestrator import autonomous_orchestrator
    try:
        await autonomous_orchestrator.stop()
        return {"status": "STOPPED", "message": "Autonomous channel orchestrator stopped"}
    except Exception as exc:
        raise HTTPException(500, f"Failed to stop autonomous loop: {exc}")


# --- Routers below declare absolute paths (e.g. /api/v1/vyralx/...). ---
# Mount them at the root; adding prefix="/api/v1" produced /api/v1/api/v1/... .
# --- Viral Predictor Integration ---
app.include_router(viral_predictor_router)

# --- Channel Growth Strategy Integration ---
app.include_router(channel_growth_strategy_router)

# --- Full Pipeline Engine Integration ---
app.include_router(full_pipeline_router)

# --- Visual Content Synthesis Integration ---
app.include_router(synthesis_router)

# --- Personalized Recommendation Integration ---
app.include_router(recommendation_router)

# --- Multilingual Content Translator Integration ---
app.include_router(translator_router)

# --- Video Analytics Dashboard Integration ---
app.include_router(analytics_router)

# --- Content Calendar Manager Integration ---
app.include_router(calendar_router)

# --- Creator Monetization Engine Integration ---
app.include_router(monetization_router)

# --- Audience Growth Predictor Integration ---
app.include_router(growth_router)

# --- Creator Collaboration Manager Integration ---
app.include_router(collab_router)
app.include_router(diagram_router)  # /api/v1/diagrams/* (self-contained HTML+SVG)

# --- Thumbnail Optimizer Integration ---
from app.services.thumbnail_optimizer import router as thumbnail_router
app.include_router(thumbnail_router, prefix="/api/v1")

# --- Content A/B Tester Integration ---
from app.services.content_ab_tester import router as ab_tester_router
app.include_router(ab_tester_router, prefix="/api/v1")

# --- Content Performance Analyzer Integration ---
from app.services.content_performance_analyzer import router as content_perf_router
app.include_router(content_perf_router, prefix="/api/v1", tags=["Content Performance"])

# --- Creator Economy Analyzer Integration ---
from app.services.creator_economy_analyzer import router as creator_economy_router
app.include_router(creator_economy_router, prefix="/api/v1", tags=["Creator Economy"])

# --- Audience Attention Predictor Integration ---
from app.services.audience_attention_predictor import router as attention_router
app.include_router(attention_router, prefix="/api/v1", tags=["Audience Attention"])

# --- Content Recommendation Explainer Integration ---
from app.services.content_recommendation_explainer import router as explainer_router
app.include_router(explainer_router, prefix="/api/v1", tags=["Recommendation Explainer"])

# --- Content Moderation Engine Integration ---
from app.services.content_moderation_engine import router as moderation_router
app.include_router(moderation_router, prefix="/api/v1", tags=["Content Moderation"])

# --- Creator Collaboration Matcher Integration ---
from app.services.creator_collaboration_matcher import router as collab_matcher_router
app.include_router(collab_matcher_router, prefix="/api/v1", tags=["Creator Collaboration"])

# --- Subscriber Retention Predictor Integration ---
from app.services.subscriber_retention_predictor import router as retention_router
app.include_router(retention_router, prefix="/api/v1")

# --- Real Media & Growth Engines (ClaudeAds, TopRank, OpenHiggsfield, Hyperframes) ---
from app.services.real_media_routes import router as real_media_router
app.include_router(real_media_router, prefix="/api/v1/vyralx")

# --- IG Corpus Channel Strategy Integration (TASK-IG3-VYR-01) ---
from app.services.channel_strategy import router as channel_strategy_router
app.include_router(channel_strategy_router, prefix="/api/v1", tags=["IG Corpus Strategy"])
# --- IG Corpus Stick-Figure Explainer Integration (TASK-IG3-VYR-02) ---
from app.services.stick_figure import router as stick_figure_router
app.include_router(stick_figure_router, prefix="/api/v1", tags=["IG Corpus Stick Figure"])
# --- What-If Narrated Story Integration (TASK-VYR-069) ---
from app.services.what_if import router as what_if_router
app.include_router(what_if_router, prefix="/api/v1", tags=["What-If Narrated Story"])
# --- IG Corpus Reddit Story Sourcing Integration (TASK-IG3-VYR-03) ---
from app.services.reddit_trends import router as reddit_trends_router
app.include_router(reddit_trends_router, prefix="/api/v1", tags=["IG Corpus Reddit Trends"])
# --- IG Corpus Competitor-Ad Intelligence Integration (TASK-IG3-VYR-04) ---
from app.services.competitor_ads import router as competitor_ads_router
app.include_router(competitor_ads_router, prefix="/api/v1", tags=["IG Corpus Competitor Ads"])
# --- IG Corpus Take Verification Integration (TASK-IG3-VYR-05) ---
from app.services.take_verification import router as take_verification_router
app.include_router(take_verification_router, prefix="/api/v1", tags=["IG Corpus Take Verification"])
# --- IG Corpus Motion Templates Integration (TASK-IG3-VYR-07) ---
from app.services.motion_templates import router as motion_templates_router
app.include_router(motion_templates_router, prefix="/api/v1", tags=["IG Corpus Motion Templates"])
# --- IG Corpus Idea Generator Integration (TASK-IG3-VYR-08) ---
from app.services.idea_generator import router as idea_generator_router
app.include_router(idea_generator_router, prefix="/api/v1", tags=["IG Corpus Idea Generator"])
# --- IG Corpus Production Rules Integration (TASK-IG3-VYR-09) ---
from app.services.production_rules import router as production_rules_router
app.include_router(production_rules_router, prefix="/api/v1", tags=["IG Corpus Production Rules"])
