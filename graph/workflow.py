"""LangGraph 状态机：巡航 → 匹配 → 投递 → 风控闭环。

节点职责：
  guard  作息窗口 + 每日配额检查，决定下一步走向
  sleep  不在窗口 / 配额用尽时阻塞等待（可 Ctrl+C）
  scan   抓取新岗位入队；命中验证码 → Webhook + interrupt 挂起
  match  每次只处理一条岗位（硬过滤 + 打分 + 话术质检）
  apply  真实点击「立即沟通」并发送话术；命中验证码同样 interrupt
  nap    每连续处理 15~20 个岗位强制休眠 5~8 分钟

Checkpoint 用 SqliteSaver 落盘，验证码挂起后可用 `python main.py --continue` 恢复。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Callable, TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from loguru import logger

from browser.platform_adapter import ApplyError, PlatformAdapter
from browser.driver import CaptchaDetectedError
from core.guardian import Guardian
from core.llm import LLMClient
from core.matcher import process_job
from storage.db import Database
from utils.config import resolve
from utils.notifier import Notifier


class PilotState(TypedDict, total=False):
    keywords: list[str]
    limit: int
    pending: list[dict[str, Any]]  # 待处理岗位队列
    current: dict[str, Any]  # 当前正在处理的岗位
    current_decision: str  # approved / dry_run / skipped / apply_failed
    processed: int
    applied: int
    since_nap: int
    status: str  # running / finished / waiting_window / quota_reached / captcha_paused
    note: str


class PilotWorkflow:
    def __init__(
        self,
        settings: dict[str, Any],
        db: Database,
        llm: LLMClient,
        adapter: PlatformAdapter,
        guardian: Guardian,
        notifier: Notifier,
        profile: dict[str, Any],
        on_record: Callable[[int, int, dict[str, Any]], None] | None = None,
    ):
        self.settings = settings
        self.db = db
        self.llm = llm
        self.adapter = adapter
        self.guardian = guardian
        self.notifier = notifier
        self.profile = profile
        self.on_record = on_record

        self.dry_run = bool(settings.get("dry_run", True))
        wf_cfg = settings.get("workflow", {})
        self.scan_batch = int(wf_cfg.get("scan_batch", 10))
        self.checkpoint_path = resolve(wf_cfg.get("checkpoint_db", "./data/checkpoints.db"))
        self._conn: sqlite3.Connection | None = None

    # ------------------------------------------------------------------
    # 节点
    # ------------------------------------------------------------------
    def _guard(self, state: PilotState) -> dict[str, Any]:
        processed = state.get("processed", 0)
        limit = state.get("limit", 0)
        if state.get("status") == "finished" or processed >= limit:
            self.db.set_state("idle")
            return {"status": "finished", "note": f"已处理 {processed}/{limit} 条"}

        if not self.guardian.in_work_window():
            logger.info(f"不在作息窗口内 | {self.guardian.status_line()}")
            self.db.set_state("idle")
            return {"status": "waiting_window"}

        if not self.dry_run and self.guardian.quota_reached():
            msg = f"今日已投递 {self.guardian.applied_today()} 条，达到上限 {self.guardian.daily_quota}"
            logger.warning(msg)
            self.notifier.send("quota", "今日投递配额已用尽", msg)
            self.db.set_state("quota_reached")
            return {"status": "quota_reached"}

        self.db.set_state("running")
        return {"status": "running"}

    def _sleep(self, state: PilotState) -> dict[str, Any]:
        if state.get("status") == "quota_reached":
            self.guardian.wait_for_next_day()
            if self.guardian.quota_reached():
                # 等待后配额仍未重置（debug 跳过等待等），直接收工，避免死循环
                return {"status": "finished", "note": "今日配额已用尽，等待下次运行"}
        else:
            self.guardian.wait_for_window()
        return {"status": "running"}

    def _scan(self, state: PilotState) -> dict[str, Any]:
        remaining = state.get("limit", 0) - state.get("processed", 0)
        batch = min(remaining, self.scan_batch)
        if batch <= 0:
            return {"status": "finished"}

        try:
            jobs = self.adapter.scan(state.get("keywords", []), limit=batch)
        except CaptchaDetectedError as exc:
            logger.error(f"巡航命中风控：{exc}")
            self.notifier.send("captcha", "巡航命中验证码，任务已挂起", str(exc))
            self.db.set_state("captcha_paused")
            # 挂起：人工在浏览器里过验证后，用 --continue 恢复，本节点会重新执行
            interrupt({"reason": "captcha", "stage": "scan", "detail": str(exc)})
            return {"status": "running"}

        if not jobs:
            return {"status": "finished", "note": "没有抓到新岗位"}
        logger.info(f"入队 {len(jobs)} 条岗位")
        return {"pending": jobs, "status": "running"}

    def _match(self, state: PilotState) -> dict[str, Any]:
        pending = list(state.get("pending") or [])
        if not pending:
            return {"status": "finished"}

        job = pending[0]
        rest = pending[1:]
        record = process_job(
            job, self.profile, self.llm, self.settings, self.db, dry_run=self.dry_run
        )
        processed = state.get("processed", 0) + 1
        if self.on_record:
            self.on_record(processed, state.get("limit", 0), record)

        job = {**job, "greeting": record.get("greeting", "")}
        return {
            "pending": rest,
            "current": job,
            "current_decision": record["decision"],
            "processed": processed,
        }

    def _apply(self, state: PilotState) -> dict[str, Any]:
        job = state.get("current") or {}
        job_id = job.get("job_id")
        greeting = job.get("greeting", "")
        try:
            self.adapter.apply(job, greeting)
        except CaptchaDetectedError as exc:
            logger.error(f"投递命中风控：{exc}")
            self.notifier.send("captcha", "投递命中验证码，任务已挂起", f"{exc}\n岗位：{job_id}")
            self.db.set_state("captcha_paused")
            # 注意：恢复后本节点会重试投递，若验证码前消息已发出，可能出现重复打招呼
            interrupt({"reason": "captcha", "stage": "apply", "detail": str(exc), "job_id": job_id})
            return {}
        except ApplyError as exc:
            logger.warning(f"投递失败，跳过 {job_id}：{exc}")
            self.db.update_job(job_id, status="skipped", match_reason=f"投递失败：{exc}")
            return {"current_decision": "apply_failed"}

        self.db.update_job(job_id, status="applied", greeting_sent=greeting)
        self.db.bump("applied_count")
        return {"applied": state.get("applied", 0) + 1}

    def _nap(self, state: PilotState) -> dict[str, Any]:
        since = state.get("since_nap", 0) + 1
        if self.guardian.should_nap(since):
            self.guardian.nap()
            return {"since_nap": 0}
        return {"since_nap": since}

    # ------------------------------------------------------------------
    # 路由
    # ------------------------------------------------------------------
    def _route_after_guard(self, state: PilotState) -> str:
        status = state.get("status")
        if status == "finished":
            return END
        if status in ("waiting_window", "quota_reached"):
            return "sleep"
        if not state.get("pending"):
            return "scan"
        return "match"

    def _route_after_match(self, state: PilotState) -> str:
        if state.get("current_decision") == "approved" and not self.dry_run:
            return "apply"
        return "nap"

    # ------------------------------------------------------------------
    # 图
    # ------------------------------------------------------------------
    def build(self) -> StateGraph:
        graph = StateGraph(PilotState)
        graph.add_node("guard", self._guard)
        graph.add_node("sleep", self._sleep)
        graph.add_node("scan", self._scan)
        graph.add_node("match", self._match)
        graph.add_node("apply", self._apply)
        graph.add_node("nap", self._nap)

        graph.add_edge(START, "guard")
        graph.add_conditional_edges(
            "guard",
            self._route_after_guard,
            {"sleep": "sleep", "scan": "scan", "match": "match", END: END},
        )
        graph.add_edge("sleep", "guard")
        graph.add_edge("scan", "guard")
        graph.add_conditional_edges("match", self._route_after_match, {"apply": "apply", "nap": "nap"})
        graph.add_edge("apply", "nap")
        graph.add_edge("nap", "guard")
        return graph

    def compile(self):
        Path(self.checkpoint_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.checkpoint_path), check_same_thread=False)
        return self.build().compile(checkpointer=SqliteSaver(self._conn))

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    # ------------------------------------------------------------------
    def run(self, thread_id: str, initial: dict[str, Any] | None = None, resume: bool = False) -> dict[str, Any]:
        """执行或恢复状态机。返回最终状态与是否处于挂起。"""
        graph = self.compile()
        config = {"configurable": {"thread_id": thread_id}}

        if resume:
            snapshot = graph.get_state(config)
            if not snapshot or not snapshot.next:
                logger.warning(f"线程 {thread_id} 没有可恢复的挂起任务")
                return {"interrupted": False, "state": dict(snapshot.values or {}) if snapshot else {}}
            logger.info(f"从 checkpoint 恢复（挂起于 {list(snapshot.next)}）")
            graph.invoke(Command(resume={"action": "continue"}), config)
        else:
            graph.invoke(initial or {}, config)

        snapshot = graph.get_state(config)
        values = dict(snapshot.values or {})
        interrupted = bool(snapshot.next)
        if interrupted:
            self.db.set_state("captcha_paused")
            logger.warning(
                f"任务已挂起（{list(snapshot.next)}）。请在浏览器中完成验证后执行："
                f"python main.py --continue --thread {thread_id}"
            )
        else:
            self.db.set_state("idle")
        return {"interrupted": interrupted, "next": list(snapshot.next or []), "state": values}
