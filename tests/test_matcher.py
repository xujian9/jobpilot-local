"""黑名单关键词（否定词 + 词边界）、话术 A/B 分流、硬过滤。"""

from core.matcher import hard_filter, keyword_hit, pick_variant


class TestKeywordHit:
    def test_plain_hit(self):
        assert keyword_hit("这家公司做人力外包服务", "外包")
        assert keyword_hit("驻场开发优先", "驻场")

    def test_negated_not_hit(self):
        # 「非外包」「不驻场」「无需驻场」不误杀
        assert not keyword_hit("公司为非人力外包服务商", "外包")
        assert not keyword_hit("本岗位不驻场", "驻场")
        assert not keyword_hit("无需驻场，远程即可", "驻场")
        assert not keyword_hit("并非外包团队", "外包")

    def test_negation_stops_at_sentence_break(self):
        # 标点隔开，否定词不再作用于后面的关键词
        assert keyword_hit("不加班，外包勿扰", "外包")

    def test_ascii_word_boundary(self):
        assert keyword_hit("熟悉 java 语言", "java")
        assert not keyword_hit("熟悉 javascript 语言", "java")
        assert keyword_hit("会 go 和 python", "go")
        assert not keyword_hit("会 google 搜索", "go")

    def test_empty(self):
        assert not keyword_hit("", "外包")
        assert not keyword_hit("文本", "")


class TestPickVariant:
    def test_random_pick_from_config(self):
        cfg = {"greeting_variants": [
            {"name": "project", "instruction": "A"},
            {"name": "concise", "instruction": "B"},
            {"name": "jd", "instruction": "C"},
        ]}
        names = {pick_variant(cfg)["name"] for _ in range(60)}
        assert names <= {"project", "concise", "jd"}
        assert len(names) >= 2  # 随机分流确实生效

    def test_fallback_default(self):
        assert pick_variant({})["name"] == "default"
        assert pick_variant({"greeting_variants": [{"instruction": "缺 name"}]})["name"] == "default"


class TestHardFilter:
    def test_blacklist_company(self):
        reason = hard_filter({"company_name": "XX外包服务有限公司"}, {"blacklist_keywords": ["外包"]})
        assert reason and "公司名命中黑名单" in reason

    def test_negation_in_jd_kept(self):
        reason = hard_filter(
            {"company_name": "某科技公司", "jd_text": "无需驻场，可远程"},
            {"blacklist_keywords": ["驻场"]},
        )
        assert reason is None

    def test_inactive_hr(self):
        reason = hard_filter(
            {"company_name": "某公司", "hr_active_status": "本月活跃"},
            {"blacklist_keywords": [], "inactive_hr_markers": ["半年前活跃"]},
        )
        assert reason is None
        reason = hard_filter(
            {"company_name": "某公司", "hr_active_status": "半年前活跃"},
            {"blacklist_keywords": [], "inactive_hr_markers": ["半年前活跃"]},
        )
        assert reason and "HR 长期不活跃" in reason
