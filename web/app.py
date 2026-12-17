"""Phase 4 极简本地面板（FastAPI 单页应用）。

能力：
  - 拖拽上传简历 PDF + 目标职业 → 生成画像（core.profiler）
  - 一键启停「巡航投递」与「收件箱托管」（以子进程跑 main.py --auto / --inbox）
  - 今日战报、岗位库、待人工接管消息（可标记已处理）、运行日志

安全：默认只监听 127.0.0.1；面板只做本地操作，不对外暴露任何接口。
启动：python main.py --web   或   uvicorn web.app:app --host 127.0.0.1 --port 8765
"""

from __future__ import annotations

import subprocess
import sys
import time
from typing import Any

from fastapi import Depends, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from storage.db import Database
from utils.config import ROOT_DIR, load_settings, resolve, setup_logging

MAX_UPLOAD_BYTES = 20 * 1024 * 1024
JOB_STATUSES = ("scanned", "skipped", "dry_run", "applied", "apply_failed", "replied", "interview")

app = FastAPI(title="JobPilot-Local", docs_url=None, redoc_url=None)


# ----------------------------------------------------------------------
# 依赖
# ----------------------------------------------------------------------
def get_db():
    settings = load_settings()
    db = Database(resolve(settings["storage"]["db_path"]))
    try:
        yield db
    finally:
        db.close()


