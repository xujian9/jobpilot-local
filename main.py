"""JobPilot-Local CLI 入口。

Phase 1：
  python main.py --init --resume ./test.pdf --role "Python开发"
  python main.py --scan --limit 10
Phase 2：
  python main.py --match --limit 10     # 对已抓取的 scanned 岗位打分 + 生成话术（演习）
  python main.py --run --limit 10       # 抓取 → 过滤 → 打分 → 话术 全链路（演习）
Phase 3：
  python main.py --auto --limit 30      # LangGraph 挂机：巡航 + 匹配 + 投递 + 风控闭环
  python main.py --continue             # 验证码挂起后从 checkpoint 恢复
Phase 4：
  python main.py --inbox --limit 10     # 处理一轮未读 HR 消息（分类 / 回复 / 发简历 / 升级人工）
  python main.py --inbox --loop         # 持续轮询未读消息
  python main.py --web                  # 本地面板：http://127.0.0.1:8765
  python main.py --status               # 查看画像与今日战报
  python main.py --doctor               # 环境与配置自检（配置/LLM/画像/登录/浏览器/选择器/数据库/护栏）
"""

from __future__ import annotations

import argparse
import sys
from typing import Any

from loguru import logger

from utils.config import load_settings, resolve, setup_logging

STAGE_LABELS = {
    "hard_filter": "硬过滤",
    "llm_score": "LLM 打分",
    "greeting_qc": "话术质检",
    "passed": "通过",
}


def _print_jobs(jobs: list[dict[str, Any]]) -> None:
    if not jobs:
        print("（本次没有新增岗位）")
        return
    print("\n" + "=" * 78)
    print(f"{'#':<3}{'公司':<20}{'岗位':<22}{'薪资':<14}{'HR活跃':<10}")
    print("-" * 78)
    for i, job in enumerate(jobs, 1):
        print(
            f"{i:<3}"
            f"{(job.get('company_name') or '-')[:18]:<20}"
            f"{(job.get('job_title') or '-')[:20]:<22}"
            f"{(job.get('salary_range') or '-')[:12]:<14}"
            f"{(job.get('hr_active_status') or '未知')[:8]:<10}"
        )
    print("=" * 78)


def _print_record(idx: int, total: int, rec: dict[str, Any]) -> None:
    marks = {
        "dry_run": "✅ 演习通过（未发送）",
        "approved": "✅ 通过（进入投递）",
    }
    mark = marks.get(rec["decision"], "⛔ 淘汰")
    print(
        f"\n[{idx}/{total}] {rec.get('company_name') or '-'} | {rec.get('job_title') or '-'} | "
        f"{rec.get('salary_range') or '-'} | HR {rec.get('hr_active_status') or '未知'}"
    )
    print(f"  结论 : {mark}（{STAGE_LABELS.get(rec['stage'], rec['stage'])}）")
    if rec.get("score") is not None:
        print(f"  打分 : {rec['score']} / 100")
    print(f"  理由 : {rec.get('reason') or '-'}")
    if rec.get("greeting"):
        print(f"  话术（{rec['greeting_len']} 字）: {rec['greeting']}")


def _print_match_summary(records: list[dict[str, Any]]) -> None:
    passed = [r for r in records if r["decision"] == "dry_run"]
    skipped = [r for r in records if r["decision"] != "dry_run"]
    by_stage: dict[str, int] = {}
    for r in skipped:
        key = STAGE_LABELS.get(r["stage"], r["stage"])
        by_stage[key] = by_stage.get(key, 0) + 1

    print("\n" + "=" * 78)
    print(f"演习汇总：处理 {len(records)} 条 | 通过 {len(passed)} 条（dry_run，未发送）| 淘汰 {len(skipped)} 条")
    if by_stage:
        print("淘汰分布：" + " | ".join(f"{k} {v} 条" for k, v in by_stage.items()))
    print("=" * 78)


