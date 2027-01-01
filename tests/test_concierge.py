"""零 Token 意图分类、联系方式脱敏、防幻觉数字校验、系统消息识别。"""

from core.concierge import (
    classify_by_rules,
    has_contact,
    is_system_message,
    sanitize_outbound,
    unknown_numbers,
)

CFG = {
    "reject_keywords": ["不符合", "已招到", "岗位关闭"],
    "escalate_keywords": ["面试", "薪资", "期望待遇"],
    "contact_keywords": ["联系方式", "微信", "电话"],
    "resume_keywords": ["简历"],
    "greeting_markers": ["你好", "你好呀"],
}


class TestClassifyByRules:
    def test_reject_first(self):
        intent, esc = classify_by_rules("抱歉，经验不符合我们的要求", CFG)
        assert intent == "reject" and esc == ""

    def test_escalate_interview(self):
        intent, esc = classify_by_rules("明天可以约个面试时间吗？", CFG)
        assert intent == "escalate" and esc == "interview"

    def test_escalate_salary(self):
        intent, esc = classify_by_rules("聊聊薪资吧，你的期望待遇是多少", CFG)
        assert intent == "escalate"

    def test_escalate_contact(self):
        intent, esc = classify_by_rules("方便留个联系方式吗？加个微信", CFG)
        assert intent == "escalate" and esc == "contact"

    def test_ask_resume(self):
        intent, _ = classify_by_rules("方便发一份简历过来看看吗", CFG)
        assert intent == "ask_resume"

    def test_greeting_exact_match(self):
        intent, esc = classify_by_rules("你好", CFG)
        assert intent == "routine_qa" and esc == "greeting"
        # 非精确相等不算打招呼
        assert classify_by_rules("你好，想问下岗位还招吗", CFG)[0] is None

    def test_unknown(self):
        assert classify_by_rules("今天天气怎么样", CFG) == (None, "")
        assert classify_by_rules("", CFG) == ("escalate", "other")


class TestHasContact:
    def test_phone_email(self):
        assert has_contact("打我电话 13812345678")
        assert has_contact("邮箱 abc@example.com")

    def test_words(self):
        assert has_contact("加我微信聊")
        assert has_contact("留个联系方式呗")

    def test_clean(self):
        assert not has_contact("今天天气不错，适合面试")
        assert not has_contact("")


class TestSanitizeOutbound:
    def test_removes_sentence_with_phone(self):
        text = "你好，我对岗位很感兴趣。方便的话打我电话 13812345678 详细聊。期待回复！"
        cleaned, removed = sanitize_outbound(text)
        assert "13812345678" not in cleaned
        assert len(removed) == 1 and "13812345678" in removed[0]
        assert "对岗位很感兴趣" in cleaned and "期待回复" in cleaned

    def test_clean_text_untouched(self):
        text = "你好，我对这个岗位很感兴趣，随时可以聊。"
        cleaned, removed = sanitize_outbound(text)
        assert cleaned == text and removed == []


class TestUnknownNumbers:
    def test_flags_new_number(self):
        profile = {"facts": {"期望薪资": "18-25K"}, "skills": [], "projects": []}
        assert "5" in unknown_numbers("我有 5 年经验", profile)

    def test_allows_known_number(self):
        profile = {"facts": {"期望薪资": "18-25K"}, "skills": [], "projects": []}
        # 5 是 25 的子串，但按完整数字 token 比对不应误伤
        assert unknown_numbers("期望 25K 以上", profile) == []


class TestSystemMessage:
    def test_markers(self):
        assert is_system_message("对方已读", ["已读", "撤回了一条消息"])
        assert not is_system_message("你好，看了你的简历不错", ["已读", "撤回了一条消息"])

    def test_empty(self):
        assert is_system_message("", ["已读"])