def tail_logs(lines: int = 200) -> list[str]:
    """取最新日志文件末尾若干行（优先业务日志，其次子进程 stdout）。"""
    log_dir = resolve(load_settings().get("logging", {}).get("dir", "./logs"))
    if not log_dir.exists():
        return []
    files = sorted(log_dir.glob("job_pilot_*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not files:
        files = sorted(log_dir.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not files:
        return []
    try:
        text = files[0].read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []
    return text.splitlines()[-max(1, min(lines, 1000)):]


# ----------------------------------------------------------------------
# 子进程管理（一键启停）
# ----------------------------------------------------------------------
class Runner:
    """以子进程方式运行 CLI 任务，避免面板与浏览器自动化互相阻塞。"""

    MODES = {
        "auto": ["--auto"],
        "inbox": ["--inbox"],
        "inbox_loop": ["--inbox", "--loop"],
    }

    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None
        self.mode: str | None = None
        self.started_at: float | None = None
        self.cmd: list[str] = []

    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self, mode: str, limit: int) -> dict[str, Any]:
        if mode not in self.MODES:
            raise HTTPException(400, f"未知模式: {mode}")
        if self.running():
            raise HTTPException(409, f"已有任务在运行（{self.mode}），请先停止")

        cmd = [sys.executable, "main.py", *self.MODES[mode], "--limit", str(int(limit))]
        log_dir = resolve(load_settings().get("logging", {}).get("dir", "./logs"))
        log_dir.mkdir(parents=True, exist_ok=True)
        with (log_dir / "runner.log").open("a", encoding="utf-8") as sink:
            self.proc = subprocess.Popen(
                cmd,
                cwd=str(ROOT_DIR),
                stdout=sink,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
            )
        self.mode = mode
        self.started_at = time.time()
        self.cmd = cmd
        return self.status()

    def stop(self) -> dict[str, Any]:
        if not self.running():
            self.proc = None
            return self.status()
        assert self.proc is not None
        self.proc.terminate()
        try:
            self.proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self.proc = None
        return self.status()

    def status(self) -> dict[str, Any]:
        alive = self.running()
        return {
            "running": alive,
            "mode": self.mode if alive else None,
            "pid": self.proc.pid if alive and self.proc else None,
            "elapsed": int(time.time() - self.started_at) if alive and self.started_at else 0,
            "cmd": " ".join(self.cmd) if alive else "",
        }


runner = Runner()


class StartRequest(BaseModel):
    mode: str = "auto"
    limit: int | None = None


# ----------------------------------------------------------------------
# API
# ----------------------------------------------------------------------
@app.get("/api/state")
def api_state(db: Database = Depends(get_db)) -> dict[str, Any]:
    settings = load_settings()
    web_cfg = settings.get("web", {})
    profile_row = db.get_profile()
    stats = db.ensure_today()
    guardian_cfg = settings.get("guardian", {})

    profile = None
    if profile_row:
        p = profile_row.get("profile") or {}
        profile = {
            "target_role": profile_row["target_role"],
            "updated_at": profile_row["updated_at"],
            "keywords": profile_row.get("keywords") or [],
            "skills": p.get("skills") or [],
            "experience_years": p.get("experience_years"),
            "facts": p.get("facts") or {},
            "projects": p.get("projects") or [],
        }

    return {
        "dry_run": bool(settings.get("dry_run", True)),
        "debug": bool(settings.get("debug", False)),
        "llm_ready": bool(settings.get("llm", {}).get("api_key")),
        "profile": profile,
        "today": stats,
        "quota": {
            "used": int(stats["applied_count"]),
            "limit": int(guardian_cfg.get("daily_apply_quota", 30)),
        },
        "job_counts": {status: db.count_jobs(status) for status in JOB_STATUSES},
        "job_total": db.count_jobs(),
        "pending": db.list_pending(limit=50),
        "pending_count": db.count_pending(),
        "awaiting_review": stats.get("state") == "awaiting_review",
        "first_apply_reviewed": db.get_flag("first_apply_reviewed") == "1",
        "recent_failures": db.list_apply_failures(limit=10),
        "runner": runner.status(),
        "logs": tail_logs(int(web_cfg.get("log_lines", 200))),
        "defaults": {
            "auto_limit": int(web_cfg.get("auto_limit", 30)),
            "inbox_limit": int(web_cfg.get("inbox_limit", 10)),
        },
    }


@app.post("/api/init")
def api_init(resume: UploadFile = File(...), role: str = Form(...)) -> dict[str, Any]:
    """上传 PDF + 目标职业 → 生成画像并落库。"""
    from core.llm import LLMClient, LLMError
    from core.profiler import run_init

    role = (role or "").strip()
    if not role:
        raise HTTPException(400, "请填写目标职业")

    filename = resume.filename or "resume.pdf"
    if not filename.lower().endswith(".pdf"):
        raise HTTPException(400, "仅支持 PDF 简历")

    data = resume.file.read()
    if not data:
        raise HTTPException(400, "上传的文件为空")
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(400, "简历文件超过 20MB")

    settings = load_settings()
    target = resolve(settings.get("concierge", {}).get("resume_path", "./data/uploads/resume.pdf"))
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)

    db = Database(resolve(settings["storage"]["db_path"]))
    try:
        llm = LLMClient()
        profile = run_init(str(target), role, db, llm)
    except LLMError as exc:
        raise HTTPException(400, str(exc)) from exc
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(400, f"简历解析失败：{exc}") from exc
    finally:
        db.close()

    return {"ok": True, "resume_saved": str(target), "profile": profile.model_dump()}


@app.post("/api/start")
def api_start(req: StartRequest) -> dict[str, Any]:
    settings = load_settings()
    web_cfg = settings.get("web", {})
    if req.mode == "auto":
        limit = req.limit or int(web_cfg.get("auto_limit", 30))
    else:
        limit = req.limit or int(web_cfg.get("inbox_limit", 10))
    return runner.start(req.mode, limit)


@app.post("/api/stop")
def api_stop() -> dict[str, Any]:
    return runner.stop()


@app.get("/api/jobs")
def api_jobs(status: str | None = None, limit: int = 50, db: Database = Depends(get_db)) -> dict[str, Any]:
    if status and status not in JOB_STATUSES:
        raise HTTPException(400, f"未知状态: {status}")
    return {"jobs": db.list_jobs(status=status, limit=max(1, min(limit, 200)))}


@app.get("/api/messages")
def api_messages(
    conversation_id: str | None = None, limit: int = 50, db: Database = Depends(get_db)
) -> dict[str, Any]:
    return {"messages": db.list_messages(conversation_id=conversation_id, limit=max(1, min(limit, 200)))}


@app.post("/api/messages/{message_id}/handle")
def api_handle(message_id: int, db: Database = Depends(get_db)) -> dict[str, Any]:
    db.mark_handled(message_id)
    return {"ok": True, "pending_count": db.count_pending()}


# ----------------------------------------------------------------------
# 单页前端
# ----------------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return HTML_PAGE


HTML_PAGE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>JobPilot-Local 本地面板</title>
<style>
:root{
  --bg:#f6f7f9; --card:#ffffff; --text:#1c1f24; --muted:#6b7280; --line:#e5e7eb;
  --brand:#2f6fed; --ok:#12a150; --warn:#d97706; --danger:#dc2626; --code-bg:#0f172a; --code-text:#e2e8f0;
}
@media (prefers-color-scheme: dark){
  :root{
    --bg:#12151a; --card:#1b1f26; --text:#e6e9ee; --muted:#9aa3b2; --line:#2a303a;
    --brand:#5b8dff; --ok:#34d399; --warn:#fbbf24; --danger:#f87171; --code-bg:#0b0f17; --code-text:#d7e0ea;
  }
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:14px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
header{display:flex;align-items:center;gap:12px;padding:16px 24px;border-bottom:1px solid var(--line);background:var(--card);position:sticky;top:0;z-index:5}
header h1{font-size:16px;margin:0;font-weight:600}
.badge{font-size:12px;padding:2px 8px;border-radius:999px;border:1px solid var(--line);color:var(--muted)}
.badge.dry{color:var(--warn);border-color:var(--warn)}
.badge.live{color:var(--danger);border-color:var(--danger)}
main{max-width:1080px;margin:0 auto;padding:20px 24px 60px;display:grid;gap:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px 18px}
.card h2{font-size:14px;margin:0 0 12px;font-weight:600}
.row{display:flex;gap:12px;flex-wrap:wrap;align-items:center}
.drop{flex:1;min-width:240px;border:1.5px dashed var(--line);border-radius:10px;padding:18px;text-align:center;color:var(--muted);cursor:pointer;transition:.15s}
.drop.over{border-color:var(--brand);color:var(--brand);background:rgba(47,111,237,.06)}
input[type=text],input[type=number],select{background:transparent;color:var(--text);border:1px solid var(--line);border-radius:8px;padding:8px 10px;font:inherit}
button{background:var(--brand);color:#fff;border:0;border-radius:8px;padding:8px 14px;font:inherit;cursor:pointer}
button.ghost{background:transparent;color:var(--text);border:1px solid var(--line)}
button.danger{background:var(--danger)}
button:disabled{opacity:.5;cursor:not-allowed}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:12px}
.stat{border:1px solid var(--line);border-radius:10px;padding:12px 14px}
.stat .k{color:var(--muted);font-size:12px}
.stat .v{font-size:22px;font-weight:600;margin-top:2px}
.bar{height:6px;border-radius:999px;background:var(--line);overflow:hidden;margin-top:8px}
.bar>i{display:block;height:100%;background:var(--brand)}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:8px 8px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--muted);font-weight:500}
.pill{font-size:11px;padding:1px 7px;border-radius:999px;border:1px solid var(--line);color:var(--muted)}
.msg{border:1px solid var(--line);border-left:3px solid var(--warn);border-radius:8px;padding:10px 12px;margin-bottom:10px}
.msg .meta{color:var(--muted);font-size:12px;margin-bottom:4px}
.msg .body{white-space:pre-wrap}
pre{background:var(--code-bg);color:var(--code-text);border-radius:8px;padding:12px;max-height:260px;overflow:auto;font-size:12px;line-height:1.5;margin:0}
.muted{color:var(--muted)}
.kv{display:grid;grid-template-columns:110px 1fr;gap:4px 12px;font-size:13px}
.tag{display:inline-block;font-size:12px;border:1px solid var(--line);border-radius:6px;padding:1px 6px;margin:0 4px 4px 0;color:var(--muted)}
.toast{position:fixed;right:24px;bottom:24px;background:var(--card);border:1px solid var(--line);border-left:3px solid var(--brand);border-radius:8px;padding:10px 14px;box-shadow:0 6px 24px rgba(0,0,0,.18);opacity:0;transform:translateY(8px);transition:.2s;z-index:9}
.toast.show{opacity:1;transform:none}
</style>
</head>
<body>
<header>
  <h1>JobPilot-Local 本地面板</h1>
  <span id="modeBadge" class="badge">加载中…</span>
  <span id="llmBadge" class="badge">LLM</span>
  <span style="flex:1"></span>
  <span id="runnerBadge" class="badge">空闲</span>