# ----------------------------------------------------------------------
# --init
# ----------------------------------------------------------------------
def cmd_init(args: argparse.Namespace) -> int:
    from core.llm import LLMClient, LLMError
    from core.profiler import run_init
    from storage.db import Database

    settings = load_settings()
    db = Database(resolve(settings["storage"]["db_path"]))
    try:
        llm = LLMClient()  # 未配置 API Key 会在这里直接报错
        profile = run_init(args.resume, args.role, db, llm)
    except LLMError as exc:
        logger.error(str(exc))
        return 1
    except (FileNotFoundError, ValueError) as exc:
        logger.error(f"简历解析失败：{exc}")
        return 1

    # 留一份附件简历给 Concierge 发送用
    try:
        import shutil
        from pathlib import Path

        target = resolve(settings.get("concierge", {}).get("resume_path", "./data/uploads/resume.pdf"))
        target.parent.mkdir(parents=True, exist_ok=True)
        source = Path(args.resume)
        if source.resolve() != target.resolve():
            shutil.copy2(source, target)
        logger.info(f"附件简历已就绪：{target}")
    except Exception as exc:  # noqa: BLE001 - 复制失败不影响画像
        logger.warning(f"附件简历复制失败（Concierge 将无法自动发简历）：{exc}")

    print("\n=== 候选人画像 ===")
    print(f"目标职业   : {args.role}")
    print(f"工作年限   : {profile.experience_years}")
    print(f"核心技能   : {'、'.join(profile.skills)}")
    print(f"搜索关键词 : {'、'.join(profile.search_keywords)}")
    print(f"黑名单     : {'、'.join(profile.blacklist_keywords)}")
    print("\n--- 核心项目 ---")
    for p in profile.projects:
        print(f"· {p.title}\n  痛点: {p.pain_point}\n  成果: {p.outcome}")
    print("\n--- 事实库（自动回复 HR 的唯一依据）---")
    for k, v in profile.facts.items():
        print(f"· {k}: {v}")
    return 0


# ----------------------------------------------------------------------
# 匹配流水线（Phase 2 演习）
# ----------------------------------------------------------------------
def _match_flow(settings: dict[str, Any], db, profile_row: dict[str, Any], limit: int) -> int:
    from core.llm import LLMClient, LLMError
    from core.matcher import process_job

    if not settings.get("dry_run", True):
        logger.warning("Phase 2 尚未实现真实投递，本次强制按 dry_run 处理：只打分与生成话术，不发送任何消息")

    try:
        llm = LLMClient()
    except LLMError as exc:
        logger.error(str(exc))
        return 1

    jobs = db.list_jobs(status="scanned", limit=limit)
    if not jobs:
        logger.info("没有待处理的 scanned 岗位，先执行 --scan 或直接用 --run")
        return 0

    logger.info(f"开始演习匹配：{len(jobs)} 条岗位 | 通过线 {settings.get('match', {}).get('pass_score', 70)} 分")
    records: list[dict[str, Any]] = []
    try:
        for idx, job in enumerate(jobs, 1):
            record = process_job(job, profile_row["profile"], llm, settings, db)
            records.append(record)
            _print_record(idx, len(jobs), record)
    except KeyboardInterrupt:
        logger.warning("用户中断，已完成的结果已落库")
    except LLMError as exc:
        logger.error(f"LLM 调用失败，演习中止：{exc}")

    if records:
        _print_match_summary(records)
    return 0


def cmd_match(args: argparse.Namespace) -> int:
    from storage.db import Database

    settings = load_settings()
    db = Database(resolve(settings["storage"]["db_path"]))
    profile_row = db.get_profile()
    if not profile_row:
        logger.error("尚未初始化画像，请先执行：python main.py --init --resume <pdf> --role <职业>")
        return 1
    return _match_flow(settings, db, profile_row, args.limit)


