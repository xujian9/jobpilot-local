"""环境与配置自检（--doctor / 面板「体检」）。

逐项检查并给出「通过 / 警告 / 失败 + 修复建议」，覆盖：
配置解析、大模型连通性、候选人画像与附件简历、Chrome 登录缓存、
浏览器与依赖、选择器配置完整性、数据库与迁移、风控护栏状态。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from utils.config import load_selectors, load_settings, resolve

REQUIRED_SECTIONS = ("llm", "browser", "guardian", "scan", "match", "concierge", "workflow", "storage", "logging")

# 关键选择器路径（缺失会导致核心链路直接失效，必须非空列表）
REQUIRED_SELECTORS = (
    "login.logged_in",
    "search.input",
    "list.card",
    "detail.chat_button",
    "captcha.elements",
    "chat.conversation_item",
    "chat.input_box",
    "chat.send_button",
)

STATUS_ICONS = {"pass": "✅", "warn": "⚠️", "fail": "❌"}


def _check(name: str, status: str, message: str, hint: str = "") -> dict[str, Any]:
    return {"name": name, "status": status, "message": message, "hint": hint}


def _report(checks: list[dict[str, Any]]) -> dict[str, Any]:
    summary = {"pass": 0, "warn": 0, "fail": 0}
    for item in checks:
        summary[item["status"]] = summary.get(item["status"], 0) + 1
    return {
        "ok": summary["fail"] == 0,
        "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "summary": summary,
        "checks": checks,
    }


def _get_path(data: dict[str, Any], dotted: str) -> Any:
    cur: Any = data
    for part in dotted.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def _run(name: str, fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """单检查项兜底：内部异常转成 fail，避免整个体检崩掉。"""
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001
        return _check(name, "fail", f"检查执行异常：{type(exc).__name__}: {exc}")


def run_doctor(
    settings: dict[str, Any] | None = None,
    db: Any = None,
    probe_llm: bool = True,
) -> dict[str, Any]:
    """执行全部自检，返回 {ok, checked_at, summary, checks}。

    probe_llm=True 时会真实调用一次极小的大模型请求验证连通性（会消耗极少 Token）。
    """
    checks: list[dict[str, Any]] = []

    try:
        settings = settings or load_settings()
    except Exception as exc:  # noqa: BLE001
        checks.append(_check("配置", "fail", f"settings.yaml 读取失败：{exc}", "检查 config/settings.yaml 格式是否正确"))
        return _report(checks)

    # 1) 配置
    def check_config() -> dict[str, Any]:
        missing = [k for k in REQUIRED_SECTIONS if not settings.get(k)]
        if missing:
            return _check("配置", "fail", f"settings.yaml 缺少段落：{', '.join(missing)}", "对照 README 的配置说明补齐")
        mode = "演习模式（dry_run=true，不真实投递）" if settings.get("dry_run", True) else "真实投递模式（dry_run=false）"
        return _check("配置", "pass", f"settings.yaml 解析正常 · {mode}")

    checks.append(_run("配置", check_config))

    # 2) 大模型
    def check_llm() -> dict[str, Any]:
        cfg = dict(settings.get("llm", {}))
        if not cfg.get("api_key"):
            return _check(
                "大模型", "fail", "未配置 LLM API Key",
                "在 config/settings.yaml 填 llm.api_key，或设置环境变量 JOBPILOT_LLM_API_KEY",
            )
        model = cfg.get("model", "-")
        if not probe_llm:
            return _check("大模型", "pass", f"已配置 API Key（模型 {model}，未做连通性探测）")
        from core.llm import LLMClient

        probe_cfg = {
            **cfg,
            "max_retries": 1,
            "max_tokens": 16,
            "timeout": min(float(cfg.get("timeout", 60)), 15),
        }
        client = LLMClient(probe_cfg)
        reply = client.chat("你是连通性测试助手，只回复 OK。", "ping")
        return _check("大模型", "pass", f"调用成功（{model}）：{str(reply).strip()[:20]}")

    checks.append(_run("大模型", check_llm))

    # 数据库（未传入则自建并负责关闭）
    own_db = False
    if db is None:
        from storage.db import Database

        db = Database(resolve(settings.get("storage", {}).get("db_path", "./data/job_pilot.db")))
        own_db = True

    try:
        # 3) 画像与简历
        def check_profile() -> dict[str, Any]:
            row = db.get_profile()
            if not row:
                return _check(
                    "画像与简历", "fail", "尚未初始化候选人画像",
                    "python main.py --init --resume <简历.pdf> --role <目标职业>",
                )
            keywords = row.get("keywords") or []
            resume = resolve(settings.get("concierge", {}).get("resume_path", "./data/uploads/resume.pdf"))
            base = f"目标职业 {row.get('target_role') or '-'} · 关键词 {len(keywords)} 个"
            if resume.is_file():
                return _check("画像与简历", "pass", f"{base} · 附件简历已就绪")
            return _check(
                "画像与简历", "warn", f"{base} · 附件简历缺失（收件箱无法自动发简历）",
                "重新执行 --init 会自动把简历复制到 data/uploads/resume.pdf",
            )

        checks.append(_run("画像与简历", check_profile))

        # 4) 登录态（只能判断本地是否有登录缓存，Cookie 是否有效需实测）
        def check_login() -> dict[str, Any]:
            profile_dir = resolve(settings.get("browser", {}).get("user_data_dir", "./data/chrome_profile"))
            has_profile = profile_dir.is_dir() and any(
                p.is_dir() and p.name.startswith(("Default", "Profile")) for p in profile_dir.iterdir()
            )
            if has_profile:
                return _check(
                    "登录态", "pass", "检测到 Chrome 持久化登录目录（Cookie 是否仍有效请运行 --scan 验证）"
                )
            return _check(
                "登录态", "warn", "尚未检测到登录缓存，需要扫码登录",
                "运行 python main.py --scan --limit 5，在弹出的 Chrome 里扫码",
            )

        checks.append(_run("登录态", check_login))

        # 5) 浏览器与依赖
        def check_browser() -> dict[str, Any]:
            import importlib.util

            from browser.driver import BrowserDriver

            if importlib.util.find_spec("DrissionPage") is None:
                return _check("浏览器", "fail", "未安装 DrissionPage", "pip install -r requirements.txt")
            configured = str(settings.get("browser", {}).get("chrome_path") or "").strip()
            chrome = configured if configured and Path(configured).exists() else BrowserDriver._detect_chrome()
            if not chrome:
                return _check(
                    "浏览器", "fail", "未找到 Chrome 浏览器",
                    "安装 Chrome，或在 config/settings.yaml 的 browser.chrome_path 指定路径",
                )
            return _check("浏览器", "pass", f"Chrome 就绪：{chrome}")

        checks.append(_run("浏览器", check_browser))

        # 6) 选择器配置
        def check_selectors() -> dict[str, Any]:
            selectors = load_selectors()
            missing = [
                path for path in REQUIRED_SELECTORS
                if not isinstance(_get_path(selectors, path), list) or not _get_path(selectors, path)
            ]
            if missing:
                return _check(
                    "选择器配置", "fail", f"关键选择器缺失或为空：{', '.join(missing)}",
                    "检查 config/selectors/platform.yaml（平台改版后需同步更新）",
                )
            total = sum(
                1 for group in selectors.values() if isinstance(group, dict) for v in group.values() if isinstance(v, list)
            )
            return _check("选择器配置", "pass", f"关键选择器齐全（共 {total} 组）")

        checks.append(_run("选择器配置", check_selectors))

        # 7) 数据库与迁移
        def check_db() -> dict[str, Any]:
            jobs = db.count_jobs()
            pending = db.count_pending()
            stats = db.ensure_today()
            tables = {row[0] for row in db._conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            job_cols = {row[1] for row in db._conn.execute("PRAGMA table_info(applied_jobs)")}
            fail_cols = {row[1] for row in db._conn.execute("PRAGMA table_info(apply_failures)")}
            missing = []
            if "audit_log" not in tables:
                missing.append("audit_log")
            for col in ("greeting_variant", "fail_screenshot"):
                if col not in job_cols:
                    missing.append(f"applied_jobs.{col}")
            if "screenshot" not in fail_cols:
                missing.append("apply_failures.screenshot")
            if missing:
                return _check("数据库", "fail", f"表结构缺少字段：{', '.join(missing)}", "删除 data/jobpilot.db 重建或检查迁移逻辑")
            return _check(
                "数据库", "pass",
                f"岗位 {jobs} 条 · 待接管 {pending} 条 · 今日状态 {stats.get('state') or 'idle'}",
            )

        checks.append(_run("数据库", check_db))

        # 8) 风控护栏状态
        def check_guardian() -> dict[str, Any]:
            from core.guardian import Guardian

            guardian = Guardian(settings, db)
            if guardian.frozen_today():
                return _check("风控护栏", "warn", f"今日验证码冻结：{guardian.status_line()}", "今天不要再运行，明天自动解冻")
            block = guardian.round_block_reason()
            if block:
                return _check("风控护栏", "warn", f"{block} | {guardian.status_line()}", "属正常护栏，冷却结束或次日自动恢复")
            return _check("风控护栏", "pass", guardian.status_line())

        checks.append(_run("风控护栏", check_guardian))
    finally:
        if own_db:
            db.close()

    return _report(checks)


def format_report(report: dict[str, Any]) -> str:
    """把体检结果格式化成终端友好的文本。"""
    lines = ["", "=" * 66, "系统体检报告", "-" * 66]
    for item in report.get("checks", []):
        icon = STATUS_ICONS.get(item["status"], "?")
        lines.append(f"{icon} {item['name']}：{item['message']}")
        if item.get("hint"):
            lines.append(f"   ↳ 建议：{item['hint']}")
    summary = report.get("summary", {})
    lines.append("-" * 66)
    verdict = "全部通过" if report.get("ok") else "存在问题，请按建议处理"
    lines.append(
        f"结论：{verdict}（通过 {summary.get('pass', 0)} · 警告 {summary.get('warn', 0)} · 失败 {summary.get('fail', 0)}）"
        f"  {report.get('checked_at', '')}"
    )
    lines.append("=" * 66)
    return "\n".join(lines)