</header>

<main>
  <section class="card">
    <h2>① 简历与目标职业</h2>
    <div class="row">
      <div id="drop" class="drop">拖拽 PDF 简历到这里，或点击选择文件<div id="fileName" class="muted" style="margin-top:6px;font-size:12px">未选择文件</div></div>
      <input id="role" type="text" placeholder="目标职业，如：Python后端开发" style="width:220px">
      <button id="btnInit">生成画像</button>
    </div>
    <div id="profileBox" style="margin-top:14px"></div>
  </section>

  <section class="card">
    <h2>② 一键启停</h2>
    <div class="row">
      <label class="muted">条数 <input id="limit" type="number" min="1" max="80" value="30" style="width:80px"></label>
      <button id="btnAuto">开始巡航投递</button>
      <button id="btnInbox" class="ghost">处理收件箱</button>
      <button id="btnLoop" class="ghost">持续托管收件箱</button>
      <button id="btnStop" class="danger" disabled>停止</button>
      <span id="runnerInfo" class="muted"></span>
    </div>
    <div id="reviewBox" class="msg" style="display:none;margin-top:12px;border-left-color:var(--danger)"></div>
    <p class="muted" style="margin:10px 0 0;font-size:12px">巡航与收件箱都以子进程运行；验证码命中会自动熔断，需在弹出的 Chrome 里手动处理。</p>
  </section>

  <section class="card">
    <h2>③ 今日战报</h2>
    <div class="stats" id="stats"></div>
    <div class="muted" style="margin-top:10px;font-size:12px">投递配额 <span id="quotaText"></span></div>
    <div class="bar"><i id="quotaBar" style="width:0%"></i></div>
  </section>

  <section class="card">
    <h2>④ 待人工接管 <span id="pendingCount" class="pill">0</span></h2>
    <div id="pending"></div>
  </section>

  <section class="card">
    <h2>⑤ 岗位库</h2>
    <div class="row" style="margin-bottom:10px">
      <select id="jobStatus">
        <option value="">全部状态</option>
        <option value="scanned">scanned 已抓取</option>
        <option value="dry_run">dry_run 演习通过</option>
        <option value="applied">applied 已投递</option>
        <option value="apply_failed">apply_failed 投递失败</option>
        <option value="replied">replied 已回复</option>
        <option value="interview">interview 约面</option>
        <option value="skipped">skipped 已淘汰</option>
      </select>
      <button id="btnJobs" class="ghost">刷新列表</button>
      <span id="jobCounts" class="muted"></span>
    </div>
    <div id="jobs"></div>
  </section>

  <section class="card">
    <h2>⑥ 运行日志</h2>
    <pre id="logs">（暂无日志）</pre>
  </section>