# ----------------------------------------------------------------------
# --scan / --run
# ----------------------------------------------------------------------
def cmd_scan(args: argparse.Namespace, then_match: bool = False) -> int:
    from browser.platform_adapter import PlatformAdapter
    from browser.driver import BrowserDriver, CaptchaDetectedError
    from core.guardian import Guardian
    from storage.db import Database

    settings = load_settings()
    db = Database(resolve(settings["storage"]["db_path"]))

    profile_row = db.get_profile()
    if not profile_row:
        logger.error("尚未初始化画像，请先执行：python main.py --init --resume <pdf> --role <职业>")
        return 1

    guardian = Guardian(settings, db)
    if guardian.frozen_today():
        logger.error("今日已因验证码冻结，不再巡航（验证码是封号前兆，请明天再试）")
        return 3

    keywords = args.keywords or profile_row["keywords"]
    if not keywords:
        logger.error("没有可用搜索词，请重新 --init 或用 --keywords 指定")
        return 1

    logger.info(f"目标职业：{profile_row['target_role']} | 搜索词：{keywords} | 上限：{args.limit}")
    if settings.get("dry_run", True):
        logger.info("当前为 dry_run 演习模式：只巡航抓取，不发送任何消息")

    driver = BrowserDriver(settings)
    adapter = PlatformAdapter(driver, db)
    db.set_state("running")
    try:
        with driver:
            if not adapter.ensure_login(wait_seconds=args.login_wait):
                db.set_state("idle")
                return 1
            jobs = adapter.scan(keywords, limit=args.limit)
        _print_jobs(jobs)
        stats = db.bump("scanned_count", 0)
        print(
            f"\n今日累计：浏览 {stats['scanned_count']} 条 | 投递 {stats['applied_count']} 条 | "
            f"自动回复 {stats['replied_count']} 条"
        )
        db.set_state("idle")
    except CaptchaDetectedError as exc:
        db.set_state("captcha_paused")
        guardian.captcha_freeze()
        logger.error(f"⚠️ 命中风控/验证码，任务已熔断：{exc}")
        logger.error("请在浏览器中手动完成验证后重新执行命令；频繁重试会加速封号")
        return 2
    except KeyboardInterrupt:
        db.set_state("idle")
        logger.warning("用户中断，任务已安全停止")
        return 130
    except Exception as exc:  # noqa: BLE001
        db.set_state("idle")
        logger.exception(f"巡航过程异常终止: {exc}")
        return 1

    if then_match:
        return _match_flow(settings, db, profile_row, args.limit)
    return 0


