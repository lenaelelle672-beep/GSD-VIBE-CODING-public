/* ═══════════════════════════════════════════════════
   GSD Enterprise Agent Companion HUD
   Project command center + task companion board
   ═══════════════════════════════════════════════════ */

const STAGES = ["BOOT","GRAPHIFY","PLANNING","NEGOTIATING","BUILDING","EVALUATING","INVESTIGATING","DONE"];
const STAGE_ALIASES = {
    INITIALIZING: 'BOOT',
    TEST_WRITING: 'EVALUATING',
    TESTING: 'EVALUATING',
    FAILED: 'INVESTIGATING',
    FAILURE: 'INVESTIGATING',
    SWARM_FAILED: 'INVESTIGATING',
    SHIPPED: 'DONE',
    SWARM_END: 'DONE',
};
const STAGE_PROGRESS = {BOOT:5,GRAPHIFY:15,PLANNING:25,NEGOTIATING:40,BUILDING:60,EVALUATING:80,INVESTIGATING:85,DONE:100};
const ROBOT_MAP = {
    BOOT:      {emoji:'🤖', cls:'robot-boot'},
    GRAPHIFY:  {emoji:'📡', cls:'robot-plan'},
    PLANNING:  {emoji:'⚙️', cls:'robot-plan'},
    NEGOTIATING:{emoji:'🤝', cls:'robot-plan'},
    BUILDING:  {emoji:'🔨', cls:'robot-build'},
    EVALUATING:{emoji:'🔍', cls:'robot-eval'},
    INVESTIGATING:{emoji:'⚠️', cls:'robot-error'},
    DONE:      {emoji:'✅', cls:'robot-done'},
};

const AGENT_IDENTITIES = [
    {name:'棱镜 Agent', glyph:'◆', tone:'violet'},
    {name:'脉冲 Agent', glyph:'✦', tone:'blue'},
    {name:'轨道 Agent', glyph:'◌', tone:'cyan'},
    {name:'矩阵 Agent', glyph:'⊞', tone:'green'},
    {name:'信标 Agent', glyph:'▲', tone:'amber'},
    {name:'向量 Agent', glyph:'↗', tone:'coral'},
    {name:'晶格 Agent', glyph:'◇', tone:'violet'},
    {name:'中继 Agent', glyph:'⌁', tone:'blue'},
];

const STAGE_META = {
    BOOT: {label:'召唤中', mood:'待机', action:'正在唤醒任务伙伴', gear:'✨', next:'等待任务拆解和上下文注入'},
    GRAPHIFY: {label:'侦查图谱', mood:'扫描', action:'正在扫描项目结构和依赖图谱', gear:'📡', next:'输出候选修改范围'},
    PLANNING: {label:'规划中', mood:'思考', action:'正在拆解需求、整理 PRD/Phase', gear:'💭', next:'形成可执行计划'},
    NEGOTIATING: {label:'协商中', mood:'对齐', action:'正在协商验收标准和边界', gear:'🤝', next:'锁定任务 contract'},
    BUILDING: {label:'构建中', mood:'专注', action:'正在修改代码或生成实现', gear:'🔧', next:'完成变更后进入验证'},
    EVALUATING: {label:'验收中', mood:'自检', action:'正在运行测试/验收检查', gear:'🛡️', next:'汇总证据并判定结果'},
    INVESTIGATING: {label:'需关注', mood:'受阻', action:'遇到错误，正在定位阻塞原因', gear:'💨', next:'需要修复或人工介入'},
    DONE: {label:'已交付', mood:'进化', action:'任务已完成，等待归档或复盘', gear:'🏅', next:'沉淀证据和经验'},
};

function stableHash(text){
    let h = 0;
    for(let i=0;i<text.length;i++) h = ((h << 5) - h + text.charCodeAt(i)) | 0;
    return Math.abs(h);
}

function normalizeStage(stage){
    const normalized = String(stage || 'BOOT').toUpperCase();
    if(STAGE_ALIASES[normalized]) return STAGE_ALIASES[normalized];
    return STAGES.includes(normalized) ? normalized : 'BOOT';
}

function getAgentForTask(taskId){
    return AGENT_IDENTITIES[stableHash(taskId || 'SYS') % AGENT_IDENTITIES.length];
}

function getAgentLevel(task){
    const stage = normalizeStage(task.stage);
    if(task.status === 'done' || (task.score || 0) >= 90) return 3;
    if(stage === 'EVALUATING' || (task.score || 0) >= 60) return 2;
    if(['NEGOTIATING','BUILDING'].includes(stage)) return 1;
    return 0;
}

function latestUsefulLog(task){
    const logs = (task.logs || []).filter(l => l.msg && l.msg.trim());
    return logs.length ? logs[logs.length - 1] : null;
}

function taskRisk(task){
    if(isBackendIdleCachedTask(task)) return {label:'失联', cls:'risk-high'};
    const latest = (latestUsefulLog(task)?.msg || '').toLowerCase();
    const stage = normalizeStage(task.stage);
    if(task.status === 'error' || stage === 'INVESTIGATING') return {label:'高', cls:'risk-high'};
    if(latest.includes('error') || latest.includes('失败') || latest.includes('崩毁') || latest.includes('rollback')) return {label:'高', cls:'risk-high'};
    if(['BUILDING','EVALUATING'].includes(stage)) return {label:'中', cls:'risk-mid'};
    return {label:'低', cls:'risk-low'};
}

function companionRole(task){
    const stage = normalizeStage(task.stage);
    if(task.current_agent) return task.current_agent;
    if(stage === 'EVALUATING') return 'Quality Guard';
    if(stage === 'BUILDING') return 'Builder Agent';
    if(['PLANNING','GRAPHIFY'].includes(stage)) return 'Planner Scout';
    return 'GSD Companion';
}

function nextStepFor(task){
    if(isBackendIdleCachedTask(task)) return '后端已待机，此卡片是本地缓存；可重试、删除或清空看板缓存';
    if(task.status === 'error') return '查看阻塞原因，准备重试或人工介入';
    return (STAGE_META[normalizeStage(task.stage)] || STAGE_META.BOOT).next;
}

// ══════════════════════════════════════════
// PROJECT MANAGER
// ══════════════════════════════════════════
class ProjectManager {
    constructor() {
        this.projects = {};
        this.activeTab = null;
        this.boundProject = '__auto__';
        this.stats = {total:0, done:0, fail:0};
        this.load();
    }
    createProject(name) {
        const id = 'P-' + Date.now().toString(36).toUpperCase();
        this.projects[id] = {name, status:'active', tasks:{}, logs:[], createdAt:new Date().toISOString(), completedAt:null};
        this.save(); return id;
    }
    getOrCreateByName(name) {
        for (const [id, p] of Object.entries(this.projects)) { if (p.name === name) return id; }
        return this.createProject(name);
    }
    activateProject(id) { if(this.projects[id]){this.projects[id].status='active';this.projects[id].completedAt=null;this.save()} }
    standbyProject(id) { if(this.projects[id]){this.projects[id].status='standby';this.save();if(this.activeTab==='proj:'+id)this.activeTab=null} }
    completeProject(id) { if(this.projects[id]){this.projects[id].status='completed';this.projects[id].completedAt=new Date().toISOString();this.save()} }
    ensureTask(projId, taskId) {
        const proj = this.projects[projId]; if (!proj) return;
        // 跨项目去重：如果 task 已存在于其他项目中，不在当前项目重复创建
        if (!proj.tasks[taskId]) {
            const existingProjId = this.findProjectByTask(taskId);
            if (existingProjId && existingProjId !== projId) return this.projects[existingProjId].tasks[taskId];
            proj.tasks[taskId] = {stage:'BOOT', score:null, status:'running', logs:[], prompt:''}; this.stats.total++;
        }
        return proj.tasks[taskId];
    }
    findProjectByTask(taskId) {
        for (const [id, p] of Object.entries(this.projects)) {
            if (p.tasks && p.tasks[taskId]) return id;
        }
        return null;
    }
    updateTaskStage(projId, taskId, stage) {
        const task = this.ensureTask(projId, taskId); if (!task) return;
        stage = normalizeStage(stage);
        const previousStatus = task.status;
        task.stage = stage;
        if (stage === 'DONE' && task.status !== 'done') { task.status = 'done'; this.stats.done++; this.checkProjectCompletion(projId); }
        else if (stage === 'INVESTIGATING' && task.status !== 'error') { task.status = 'error'; this.stats.fail++; }
        else if (!['DONE','INVESTIGATING'].includes(stage) && task.status !== 'running') {
            if (previousStatus === 'done') this.stats.done = Math.max(0, this.stats.done - 1);
            if (previousStatus === 'error') this.stats.fail = Math.max(0, this.stats.fail - 1);
            task.status = 'running';
            task.score = null;
        }
        this.save();
    }
    checkProjectCompletion(projId) {
        const proj = this.projects[projId]; if (!proj) return;
        const tasks = Object.values(proj.tasks);
        if (tasks.length > 0 && tasks.every(t => t.status === 'done')) this.completeProject(projId);
    }
    logToProject(projId, msg, type='normal', tsStr=null) {
        const proj = this.projects[projId]; if (!proj) return;
        if (!Array.isArray(proj.logs)) proj.logs = [];
        const ts = tsStr || timeNow();

        // 防重放阻断：抵御刷新时后端 SSE 的洪水重灌
        if (proj.logs.slice(-50).some(l => l.ts === ts && l.msg === msg)) return false;

        proj.logs.push({ts, msg, type});
        if (proj.logs.length > 50) proj.logs.shift();
        return true;
    }
    save() { try { localStorage.setItem('vib_v5', JSON.stringify({projects:this.projects,bound:this.boundProject,stats:this.stats})); } catch(e){} }
    replaceFromSnapshot(payload) {
        this.projects = (payload?.projects && typeof payload.projects === 'object') ? payload.projects : {};
        this.boundProject = payload?.bound || '__auto__';
        if(this.activeTab?.startsWith('proj:') && !this.projects[this.activeTab.slice(5)]) this.activeTab = null;
        this.recount();
        this.save();
    }
    recount() {
        let tDone = 0, tRun = 0, tFail = 0, tStale = 0, tTotal = 0;
        Object.values(this.projects).forEach(proj => {
            if (proj?.tasks) {
                Object.values(proj.tasks).forEach(t => {
                    tTotal++;
                    if (t.status === 'done') tDone++;
                    else if (t.status === 'running' || t.status === 'idle') tRun++;
                    else if (t.status === 'error') tFail++;
                    else if (t.status === 'stale') tStale++;
                });
            }
        });
        this.stats = { total: tTotal, done: tDone, running: tRun, fail: tFail, stale: tStale };
    }
    load() {
        try {
            const d=JSON.parse(localStorage.getItem('vib_v5')||'{}');
            this.projects=(d.projects && typeof d.projects === 'object') ? d.projects : {};
            this.boundProject=d.bound||'__auto__';

            // [V64 - 霸王纪元修正，抛弃随缘日志扫描，直接动用手术刀]
            Object.entries(this.projects).forEach(([projId, proj]) => {
                if (!proj || typeof proj !== 'object') {
                    delete this.projects[projId];
                    return;
                }
                if (!Array.isArray(proj.logs)) proj.logs = [];
                if (!proj.tasks || typeof proj.tasks !== 'object') proj.tasks = {};
                Object.entries(proj.tasks).forEach(([tid, task]) => {
                        if (!task || typeof task !== 'object') {
                            delete proj.tasks[tid];
                            return;
                        }
                        if (!Array.isArray(task.logs)) task.logs = [];
                        const stage = normalizeStage(task.stage);
                        if (task.status !== 'done' && stage !== 'DONE') task.score = null;
                        if (task.status === 'done' && stage !== 'DONE' && (task.score === null || task.score === undefined)) {
                            task.status = 'running';
                        }
                });
            });

            this.recount();
            this.save();
        } catch(e){}
    }
    activeProjects() { return Object.entries(this.projects).filter(([,p]) => p && p.status === 'active'); }
    standbyProjects() { return Object.entries(this.projects).filter(([,p]) => p && p.status === 'standby'); }
    completedProjects() { return Object.entries(this.projects).filter(([,p]) => p && p.status === 'completed'); }
    findProjectByTask(taskId) { for (const [id, p] of Object.entries(this.projects)) { if (p.tasks && p.tasks[taskId]) return id; } return null; }
}

