"""作息窗口、每日配额、轮次/冷却/验证码冻结护栏、城市码解析。"""

from datetime import datetime, timedelta

from core.guardian import Guardian

SETTINGS = {
    "debug": False,
    "guardian": {
        "work_windows": [["09:00", "18:00"]],
        "workdays_only": True,
        "daily_apply_quota": 30,
        "rounds_per_day": 1,
        "round_cooldown_hours": 4,
        "max_cities": 2,
        "freeze_after_captcha": True,
    },
}


def make(settings=None):
    return Guardian(settings or SETTINGS, None)


class TestWorkWindow:
    def test_in_window(self):
        g = make()
        assert g.in_work_window(datetime(2027, 1, 6, 10, 0))  # 周三

    def test_out_of_window(self):
        g = make()
        assert not g.in_work_window(datetime(2027, 1, 6, 20, 0))
        assert not g.in_work_window(datetime(2027, 1, 9, 10, 0))  # 周六

    def test_debug_ignores_window(self):
        g = make({**SETTINGS, "debug": True})
        assert g.in_work_window(datetime(2027, 1, 9, 3, 0))


class TestQuota:
    def test_quota(self, db):
        g = Guardian(SETTINGS, db)
        assert g.applied_today() == 0
        assert g.remaining_quota() == 30
        db.bump("applied_count", 30)
        assert g.quota_reached()


class TestRoundGuard:
    def test_first_round_allowed(self, db):
        g = Guardian(SETTINGS, db)
        assert g.round_block_reason() is None

    def test_rounds_limit(self, db):
        g = Guardian(SETTINGS, db)
        g.start_round()
        assert g.rounds_today() == 1
        reason = g.round_block_reason()
        assert reason and "轮次已用完" in reason

    def test_debug_bypasses_rounds(self, db):
        g = Guardian({**SETTINGS, "debug": True}, db)
        g.start_round()
        assert g.round_block_reason() is None

    def test_captcha_freeze(self, db):
        g = Guardian(SETTINGS, db)
        assert not g.frozen_today()
        g.captcha_freeze()
        assert g.frozen_today()
        assert "冻结" in g.round_block_reason()
        # 关闭冻结开关后不再拦截
        g2 = Guardian({**SETTINGS, "guardian": {**SETTINGS["guardian"], "freeze_after_captcha": False}}, db)
        assert not g2.frozen_today()
        assert g2.round_block_reason() is None

    def test_cooldown_blocks_even_with_quota(self, db):
        cfg = {**SETTINGS, "guardian": {**SETTINGS["guardian"], "rounds_per_day": 5, "round_cooldown_hours": 4}}
        g = Guardian(cfg, db)
        g.start_round()
        reason = g.round_block_reason()
        assert reason and "冷却" in reason


class TestCityCodes:
    def test_city_codes_list(self, db):
        g = Guardian(SETTINGS, db)
        codes = g.city_codes({"city_codes": ["101010100", "101210100", "101280100"], "city_code": "101210100"})
        assert codes == ["101010100", "101210100"]  # 受 max_cities=2 限制

    def test_fallback_single_city(self, db):
        g = Guardian(SETTINGS, db)
        assert g.city_codes({"city_code": "101210100"}) == ["101210100"]

    def test_empty(self, db):
        g = Guardian(SETTINGS, db)
        assert g.city_codes({}) == []