# ----------------------------------------------------------------------
# --auto / --continue（Phase 3：LangGraph 全自动状态机）
# ----------------------------------------------------------------------
def cmd_auto(args: argparse.Namespace, resume: bool = False) -> int:
    from browser.platform_adapter import PlatformAdapter
    from browser.driver import BrowserDriver, CaptchaDetectedError
    from core.guardian import Guardian
    from core.llm import LLMClient, LLMError
    from graph.workflow import PilotWorkflow
    from storage.db import Database
    from utils.notifier import Notifier

    settings = load_settings()
    db = Database(resolve(settings["storage"]["db_path"]))
    profile_row = db.get_profile()
    if not profile_row:
        logger.error("尚未初始化画像，请先执行：python main.py --init --resume <pdf> --role <职业>")
        return 1

    try:
        llm = LLMClient()
    except LLMError as exc:
        logger.error(str(exc))
        return 1

    dry_run = bool(settings.get("dry_run", True))
    thread_id = args.thread or settings.get("workflow", {}).get("thread_id", "jobpilot")
    if dry_run:
        logger.info("dry_run 演习模式：全程只打分与生成话术，不点击发送")
    else:
        logger.warning("⚠️ 真实投递模式：将点击「立即沟通」并发送打招呼语")

    guardian = Guardian(settings, db)
    notifier = Notifier(settings)
    logger.info(guardian.status_line())

    # 频率护栏：真实投递模式下检查轮次/冷却/验证码冻结（dry_run 演习不受限）
    if not dry_run:
        if resume:
            if guardian.frozen_today():
                logger.error(
                    "今日已因验证码冻结，不能继续运行（验证码是封号前兆，请明天再试；"
                    "如已确认账号安全可关闭 guardian.freeze_after_captcha）"
                )
                return 3
        else:
            block = guardian.round_block_reason()
            if block:
                logger.error(f"频率护栏拦截：{block}")
                return 3

    driver = BrowserDriver(settings)
    adapter = PlatformAdapter(driver, db)
    workflow = PilotWorkflow(
        settings,
        db,
        llm,
        adapter,
        guardian,
        notifier,
        profile_row["profile"],
        on_record=_print_record,
    )

    try:
        with driver:
            if not adapter.ensure_login(wait_seconds=args.login_wait):
                return 1
            if resume:
                actor = str(getattr(args, "actor", "cli") or "cli")
                if getattr(args, "reject", False):
                    payload = {"action": "reject", "actor": actor}
                elif getattr(args, "skip", False):
                    payload = {"action": "skip", "actor": actor}
                else:
                    payload = {"action": "continue", "actor": actor}
                result = workflow.run(thread_id, resume=True, resume_payload=payload)
            else:
                keywords = args.keywords or profile_row["keywords"]
                if not keywords:
                    logger.error("没有可用搜索词，请重新 --init 或用 --keywords 指定")
                    return 1
                if not dry_run:
                    guardian.start_round()
                initial = {
                    "keywords": keywords,
                    "limit": args.limit,
                    "pending": [],
                    "processed": 0,
                    "applied": 0,
                    "since_nap": 0,
                    "status": "running",
                }
                result = workflow.run(thread_id, initial=initial)
    except CaptchaDetectedError as exc:
        db.set_state("captcha_paused")
        guardian.captcha_freeze()
        logger.error(f"⚠️ 命中风控/验证码：{exc}（请手动验证后 --continue）")
        return 2
    except KeyboardInterrupt:
        db.set_state("idle")
        logger.warning("用户中断，状态已保存在 checkpoint，可用 --continue 恢复")
        return 130
    finally:
        workflow.close()

    state = result.get("state", {})
    stats = db.ensure_today()
    print("\n" + "=" * 78)
    print(f"状态机结果：{'挂起（等待人工处理）' if result['interrupted'] else '已结束'}")
    print(
        f"本次处理 {state.get('processed', 0)} 条 | 本次投递 {state.get('applied', 0)} 条 | "
        f"备注：{state.get('note') or '-'}"
    )
    print(
        f"今日累计：浏览 {stats['scanned_count']} | 投递 {stats['applied_count']} | "
        f"回复 {stats['replied_count']} | 状态 {stats['state']}"
    )
    if result["interrupted"] and "review" in (result.get("next") or []):
        cur = state.get("current") or {}
        print("\n[待验收] 首次真实投递已发出，请到浏览器会话核对话术气泡：")
        print(f"  公司/岗位 : {cur.get('company_name') or '-'} / {cur.get('job_title') or '-'}")
        print(f"  话术      : {cur.get('greeting') or '-'}")
        print(f"  详情链接  : {cur.get('detail_url') or '-'}")
        print("  已送达    : python main.py --continue")
        print("  未送达    : python main.py --continue --reject   # 回滚状态并扣减今日投递计数")
    print("=" * 78)
    return 2 if result["interrupted"] else 0


