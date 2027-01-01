"""Phase 4 极简本地面板（FastAPI 单页应用）。

能力：
  - 拖拽上传简历 PDF + 目标职业 → 生成画像（core.profiler）
  - 一键启停「巡航投递」与「收件箱托管」（以子进程跑 main.py --auto / --inbox）
  - 今日战报、岗位库、待人工接管消息（可标记已处理）、运行日志

安全：默认只监听 127.0.0.1；面板只做本地操作，不对外暴露任何接口。
启动：python main.py --web   或   uvicorn web.app:app --host 127.0.0.1 --port 8765
"""

from __future__ import annotations

import csv
import io
import json
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import BaseModel

from storage.db import Database
from utils.config import ROOT_DIR, load_settings, resolve, setup_logging
from utils.screenshots import screenshot_dir

MAX_UPLOAD_BYTES = 20 * 1024 * 1024
JOB_STATUSES = ("scanned", "skipped", "dry_run", "applied", "apply_failed", "replied", "interview", "rejected")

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


def _safe_json(text: str | None) -> Any:
    """app_flags 里存的 JSON 安全解析；空/坏值返回 None。"""
    if not text:
        return None
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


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

    # mode -> (CLI 参数, 是否需要 --limit)
    MODES: dict[str, tuple[list[str], bool]] = {
        "auto": (["--auto"], True),
        "inbox": (["--inbox"], True),
        "inbox_loop": (["--inbox", "--loop"], True),
        "followup": (["--followup"], True),
        "resume": (["--continue", "--actor", "web"], False),
        "resume_reject": (["--continue", "--reject", "--actor", "web"], False),
        "resume_skip": (["--continue", "--skip", "--actor", "web"], False),
    }

    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None
        self.mode: str | None = None
        self.started_at: float | None = None
        self.cmd: list[str] = []

    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self, mode: str, limit: int | None = None) -> dict[str, Any]:
        if mode not in self.MODES:
            raise HTTPException(400, f"未知模式: {mode}")
        if self.running():
            raise HTTPException(409, f"已有任务在运行（{self.mode}），请先停止")

        args, need_limit = self.MODES[mode]
        cmd = [sys.executable, "main.py", *args]
        if need_limit:
            cmd += ["--limit", str(int(limit or 10))]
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


