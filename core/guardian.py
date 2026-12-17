"""风控监护（Guardian）：作息窗口、摸鱼休眠、每日配额。

所有「该不该继续跑」的判断都集中在这里，状态机只负责调用。
debug 模式下作息与休眠会被压缩/跳过，方便本地调试。
"""

from __future__ import annotations

import random
import time
from datetime import datetime, time as dtime, timedelta
from typing import Any

from loguru import logger

from storage.db import Database


def _parse_hhmm(text: str) -> dtime:
    hour, minute = text.strip().split(":")
    return dtime(int(hour), int(minute))


class Guardian:
    def __init__(self, settings: dict[str, Any], db: Database):
        self.cfg = settings.get("guardian", {})
        self.debug = bool(settings.get("debug", False))
        self.db = db

        self.windows: list[tuple[dtime, dtime]] = [
            (_parse_hhmm(w[0]), _parse_hhmm(w[1])) for w in self.cfg.get("work_windows", [])
        ]
        self.workdays_only = bool(self.cfg.get("workdays_only", True))
        self.daily_quota = int(self.cfg.get("daily_apply_quota", 30))

        nap_every = self.cfg.get("nap_every_jobs", [15, 20])
        self.nap_every_range = (int(nap_every[0]), int(nap_every[1]))
        nap_seconds = self.cfg.get("nap_seconds", [300, 480])
        self.nap_seconds_range = (float(nap_seconds[0]), float(nap_seconds[1]))
        self.nap_after = random.randint(*self.nap_every_range)

    # ------------------------------------------------------------------
    # 作息
    # ------------------------------------------------------------------
    def in_work_window(self, now: datetime | None = None) -> bool:
        now = now or datetime.now()
        if self.debug or not self.windows:
            return True  # 调试或未配置窗口：不限制
        if self.workdays_only and now.weekday() >= 5:
            return False
        current = now.time()
        return any(start <= current <= end for start, end in self.windows)

    def next_window_start(self, now: datetime | None = None) -> datetime:
        """下一个可运行时间点（今天剩余窗口，否则下一个工作日第一个窗口）。"""
        now = now or datetime.now()
        if not self.windows:
            return now
        if not (self.workdays_only and now.weekday() >= 5):
            for start, _ in sorted(self.windows):
                if now.time() < start:
                    return now.replace(hour=start.hour, minute=start.minute, second=0, microsecond=0)
        # 往后找第一个工作日
        day = now.date() + timedelta(days=1)
        first_start = sorted(self.windows)[0][0]
        while self.workdays_only and day.weekday() >= 5:
            day += timedelta(days=1)
        return datetime.combine(day, first_start)

    def wait_for_window(self, poll_seconds: float = 30) -> None:
        """阻塞到进入作息窗口（可 Ctrl+C 中断）。"""
        if self.in_work_window():
            return
        target = self.next_window_start()
        logger.info(f"不在作息窗口内，休眠至 {target:%Y-%m-%d %H:%M}")
        self._sleep_until(target, poll_seconds)

    def wait_for_next_day(self, poll_seconds: float = 30) -> None:
        """配额用尽后：跨零点再等窗口。"""
        now = datetime.now()
        tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=1, second=0, microsecond=0)
        logger.info(f"今日配额已用尽，休眠至 {tomorrow:%Y-%m-%d %H:%M} 后重新开始")
        self._sleep_until(tomorrow, poll_seconds)
        self.wait_for_window(poll_seconds)

    def _sleep_until(self, target: datetime, poll_seconds: float = 30) -> None:
        if self.debug:
            logger.info("[debug] 跳过等待，立即继续")
            return
        while True:
            remaining = (target - datetime.now()).total_seconds()
            if remaining <= 0:
                return
            time.sleep(min(poll_seconds, remaining))

    # ------------------------------------------------------------------
    # 配额
    # ------------------------------------------------------------------
    def applied_today(self) -> int:
        return int(self.db.ensure_today()["applied_count"])

    def remaining_quota(self) -> int:
        return max(0, self.daily_quota - self.applied_today())

    def quota_reached(self) -> bool:
        return self.applied_today() >= self.daily_quota

    # ------------------------------------------------------------------
    # 摸鱼
    # ------------------------------------------------------------------
    def should_nap(self, processed_since_nap: int) -> bool:
        return processed_since_nap >= self.nap_after

    def nap(self) -> float:
        """强制休眠 5~8 分钟，并重新随机下一次阈值。"""
        seconds = random.uniform(*self.nap_seconds_range)
        if self.debug:
            seconds = min(seconds, 3.0)
        logger.info(f"摸鱼休眠 {seconds / 60:.1f} 分钟（已连续处理 {self.nap_after} 个岗位）")
        end = time.time() + seconds
        while time.time() < end:
            time.sleep(min(5, max(0.1, end - time.time())))
        self.nap_after = random.randint(*self.nap_every_range)
        return seconds

    def status_line(self) -> str:
        window = "是" if self.in_work_window() else "否"
        return (
            f"作息窗口内={window} | 今日投递 {self.applied_today()}/{self.daily_quota} | "
            f"下次摸鱼阈值 {self.nap_after}"
        )
