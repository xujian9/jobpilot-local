"""LangGraph 状态机：巡航 → 匹配 → 投递 → 风控闭环。

节点职责：
  guard   作息窗口 + 每日配额检查，决定下一步走向
  sleep   不在窗口 / 配额用尽时阻塞等待（可 Ctrl+C）
  scan    抓取新岗位入队；命中验证码 → Webhook + interrupt 挂起
  match   每次只处理一条岗位（硬过滤 + 打分 + 话术质检）
  approve 投递前人工审批（workflow.apply_approval 档位控制，off 时直通）
  apply   真实点击「立即沟通」并发送话术；命中验证码同样 interrupt
  review  首次真实投递后人工验收气泡（require_first_apply_review）
  nap     每连续处理 15~20 个岗位强制休眠 5~8 分钟

Checkpoint 用 SqliteSaver 落盘，验证码挂起后可用 `python main.py --continue` 恢复。
"""

from __future__ import annotations

import json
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
    current_approval: str  # approved / skipped（投递前人工审批结果）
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
        # 首次真实投递成功后强制暂停，人工验收气泡后再继续（防「以为发了其实没发」）
        self.require_first_apply_review = bool(wf_cfg.get("require_first_apply_review", True))
        # 投递前人工审批档位：off=不审批 | once=第一条真实投递前审批 | every=每条都审批
        self.apply_approval = str(wf_cfg.get("apply_approval", "off")).strip().lower()
        if self.apply_approval not in {"off", "once", "every"}:
            logger.warning(f"未知 apply_approval 档位：{self.apply_approval}，按 off 处理")
            self.apply_approval = "off"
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

        # 验证码当日冻结：命中后当天不再继续（恢复运行也要等次日）
        if self.guardian.frozen_today():
            msg = "今日已因验证码冻结，任务停止；请明天再运行"
            logger.warning(msg)
            self.db.set_state("captcha_frozen")
            return {"status": "frozen", "note": msg}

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
            self.guardian.captcha_freeze()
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
            "current_approval": "",
            "processed": processed,
        }

    # ------------------------------------------------------------------
    def _approval_payload(self, job: dict[str, Any]) -> dict[str, Any]:
        return {
            "reason": "apply_approval",
            "job_id": job.get("job_id"),
            "company_name": job.get("company_name"),
            "job_title": job.get("job_title"),
            "salary_range": job.get("salary_range"),
            "match_score": job.get("match_score"),
            "greeting": job.get("greeting", ""),
            "detail_url": job.get("detail_url"),
            "hint": "投递前人工放行：确认后发送话术；跳过则本次不投递该岗位。",
        }

    def _need_approval(self) -> bool:
        if self.dry_run or self.apply_approval == "off":
            return False
        if self.apply_approval == "every":
            return True
        return self.db.get_flag("apply_approvals_done") != "1"  # once：第一条投递前

    def _approve(self, state: PilotState) -> dict[str, Any]:
        """投递前人工审批闸门（审批卡片）。

        interrupt 恢复后本节点重放（幂等），approve/skip 的结果写入 current_approval，
        由路由决定是否进入 apply。审批中的岗位信息同步写入 pending_approval 标志，
        面板 /api/state 读取后展示审批卡片。
        """
        job = state.get("current") or {}
        job_id = job.get("job_id")
        if not self._need_approval():
            return {"current_approval": "approved"}

        self.db.set_flag("pending_approval", json.dumps(self._approval_payload(job), ensure_ascii=False))
        decision = interrupt(self._approval_payload(job))
        action = decision.get("action") if isinstance(decision, dict) else "approve"
        actor = str(decision.get("actor") or "cli") if isinstance(decision, dict) else "cli"
        self.db.set_flag("pending_approval", "")

        if action in ("continue", "approve"):
            if self.apply_approval == "once":
                self.db.set_flag("apply_approvals_done", "1")
            self.db.add_audit(
                "approve", job_id, job.get("company_name"), job.get("job_title"),
                job.get("greeting", ""), actor, note="投递前人工放行",
            )
            logger.success(f"人工放行 {job_id}，继续投递")
            return {"current_approval": "approved"}

        msg = "投递前人工审批未放行"
        self.db.update_job(job_id, status="skipped", match_reason=msg)
        self.db.add_audit(
            "skip", job_id, job.get("company_name"), job.get("job_title"),
            job.get("greeting", ""), actor, note="投递前人工审批跳过",
        )
        logger.warning(f"人工审批跳过 {job_id}：{msg}")
        return {"current_approval": "skipped", "note": msg}

    def _capture_screenshot(self, job: dict[str, Any], stage: str) -> str:
        """失败留痕：截图失败现场，返回文件名；适配器不支持或截图失败返回空串。"""
        try:
            capture = getattr(self.adapter, "capture_failure_screenshot", None)
            if not callable(capture):
                return ""
            return str(capture(job, stage) or "")
        except Exception:  # noqa: BLE001 - 留痕失败不影响主流程
            return ""

    def _apply(self, state: PilotState) -> dict[str, Any]:
        job = state.get("current") or {}
        job_id = job.get("job_id")
        greeting = job.get("greeting", "")
        try:
            self.adapter.apply(job, greeting)
        except CaptchaDetectedError as exc:
            logger.error(f"投递命中风控：{exc}")
            self.guardian.captcha_freeze()
            self.notifier.send("captcha", "投递命中验证码，任务已挂起", f"{exc}\n岗位：{job_id}")
            self.db.set_state("captcha_paused")
            # 注意：恢复后本节点会重试投递，若验证码前消息已发出，可能出现重复打招呼
            interrupt({"reason": "captcha", "stage": "apply", "detail": str(exc), "job_id": job_id})
            return {}
        except ApplyError as exc:
            stage = getattr(exc, "stage", "") or "unknown"
            code = getattr(exc, "code", "") or "apply_error"
            detail = getattr(exc, "detail", "") or ""
            shot = self._capture_screenshot(job, stage)
            logger.warning(f"投递失败，跳过 {job_id}：[{stage}/{code}] {exc}")
            self.db.record_apply_failure(
                job_id, stage, code, str(exc), detail,
                company_name=job.get("company_name"), screenshot=shot,
            )
            self.db.update_job(
                job_id, status="apply_failed", match_reason=f"投递失败[{stage}/{code}]：{exc}"
            )
            return {"current_decision": "apply_failed"}
        except Exception as exc:  # noqa: BLE001 - 未知异常同样落库诊断，不中断整批
            logger.exception(f"投递异常，跳过 {job_id}: {exc}")
            shot = self._capture_screenshot(job, "unexpected")
            self.db.record_apply_failure(
                job_id,
                "unexpected",
                type(exc).__name__,
                str(exc),
                company_name=job.get("company_name"),
                screenshot=shot,
            )
            self.db.update_job(
                job_id, status="apply_failed", match_reason=f"投递异常[{type(exc).__name__}]：{exc}"
            )
            return {"current_decision": "apply_failed"}

        self.db.update_job(
            job_id, status="applied", greeting_sent=greeting, fail_stage="", fail_code="", fail_detail=""
        )
        self.db.bump("applied_count")
        return {"applied": state.get("applied", 0) + 1, "current_decision": "applied"}

    def _review(self, state: PilotState) -> dict[str, Any]:
        """首次真实投递成功后的人工验收闸门。

        只在本节点内 interrupt：恢复时重放的是本节点（幂等），不会重新执行 apply 造成重复打招呼。
        """
        if self.dry_run or not self.require_first_apply_review:
            return {}
        if self.db.get_flag("first_apply_reviewed") == "1":
            return {}

        job = state.get("current") or {}
        job_id = job.get("job_id")
        decision = interrupt(
            {
                "reason": "first_apply_review",
                "job_id": job_id,
                "company_name": job.get("company_name"),
                "job_title": job.get("job_title"),
                "greeting": job.get("greeting", ""),
                "detail_url": job.get("detail_url"),
                "hint": (
                    "首次真实投递已发出，请到浏览器会话核对话术气泡："
                    "确认已送达执行 --continue；若未送达执行 --continue --reject 回滚。"
                ),
            }
        )
        action = decision.get("action") if isinstance(decision, dict) else "continue"
        actor = str(decision.get("actor") or "cli") if isinstance(decision, dict) else "cli"
        if action == "reject":
            msg = "首次投递人工验收未通过：话术未确认送达"
            self.db.record_apply_failure(job_id, "manual_review", "rejected", msg)
            self.db.update_job(job_id, status="apply_failed", match_reason=msg)
            self.db.bump("applied_count", -1)
            self.db.add_audit(
                "reject", job_id, job.get("company_name"), job.get("job_title"),
                job.get("greeting", ""), actor,
                note="首次投递验收未通过，回滚状态并扣减今日投递计数",
            )
            logger.warning(f"首次投递验收未通过，已回滚 {job_id} 的状态并扣减今日投递计数")
            return {"applied": max(0, int(state.get("applied", 0)) - 1), "note": msg}

        self.db.set_flag("first_apply_reviewed", "1")
        self.db.add_audit(
            "confirm", job_id, job.get("company_name"), job.get("job_title"),
            job.get("greeting", ""), actor, note="首次投递验收通过",
        )
        logger.success("首次投递人工验收通过，后续投递不再暂停")
        return {}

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
        if status in ("finished", "frozen"):
            return END
        if status in ("waiting_window", "quota_reached"):
            return "sleep"
        if not state.get("pending"):
            return "scan"
        return "match"

    def _route_after_match(self, state: PilotState) -> str:
        if state.get("current_decision") == "approved" and not self.dry_run:
            return "approve"
        return "nap"

    def _route_after_approve(self, state: PilotState) -> str:
        if state.get("current_approval") == "approved":
            return "apply"
        return "nap"

    def _route_after_apply(self, state: PilotState) -> str:
        # 投递成功 → 进入验收闸门（节点内部判断是否已验收/是否 dry_run）
        if state.get("current_decision") == "applied":
            return "review"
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
        graph.add_node("approve", self._approve)
        graph.add_node("apply", self._apply)
        graph.add_node("review", self._review)
        graph.add_node("nap", self._nap)

        graph.add_edge(START, "guard")
        graph.add_conditional_edges(
            "guard",
            self._route_after_guard,
            {"sleep": "sleep", "scan": "scan", "match": "match", END: END},
        )
        graph.add_edge("sleep", "guard")
        graph.add_edge("scan", "guard")
        graph.add_conditional_edges(
            "match",
            self._route_after_match,
            {"approve": "approve", "nap": "nap"},
        )
        graph.add_conditional_edges(
            "approve", self._route_after_approve, {"apply": "apply", "nap": "nap"}
        )
        graph.add_conditional_edges(
            "apply", self._route_after_apply, {"review": "review", "nap": "nap"}
        )
        graph.add_edge("review", "nap")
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
    def run(
        self,
        thread_id: str,
        initial: dict[str, Any] | None = None,
        resume: bool = False,
        resume_payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """执行或恢复状态机。返回最终状态与是否处于挂起。

        resume_payload: 恢复挂起节点时传给 interrupt() 的值，如 {"action": "continue"} / {"action": "reject"}。
        """
        graph = self.compile()
        config = {"configurable": {"thread_id": thread_id}}

        if resume:
            snapshot = graph.get_state(config)
            if not snapshot or not snapshot.next:
                logger.warning(f"线程 {thread_id} 没有可恢复的挂起任务")
                return {"interrupted": False, "state": dict(snapshot.values or {}) if snapshot else {}}
            logger.info(f"从 checkpoint 恢复（挂起于 {list(snapshot.next)}）")
            graph.invoke(Command(resume=resume_payload or {"action": "continue"}), config)
        else:
            graph.invoke(initial or {}, config)

        snapshot = graph.get_state(config)
        values = dict(snapshot.values or {})
        interrupted = bool(snapshot.next)
        next_nodes = list(snapshot.next or [])
        if interrupted:
            if "approve" in next_nodes:
                cur = values.get("current") or {}
                self.db.set_state("awaiting_approval")
                self.db.set_flag(
                    "pending_approval",
                    json.dumps(self._approval_payload(cur), ensure_ascii=False),
                )
                logger.warning(
                    f"投递待人工放行：{cur.get('company_name') or '-'} / {cur.get('job_title') or '-'}。"
                    f"可在面板审批卡片确认，或执行：python main.py --continue --thread {thread_id}；"
                    f"跳过该岗位执行：python main.py --continue --skip --thread {thread_id}"
                )
            elif "review" in next_nodes:
                cur = values.get("current") or {}
                self.db.set_state("awaiting_review")
                logger.warning(
                    f"首次投递待验收：{cur.get('company_name') or '-'} / {cur.get('job_title') or '-'}。"
                    f"请到浏览器会话核对话术气泡，确认后执行：python main.py --continue --thread {thread_id}；"
                    f"若未送达执行：python main.py --continue --reject --thread {thread_id}"
                )
            else:
                self.db.set_state("captcha_paused")
                logger.warning(
                    f"任务已挂起（{next_nodes}）。请在浏览器中完成验证后执行："
                    f"python main.py --continue --thread {thread_id}"
                )
        else:
            self.db.set_state("idle")
            self.db.set_flag("pending_approval", "")  # 正常结束/收工时清掉残留审批卡片
        return {"interrupted": interrupted, "next": next_nodes, "state": values}