# ----------------------------------------------------------------------
# --followup（自动跟进：投递后长期无回复的 HR）
# ----------------------------------------------------------------------
def cmd_followup(args: argparse.Namespace) -> int:
    from browser.platform_adapter import PlatformAdapter
    from browser.driver import BrowserDriver, CaptchaDetectedError
    from core.concierge import Concierge
    from core.guardian import Guardian
    from storage.db import Database
    from utils.notifier import Notifier

    settings = load_settings()
    db = Database(resolve(settings["storage"]["db_path"]))
    profile_row = db.get_profile()
    if not profile_row:
        logger.error("尚未初始化画像，请先执行：python main.py --init --resume <pdf> --role <职业>")
        return 1

    guardian = Guardian(settings, db)
    if guardian.frozen_today():
        logger.error("今日已因验证码冻结，不再发送跟进（请明天再试）")
        return 3

    dry_run = bool(settings.get("dry_run", True))
    if dry_run:
        logger.info("dry_run 演习模式：只筛选跟进对象并生成跟进内容，不发送任何消息")
    else:
        logger.warning("⚠️ 真实跟进模式：将向长期未回复的 HR 发送一条跟进消息")

    driver = BrowserDriver(settings)
    adapter = PlatformAdapter(driver, db)
    concierge = Concierge(
        settings,
        db,
        None,
        adapter,
        Notifier(settings),
        profile_row["profile"],
        resume_text=profile_row.get("raw_resume") or "",
    )

    records: list[dict[str, Any]] = []
    db.set_state("running")
    try:
        with driver:
            if not adapter.ensure_login(wait_seconds=args.login_wait):
                db.set_state("idle")
                return 1
            records = concierge.run_followups(limit=args.limit)
            adapter.close_extra_tabs()
    except CaptchaDetectedError as exc:
        db.set_state("captcha_paused")
        guardian.captcha_freeze()
        logger.error(f"⚠️ 命中风控/验证码，任务已熔断：{exc}")
        return 2
    except KeyboardInterrupt:
        db.set_state("idle")
        logger.warning("用户中断，任务已安全停止")
        return 130
    except Exception as exc:  # noqa: BLE001
        db.set_state("idle")
        logger.exception(f"自动跟进异常终止: {exc}")
        return 1

    db.set_state("idle")
    print("\n" + "=" * 78)
    if not records:
        print("（没有需要跟进的岗位，或未找到对应会话）")
    for idx, rec in enumerate(records, 1):
        print(f"\n[{idx}/{len(records)}] {rec.get('company_name') or '-'} | {rec.get('job_title') or '-'}")
        print(f"  动作 : {ACTION_LABELS.get(rec['action'], rec['action'])}")
        print(f"  内容 : {rec.get('content')}")
        if rec.get("reason"):
            print(f"  说明 : {rec['reason']}")
    print("=" * 78)
    return 0


# ----------------------------------------------------------------------
# --inbox（Phase 4：消息托管 Concierge）
# ----------------------------------------------------------------------
INTENT_LABELS = {
    "ask_resume": "索要简历",
    "routine_qa": "常规问答",
    "escalate": "升级人工",
    "reject": "明确拒绝",
}
AUDIT_LABELS = {
    "approve": "放行投递",
    "skip": "跳过岗位",
    "confirm": "验收通过",
    "reject": "验收回滚",
}
ACTION_LABELS = {
    "dry_run": "演习（未发送）",
    "auto_replied": "已自动回复",
    "resume_sent": "已发送附件简历",
    "escalated": "待人工接管",
    "marked_rejected": "已标记拒绝（不回复）",
    "followup_dry_run": "演习（未发送跟进）",
    "followup_sent": "已发送跟进",
    "followup_failed": "跟进发送失败",
}


def _print_inbox_records(records: list[dict[str, Any]]) -> None:
    if not records:
        print("\n（没有新的未读消息）")
        return
    for idx, rec in enumerate(records, 1):
        print(
            f"\n[{idx}/{len(records)}] {rec.get('company_name') or '-'} | "
            f"{rec.get('hr_name') or 'HR'} | {rec.get('job_title') or '-'}"
        )
        print(f"  HR 消息 : {rec['content']}")
        intent = INTENT_LABELS.get(rec["intent"], rec["intent"])
        if rec["intent"] == "escalate" and rec.get("escalate_type"):
            intent += f"（{rec['escalate_type']}）"
        print(f"  意图    : {intent}")
        print(f"  动作    : {ACTION_LABELS.get(rec['action'], rec['action'])}")
        if rec.get("reply"):
            print(f"  回复    : {rec['reply']}")
        if rec.get("reason"):
            print(f"  说明    : {rec['reason']}")


