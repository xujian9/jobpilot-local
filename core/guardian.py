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

        # 频率护栏：每日轮次 / 轮间冷却 / 城市上限 / 验证码当日冻结
        self.rounds_per_day = int(self.cfg.get("rounds_per_day", 1) or 0)
        self.round_cooldown_hours = float(self.cfg.get("round_cooldown_hours", 4) or 0)
        self.max_cities = int(self.cfg.get("max_cities", 5) or 5)
        self.freeze_after_captcha = bool(self.cfg.get("freeze_after_captcha", True))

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
    # 频率护栏（每日轮次 / 轮间冷却 / 验证码当日冻结 / 城市上限）
    # ------------------------------------------------------------------
    def rounds_today(self) -> int:
        return int(self.db.ensure_today().get("round_count") or 0)

    def last_round_at(self) -> datetime | None:
        raw = self.db.ensure_today().get("last_round_at")
        if not raw:
            return None
        try:
            return datetime.strptime(str(raw), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None

    def cooldown_remaining(self, now: datetime | None = None) -> timedelta:
        """距下一轮可启动还剩多久（0 表示已过冷却）。"""
        now = now or datetime.now()
        if self.round_cooldown_hours <= 0:
            return timedelta(0)
        last = self.last_round_at()
        if last is None:
            return timedelta(0)
        end = last + timedelta(hours=self.round_cooldown_hours)
        return max(timedelta(0), end - now)

    def frozen_today(self) -> bool:
        """今日是否因命中验证码被冻结（验证码是封号前兆，命中即当天收手）。"""
        if not self.freeze_after_captcha:
            return False
        return bool(self.db.ensure_today().get("captcha_hit_at"))

    def captcha_freeze(self) -> None:
        """记录验证码命中并冻结今日后续运行。"""
        if not self.freeze_after_captcha:
            return
        self.db.mark_captcha_hit()
        logger.warning(
            "命中验证码：今日已冻结，不再巡航/投递（验证码是封号前兆，请明天再试；"
            "可在 guardian.freeze_after_captcha 关闭）"
        )

    def round_block_reason(self, now: datetime | None = None) -> str | None:
        """判断现在能否开启新一轮真实运行。返回阻塞原因，None 表示可以。"""
        if self.frozen_today():
            return "今日已因验证码冻结，请明天再试（如已确认账号安全可在配置中关闭 freeze_after_captcha）"
        if self.debug:
            return None
        rounds = self.rounds_today()
        if self.rounds_per_day > 0 and rounds >= self.rounds_per_day:
            return (
                f"今日轮次已用完（{rounds}/{self.rounds_per_day}）；"
                "轮次上限可在 guardian.rounds_per_day 调整（建议不超过 2）"
            )
        remain = self.cooldown_remaining(now)
        if remain.total_seconds() > 0:
            minutes = int(remain.total_seconds() // 60) + 1
            return f"轮间冷却中，剩余约 {minutes // 60} 小时 {minutes % 60} 分钟（guardian.round_cooldown_hours）"
        return None

    def start_round(self) -> None:
        """开启新一轮：轮次 +1，记录启动时间。"""
        self.db.start_round()
        cap = self.rounds_per_day if self.rounds_per_day > 0 else "∞"
        logger.info(f"开始第 {self.rounds_today()}/{cap} 轮")

    def city_codes(self, scan_cfg: dict[str, Any] | None = None) -> list[str]:
        """解析城市码列表（优先 city_codes，回退 city_code），并限制数量上限。"""
        cfg = scan_cfg if scan_cfg is not None else {}
        codes = [str(c).strip() for c in (cfg.get("city_codes") or []) if str(c).strip()]
        if not codes:
            code = str(cfg.get("city_code") or "").strip()
            codes = [code] if code else []
        if self.max_cities > 0 and len(codes) > self.max_cities:
            logger.warning(
                f"配置了 {len(codes)} 个城市码，超过上限 {self.max_cities}，只使用前 {self.max_cities} 个"
            )
            codes = codes[: self.max_cities]
        return codes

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
        frozen = "是" if self.frozen_today() else "否"
        cap = self.rounds_per_day if self.rounds_per_day > 0 else "∞"
        remain = int(self.cooldown_remaining().total_seconds() // 60)
        return (
            f"作息窗口内={window} | 今日投递 {self.applied_today()}/{self.daily_quota} | "
            f"轮次 {self.rounds_today()}/{cap} | 冷却剩余 {remain} 分钟 | 验证码冻结={frozen} | "
            f"下次摸鱼阈值 {self.nap_after}"
        )