</main>

<div id="toast" class="toast"></div>

<script>
const $ = (id) => document.getElementById(id);
let pickedFile = null;

function toast(text, isError){
  const el = $('toast');
  el.textContent = text;
  el.style.borderLeftColor = isError ? 'var(--danger)' : 'var(--brand)';
  el.classList.add('show');
  clearTimeout(el._t);
  el._t = setTimeout(() => el.classList.remove('show'), 3200);
}

async function api(url, opts){
  const resp = await fetch(url, opts);
  const data = await resp.json().catch(() => ({}));
  if(!resp.ok) throw new Error(data.detail || ('请求失败 ' + resp.status));
  return data;
}

function esc(s){ return String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }

// ---- 上传 ----
const drop = $('drop');
drop.onclick = () => { const i = document.createElement('input'); i.type='file'; i.accept='.pdf'; i.onchange = e => setFile(e.target.files[0]); i.click(); };
drop.ondragover = e => { e.preventDefault(); drop.classList.add('over'); };
drop.ondragleave = () => drop.classList.remove('over');
drop.ondrop = e => { e.preventDefault(); drop.classList.remove('over'); setFile(e.dataTransfer.files[0]); };

function setFile(file){
  if(!file) return;
  pickedFile = file;
  $('fileName').textContent = file.name + ' · ' + (file.size/1024).toFixed(0) + ' KB';
}