class ReviewRequest(BaseModel):
    action: str = "confirm"  # awaiting_review: confirm=已送达 reject=回滚；awaiting_approval: approve=放行 skip=跳过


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
    from core.guardian import Guardian

    guardian = Guardian(settings, db)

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
        "llm_model": settings.get("llm", {}).get("model", ""),
        "profile": profile,
        "today": stats,
        "quota": {
            "used": int(stats["applied_count"]),
            "limit": int(guardian_cfg.get("daily_apply_quota", 30)),
        },
        "guardian": {
            "rounds_today": guardian.rounds_today(),
            "rounds_per_day": guardian.rounds_per_day,
            "frozen_today": guardian.frozen_today(),
            "cooldown_minutes": int(guardian.cooldown_remaining().total_seconds() // 60),
            "max_cities": guardian.max_cities,
            "freeze_after_captcha": guardian.freeze_after_captcha,
        },
        "job_counts": {status: db.count_jobs(status) for status in JOB_STATUSES},
        "job_total": db.count_jobs(),
        "funnel": db.funnel_stats(),
        "greeting_stats": db.greeting_stats(),
        "trend": db.daily_trend(7),
        "pending": db.list_pending(limit=50),
        "pending_count": db.count_pending(),
        "awaiting_review": stats.get("state") == "awaiting_review",
        "awaiting_approval": stats.get("state") == "awaiting_approval",
        "pending_approval": _safe_json(db.get_flag("pending_approval")),
        "first_apply_reviewed": db.get_flag("first_apply_reviewed") == "1",
        "recent_failures": db.list_apply_failures(limit=10),
        "audit": db.list_audit(limit=20),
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
    if req.mode in {"resume", "resume_reject"}:
        raise HTTPException(400, "验收恢复请使用 /api/review")
    if req.mode == "auto":
        limit = req.limit or int(web_cfg.get("auto_limit", 30))
    else:
        limit = req.limit or int(web_cfg.get("inbox_limit", 10))
    return runner.start(req.mode, limit)


@app.post("/api/review")
def api_review(req: ReviewRequest, db: Database = Depends(get_db)) -> dict[str, Any]:
    """人工闸门：验收（confirm/reject）与投递前审批（approve/skip），等价于 --continue [--reject|--skip]。"""
    action = (req.action or "confirm").strip().lower()
    state = db.ensure_today().get("state")
    if state == "awaiting_review":
        mode_by_action = {"confirm": "resume", "reject": "resume_reject"}
    elif state == "awaiting_approval":
        mode_by_action = {"approve": "resume", "skip": "resume_skip"}
    else:
        raise HTTPException(409, "当前没有待验收或待审批的投递")
    if action not in mode_by_action:
        raise HTTPException(400, f"当前状态为 {state}，action 只能是 {'/'.join(mode_by_action)}")
    return runner.start(mode_by_action[action])


@app.get("/api/jobs/export")
def api_jobs_export(status: str | None = None, db: Database = Depends(get_db)) -> Response:
    """导出岗位库为 CSV（带 BOM，Excel 直接打开不乱码）。"""
    if status and status not in JOB_STATUSES:
        raise HTTPException(400, f"未知状态: {status}")
    fields = [
        "job_id", "company_name", "job_title", "salary_range", "status", "match_score",
        "greeting_variant", "applied_at", "followed_up_at", "created_at", "detail_url",
        "match_reason", "greeting_sent",
    ]
    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    for job in db.list_jobs(status=status, limit=2000):
        row: dict[str, Any] = {}
        for key in fields:
            value = job.get(key)
            text = "" if value is None else str(value)
            # 防 CSV 公式注入：以 = + - @ 开头的单元格前置单引号
            if text[:1] in {"=", "+", "-", "@"}:
                text = "'" + text
            row[key] = text
        writer.writerow(row)
    filename = f"jobpilot_jobs_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    return Response(
        content=buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/doctor")
def api_doctor(probe: bool = True, db: Database = Depends(get_db)) -> dict[str, Any]:
    """环境与配置自检（面板「体检」）。probe=false 时跳过大模型连通性探测。"""
    from core.doctor import run_doctor

    return run_doctor(db=db, probe_llm=probe)


@app.get("/api/screenshot/{name}")
def api_screenshot(name: str) -> FileResponse:
    """查看投递失败现场截图（只允许 logs/screenshots 下的纯文件名，防目录穿越）。"""
    if not name or name in {".", ".."} or Path(name).name != name:
        raise HTTPException(400, "非法文件名")
    path = screenshot_dir(load_settings()) / name
    if not path.is_file():
        raise HTTPException(404, "截图不存在（可能已过清理期）")
    return FileResponse(path, media_type="image/png")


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


@app.post("/api/messages/handle_all")
def api_handle_all(db: Database = Depends(get_db)) -> dict[str, Any]:
    handled = db.mark_all_handled()
    return {"ok": True, "handled": handled, "pending_count": db.count_pending()}


@app.post("/api/messages/{message_id}/handle")
def api_handle(message_id: int, db: Database = Depends(get_db)) -> dict[str, Any]:
    db.mark_handled(message_id)
    return {"ok": True, "pending_count": db.count_pending()}


# ----------------------------------------------------------------------
# 单页前端（独立文件：web/static/index.html，改版式不用动后端）
# ----------------------------------------------------------------------
FRONTEND_HTML = Path(__file__).with_name("static") / "index.html"


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return FRONTEND_HTML.read_text(encoding="utf-8")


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
