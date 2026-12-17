"""统一 LLM 调用封装（OpenAI 兼容接口）。

- 支持 JSON Mode 输出，失败时自动降级为「文本 + 提取 JSON」
- 网络/限流/JSON 解析失败统一指数退避重试
- 只暴露两个方法：chat() / chat_json()，不做过度封装
"""

from __future__ import annotations

import json
import random
import re
import time
from typing import Any

from loguru import logger
from openai import OpenAI

from utils.config import load_settings


class LLMError(RuntimeError):
    """LLM 调用最终失败（重试耗尽）。"""


def _extract_json(text: str) -> dict[str, Any]:
    """从模型输出里抠出 JSON 对象，容忍 ```json 包裹和前后缀废话。"""
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if fence:
        text = fence.group(1)
    else:
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end > start:
            text = text[start : end + 1]
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"JSON 解析失败: {exc}; 原始输出前 200 字: {text[:200]}") from exc
    if not isinstance(data, dict):
        raise ValueError("模型输出不是 JSON 对象")
    return data


class LLMClient:
    def __init__(self, cfg: dict[str, Any] | None = None):
        cfg = cfg or load_settings().get("llm", {})
        self.model: str = cfg.get("model", "deepseek-chat")
        self.temperature: float = float(cfg.get("temperature", 0.3))
        self.max_tokens: int = int(cfg.get("max_tokens", 2048))
        self.max_retries: int = int(cfg.get("max_retries", 3))
        self._api_key: str = cfg.get("api_key", "")
        self._base_url: str = cfg.get("base_url", "")

        if not self._api_key:
            raise LLMError(
                "未配置 LLM API Key。请在 config/settings.yaml 的 llm.api_key 填写，"
                "或设置环境变量 JOBPILOT_LLM_API_KEY。"
            )

        self.client = OpenAI(
            api_key=self._api_key,
            base_url=self._base_url or None,
            timeout=float(cfg.get("timeout", 60)),
            max_retries=0,  # 重试由本类统一控制，便于记录日志
        )

    # ------------------------------------------------------------------
    def _request(self, messages: list[dict[str, str]], json_mode: bool) -> str:
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
        }
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        resp = self.client.chat.completions.create(**kwargs)
        return (resp.choices[0].message.content or "").strip()

    def _with_retry(self, messages: list[dict[str, str]], json_mode: bool) -> str:
        last_err: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            try:
                return self._request(messages, json_mode=json_mode)
            except Exception as exc:  # noqa: BLE001 - 供应商异常种类繁多，统一兜底
                last_err = exc
                wait = min(2**attempt, 20) + random.uniform(0, 1.5)
                logger.warning(
                    f"LLM 调用失败 (第{attempt}/{self.max_retries}次): {exc}；{wait:.1f}s 后重试"
                )
                if attempt < self.max_retries:
                    time.sleep(wait)
        raise LLMError(f"LLM 调用重试 {self.max_retries} 次仍失败: {last_err}")

    # ------------------------------------------------------------------
    def chat(self, system: str, user: str) -> str:
        """普通文本对话。"""
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        return self._with_retry(messages, json_mode=False)

    def chat_json(self, system: str, user: str) -> dict[str, Any]:
        """要求模型输出 JSON 对象；JSON Mode 不被支持时自动降级。"""
        system_json = system + "\n\n严格只输出一个合法 JSON 对象，不要任何解释或 Markdown 代码块。"
        messages = [
            {"role": "system", "content": system_json},
            {"role": "user", "content": user},
        ]

        last_err: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            # 第一次优先走 JSON Mode，后续重试降级为纯文本 + 提取
            json_mode = attempt == 1
            try:
                raw = self._with_retry(messages, json_mode=json_mode)
                return _extract_json(raw)
            except ValueError as exc:  # 解析失败：换个姿势再来
                last_err = exc
                logger.warning(f"JSON 输出解析失败 (第{attempt}次): {exc}")
                continue
        raise LLMError(f"模型未能返回合法 JSON: {last_err}")
