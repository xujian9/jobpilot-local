"""Webhook 通知：飞书 / 钉钉 / 企业微信 / Server酱。

设计原则：通知失败绝不能影响主流程，一律只记日志。

配置（`config/settings.yaml` 的 `notify` 段）：
    enabled: true
    channel: feishu | dingtalk | wecom | serverchan
    webhook: 留空时回退读取环境变量 JOBPILOT_WEBHOOK（避免把 webhook 写进版本库）
    notify_on: [captcha, quota, interview, escalate, error]
"""

from __future__ import annotations

import os
from typing import Any

import httpx
from loguru import logger

CHANNELS = ("feishu", "dingtalk", "wecom", "serverchan")


class Notifier:
    def __init__(self, settings: dict[str, Any]):
        cfg = settings.get("notify", {})
        self.enabled = bool(cfg.get("enabled", False))
        self.channel = str(cfg.get("channel", "feishu")).strip().lower()
        self.webhook = str(cfg.get("webhook", "") or "").strip() or os.environ.get(
            "JOBPILOT_WEBHOOK", ""
        ).strip()
        self.notify_on = set(cfg.get("notify_on", []) or [])

    # ------------------------------------------------------------------
    def _payload(self, text: str, title: str, content: str) -> dict[str, Any] | None:
        """按渠道构造请求体；未知渠道返回 None。"""
        if self.channel == "feishu":
            return {"msg_type": "text", "content": {"text": text}}
        if self.channel == "dingtalk":
            return {"msgtype": "text", "text": {"content": text}}
        if self.channel == "wecom":
            return {"msgtype": "text", "text": {"content": text}}
        if self.channel == "serverchan":
            return {"title": f"JobPilot {title}", "desp": content}
        return None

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
        payload = self._payload(text, title, content)
        if payload is None:
            logger.warning(f"未知通知渠道: {self.channel}（可选：{'/'.join(CHANNELS)}）")
            return False
        try:
            if self.channel == "serverchan":
                resp = httpx.post(self.webhook, data=payload, timeout=10)
            else:
                resp = httpx.post(self.webhook, json=payload, timeout=10)

            ok = resp.status_code < 300
            if ok:
                logger.success(f"[通知已推送] {event} | {title}")
            else:
                logger.warning(f"[通知失败] HTTP {resp.status_code}: {resp.text[:200]}")
            return ok
        except Exception as exc:  # noqa: BLE001 - 通知异常绝不能打断主流程
            logger.warning(f"[通知异常] {type(exc).__name__}: {exc}")
            return False