def cmd_inbox(args: argparse.Namespace) -> int:
    from browser.platform_adapter import PlatformAdapter
    from browser.driver import BrowserDriver, CaptchaDetectedError
    from core.concierge import Concierge
    from core.guardian import Guardian
    from core.llm import LLMClient, LLMError
    from storage.db import Database
    from utils.notifier import Notifier

    settings = load_settings()
    db = Database(resolve(settings["storage"]["db_path"]))
    profile_row = db.get_profile()
    if not profile_row:
        logger.error("尚未初始化画像，请先执行：python main.py --init --resume <pdf> --role <职业>")
        return 1

    try:
        llm = LLMClient()
    except LLMError as exc:
        logger.error(str(exc))
        return 1

    if settings.get("dry_run", True):
        logger.info("dry_run 演习模式：只做意图分类与生成回复，不发送任何消息")
    else:
        logger.warning("⚠️ 真实托管模式：将自动回复 HR 并发送附件简历")

    guardian = Guardian(settings, db)
    if guardian.frozen_today():
        logger.error("今日已因验证码冻结，不再处理收件箱（请明天再试）")
        return 3
    driver = BrowserDriver(settings)
    adapter = PlatformAdapter(driver, db)
    concierge = Concierge(
        settings,
        db,
        llm,
        adapter,
        Notifier(settings),
        profile_row["profile"],
        resume_text=profile_row.get("raw_resume") or "",
    )
    low, high = settings.get("concierge", {}).get("poll_interval", [45, 90])

    records: list[dict[str, Any]] = []
    db.set_state("running")
    try:
        with driver:
            if not adapter.ensure_login(wait_seconds=args.login_wait):
                db.set_state("idle")
                return 1
            while True:
                if args.loop and not guardian.in_work_window():
                    logger.info(f"不在作息窗口内，休眠等待 | {guardian.status_line()}")
                    guardian.wait_for_window()
                records.extend(concierge.run_once(max_conversations=args.limit))
                if not args.loop:
                    break
                driver.pause(float(low), float(high))
            adapter.close_extra_tabs()
    except CaptchaDetectedError as exc:
        db.set_state("captcha_paused")
        guardian.captcha_freeze()
        logger.error(f"⚠️ 命中风控/验证码，任务已熔断：{exc}")
        return 2
    except KeyboardInterrupt:
        db.set_state("idle")
        logger.warning("用户中断，任务已安全停止")
        return 130
    except Exception as exc:  # noqa: BLE001
        db.set_state("idle")
        logger.exception(f"收件箱处理异常终止: {exc}")
        return 1

    db.set_state("idle")
    _print_inbox_records(records)

    stats = db.ensure_today()
    print("\n" + "=" * 78)
    print(
        f"本轮处理 {len(records)} 条 | 自动处理 {sum(1 for r in records if not r['needs_human'])} 条 | "
        f"待人工接管 {db.count_pending()} 条"
    )
    print(
        f"今日累计：浏览 {stats['scanned_count']} | 投递 {stats['applied_count']} | "
        f"回复 {stats['replied_count']} | 状态 {stats['state']}"
    )
    print("=" * 78)
    return 0


# ----------------------------------------------------------------------
# --web（Phase 4：本地面板）
# ----------------------------------------------------------------------
def cmd_web(args: argparse.Namespace) -> int:
    import uvicorn

    from web.app import app

    cfg = load_settings().get("web", {})
    host = args.host or str(cfg.get("host", "127.0.0.1"))
    port = int(args.port or cfg.get("port", 8765))
    logger.info(f"本地面板已启动：http://{host}:{port}  （Ctrl+C 退出）")
    uvicorn.run(app, host=host, port=port, log_level="info")
    return 0