$('btnInit').onclick = async () => {
  if(!pickedFile) return toast('请先选择简历 PDF', true);
  const role = $('role').value.trim();
  if(!role) return toast('请填写目标职业', true);
  const fd = new FormData();
  fd.append('resume', pickedFile);
  fd.append('role', role);
  $('btnInit').disabled = true;
  $('btnInit').textContent = '解析中…';
  try{
    const r = await api('/api/init', {method:'POST', body: fd});
    toast('画像已生成并落库');
    renderProfile(r.profile, role);
    refresh();
  }catch(e){ toast(e.message, true); }
  finally{ $('btnInit').disabled = false; $('btnInit').textContent = '生成画像'; }
};

function renderProfile(p, role){
  const facts = p.facts || {};
  const factsHtml = Object.keys(facts).length
    ? Object.entries(facts).map(([k,v]) => `<div>${esc(k)}</div><div>${esc(v)}</div>`).join('')
    : '<div class="muted">（事实库为空）</div><div></div>';
  $('profileBox').innerHTML = `
    <div class="kv">
      <div class="muted">目标职业</div><div>${esc(role || p.target_role || '')}</div>
      <div class="muted">工作年限</div><div>${esc(p.experience_years ?? '未知')}</div>
      <div class="muted">核心技能</div><div>${(p.skills||[]).map(s=>`<span class="tag">${esc(s)}</span>`).join('')}</div>
      <div class="muted">搜索关键词</div><div>${(p.search_keywords||[]).map(s=>`<span class="tag">${esc(s)}</span>`).join('')}</div>
      <div class="muted">事实库</div><div class="kv" style="grid-template-columns:90px 1fr">${factsHtml}</div>
    </div>`;
}

// ---- 启停 ----
async function start(mode){
  const limit = parseInt($('limit').value || '10', 10);
  try{
    await api('/api/start', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({mode, limit})});
    toast('任务已启动：' + mode);
    refresh();
  }catch(e){ toast(e.message, true); }
}
$('btnAuto').onclick = () => start('auto');
$('btnInbox').onclick = () => start('inbox');
$('btnLoop').onclick = () => start('inbox_loop');
$('btnStop').onclick = async () => {
  try{ await api('/api/stop', {method:'POST'}); toast('已停止'); refresh(); }
  catch(e){ toast(e.message, true); }
};

