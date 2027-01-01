"""平台适配层抽象：流程与页面细节解耦的接口契约。

`graph.workflow` 与 `core.concierge` 只依赖 `PlatformBase` 声明的能力；
`browser.platform_adapter.PlatformAdapter` 是招聘平台（boss 直聘）的实现。
接入其他平台时继承 `PlatformBase` 实现全部抽象方法，状态机与托管逻辑零改动。

抽象方法分组：
  登录    is_logged_in / ensure_login
  找岗    scan / search / collect_cards / fetch_detail
  投递    apply
  收件箱  open_chat / list_conversations / read_conversation / send_message / send_resume
  清理    close_extra_tabs
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any


class PlatformBase(ABC):
    """招聘平台适配器接口。所有方法都由真实浏览器会话驱动。"""

    driver: Any  # BrowserDriver 实例（由实现类持有）

    # ------------------------------------------------------------------
    # 登录
    # ------------------------------------------------------------------
    @abstractmethod
    def is_logged_in(self, tab: Any = None) -> bool:
        """当前是否处于登录态。"""

    @abstractmethod
    def ensure_login(self, wait_seconds: int = 180) -> bool:
        """确保登录态，未登录时等待扫码。超时返回 False。"""

    # ------------------------------------------------------------------
    # 找岗
    # ------------------------------------------------------------------
    @abstractmethod
    def scan(self, keywords: list[str], limit: int = 10) -> list[dict[str, Any]]:
        """按关键词巡航：搜索 → 抓列表 → 抓详情，返回岗位记录列表。"""

    @abstractmethod
    def search(self, keyword: str, city: str | None = None) -> None:
        """在列表页执行一次关键词搜索。"""

    @abstractmethod
    def collect_cards(self, max_cards: int | None = None) -> list[dict[str, Any]]:
        """从当前列表页收集岗位卡片（不进详情）。"""

    @abstractmethod
    def fetch_detail(self, job: dict[str, Any]) -> dict[str, Any]:
        """进入详情页补全 JD 文本，返回更新后的岗位记录。"""

    # ------------------------------------------------------------------
    # 投递
    # ------------------------------------------------------------------
    @abstractmethod
    def apply(self, job: dict[str, Any], greeting: str) -> bool:
        """点「立即沟通」并发送打招呼语；失败抛 ApplyError，命中风控抛 CaptchaDetectedError。"""

    # ------------------------------------------------------------------
    # 收件箱（消息托管）
    # ------------------------------------------------------------------
    @abstractmethod
    def open_chat(self):
        """打开消息页，返回消息页 tab。"""

    @abstractmethod
    def list_conversations(self, only_unread: bool = True, limit: int = 20) -> list[dict[str, Any]]:
        """列出会话（默认只列未读），返回会话摘要列表。"""

    @abstractmethod
    def read_conversation(self, conv: dict[str, Any], max_messages: int = 20) -> list[dict[str, Any]]:
        """读一个会话的最近消息（inbound/outbound），返回消息列表。"""

    @abstractmethod
    def send_message(self, conv: dict[str, Any], text: str) -> bool:
        """向会话发送一条文本；发送后需气泡校验，失败抛错。"""

    @abstractmethod
    def send_resume(self, conv: dict[str, Any], resume_path: str | Path) -> bool:
        """在会话中发送附件简历，并确认简历卡片出现。"""

    # ------------------------------------------------------------------
    # 清理
    # ------------------------------------------------------------------
    @abstractmethod
    def close_extra_tabs(self) -> None:
        """关闭多余标签页，只保留主 tab。"""
