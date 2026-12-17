"""配置与日志加载：读 YAML、按环境变量覆盖敏感项、初始化 loguru。"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from loguru import logger

ROOT_DIR = Path(__file__).resolve().parent.parent
SETTINGS_PATH = ROOT_DIR / "config" / "settings.yaml"
SELECTORS_PATH = ROOT_DIR / "config" / "selectors" / "platform.yaml"

ENV_API_KEY = "JOBPILOT_LLM_API_KEY"
ENV_WEBHOOK = "JOBPILOT_WEBHOOK"


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"配置文件缺失: {path}")
    with path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def resolve(path_like: str | Path) -> Path:
    """把配置里的相对路径解析为项目内绝对路径。"""
    p = Path(path_like)
    return p if p.is_absolute() else (ROOT_DIR / p).resolve()


@lru_cache(maxsize=1)
def load_settings() -> dict[str, Any]:
    cfg = _read_yaml(SETTINGS_PATH)

    llm = cfg.setdefault("llm", {})
    if not llm.get("api_key"):
        llm["api_key"] = os.getenv(ENV_API_KEY, "").strip()

    notify = cfg.setdefault("notify", {})
    if not notify.get("webhook"):
        notify["webhook"] = os.getenv(ENV_WEBHOOK, "").strip()

    return cfg


@lru_cache(maxsize=1)
def load_selectors() -> dict[str, Any]:
    return _read_yaml(SELECTORS_PATH)


def setup_logging() -> None:
    """终端 + 文件双输出。重复调用只生效一次。"""
    cfg = load_settings().get("logging", {})
    level = cfg.get("level", "INFO")
    log_dir = resolve(cfg.get("dir", "./logs"))
    log_dir.mkdir(parents=True, exist_ok=True)

    logger.remove()
    logger.add(
        sink=lambda msg: print(msg, end=""),
        level=level,
        format=(
            "<green>{time:HH:mm:ss}</green> | <level>{level: <7}</level> | "
            "<cyan>{name}</cyan>:<cyan>{function}</cyan> - {message}"
        ),
        colorize=True,
    )
    logger.add(
        log_dir / "job_pilot_{time:YYYY-MM-DD}.log",
        level=level,
        rotation=cfg.get("rotation", "10 MB"),
        retention=cfg.get("retention", "14 days"),
        encoding="utf-8",
        enqueue=True,
    )