# ----------------------------------------------------------------------
# --status
# ----------------------------------------------------------------------
def cmd_status(_: argparse.Namespace) -> int:
    from core.guardian import Guardian
    from storage.db import Database

    settings = load_settings()
    db = Database(resolve(settings["storage"]["db_path"]))
    guardian = Guardian(settings, db)
    profile_row = db.get_profile()
    print("=== 画像 ===")
    if not profile_row:
        print("未初始化")
    else:
        print(f"目标职业   : {profile_row['target_role']}")
        print(f"搜索关键词 : {'、'.join(profile_row['keywords'])}")
        print(f"更新时间   : {profile_row['updated_at']}")

    print("\n=== 岗位库 ===")
    print(f"总记录数   : {db.count_jobs()}")
    for status in ("scanned", "skipped", "dry_run", "applied", "apply_failed", "replied", "interview", "rejected"):
        n = db.count_jobs(status)
        if n:
            print(f"  {status:<10}: {n}")

    print("\n=== 今日战报 ===")
    stats = db.ensure_today()
    print(
        f"浏览 {stats['scanned_count']} | 投递 {stats['applied_count']} | "
        f"回复 {stats['replied_count']} | 状态 {stats['state']}"
    )
    cap = guardian.rounds_per_day if guardian.rounds_per_day > 0 else "∞"
    cooldown = int(guardian.cooldown_remaining().total_seconds() // 60)
    print(
        f"轮次 {guardian.rounds_today()}/{cap} | 轮间冷却剩余 {cooldown} 分钟 | "
        f"验证码冻结 {'是' if guardian.frozen_today() else '否'}"
    )

    failures = db.list_apply_failures(limit=5)
    if failures:
        print("\n=== 最近投递失败（诊断） ===")
        for f in failures:
            shot = f" | 截图 {f.get('screenshot')}" if f.get("screenshot") else ""
            print(
                f"  · {f.get('company_name') or '-'} | [{f.get('stage')}/{f.get('code')}] "
                f"{(f.get('message') or '')[:50]} | {f.get('created_at')}{shot}"
            )

    audits = db.list_audit(limit=5)
    if audits:
        print("\n=== 人工闸门审计（最近 5 条） ===")
        for a in audits:
            print(
                f"  · {a.get('created_at')} | {AUDIT_LABELS.get(a.get('action'), a.get('action'))} | "
                f"{a.get('company_name') or '-'} / {a.get('job_title') or '-'} | 来源 {a.get('actor') or '-'}"
            )

    print("\n=== 收件箱 ===")
    print(f"待人工接管 : {db.count_pending()} 条")
    for msg in db.list_pending(limit=5):
        print(
            f"  · {msg.get('company_name') or '-'} | {msg.get('hr_name') or 'HR'}："
            f"{(msg.get('content') or '')[:40]}"
        )
    return 0


def cmd_doctor(_: argparse.Namespace) -> int:
    from core.doctor import format_report, run_doctor

    report = run_doctor(probe_llm=True)
    print(format_report(report))
    return 0 if report["ok"] else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="job-pilot-local",
        description="本地全托管求职 Agent（简历画像 + 岗位巡航 + 演习匹配 + 挂机投递 + 消息托管 + 本地面板）",
    )
    parser.add_argument("--init", action="store_true", help="解析简历并生成画像")
    parser.add_argument("--scan", action="store_true", help="巡航目标招聘平台抓取 JD")
    parser.add_argument("--match", action="store_true", help="对已抓取岗位打分并生成话术（演习）")
    parser.add_argument("--run", action="store_true", help="抓取 → 过滤 → 打分 → 话术 全链路（演习）")
    parser.add_argument("--auto", action="store_true", help="启动 LangGraph 全自动状态机（挂机）")
    parser.add_argument("--continue", dest="continue_run", action="store_true", help="从 checkpoint 恢复挂起的任务")
    parser.add_argument(
        "--reject",
        action="store_true",
        help="配合 --continue：首次投递人工验收未通过（话术未送达），回滚该岗位状态",
    )
    parser.add_argument(
        "--skip",
        action="store_true",
        help="配合 --continue：投递前人工审批不放行，跳过该岗位（本次运行不再投递它）",
    )
    parser.add_argument("--inbox", action="store_true", help="处理未读 HR 消息（分类 / 自动回复 / 发简历 / 升级人工）")
    parser.add_argument("--loop", action="store_true", help="配合 --inbox：按间隔持续轮询未读消息")
    parser.add_argument("--followup", action="store_true", help="自动跟进：给投递后长期无回复的 HR 发一条跟进（同岗位仅一次）")
    parser.add_argument("--web", action="store_true", help="启动本地面板（上传简历 / 一键启停 / 战报 / 待接管消息）")
    parser.add_argument("--host", type=str, help="面板监听地址（默认取配置 web.host）")
    parser.add_argument("--port", type=int, help="面板端口（默认取配置 web.port）")
    parser.add_argument("--thread", type=str, help="状态机线程 ID（默认取配置 workflow.thread_id）")
    parser.add_argument("--status", action="store_true", help="查看画像与今日战报")
    parser.add_argument("--doctor", action="store_true", help="环境与配置自检（配置/LLM/画像/登录/浏览器/选择器/数据库/护栏）")
    parser.add_argument("--actor", type=str, default="cli", help=argparse.SUPPRESS)  # 审计来源标记（cli/web）
    parser.add_argument("--resume", type=str, help="简历 PDF 路径（配合 --init）")
    parser.add_argument("--role", type=str, help="目标职业（配合 --init）")
    parser.add_argument("--limit", type=int, default=10, help="本次处理的岗位数上限（默认 10）")
    parser.add_argument(
        "--keywords", type=str, nargs="*", help="覆盖画像里的搜索词（配合 --scan / --run）"
    )
    parser.add_argument(
        "--login-wait", type=int, default=180, help="等待扫码登录的最长秒数（默认 180）"
    )
    return parser


