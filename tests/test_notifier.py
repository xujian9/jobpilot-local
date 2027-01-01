"""通知渠道：启用开关、事件订阅、webhook 环境变量兜底、各渠道 payload。"""

import pytest

from utils.notifier import Notifier

BASE = {"notify": {"enabled": True, "channel": "feishu", "webhook": "https://hook.example/x", "notify_on": ["captcha"]}}


class FakeResp:
    def __init__(self, status_code=200, text=""):
        self.status_code = status_code
        self.text = text


@pytest.fixture()
def capture(monkeypatch):
    calls = []

    def fake_post(url, json=None, data=None, timeout=None):
        calls.append({"url": url, "json": json, "data": data})
        return FakeResp()

    monkeypatch.setattr("utils.notifier.httpx.post", fake_post)
    return calls


class TestDisabled:
    def test_not_enabled_no_http(self, monkeypatch):
        def boom(*a, **k):
            raise AssertionError("不应发起 HTTP 请求")

        monkeypatch.setattr("utils.notifier.httpx.post", boom)
        n = Notifier({"notify": {"enabled": False, "webhook": "https://hook.example/x"}})
        assert n.send("captcha", "t", "c") is False

    def test_event_not_subscribed(self, capture):
        n = Notifier(BASE)
        assert n.send("interview", "t", "c") is False  # notify_on 只有 captcha
        assert capture == []


class TestWebhook:
    def test_missing_webhook(self, monkeypatch):
        monkeypatch.delenv("JOBPILOT_WEBHOOK", raising=False)
        n = Notifier({"notify": {"enabled": True, "webhook": ""}})
        assert n.send("captcha", "t", "c") is False

    def test_env_fallback(self, capture, monkeypatch):
        monkeypatch.setenv("JOBPILOT_WEBHOOK", "https://hook.example/from-env")
        n = Notifier({"notify": {"enabled": True, "webhook": "", "notify_on": ["captcha"]}})
        assert n.send("captcha", "t", "c") is True
        assert capture[0]["url"] == "https://hook.example/from-env"


class TestChannels:
    def test_feishu_payload(self, capture):
        n = Notifier(BASE)
        assert n.send("captcha", "命中验证码", "请处理") is True
        body = capture[0]["json"]
        assert body["msg_type"] == "text"
        assert "【JobPilot】命中验证码" in body["content"]["text"]

    def test_dingtalk_payload(self, capture):
        n = Notifier({**BASE, "notify": {**BASE["notify"], "channel": "dingtalk"}})
        assert n.send("captcha", "t", "c") is True
        assert capture[0]["json"]["msgtype"] == "text"

    def test_wecom_payload(self, capture):
        n = Notifier({**BASE, "notify": {**BASE["notify"], "channel": "wecom"}})
        assert n.send("captcha", "t", "c") is True
        assert capture[0]["json"]["msgtype"] == "text"

    def test_serverchan_uses_form_data(self, capture):
        n = Notifier({**BASE, "notify": {**BASE["notify"], "channel": "serverchan"}})
        assert n.send("captcha", "t", "c") is True
        assert capture[0]["data"] is not None and capture[0]["json"] is None

    def test_unknown_channel(self):
        n = Notifier({**BASE, "notify": {**BASE["notify"], "channel": "sms"}})
        assert n.send("captcha", "t", "c") is False


class TestFailure:
    def test_http_error_returns_false(self, monkeypatch):
        monkeypatch.setattr("utils.notifier.httpx.post", lambda *a, **k: FakeResp(500, "err"))
        n = Notifier(BASE)
        assert n.send("captcha", "t", "c") is False

    def test_exception_returns_false(self, monkeypatch):
        def boom(*a, **k):
            raise OSError("network down")

        monkeypatch.setattr("utils.notifier.httpx.post", boom)
        n = Notifier(BASE)
        assert n.send("captcha", "t", "c") is False
