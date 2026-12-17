"""Webhook 通知：飞书 / 钉钉 / Server酱。

设计原则：通知失败绝不能影响主流程，一律只记日志。
"""

from __future__ import annotations

from typing import Any

import httpx
from loguru import logger


class Notifier:
    def __init__(self, settings: dict[str, Any]):
        cfg = settings.get("notify", {})
        self.enabled = bool(cfg.get("enabled", False))
        self.channel = str(cfg.get("channel", "feishu")).lower()
        self.webhook = str(cfg.get("webhook", "")).strip()
        self.notify_on = set(cfg.get("notify_on", []) or [])

    # ------------------------------------------------------------------
    def send(self, event: str, title: str, content: str) -> bool:
        """按事件类型推送。返回是否真的发送成功。"""
        if not self.enabled:
            logger.info(f"[通知·未启用] {event} | {title} | {content}")
            return False
        if self.notify_on and event not in self.notify_on:
            logger.debug(f"[通知·事件未订阅] {event}")
            return False
        if not self.webhook:
            logger.warning(f"[通知·未配置 Webhook] {event} | {title} | {content}")
            return False

        text = f"【JobPilot】{title}\n{content}"
        try:
            if self.channel == "feishu":
                payload: dict[str, Any] = {"msg_type": "text", "content": {"text": text}}
                resp = httpx.post(self.webhook, json=payload, timeout=10)
            elif self.channel == "dingtalk":
                payload = {"msgtype": "text", "text": {"content": text}}
                resp = httpx.post(self.webhook, json=payload, timeout=10)
            elif self.channel == "serverchan":
                resp = httpx.post(
                    self.webhook, data={"title": f"JobPilot {title}", "desp": content}, timeout=10
                )
            else:
                logger.warning(f"未知通知渠道: {self.channel}")
                return False

            ok = resp.status_code < 300
            if ok:
                logger.success(f"[通知已推送] {event} | {title}")
            else:
                logger.warning(f"[通知失败] HTTP {resp.status_code}: {resp.text[:200]}")
            return ok
        except Exception as exc:  # noqa: BLE001 - 通知异常绝不能打断主流程
            logger.warning(f"[通知异常] {type(exc).__name__}: {exc}")
            return False