// ══════════════════════════════════════════
// GLOBALS
// ══════════════════════════════════════════
const PM = new ProjectManager();
let RUNTIME_ENGINE = {status:'UNKNOWN', active_tasks:0};
const $=s=>document.querySelector(s);
const $$=s=>document.querySelectorAll(s);
function esc(t){const d=document.createElement('div');d.textContent=t;return d.innerHTML}
function timeNow(){const n=new Date();return `${String(n.getHours()).padStart(2,'0')}:${String(n.getMinutes()).padStart(2,'0')}:${String(n.getSeconds()).padStart(2,'0')}`}
function isBackendIdleCachedTask(task){ return task?.status === 'stale' || (task?.status === 'running' && RUNTIME_ENGINE.status === 'STANDBY' && Number(RUNTIME_ENGINE.active_tasks || 0) === 0); }
function cachedRunningEntries(proj){ return Object.entries(proj?.tasks || {}).filter(([,t]) => isBackendIdleCachedTask(t)); }
function taskSourceLabel(taskId, task){
    if(String(taskId || '').startsWith('DEMO-')) return '演示任务';
    if(!task?.prompt) return '本地缓存任务';
    return '本地任务缓存';
}
function buildCacheMismatchNotice(proj){
    const cached = cachedRunningEntries(proj);
    if(!cached.length) return '';
    const shown = cached.slice(0, 6);
    const examples = shown.map(([tid, task]) => `${esc(tid)} · ${taskSourceLabel(tid, task)}`).join(' / ');
    const suffix = cached.length > shown.length ? ` / 另 ${cached.length - shown.length} 个` : '';
    return `<div class="cache-mismatch-notice">
        <strong>看板缓存与执行器终态不一致</strong>
        <span>后端引擎当前为 ${esc(RUNTIME_ENGINE.status || 'UNKNOWN')}，active_tasks=${Number(RUNTIME_ENGINE.active_tasks || 0)}；这里的 ${cached.length} 个卡片没有收到 DONE/ERROR 终态，已按“本地残留 / 未收敛”展示，不代表真实执行中。</span>
        <small>${examples}${suffix}</small>
    </div>`;
}
function safeAttr(t){ return esc(String(t ?? '')).replace(/"/g, '&quot;'); }
function safeDomId(t){ return String(t ?? 'task').replace(/[^a-zA-Z0-9_-]/g, '_').slice(0, 80) || 'task'; }
function sanitizeHtml(html){
    const template = document.createElement('template');
    template.innerHTML = html || '';
    const allowedTags = new Set(['a','p','br','hr','ul','ol','li','strong','em','b','i','code','pre','blockquote','table','thead','tbody','tr','th','td','h1','h2','h3','h4','h5','h6']);
    const allowedAttrs = {a: new Set(['href','title']), th: new Set(['colspan','rowspan']), td: new Set(['colspan','rowspan'])};
    const clean = (node) => {
        [...node.children].forEach(clean);
        const tag = node.tagName?.toLowerCase();
        if(!tag) return;
        if(!allowedTags.has(tag)) {
            node.replaceWith(document.createTextNode(node.textContent || ''));
            return;
        }
        [...node.attributes].forEach(attr => {
            const name = attr.name.toLowerCase();
            const value = attr.value.trim().toLowerCase();
            const tagAllowed = allowedAttrs[tag]?.has(name) || false;
            if(!tagAllowed || name.startsWith('on') || value.startsWith('javascript:') || value.startsWith('data:')) node.removeAttribute(attr.name);
        });
        if(tag === 'a' && node.getAttribute('href')) node.setAttribute('rel', 'noopener noreferrer');
    };
    [...template.content.children].forEach(clean);
    return template.innerHTML;
}
function renderMarkdown(text){ return window.marked?.parse ? sanitizeHtml(marked.parse(text || '')) : `<pre>${esc(text || '')}</pre>`; }
function renderMarkdownInline(text){ return window.marked?.parseInline ? sanitizeHtml(marked.parseInline(text || '')) : esc(text || ''); }

// ══════════════════════════════════════════
// CLOCK
// ══════════════════════════════════════════
function startClock(){ const el=$('#sys-clock'); const tick=()=>{el.textContent=timeNow()}; tick(); setInterval(tick,1000); }

// ══════════════════════════════════════════
// STATS
// ══════════════════════════════════════════
function renderStats(){
    $('#st-total').textContent=PM.stats.total;
    $('#st-done').textContent=PM.stats.done;
    $('#st-fail').textContent=PM.stats.fail;
}

// ══════════════════════════════════════════
// TABS
// ══════════════════════════════════════════
function renderTabs(){
    const bar=$('#tab-bar'); bar.innerHTML='';
    PM.activeProjects().forEach(([id,p])=>{
        const unread = (PM.activeTab !== 'proj:'+id) ? Object.values(p.tasks || {}).filter(t=>t && t.status==='running' && !isBackendIdleCachedTask(t)).length : 0;
        const t=document.createElement('div');
        t.className='tab-item'+(PM.activeTab==='proj:'+id?' active':'');
        t.innerHTML=`<span class="tab-dot dot-active"></span>${esc(p.name)}${unread?`<span class="tab-badge">${unread}</span>`:''}
            <button class="pause-btn" data-id="${id}" title="暂停下线">⏸</button>`;
        t.addEventListener('click',(e)=>{
            if(e.target.classList.contains('pause-btn')){PM.standbyProject(e.target.dataset.id);safeRenderAll();return;}
            switchTab('proj:'+id);
        });
        bar.appendChild(t);
    });
    // Standby
    const sb=document.createElement('div');
    sb.className='tab-item tab-special'+(PM.activeTab==='standby'?' active':'');
    sb.innerHTML=`<span class="tab-dot dot-standby"></span>候选区${PM.standbyProjects().length?` (${PM.standbyProjects().length})`:''}`;
    sb.onclick=()=>switchTab('standby'); bar.appendChild(sb);
    // Archive
    const ar=document.createElement('div');
    ar.className='tab-item tab-special'+(PM.activeTab==='archive'?' active':'');
    ar.innerHTML=`<span class="tab-dot dot-archive"></span>归档${PM.completedProjects().length?` (${PM.completedProjects().length})`:''}`;
    ar.onclick=()=>switchTab('archive'); bar.appendChild(ar);
}

function switchTab(tab){ PM.activeTab=tab; safeRenderAll(); }

// ══════════════════════════════════════════
// PROJECT SELECTOR
// ══════════════════════════════════════════
function renderProjectSelect(){
    const sel=$('#proj-select');
    sel.innerHTML='<option value="__auto__">🔄 自动分配</option>';
    PM.activeProjects().forEach(([id,p])=>{
        const opt=document.createElement('option'); opt.value=id; opt.textContent=p.name; sel.appendChild(opt);
    });
    sel.value = PM.boundProject && sel.querySelector(`option[value="${PM.boundProject}"]`) ? PM.boundProject : '__auto__';
}

// ══════════════════════════════════════════
// CONTENT RENDERING
// ══════════════════════════════════════════
function renderContent(){
    const projView=$('#project-view'), sbView=$('#standby-view'), arView=$('#archive-view');
    projView.classList.remove('hidden'); sbView.classList.add('hidden'); arView.classList.add('hidden');

    if(PM.activeTab==='standby'){ projView.classList.add('hidden'); sbView.classList.remove('hidden'); renderStandbyList(); renderLogPanel(null); return; }
    if(PM.activeTab==='archive'){ projView.classList.add('hidden'); arView.classList.remove('hidden'); renderArchiveList(); renderLogPanel(null); return; }

    const projId = PM.activeTab?.startsWith('proj:') ? PM.activeTab.slice(5) : null;
    const proj = projId ? PM.projects[projId] : null;
    if(!proj){ projView.innerHTML='<div class="empty-state"><div class="e-icon">◇</div><p>选择一个项目页签开始...</p></div>'; renderLogPanel(null); return; }

    const tasks = Object.entries(proj.tasks || {});
    const stale = tasks.filter(([,t])=>isBackendIdleCachedTask(t));
    const running = tasks.filter(([,t])=>t.status==='running' && !isBackendIdleCachedTask(t));
    const done = tasks.filter(([,t])=>t.status==='done');
    const errors = tasks.filter(([,t])=>t.status==='error');
    let html = '';
    html += buildCacheMismatchNotice(proj);
    html += buildGroup('⚡','进行中',running,'group-running',projId);
    html += buildGroup('🟠','本地残留 / 未收敛',stale,'group-stale',projId);
    html += buildGroup('✅','已完成',done,'group-done',projId);
    html += buildGroup('❌','出错',errors,'group-error',projId);
    if(tasks.length===0) html='<div class="empty-state"><div class="e-icon">◇</div><p>该项目暂无任务，在左侧启动指令。</p></div>';
    projView.innerHTML=html;

    // Bind group collapse
    projView.querySelectorAll('.group-header').forEach(h=>{ h.addEventListener('click',()=>{ h.classList.toggle('collapsed'); const g=h.nextElementSibling; if(g) g.classList.toggle('collapsed-grid'); }); });
    // Bind overlay dismiss
    projView.querySelectorAll('.pod-overlay.show').forEach(ov=>{ ov.addEventListener('click',()=>ov.classList.add('dismissed')); });
    // Bind expand
    projView.querySelectorAll('.pod-act.act-expand').forEach(btn=>{ btn.addEventListener('click',(e)=>{ e.stopPropagation(); const pod=btn.closest('.task-pod'); const term=pod.querySelector('.pod-term'); term.classList.toggle('expanded'); btn.textContent=term.classList.contains('expanded')?'⬆':'📋'; }); });
    // Bind inject send
    projView.querySelectorAll('.inject-send').forEach(btn=>{ btn.addEventListener('click',(e)=>{ e.stopPropagation(); const pod=btn.closest('.task-pod'); const input=pod.querySelector('.inject-input'); const taskId=pod.dataset.taskid; const projId2=pod.dataset.projid; if(input.value.trim()) doInjectCommand(projId2,taskId,input.value.trim()); input.value=''; }); });
    // Bind retry
    projView.querySelectorAll('.pod-act.act-retry').forEach(btn=>{ btn.addEventListener('click',(e)=>{ e.stopPropagation(); const pod=btn.closest('.task-pod'); const taskId=pod.dataset.taskid; const projId2=pod.dataset.projid; doRetryTask(projId2,taskId); }); });
    // Bind stop/delete without inline handlers so SSE task IDs cannot inject DOM JS
    projView.querySelectorAll('.pod-act.act-stop').forEach(btn=>{ btn.addEventListener('click',(e)=>{ e.stopPropagation(); const pod=btn.closest('.task-pod'); doStopTask(pod.dataset.projid,pod.dataset.taskid); }); });
    projView.querySelectorAll('.pod-act.act-delete').forEach(btn=>{ btn.addEventListener('click',(e)=>{ e.stopPropagation(); const pod=btn.closest('.task-pod'); doDeleteTask(pod.dataset.projid,pod.dataset.taskid); }); });
}

function buildGroup(icon, label, tasks, cls, projId){
    if(tasks.length===0) return '';
    let cards=''; tasks.forEach(([tid,t],i)=>{ cards+=buildPod(tid,t,i,projId); });
    return `<div class="task-group ${cls}"><div class="group-header"><span class="g-chevron">▼</span><span class="g-icon">${icon}</span> ${label}<span class="g-count">${tasks.length}</span></div><div class="group-grid">${cards}</div></div>`;
}

function buildPod(taskId, task, index, projId){
    const stage = normalizeStage(task.stage);
    const safeTaskId = safeAttr(taskId);
    const safeProjId = safeAttr(projId);
    const podDomId = safeDomId(taskId);
    const agent = getAgentForTask(taskId);
    const meta = STAGE_META[stage] || STAGE_META.BOOT;
    const progress = STAGE_PROGRESS[stage] || 0;
    const isDone = task.status==='done', isError = task.status==='error';
    const stale = isBackendIdleCachedTask(task);
    const podCls = isDone?'pod-done':isError?'pod-error':stale?'pod-stale':'';
    const agentLevel = getAgentLevel(task);
    const risk = taskRisk(task);
    const latest = latestUsefulLog(task);
    const currentWork = latest ? latest.msg : meta.action;
    const role = companionRole(task);
    const phase = task.phase || '等待 Phase 锁定';
    const numericScore = Number(task.score);
    const scoreText = Number.isFinite(numericScore) ? `${numericScore}分` : '--';

    let stagesHtml = STAGES.map(s=>{
        let cls='stg'; const idx=STAGES.indexOf(s), curIdx=STAGES.indexOf(stage);
        if(idx<curIdx) cls+=' stg-done'; else if(idx===curIdx) cls+= isError?' stg-error':' stg-active';
        return `<span class="${cls}">${s}</span>`;
    }).join('');

    const keyLogs = (task.logs || []).slice(-4).map(l => `<div class="companion-log-row ${l.type || ''}">
        <span>${l.ts || '--'}</span><b>${formatLongText(l.msg || '', 96)}</b>
    </div>`).join('') || '<div class="companion-log-empty">等待 Agent 回传关键事件...</div>';

    const ovShow = isDone||isError||stale;
    const ovCls = isError?'pod-overlay ov-fail':stale?'pod-overlay ov-stale':'pod-overlay';
    const ovIcon = isDone?'🏅':stale?'🟠':'🚨';
    const ovText = isDone?'任务完成':stale?'未收敛缓存':'需要关注';

    const workText = stale ? '后端当前没有活跃任务；此卡片来自浏览器本地缓存，且没有收到 DONE/ERROR 终态。' : currentWork;

    return `<div class="task-pod companion-card ${podCls} agent-level-${agentLevel}" style="animation-delay:${index*0.06}s" id="pod-${podDomId}" data-taskid="${safeTaskId}" data-projid="${safeProjId}">
        <div class="${ovCls}${ovShow?' show':''}">
            <div class="ov-icon">${ovIcon}</div>
            <div class="ov-text">${ovText}</div>
            <div class="ov-hint">点击查看详情</div>
        </div>
        <div class="pod-head companion-head">
            <div class="agent-mark agent-${agent.tone} stage-${stage.toLowerCase()}" role="img" aria-label="${safeAttr(agent.name)}">
                <span class="agent-orbit agent-orbit-a" aria-hidden="true"></span>
                <span class="agent-orbit agent-orbit-b" aria-hidden="true"></span>
                <span class="agent-core" aria-hidden="true">${agent.glyph}</span>
                <span class="agent-gear">${meta.gear}</span>
                <span class="agent-lv">Lv.${agentLevel + 1}</span>
            </div>
            <div class="companion-identity">
                <div class="companion-kicker">${esc(role)}</div>
                <div class="pod-name">${esc(taskId)} · ${esc(agent.name)}</div>
                <div class="companion-mood">${esc(meta.mood)} · ${esc(meta.label)}</div>
            </div>
            <span class="pod-score health-score">${scoreText}</span>
            <div class="pod-actions">
                <button class="pod-act act-expand" title="展开/收起日志" aria-label="展开/收起日志">📋</button>
                <button class="pod-act act-retry" title="重新执行任务" aria-label="重新执行任务">🔄</button>
                <button class="pod-act act-stop" title="标记为阻塞/停止显示" aria-label="标记为阻塞">⏹</button>
                <button class="pod-act act-delete" title="从看板删除任务" aria-label="删除任务">🗑</button>
            </div>
        </div>
        <div class="pod-progress"><div class="pod-progress-fill" style="width:${progress}%"></div></div>
        <div class="companion-status-grid">
            <div class="companion-status"><span>当前动作</span><b>${formatLongText(workText, 130)}</b></div>
            <div class="companion-status"><span>当前 Phase</span><b>${formatLongText(phase, 100)}</b></div>
            <div class="companion-status"><span>风险</span><b class="${risk.cls}">${risk.label}</b></div>
            <div class="companion-status"><span>下一步</span><b>${esc(nextStepFor(task))}</b></div>
        </div>
        <div class="pod-stages companion-stages">${stagesHtml}</div>
        <div class="pod-term companion-memory" id="term-${podDomId}">${keyLogs}</div>
        <div class="pod-inject">
            <input type="text" class="inject-input" placeholder="追加指令..." />
            <button class="inject-send">发送</button>
        </div>
    </div>`;
}

// ══════════════════════════════════════════
// INJECT & RETRY
// ══════════════════════════════════════════
async function doInjectCommand(projId, taskId, instruction) {
    const proj = PM.projects[projId];
    if (!proj) return;
    PM.logToProject(projId, `[INJECT] → ${taskId}: ${instruction}`, 'system');
    try {
        const body = {prompt: instruction, project_name: proj.name, sandbox_reuse: taskId};
        await fetch('/api/run', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
    } catch(e) { PM.logToProject(projId, `[INJECT] 发送失败: ${e.message}`, 'error'); }
    safeRenderAll();
}

async function doRetryTask(projId, taskId) {
    const proj = PM.projects[projId];
    if (!proj || !proj.tasks[taskId]) return;
    const task = proj.tasks[taskId];
    const recentLogs = (task.logs || []).slice(-5).map(l => `[${l.ts || '--'}] ${l.msg || ''}`).join('\n');
    const retrySource = task.prompt || task.phase || recentLogs;
    if(!retrySource || retrySource.trim().length < 12){
        showAlert('无法重试', '这个任务缺少原始需求上下文。请在输入框里重新输入完整需求，避免生成 user_task 这类假测试。');
        return;
    }
    // Reset task state
    const previousStatus = task.status;
    task.status = 'running'; task.stage = 'BOOT';
    if (previousStatus === 'done') PM.stats.done--;
    if (previousStatus === 'error') PM.stats.fail--;
    PM.logToProject(projId, `[RETRY] 重新执行 ${taskId}`, 'system');
    PM.save();
    try {
        const body = {
            prompt: `重试并修复 GSD 任务 ${taskId}。\n\n原始/当前上下文：\n${retrySource}\n\n最近日志：\n${recentLogs || '无'}\n\n要求：保留原业务目标和验收标准，不要生成 user_task 等与项目无关的假模块。`,
            project_name: proj.name,
            sandbox_reuse: taskId
        };
        await fetch('/api/run', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
    } catch(e) { PM.logToProject(projId, `[RETRY] 启动失败: ${e.message}`, 'error'); }
    safeRenderAll();
}

window.doActivate=function(id){ PM.activateProject(id); switchTab('proj:'+id); };
window.doViewArchive=function(id){ PM.activateProject(id); switchTab('proj:'+id); };

function doStopTask(projId, taskId) {
    const proj = PM.projects[projId];
    if (!proj || !proj.tasks[taskId]) return;
    const task = proj.tasks[taskId];
    if (task.status !== 'running') return;
    task.status = 'error';
    task.stage = 'INVESTIGATING';
    PM.stats.fail++;
    PM.logToProject(projId, `[STOP] ⏹ 手动停止 ${taskId}`, 'error');
    task.logs.push({ts: timeNow(), msg: '⏹ 任务被用户手动停止', type: 'error'});
    PM.save(); safeRenderAll();
}

function doDeleteTask(projId, taskId) {
    const proj = PM.projects[projId];
    if (!proj || !proj.tasks[taskId]) return;
    const task = proj.tasks[taskId];
    // 更新统计
    if (task.status === 'done') PM.stats.done--;
    else if (task.status === 'error') PM.stats.fail--;
    PM.stats.total--;
    delete proj.tasks[taskId];
    PM.logToProject(projId, `[DELETE] 🗑 移除任务 ${taskId}`, 'system');
    PM.save(); safeRenderAll();
}

// ══════════════════════════════════════════
// LOG PANEL
// ══════════════════════════════════════════
function renderLogPanel(projId){
    const nameEl=$('#log-proj-name'), mainBody=$('#log-body-main');
    if(!projId||!PM.projects[projId]){
        nameEl.textContent='Project Intelligence';
        if(mainBody) mainBody.innerHTML='<p class="log-placeholder">选择项目后显示 PRD、Phase、当前任务和阻塞问题。</p>';
        return;
    }
    const proj=PM.projects[projId];
    nameEl.textContent=`Project Intelligence · ${proj.name}`;

    if(mainBody) {
        const cacheKey = proj.name;
        if(_projectDocsCache[cacheKey]){
            renderProjectDocsPanel(_projectDocsCache[cacheKey], mainBody);
        } else {
            mainBody.innerHTML=buildProjectOverviewHtml(projId, null) + '<p class="log-placeholder compact">正在加载项目 PRD / Roadmap / Phase...</p>';
            if(!_projectDocsLoading[cacheKey]) fetchProjectDocs(proj.name, mainBody);
        }
    }
}

// ═══ 需求进度面板缓存 ═══
let _projectDocsCache = {};
let _projectDocsCacheTime = {};
let _projectDocsLoading = {};

function findProjectIdByName(name){
    for(const [id, p] of Object.entries(PM.projects)) if(p.name === name) return id;
    return null;
}

function summarizeTasks(proj){
    const entries = Object.entries(proj.tasks || {});
    const tasks = entries.map(([,t]) => t);
    const total = tasks.length;
    const done = tasks.filter(t => t.status === 'done').length;
    const cachedRunning = entries.filter(([,t]) => isBackendIdleCachedTask(t)).length;
    const running = tasks.filter(t => t.status === 'running' && !isBackendIdleCachedTask(t)).length;
    const error = tasks.filter(t => t.status === 'error').length;
    const current = tasks.find(t => t.status === 'running' && !isBackendIdleCachedTask(t)) || tasks.find(t => t.status === 'error') || tasks.find(t => t.status === 'running') || tasks[tasks.length - 1] || null;
    return {tasks, total, done, running, cachedRunning, error, current, pct: total ? Math.round((done / total) * 100) : 0};
}

function percent(done, total){
    return total > 0 ? Math.round((done / total) * 100) : null;
}

function calculateProjectProgress(summary, docs){
    if(summary.total > 0) return summary.pct;

    const candidates = [];
    if(docs?.sprints?.length){
        const total = docs.sprints.reduce((sum, s) => sum + (Number(s.total_count) || 0), 0);
        const done = docs.sprints.reduce((sum, s) => sum + (Number(s.done_count) || 0), 0);
        const pct = percent(done, total);
        if(pct !== null) candidates.push(pct);
    }
    if(docs?.features?.length){
        candidates.push(percent(docs.features.filter(f => f.status === 'done').length, docs.features.length));
    }
    if(docs?.phases?.length){
        const weightedDone = docs.phases.reduce((sum, p) => sum + (p.status === 'done' ? 1 : p.status === 'in_progress' ? 0.35 : 0), 0);
        candidates.push(percent(weightedDone, docs.phases.length));
    }
    const usable = candidates.filter(v => Number.isFinite(v));
    return usable.length ? Math.max(...usable) : 0;
}

function buildProjectOverviewHtml(projId, docs){
    const proj = PM.projects[projId];
    if(!proj) return '';
    const s = summarizeTasks(proj);
    const current = s.current;
    const currentLog = current ? latestUsefulLog(current) : null;
    const phaseFromTask = current?.phase || '';
    const activePhase = docs?.phases?.find(p => p.status === 'in_progress') || docs?.phases?.find(p => p.status === 'planned') || null;
    const phaseLabel = phaseFromTask || (activePhase ? `Phase ${activePhase.number}: ${activePhase.title}` : '等待 Phase 数据');
    const issueTask = s.tasks.find(t => t.status === 'error' || (latestUsefulLog(t)?.msg || '').toLowerCase().includes('error'));
    const issueLog = issueTask ? latestUsefulLog(issueTask) : null;
    const projectPct = calculateProjectProgress(s, docs);
    const cacheNotice = buildCacheMismatchNotice(proj);
    const currentTitle = s.running > 0 ? (current?.current_agent || current?.stage || 'Active Task') : (s.cachedRunning > 0 ? '后端待机，本地看板缓存' : '暂无活跃任务');
    const currentText = s.running > 0 && currentLog ? currentLog.msg : (s.cachedRunning > 0 ? `${s.cachedRunning} 个本地任务仍标记为进行中，但执行器 active_tasks=0。` : '等待 Agent 事件流更新。');

    return `<div class="intel-dashboard">
        <div class="intel-hero">
            <div>
                <span class="intel-label">项目总进度</span>
                <h3>${esc(proj.name)}</h3>
            </div>
            <strong>${projectPct}%</strong>
        </div>
        <div class="intel-progress"><span style="width:${projectPct}%"></span></div>
        ${cacheNotice}
        <div class="intel-kpis">
            <div><b>${s.total}</b><span>总任务</span></div>
            <div><b>${s.running}</b><span>执行中</span></div>
            <div><b>${s.done}</b><span>已完成</span></div>
            <div><b>${s.error}</b><span>异常</span></div>
        </div>
        <div class="intel-current">
            <span class="intel-label">当前正在开发</span>
            <h4>${esc(currentTitle)}</h4>
            <p>${formatLongText(currentText, 150)}</p>
        </div>
        <div class="intel-phase">
            <span class="intel-label">当前 Phase</span>
            <p>${formatLongText(phaseLabel, 150)}</p>
        </div>
        <div class="intel-issue ${issueTask ? 'has-issue' : ''}">
            <span class="intel-label">阻塞/问题</span>
            <p>${issueTask ? formatLongText(`[${Object.keys(proj.tasks).find(k => proj.tasks[k] === issueTask) || 'TASK'}] ${issueLog?.msg || '出现异常'}`, 150) : '当前未发现显式阻塞。'}</p>
        </div>
    </div>`;
}

async function fetchProjectDocs(projectName, container) {
    if(!container) return;
    _projectDocsLoading[projectName] = true;
    const projId = findProjectIdByName(projectName);
    container.innerHTML = (projId ? buildProjectOverviewHtml(projId, null) : '') + '<p class="log-placeholder compact">⏳ 正在拉取项目数据...</p>';

    try {
        const res = await fetch(`/api/project-docs/${encodeURIComponent(projectName)}`);
        const data = await res.json();
        data.project = data.project || projectName;
        if(data.error){
            container.innerHTML = (projId ? buildProjectOverviewHtml(projId, data) : '') + `<p class="log-placeholder">⚠️ ${esc(data.error)}</p>`;
            return;
        }
        _projectDocsCache[projectName] = data;
        _projectDocsCacheTime[projectName] = Date.now();
        renderProjectDocsPanel(data, container);
    } catch(e){
        container.innerHTML = (projId ? buildProjectOverviewHtml(projId, null) : '') + `<p class="log-placeholder" style="color:#ef4444;">拉取失败: ${e.message}</p>`;
    } finally {
        _projectDocsLoading[projectName] = false;
    }
}

function renderProjectDocsPanel(data, container){
    if(!container) return;
    let html = buildProjectOverviewHtml(findProjectIdByName(data.project), data);

    // ═══ 第零层：ROADMAP 路线图 ═══
    if(data.roadmap_raw){
        html += `<div class="req-section req-prd-overview expanded">
            <div class="req-section-header" data-action="toggle-expanded">
                <span class="req-section-icon">🗺️</span>
                <span class="req-section-title">ROADMAP 项目蓝图</span>
                <span class="req-section-chevron">▶</span>
            </div>
            <div class="req-section-detail" style="display:block;">
                <div class="req-prd-full markdown-body">${renderMarkdown(data.roadmap_raw)}</div>
            </div>
        </div>`;
    }

    // ═══ 第一层：业务需求看板（Sprint） ═══
    if(data.sprints && data.sprints.length > 0){
        const totalSprints = data.sprints.length;
        const doneSprints = data.sprints.filter(s=>s.status==='done').length;
        const currentSprint = data.sprints.find(s=>s.status==='in_progress') || data.sprints.find(s=>s.status==='planned');

        let sprintHtml = data.sprints.map(s => {
            const icon = s.status === 'done' ? '✅' : s.status === 'in_progress' ? '🔧' : '⏳';
            const sprintStatusCls = s.status === 'done' ? 'sprint-done' : s.status === 'in_progress' ? 'sprint-active' : 'sprint-planned';
            const pct = s.total_count > 0 ? Math.round((s.done_count / s.total_count) * 100) : 0;

            let tasksHtml = '';
            if(s.tasks && s.tasks.length > 0){
                tasksHtml = s.tasks.map(t => {
                    const tIcon = t.status === 'done' ? '✅' : t.status === 'in_progress' ? '🔧' : '⏳';
                    const tCls = t.status === 'done' ? 'feat-done' : t.status === 'in_progress' ? 'feat-active' : '';
                    return `<div class="feat-item ${tCls}">
                        <span class="feat-icon">${tIcon}</span>
                        <span class="feat-name">${esc(t.name)}</span>
                        ${t.notes ? `<span class="feat-pri pri-p2">${esc(t.notes.substring(0,30))}</span>` : ''}
                    </div>`;
                }).join('');
            }

            return `<div class="sprint-card ${sprintStatusCls}">
                <div class="sprint-header" data-action="toggle-expanded">
                    <span class="sprint-icon">${icon}</span>
                    <span class="sprint-title">Sprint ${s.number}: ${esc(s.title)}</span>
                    <span class="req-feat-progress-badge">${s.done_count}/${s.total_count}</span>
                    <span class="req-section-chevron">▶</span>
                </div>
                <div class="sprint-bar"><div class="req-feat-bar-fill" style="width:${pct}%"></div></div>
                <div class="sprint-tasks">${tasksHtml}</div>
            </div>`;
        }).join('');

        html += `<div class="req-section">
            <div class="req-section-header">
                <span class="req-section-icon">📑</span>
                <span class="req-section-title">业务需求看板</span>
                <span class="req-feat-progress-badge">Sprint ${doneSprints}/${totalSprints}</span>
            </div>
            <div class="sprint-list">${sprintHtml}</div>
        </div>`;
    }

    // ═══ 第二层：技术执行面 ═══
    let techHtml = '';

    // PRD 摘要（可折叠展开完整内容）
    if(data.prd_summary || data.prd_raw){
        const summaryText = data.prd_summary || '（摘要不可用）';
        techHtml += `<div class="req-section req-prd-overview">
            <div class="req-section-header" data-action="toggle-expanded">
                <span class="req-section-icon">📄</span>
                <span class="req-section-title">技术 PRD</span>
                <span class="req-section-chevron">▶</span>
            </div>
            <div class="req-section-summary">${esc(summaryText)}</div>
            <div class="req-section-detail">
                <div class="req-prd-full markdown-body">${renderMarkdown(data.prd_raw || '')}</div>
            </div>
        </div>`;
    }

    // 功能需求清单 (F1-F5)
    if(data.features && data.features.length > 0){
        const doneCount = data.features.filter(f=>f.status==='done').length;
        const totalCount = data.features.length;
        const progressPct = Math.round((doneCount / totalCount) * 100);

        let featHtml = data.features.map(f => {
            const icon = f.status === 'done' ? '✅' : f.status === 'in_progress' ? '🔧' : '⏳';
            const statusCls = f.status === 'done' ? 'feat-done' : f.status === 'in_progress' ? 'feat-active' : '';
            const priBadgeCls = f.priority === 'P0' ? 'pri-p0' : f.priority === 'P1' ? 'pri-p1' : 'pri-p2';
            return `<div class="feat-item ${statusCls}">
                <span class="feat-icon">${icon}</span>
                <span class="feat-id">${esc(f.id)}</span>
                <span class="feat-name">${esc(f.name)}</span>
                <span class="feat-pri ${priBadgeCls}">${esc(f.priority)}</span>
            </div>`;
        }).join('');

        techHtml += `<div class="req-section req-features">
            <div class="req-section-header">
                <span class="req-section-icon">📋</span>
                <span class="req-section-title">技术功能点</span>
                <span class="req-feat-progress-badge">${doneCount}/${totalCount}</span>
            </div>
            <div class="req-feat-bar"><div class="req-feat-bar-fill" style="width:${progressPct}%"></div></div>
            <div class="req-feat-list">${featHtml}</div>
        </div>`;
    }

    // Phase 执行进度
    if(data.phases && data.phases.length > 0){
        const donePhases = data.phases.filter(p=>p.status==='done').length;
        const totalPhases = data.phases.length;
        const phasePct = Math.round((donePhases / totalPhases) * 100);
        const currentPhase = data.git_progress?.current_phase || 0;

        let phaseHtml = data.phases.map(p => {
            const icon = p.status === 'done' ? '✅' : p.status === 'in_progress' ? '🔥' : '⏳';
            const statusCls = p.status === 'done' ? 'phase-done' : p.status === 'in_progress' ? 'phase-active' : '';
            return `<div class="phase-item ${statusCls}">
                <span class="phase-icon">${icon}</span>
                <div class="phase-info">
                    <div class="phase-title">Phase ${p.number}: ${esc(p.title)}</div>
                    ${p.acceptance ? `<div class="phase-accept">验收: ${esc(p.acceptance.substring(0,80))}</div>` : ''}
                </div>
            </div>`;
        }).join('');

        techHtml += `<div class="req-section req-phases">
            <div class="req-section-header">
                <span class="req-section-icon">🎯</span>
                <span class="req-section-title">Phase 执行进度</span>
                <span class="req-feat-progress-badge">Phase ${currentPhase||'?'}/${totalPhases}</span>
            </div>
            <div class="req-phase-bar"><div class="req-phase-bar-fill" style="width:${phasePct}%"></div></div>
            <div class="req-phase-list">${phaseHtml}</div>
        </div>`;
    }

    if(techHtml) {
        html += `<div class="tech-execution-section">
            <div class="tech-section-divider">🔧 技术执行面</div>
            ${techHtml}
        </div>`;
    }

    // ═══ 第三层：Git 最近提交 ═══
    if(data.git_progress && data.git_progress.recent_commits && data.git_progress.recent_commits.length > 0){
        const commitsHtml = data.git_progress.recent_commits.slice(0, 8).map(c =>
            `<div class="git-commit-item">${esc(c)}</div>`
        ).join('');
        html += `<div class="req-section req-git">
            <div class="req-section-header" data-action="toggle-expanded">
                <span class="req-section-icon">🔀</span>
                <span class="req-section-title">最近提交</span>
                <span class="req-section-chevron">▶</span>
            </div>
            <div class="req-section-detail">
                <div class="git-commit-list">${commitsHtml}</div>
            </div>
        </div>`;
    }

    container.innerHTML = html || '<p class="log-placeholder">未找到 PRD/Plan 文档</p>';
}


/** 异步请求文件并渲染用 Marked 解析的结果 */
async function fetchAndRenderArtifact(taskId, filename, btnEl) {
    const viewer = document.getElementById(`art-viewer-${taskId}`);
    if(!viewer) return;

    if(btnEl) btnEl.textContent = '⏳ 加载中...';
    viewer.style.display = 'block';
    viewer.innerHTML = `<span style="color:var(--text-sub,#888)">拉取 ${filename}...</span>`;

    try {
        const res = await fetch(`/api/artifact/${taskId}/${filename}`);
        const text = await res.text();

        if (text.startsWith('Wait for generation') || text.startsWith('Error')) {
            viewer.innerHTML = `<span style="color:#ef4444">${esc(text)}</span>`;
        } else {
            const parsedHTML = renderMarkdown(text);
            viewer.innerHTML = parsedHTML;
        }
    } catch (err) {
        viewer.innerHTML = `<span style="color:#ef4444">网络断链：${err.message}</span>`;
    }
    if(btnEl) setTimeout(()=>{ btnEl.textContent = btnEl.textContent.includes('PRD') ? '📄 PRD' : '📋 Plan+Phase'; }, 800);
}

// —— 辅助文本折叠函数 ——
function formatLongText(msg, limit=120) {
    if(!msg) return '';
    if(msg.length <= limit) return esc(msg);
    return `<details class="log-details"><summary>${esc(msg.substring(0, limit))}...</summary><div class="log-details-body">${esc(msg)}</div></details>`;
}

/** 构建单个 task 的 Plan 任务视图 — 关注「在做什么」而非技术阶段 */
function buildPipelineView(tid, task){
    const stage = normalizeStage(task.stage);
    const isActive = task.status === 'running';
    const isDone = task.status === 'done';
    const isError = task.status === 'error';
    const progress = STAGE_PROGRESS[stage] || 0;
    const robot = ROBOT_MAP[stage] || ROBOT_MAP.BOOT;
    const numericScore = Number(task.score);
    const scoreText = Number.isFinite(numericScore) ? `${numericScore}分` : '';

    // 从日志中提取"在做什么"——只取有实际内容的日志
    const allLogs = (task.logs||[]).filter(l => l.msg && l.msg.length > 10);
    const recentLogs = allLogs.slice(-5);

    // 第一条日志通常包含任务描述（启动信号里的 prompt 摘要）
    const firstLog = allLogs[0];
    const taskDesc = firstLog ? formatLongText(firstLog.msg.replace(/^[🔥🕸️📐🤝🔨🔍⚠️✅❌💭#\s]+/, ''), 120) : '等待任务分配...';

    // 最新一条日志 = 当前正在做的事
    const latestLog = allLogs.slice(-1)[0];
    const currentWork = latestLog ? latestLog.msg : '';

    // 状态样式
    const statusCls = isDone ? 'plan-done' : isError ? 'plan-error' : 'plan-active';
    const badgeHtml = isActive ? '<span class="plan-badge">⚡ 执行中</span>'
        : isDone ? '<span class="plan-badge plan-badge-done">✅ 完成</span>'
        : isError ? '<span class="plan-badge plan-badge-error">❌ 异常</span>' : '';

    // 最近日志时间线（展示具体在做什么）
    const logsHtml = recentLogs.length > 0 ? recentLogs.map(l =>
        `<div class="plan-log-row">
            <span class="plan-log-ts">${l.ts || '--'}</span>
            <span class="plan-log-text">${formatLongText(l.msg, 100)}</span>
        </div>`
    ).join('') : '<p class="plan-log-empty">等待 Agent 回传数据...</p>';

    return `<div class="plan-task ${statusCls}">
        <div class="plan-header">
            <span class="plan-robot">${robot.emoji}</span>
            <span class="plan-tid">${esc(tid)}</span>
            <span class="plan-stage-tag">${stage}</span>
            ${badgeHtml}
            ${scoreText ? `<span class="plan-score">${scoreText}</span>` : ''}
        </div>
        <div class="plan-bar"><div class="plan-bar-fill" style="width:${progress}%"></div></div>
        <div class="plan-desc">${taskDesc}</div>
        ${task.phase ? `<div class="plan-phase-focus" style="margin-top:8px; padding:6px 10px; background:rgba(0,255,170,0.1); border-left:3px solid #00ffaa; border-radius:0 4px 4px 0;">
            <span style="color:#00ffaa; font-weight:600; font-size:0.8rem; display:block; margin-bottom:4px;">📌 当前 Phase (执行靶向):</span>
            <span style="color:var(--text-bright); font-size:0.85rem;">${renderMarkdownInline(task.phase)}</span>
        </div>` : ''}
        ${currentWork && isActive ? `<div class="plan-current">
            <span class="plan-current-label">日志:</span>
            <span class="plan-current-text">${formatLongText(currentWork, 150)}</span>
        </div>` : ''}
        <div class="plan-timeline">${logsHtml}</div>
    </div>`;
}

/** 渲染 Thinking 决策链 */
function renderThinkingChain(proj, container){
    // 从所有 task 日志 + 项目日志中提取决策事件
    const thinkingEvents = [];

    // 从项目日志中提取
    (proj.logs || []).forEach(l => {
        const te = classifyThinking(l.msg, l.ts, l.type);
        if(te) thinkingEvents.push(te);
    });

    // 从 task 日志中提取
    Object.entries(proj.tasks || {}).forEach(([tid, t]) => {
        (t.logs||[]).forEach(l => {
            const te = classifyThinking(l.msg, l.ts || '', l.type || 'normal', tid);
            if(te) thinkingEvents.push(te);
        });
    });

    // 去重并按时间倒序（最近的在上面），取最近 15 条
    const unique = [];
    const seen = new Set();
    thinkingEvents.reverse().forEach(e => {
        const key = e.ts + e.text.substring(0, 40);
        if(!seen.has(key)){ seen.add(key); unique.push(e); }
    });
    const recent = unique.slice(0, 15);

    if(recent.length === 0){
        container.innerHTML = '<p class="log-placeholder">暂无思考记录，等待 Agent 启动...</p>';
        return;
    }

    container.innerHTML = recent.map(e =>
        `<div class="think-item think-${e.level}">
            <span class="think-icon">${e.icon}</span>
            <div class="think-body">
                <div class="think-meta">
                    <span class="think-ts">${e.ts}</span>
                    ${e.taskId ? `<span class="think-task">${esc(e.taskId)}</span>` : ''}
                    <span class="think-type">${e.label}</span>
                </div>
                <div class="think-text">${formatLongText(e.text, 150)}</div>
            </div>
        </div>`
    ).join('');
}

/** 日志分类器：将原始日志转换为 Thinking 事件 */
function classifyThinking(msg, ts, type, taskId=''){
    if(!msg || msg.length < 5) return null;
    const m = msg.toLowerCase();

    // 决策类
    if(m.includes('refine') || m.includes('微调'))
        return {icon:'🔧', label:'策略:微调', level:'decision', text:msg, ts, taskId};
    if(m.includes('pivot') || m.includes('推翻'))
        return {icon:'🔄', label:'策略:转向', level:'decision', text:msg, ts, taskId};
    if(m.includes('rollback') || m.includes('回退') || m.includes('回溯'))
        return {icon:'🚨', label:'防御:回滚', level:'danger', text:msg, ts, taskId};

    // 结果类
    if(m.includes('通关') || m.includes('验收通过') || m.includes('通过'))
        return {icon:'✅', label:'结果:通过', level:'success', text:msg, ts, taskId};
    if(m.includes('崩毁') || m.includes('死胡同') || m.includes('dead-end'))
        return {icon:'❌', label:'结果:失败', level:'danger', text:msg, ts, taskId};

    // 阶段类（关键阶段转换）
    if(m.includes('graphify') || m.includes('图谱'))
        return {icon:'🕸️', label:'思考:图谱', level:'observe', text:msg, ts, taskId};
    if(m.includes('prd') || m.includes('plan') || m.includes('phase') || m.includes('planner') || m.includes('spec') || m.includes('规格') || m.includes('计划'))
        return {icon:'📐', label:'思考:规划', level:'observe', text:msg, ts, taskId};
    if(m.includes('contract') || m.includes('协商'))
        return {icon:'🤝', label:'思考:协商', level:'observe', text:msg, ts, taskId};
    if(m.includes('vibe') || m.includes('vibedrive') || m.includes('vibeexecutor') || m.includes('aider') || m.includes('builder') || m.includes('物理打击') || m.includes('构建') || m.includes('解析出') || m.includes('覆写'))
        return {icon:'🔨', label:'执行:构建', level:'action', text:msg, ts, taskId};
    if(m.includes('evaluator') || m.includes('验证') || m.includes('评估') || m.includes('测试'))
        return {icon:'🔍', label:'执行:评估', level:'action', text:msg, ts, taskId};

    // 错误类
    if(type === 'error')
        return {icon:'⚠️', label:'异常', level:'danger', text:msg, ts, taskId};

    // 兜底：任何超过15字符的日志都放进来（不再丢弃）
    if(msg.length > 15)
        return {icon:'💭', label:'日志', level:'observe', text:msg, ts, taskId};

    return null;
}

// ══════════════════════════════════════════
// STANDBY & ARCHIVE
// ══════════════════════════════════════════
function renderStandbyList(){
    const el=$('#standby-list'); const items=PM.standbyProjects();
    if(items.length===0){el.innerHTML='<p style="color:var(--text-sub);font-size:.8rem">候选区为空</p>';return;}
    el.innerHTML=items.map(([id,p])=>`<div class="proj-list-item"><span class="pli-dot" style="background:var(--warning)"></span><span class="pli-name">${esc(p.name)}</span><span class="pli-meta">${Object.keys(p.tasks || {}).length} 任务</span><button class="pli-action act-project" data-id="${safeAttr(id)}">激活</button></div>`).join('');
    el.querySelectorAll('.act-project').forEach(btn => btn.addEventListener('click', () => doActivate(btn.dataset.id)));
}
function renderArchiveList(){
    const el=$('#archive-list'); const items=PM.completedProjects();
    if(items.length===0){el.innerHTML='<p style="color:var(--text-sub);font-size:.8rem">暂无已完成项目</p>';return;}
    el.innerHTML=items.map(([id,p])=>{
        const dt=p.completedAt?new Date(p.completedAt).toLocaleString('zh-CN'):'--';
        return `<div class="proj-list-item"><span class="pli-dot" style="background:var(--text-sub)"></span><span class="pli-name">${esc(p.name)}</span><span class="pli-meta">${Object.keys(p.tasks || {}).length} 任务 · ${dt}</span><button class="pli-action act-project" data-id="${safeAttr(id)}" data-action="activate">重启</button><button class="pli-action act-project" data-id="${safeAttr(id)}" data-action="view">查看</button></div>`;
    }).join('');
    el.querySelectorAll('.act-project').forEach(btn => btn.addEventListener('click', () => btn.dataset.action === 'view' ? doViewArchive(btn.dataset.id) : doActivate(btn.dataset.id)));
}

// ══════════════════════════════════════════
// LOG DRAWER (按需获取，点击才渲染)
// ══════════════════════════════════════════
let _logDrawerOpen = false;
let _logOverlay = null;

function openLogDrawer(){
    const panel = $('#log-panel');
    const fab = $('#log-fab');
    // 创建遮罩
    if(!_logOverlay){
        _logOverlay = document.createElement('div');
        _logOverlay.className = 'log-overlay';
        _logOverlay.addEventListener('click', closeLogDrawer);
        document.body.appendChild(_logOverlay);
    }
    // 获取当前项目数据并渲染
    const projId = PM.activeTab?.startsWith('proj:') ? PM.activeTab.slice(5) : null;
    renderLogPanel(projId);
    // 打开动画
    requestAnimationFrame(()=>{
        panel.classList.add('open');
        _logOverlay.classList.add('show');
        fab.classList.add('hidden');
    });
    _logDrawerOpen = true;
}

function closeLogDrawer(){
    const panel = $('#log-panel');
    const fab = $('#log-fab');
    panel.classList.remove('open');
    if(_logOverlay) _logOverlay.classList.remove('show');
    fab.classList.remove('hidden');
    _logDrawerOpen = false;
}

// ══════════════════════════════════════════
// RENDER ALL (节流保护)
// ══════════════════════════════════════════
let _renderPending = false;
function renderAll(){ renderTabs(); renderContent(); renderProjectSelect(); renderStats(); }
function renderFatalError(err){
    console.error('[GSD HUD] render failed', err);
    const el = document.getElementById('project-view') || document.body;
    el.innerHTML = `<div class="empty-state"><div class="e-icon">!</div><p>看板渲染失败：${esc(err?.message || String(err))}</p><button class="cyber-btn secondary" data-action="clear-local-cache">清空本地缓存并刷新</button></div>`;
}
function safeRenderAll(){
    try { renderAll(); }
    catch(err) { renderFatalError(err); }
}
async function syncBoardFromBackend({render=false} = {}){
    try{
        const res = await fetch('/api/board/state', {cache:'no-store'});
        if(!res.ok) throw new Error(String(res.status));
        const payload = await res.json();
        PM.replaceFromSnapshot(payload);
        if(payload.engine) RUNTIME_ENGINE = payload.engine;
        const active = PM.activeProjects();
        if(active.length > 0 && !PM.activeTab) PM.activeTab = 'proj:' + active[0][0];
        if(active.length === 0) PM.activeTab = null;
        if(render) safeRenderAll();
        return true;
    }catch(e){
        console.warn('[GSD HUD] board state sync failed, using local cache', e);
        return false;
    }
}
function scheduleRender() {
    if(_renderPending) return;
    _renderPending = true;
    requestAnimationFrame(()=>{ _renderPending = false; safeRenderAll(); });
}

// ══════════════════════════════════════════
// SSE
// ══════════════════════════════════════════
function connectSSE(){
    const src=new EventSource("/api/events");
    src.onmessage=function(ev){
        let p;
        try { p=JSON.parse(ev.data); }
        catch(e) { console.warn('SSE payload parse failed', e); return; }
        p.data = (p.data && typeof p.data === 'object') ? p.data : {};
        p.message = String(p.message || '');

        // V5 Telemetry 拦截
        if(p.data && p.data.type === 'telemetry') {
            const elCpu = document.getElementById('tval-cpu');
            const elRam = document.getElementById('tval-ram');
            const elVram = document.getElementById('tval-vram');
            if(elCpu) elCpu.textContent = p.data.cpu + '%';
            if(elRam) elRam.textContent = p.data.ram + ' GB';
            if(elVram) {
                elVram.textContent = p.data.vram;
                if(p.data.vram === 'IDLE') elVram.style.color = 'var(--text-sub)';
                else elVram.style.color = '#ef4444';
            }
            return;
        }

        const taskId=String(p.task_id||'SYS'), projName=String(p.project||'未分组');
        const projId=PM.getOrCreateByName(projName);
        if(!PM.activeTab) PM.activeTab='proj:'+projId;

        if(p.type==='status'){
            const task=PM.ensureTask(projId,taskId);
            const msgTs = p.timestamp||timeNow();
            if (!task) return;
            if (!task.logs.some(l => l.ts === msgTs && l.msg === p.message)) {
                task.logs.push({ts:msgTs, msg:p.message, type:'system'});
            }
            PM.updateTaskStage(projId,taskId,p.data.stage);
            PM.logToProject(projId,`[${taskId}] ${p.message}`,'system', msgTs);
            if(p.data.stage==='DONE' || p.data.stage==='EVALUATING'){
                _projectDocsCache = {};
                const logBody = document.getElementById('log-body-main');
                if(logBody && PM.projects[projId]){
                    fetchProjectDocs(PM.projects[projId].name, logBody);
                }
            }
        } else {
            const task=PM.ensureTask(projId,taskId);
            const msgTs = p.timestamp||timeNow();
            if (!task) return;

            // external_hook 等事件也更新 stage
            if(p.data.stage){
                PM.updateTaskStage(projId, taskId, p.data.stage);
            }

            if(p.data && p.data.phase_focus){
                task.phase = p.data.phase_focus;
            }

            const agentMatch = p.message.match(/\[Role-([^\]]+)\]/);
            if(agentMatch && agentMatch[1]){
                task.current_agent = agentMatch[1];
            } else if (p.message.includes('[SwarmSupervisor]')){
                task.current_agent = 'Swarm_Supervisor';
            } else if (p.message.includes('[GSD-Orchestrator]')){
                task.current_agent = 'Global_Orchestrator';
            } else if (p.message.includes('[VibeClient]') || p.message.includes('[VibeDrive]')){
                task.current_agent = 'VibeDrive_LLM_Connector';
            } else if (p.message.includes('[VibeExecutor]')){
                task.current_agent = 'VibeExecutor_CodePatcher';
            } else if (p.message.includes('[Evaluator]')){
                task.current_agent = 'Quality_Guard_Evaluator';
            }

            if(p.data.score!==undefined){
                const numericScore = Number(p.data.score);
                task.score=Number.isFinite(numericScore) ? numericScore : null;
                // [V61 - 致命纠错] 后端如果是 Swarm 模式，最后不发 stage="DONE" 而是只发了 score。此时必须帮它收尾落地成已完成！
                if (task.status !== 'done') {
                    if (task.status === 'running') PM.stats.running = Math.max(0, PM.stats.running - 1);
                    if (task.status === 'error') PM.stats.fail = Math.max(0, PM.stats.fail - 1);
                    task.status = 'done';
                    PM.stats.done++;
                    PM.checkProjectCompletion(projId);
                }
                if (!task.logs.some(l => l.ts === msgTs && l.msg === p.message)) task.logs.push({ts:msgTs, msg:p.message, type:'success'});
                PM.logToProject(projId,`[${taskId}] ${p.message}`,'success', msgTs);
            } else if(p.data.state==='error'||p.data.state==='rollback'){
                if (!task.logs.some(l => l.ts === msgTs && l.msg === p.message)) task.logs.push({ts:msgTs, msg:p.message, type:'error'});
                PM.logToProject(projId,`[${taskId}] ${p.message}`,'error', msgTs);
            } else {
                if (!task.logs.some(l => l.ts === msgTs && l.msg === p.message)) task.logs.push({ts:msgTs, msg:p.message, type:'normal'});
                PM.logToProject(projId,`[${taskId}] ${p.message}`,'normal', msgTs);
            }
        }
        PM.save(); scheduleRender();
    };
    src.onerror=function(){ console.error('SSE断线'); src.close(); setTimeout(connectSSE,5000); };
}

// ══════════════════════════════════════════
// LAUNCH
// ══════════════════════════════════════════
$('#btn-fire').addEventListener('click',async()=>{
    const req=$('#mission-prompt').value.trim(); if(!req) return;
    const projSel=$('#proj-select').value;
    $('#mission-prompt').value=''; $('#btn-fire').textContent='⚡ LAUNCHING...';
    try{
        const body={prompt:req};
        if(projSel!=='__auto__' && PM.projects[projSel]) body.project_name = PM.projects[projSel].name;
        const res=await fetch('/api/run',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
        const data=await res.json();
        if(data.status==='error'){ showAlert('LAUNCH FAILED',data.msg); }
        else if(data.pods){ data.pods.forEach(pod=>{ const pid=PM.getOrCreateByName(pod.project); const task=PM.ensureTask(pid,pod.id); if(task && pod.prompt) task.prompt = pod.prompt; if(!PM.activeTab) PM.activeTab='proj:'+pid; }); PM.save(); safeRenderAll(); }
    }catch(e){ showAlert('UPLINK BROKEN','检查 Server 连接'); }
    finally{ setTimeout(()=>{$('#btn-fire').textContent='启动任务 (LAUNCH)'},1500); }
});

$('#btn-purge').addEventListener('click', async () => {
    if(!confirm('此操作将清空当前浏览器中的本地看板缓存，并清空控制台 SSE 历史事件。\n不会影响底层代码沙箱。\n\n是否确认清空？')) return;
    const btn = $('#btn-purge');
    const previousText = btn.textContent;
    btn.disabled = true;
    btn.textContent = '清空中...';
    try {
        const res = await fetch('/api/events/clear', {method:'POST'});
        if(!res.ok) throw new Error(`HTTP ${res.status}`);
        localStorage.removeItem('vib_v5');
        window.location.reload();
    } catch(e) {
        localStorage.removeItem('vib_v5');
        PM.projects = {}; PM.activeTab = null; PM.boundProject = '__auto__'; PM.stats = {total:0, done:0, running:0, fail:0};
        PM.save(); safeRenderAll();
        showAlert('本地缓存已清空', `但 SSE 历史清空失败：${e.message}。如果刷新后旧任务仍出现，请重启控制台服务。`);
    } finally {
        btn.disabled = false;
        btn.textContent = previousText;
    }
});

$('#btn-halt').addEventListener('click',async()=>{
    if(!confirm('确认请求停止当前引擎任务？\n如果引擎卡住，这会将控制台状态切回待机。')) return;
    try{
        $('#btn-halt').textContent='🔥 HALTING...';
        await fetch('/api/engine/stop',{method:'POST'});
    }catch(e){
        showAlert('ERROR','无法连接控制器');
    }finally{
            setTimeout(()=>{$('#btn-halt').textContent='停止当前引擎'},1500);
    }
});

function setRuntimeDot(id, state){
    const el = document.getElementById(id);
    if(!el) return;
    el.classList.remove('d-green','d-amber','d-red','d-cyan');
    el.classList.add(state);
}

function updateRuntimePanel(runtime){
    const cpu = Number(runtime.cpu_percent);
    const mem = Number(runtime.memory_used_gb);
    const engine = runtime.engine || {};
    const previousStatus = RUNTIME_ENGINE.status;
    const previousActive = Number(RUNTIME_ENGINE.active_tasks || 0);
    RUNTIME_ENGINE = engine;
    const cpuEl = document.getElementById('tval-cpu');
    const ramEl = document.getElementById('tval-ram');
    const vramEl = document.getElementById('tval-vram');
    const eventEl = document.getElementById('tval-event');
    if(cpuEl) cpuEl.textContent = Number.isFinite(cpu) ? `${cpu.toFixed(1)}%` : 'N/A';
    if(ramEl) ramEl.textContent = Number.isFinite(mem) ? `${mem.toFixed(1)}GB` : 'N/A';
    if(vramEl) vramEl.textContent = runtime.vram_status || 'N/A';
    if(eventEl) eventEl.textContent = runtime.event_bus || 'SYNC';

    setRuntimeDot('dot-cpu', Number.isFinite(cpu) && cpu > 85 ? 'd-red' : Number.isFinite(cpu) && cpu > 65 ? 'd-amber' : 'd-cyan');
    setRuntimeDot('dot-ram', Number.isFinite(mem) ? 'd-amber' : 'd-cyan');
    setRuntimeDot('dot-vram', runtime.vram_status === 'N/A' ? 'd-cyan' : 'd-green');
    setRuntimeDot('dot-event', runtime.event_bus === 'SYNC' ? 'd-green' : 'd-red');

    const active = Number(engine.active_tasks || 0);
    const disp = engine.status === 'RUNNING' ? `引擎运行中(${active})` : engine.status === 'ERROR' ? '引擎异常' : '引擎待机';
    const timeDom=$('#sys-clock');
    if(timeDom) timeDom.innerText = disp + ' | ' + new Date().toLocaleTimeString('en-US',{hour12:false});

    if(previousStatus !== engine.status || previousActive !== active) {
        if(engine.status !== 'RUNNING' && active === 0) syncBoardFromBackend({render:true});
        else scheduleRender();
    }
}

async function refreshRuntimePanel(){
    try{
        const r=await fetch('/api/runtime');
        if(!r.ok) throw new Error(String(r.status));
        updateRuntimePanel(await r.json());
    }catch(e){
        const eventEl = document.getElementById('tval-event');
        if(eventEl) eventEl.textContent = 'LOST';
        setRuntimeDot('dot-event', 'd-red');
    }
}

refreshRuntimePanel();
setInterval(refreshRuntimePanel, 3000);

$('#btn-new-proj').addEventListener('click',()=>{
    const modal = $('#input-modal');
    const input = $('#input-modal-val');
    modal.classList.remove('hidden');
    input.value = '';
    setTimeout(()=> input.focus(), 100);
});
$('#input-modal-ok').addEventListener('click', ()=>{
    const name = $('#input-modal-val').value.trim();
    if(name){ const id=PM.createProject(name); PM.boundProject=id; switchTab('proj:'+id); }
    $('#input-modal').classList.add('hidden');
});
$('#input-modal-cancel').addEventListener('click', ()=>{ $('#input-modal').classList.add('hidden'); });
$('#input-modal-val').addEventListener('keydown', (e)=>{ if(e.key==='Enter') $('#input-modal-ok').click(); });
$('#proj-select').addEventListener('change',(e)=>{ PM.boundProject=e.target.value; PM.save(); });
function showAlert(t,m){$('#alert-title').textContent=t;$('#alert-msg').textContent=m;$('#alert-curtain').classList.remove('hidden')}
$('#btn-close-alert').addEventListener('click',()=>{$('#alert-curtain').classList.add('hidden')});
$('#btn-global-preview').addEventListener('click',()=>{
    window.open('http://localhost:3000', '_blank', 'noopener,noreferrer');
});
document.addEventListener('click', (event) => {
    const toggle = event.target.closest('[data-action="toggle-expanded"]');
    if(toggle){
        toggle.parentElement?.classList.toggle('expanded');
        return;
    }
    const clearButton = event.target.closest('[data-action="clear-local-cache"]');
    if(clearButton){
        localStorage.removeItem('vib_v5');
        window.location.reload();
    }
});

// 全局清空函数（供控制台/自动化调用）
window.clearAllTasks = function() {
    PM.projects = {}; PM.activeTab = null; PM.stats = {total:0, done:0, fail:0};
    PM.save(); safeRenderAll();
    console.log('[CLEAR] 所有项目和任务已清空');
};

// 缓存失效并重新拉取需求进度（手动刷新专用）
window.invalidateProjectDocsCache = function() {
    _projectDocsCache = {};
    _projectDocsCacheTime = {};
    const projId = PM.activeTab?.startsWith('proj:') ? PM.activeTab.slice(5) : null;
    if(projId) {
        const mainBody = $('#log-body-main');
        if(mainBody) {
            const proj = PM.projects[projId];
            if(proj) fetchProjectDocs(proj.name, mainBody);
        }
    }
};

// ══════════════════════════════════════════
// INIT
// ══════════════════════════════════════════
window.addEventListener('DOMContentLoaded', async ()=>{
    try {
        startClock();
        await syncBoardFromBackend();
        // 数据卫生：清除跨项目的重复任务（保留最早出现的那个）
        const seenTasks = {};
        for (const [id, p] of Object.entries(PM.projects)) {
            if (!p || !p.tasks) continue;
            for (const tid of Object.keys(p.tasks || {})) {
                if (seenTasks[tid]) { delete p.tasks[tid]; console.log(`[CLEAN] 移除重复任务 ${tid} from ${p.name}`); }
                else seenTasks[tid] = id;
            }
        }
        PM.save();
        const active=PM.activeProjects();
        if(active.length>0 && !PM.activeTab) PM.activeTab='proj:'+active[0][0];
        safeRenderAll();
        initLogDrawer();
        initFreeModelPanel();
        connectSSE();
    } catch(err) {
        renderFatalError(err);
    }
});

// ══════════════════════════════════════════
// FREE MODEL PANEL
// ══════════════════════════════════════════
function initFreeModelPanel(){
    const toggle = $('#free-model-toggle');
    const body = $('#free-model-body');
    const chevron = $('#free-model-chevron');
    const refreshBtn = $('#btn-refresh-models');

    if(toggle){
        toggle.addEventListener('click', ()=>{
            const isOpen = body.style.display !== 'none';
            body.style.display = isOpen ? 'none' : 'block';
            chevron.textContent = isOpen ? '▶' : '▼';
            if(!isOpen) fetchFreeModels();
        });
    }
    if(refreshBtn){
        refreshBtn.addEventListener('click', async ()=>{
            refreshBtn.textContent = '⏳ 刷新中...';
            try {
                await fetch('/api/free-models/refresh', {method:'POST'});
                await fetchFreeModels();
            } catch(e) {}
            setTimeout(()=>{ refreshBtn.textContent = '🔄 刷新'; }, 1000);
        });
    }
    // 启动时静默拉取一次计数
    fetchFreeModelCount();
}

async function fetchFreeModelCount(){
    try {
        const res = await fetch('/api/free-models');
        const data = await res.json();
        const countEl = $('#free-model-count');
        if(countEl) countEl.textContent = data.count || '0';
    } catch(e) {}
}

async function fetchFreeModels(){
    const listEl = $('#free-model-list');
    const updatedEl = $('#free-model-updated');
    const countEl = $('#free-model-count');
    if(!listEl) return;
    listEl.innerHTML = '<p style="color:#888;font-size:0.75rem;">拉取中...</p>';
    try {
        const res = await fetch('/api/free-models');
        const data = await res.json();
        if(countEl) countEl.textContent = data.count || '0';
        if(updatedEl && data.last_fetched){
            const d = new Date(data.last_fetched * 1000);
            updatedEl.textContent = `更新于 ${d.toLocaleTimeString('zh-CN', {hour12:false})}`;
        }
        if(!data.models || data.models.length === 0){
            listEl.innerHTML = '<p style="color:#ef4444;font-size:0.75rem;">未探测到免费模型</p>';
            return;
        }
        listEl.innerHTML = data.models.map(m => {
            const ctxK = m.context_length ? Math.round(m.context_length/1000) + 'K' : '?';
            return `<div class="free-model-item">
                <span class="fm-name" title="${esc(m.id)}">${esc(m.name || m.id)}</span>
                <span class="fm-ctx">${ctxK}</span>
            </div>`;
        }).join('');
    } catch(e) {
        listEl.innerHTML = `<p style="color:#ef4444;font-size:0.75rem;">拉取失败: ${e.message}</p>`;
    }
}

// 日志抽屉初始化
function initLogDrawer(){
    // 浮动按钮 → 打开
    const fab = $('#log-fab');
    if(fab) fab.addEventListener('click', openLogDrawer);
    // 关闭按钮
    const closeBtn = $('#log-close');
    if(closeBtn) closeBtn.addEventListener('click', closeLogDrawer);
    // 🔄 手动刷新按钮
    const refreshBtn = $('#log-refresh');
    if(refreshBtn) refreshBtn.addEventListener('click', () => {
        invalidateProjectDocsCache();
    });
}