// ---- 状态刷新 ----
async function refresh(){
  try{
    const s = await api('/api/state');
    const badge = $('modeBadge');
    badge.textContent = s.dry_run ? 'dry_run 演习模式（不发送）' : '真实投递模式';
    badge.className = 'badge ' + (s.dry_run ? 'dry' : 'live');
    $('llmBadge').textContent = s.llm_ready ? 'LLM 已配置' : 'LLM 未配置 API Key';
    $('llmBadge').className = 'badge ' + (s.llm_ready ? '' : 'dry');

    if(s.profile && !$('profileBox').innerHTML){
      $('role').value = s.profile.target_role || '';
      renderProfile({...s.profile, search_keywords: s.profile.keywords}, s.profile.target_role);
    }

    const t = s.today || {};
    $('stats').innerHTML = [
      ['浏览', t.scanned_count], ['投递', t.applied_count], ['自动回复', t.replied_count],
      ['待接管', s.pending_count], ['岗位总数', s.job_total], ['运行状态', t.state || 'idle'],
    ].map(([k,v]) => `<div class="stat"><div class="k">${k}</div><div class="v">${esc(v ?? 0)}</div></div>`).join('');

    const pct = s.quota.limit ? Math.min(100, Math.round(s.quota.used / s.quota.limit * 100)) : 0;
    $('quotaText').textContent = `${s.quota.used} / ${s.quota.limit}`;
    $('quotaBar').style.width = pct + '%';

    if(s.awaiting_review){
      $('reviewBox').style.display = '';
      $('reviewBox').innerHTML = '<b>⏸ 首次真实投递待人工验收</b><div class="muted" style="font-size:12px;margin-top:4px">请到浏览器会话核对话术气泡：确认已送达执行 <code>python main.py --continue</code>；若未送达执行 <code>python main.py --continue --reject</code> 回滚。状态机在验收前不会继续投递。</div>';
    } else { $('reviewBox').style.display = 'none'; }

    const r = s.runner || {};
    $('runnerBadge').textContent = r.running ? `运行中 · ${r.mode} · ${r.elapsed}s` : '空闲';
    $('runnerInfo').textContent = r.running ? `PID ${r.pid} · ${r.cmd}` : '';
    $('btnStop').disabled = !r.running;

    $('pendingCount').textContent = s.pending_count;
    $('pending').innerHTML = (s.pending || []).length
      ? s.pending.map(m => `
        <div class="msg">
          <div class="meta">${esc(m.company_name || '未知公司')} · ${esc(m.hr_name || 'HR')} · ${esc(m.job_title || '')}
            · <span class="pill">${esc(m.escalate_type || 'other')}</span> · ${esc(m.created_at || '')}</div>
          <div class="body">${esc(m.content)}</div>
          <div class="muted" style="font-size:12px;margin-top:4px">原因：${esc(m.reason || '-')}</div>
          <div style="margin-top:8px"><button class="ghost" onclick="handleMsg(${m.id})">标记已处理</button></div>
        </div>`).join('')
      : '<div class="muted">暂无待接管消息</div>';

    $('jobCounts').textContent = Object.entries(s.job_counts || {}).map(([k,v]) => `${k} ${v}`).join(' · ');
    $('logs').textContent = (s.logs || []).join('\\n') || '（暂无日志）';
    $('logs').scrollTop = $('logs').scrollHeight;
  }catch(e){ /* 面板允许短暂失联 */ }
}

window.handleMsg = async (id) => {
  try{ await api('/api/messages/' + id + '/handle', {method:'POST'}); toast('已标记处理'); refresh(); }
  catch(e){ toast(e.message, true); }
};

// ---- 岗位列表 ----
$('btnJobs').onclick = loadJobs;
async function loadJobs(){
  const status = $('jobStatus').value;
  try{
    const r = await api('/api/jobs?limit=50' + (status ? '&status=' + status : ''));
    const rows = r.jobs || [];
    $('jobs').innerHTML = rows.length ? `
      <table>
        <thead><tr><th>公司</th><th>岗位</th><th>薪资</th><th>分数</th><th>状态</th><th>诊断</th><th>时间</th></tr></thead>
        <tbody>${rows.map(j => `
          <tr>
            <td>${esc(j.company_name)}</td>
            <td>${esc(j.job_title)}</td>
            <td>${esc(j.salary_range)}</td>
            <td>${j.match_score ?? '-'}</td>
            <td><span class="pill">${esc(j.status)}</span></td>
            <td class="muted" title="${esc(j.fail_detail || j.match_reason || '')}">${j.fail_stage ? esc(j.fail_stage + '/' + j.fail_code) : '-'}</td>
            <td class="muted">${esc(j.created_at)}</td>
          </tr>`).join('')}
        </tbody>
      </table>` : '<div class="muted">没有符合条件的岗位</div>';
  }catch(e){ toast(e.message, true); }
}

refresh();
loadJobs();
setInterval(refresh, 5000);
</script>
</body>
</html>
"""


def main() -> None:
    """直接运行：python web/app.py"""
    import uvicorn

    setup_logging()
    cfg = load_settings().get("web", {})
    uvicorn.run(
        app,
        host=str(cfg.get("host", "127.0.0.1")),
        port=int(cfg.get("port", 8765)),
        log_level="info",
    )


if __name__ == "__main__":
    main()