def _dispatch(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    if args.init:
        if not args.resume or not args.role:
            parser.error("--init 需要同时提供 --resume <pdf路径> 和 --role <目标职业>")
        return cmd_init(args)
    if args.web:
        return cmd_web(args)
    if args.inbox:
        return cmd_inbox(args)
    if args.followup:
        return cmd_followup(args)
    if args.auto:
        return cmd_auto(args)
    if args.continue_run:
        return cmd_auto(args, resume=True)
    if args.run:
        return cmd_scan(args, then_match=True)
    if args.scan:
        return cmd_scan(args)
    if args.match:
        return cmd_match(args)
    if args.status:
        return cmd_status(args)
    if args.doctor:
        return cmd_doctor(args)

    parser.print_help()
    return 0


def main() -> int:
    setup_logging()
    parser = build_parser()
    args = parser.parse_args()
    try:
        return _dispatch(parser, args)
    except KeyboardInterrupt:
        logger.warning("用户中断，已退出")
        return 130
    except Exception as exc:  # noqa: BLE001 - 兜底：记录并推送，未捕获异常不静默
        logger.exception(f"未捕获异常：{type(exc).__name__}: {exc}")
        try:
            from utils.notifier import Notifier

            Notifier(load_settings()).send(
                "error", "任务异常退出", f"{type(exc).__name__}: {exc}"
            )
        except Exception:  # noqa: BLE001 - 通知失败不影响退出码
            pass
        return 1


if __name__ == "__main__":
    sys.exit(main())
