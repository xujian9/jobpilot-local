"""投递失败截图留痕：命名、保存与过期清理。

截图统一落在 `logging.screenshot_dir`（默认 ./logs/screenshots），
文件名 `{时间}_{公司}_{stage}.png`，默认保留 `logging.screenshot_keep_days` 天。
"""

from __future__ import annotations

import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from utils.config import resolve

_BAD_CHARS = re.compile(r'[\\/:*?"<>|\s]+')


def screenshot_dir(settings: dict[str, Any]) -> Path:
    cfg = settings.get("logging", {}) if settings else {}
    return resolve(cfg.get("screenshot_dir", "./logs/screenshots"))


def screenshot_keep_days(settings: dict[str, Any]) -> int:
    cfg = settings.get("logging", {}) if settings else {}
    try:
        return int(cfg.get("screenshot_keep_days", 7))
    except (TypeError, ValueError):
        return 7


def _safe_part(text: Any, limit: int, fallback: str) -> str:
    cleaned = _BAD_CHARS.sub("_", str(text or "")).strip("._")
    return cleaned[:limit] or fallback


def failure_screenshot_name(job: dict[str, Any], stage: str, now: datetime | None = None) -> str:
    """生成截图文件名（纯文件名，不含目录）：{时间}_{公司}_{stage}.png。"""
    now = now or datetime.now()
    company = _safe_part(job.get("company_name"), 16, "unknown")
    stage_part = _safe_part(stage, 20, "unknown")
    return f"{now.strftime('%Y%m%d_%H%M%S')}_{company}_{stage_part}.png"


def cleanup_old_screenshots(directory: Path, keep_days: int = 7) -> int:
    """删除目录下超过保留期的 png 截图，返回删除数量。"""
    if keep_days <= 0 or not directory.exists():
        return 0
    cutoff = time.time() - keep_days * 86400
    removed = 0
    for path in directory.glob("*.png"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed
