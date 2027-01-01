"""环境与配置自检（--doctor）：全部通过、缺项失败、LLM 探测、报告格式。"""

import importlib.util

from core import doctor
from core.doctor import format_report, run_doctor


def make_settings(tmp_path):
    resume = tmp_path / "resume.pdf"
    resume.write_bytes(b"%PDF-1.4")
    profile_dir = tmp_path / "chrome_profile"
    (profile_dir / "Default").mkdir(parents=True)
    chrome = tmp_path / "chrome.exe"
    chrome.write_bytes(b"")
    return {
        "dry_run": True,
        "llm": {"api_key": "sk-test", "model": "qwen-plus", "base_url": ""},
        "browser": {"user_data_dir": str(profile_dir), "chrome_path": str(chrome)},
        "guardian": {"rounds_per_day": 1},
        "scan": {"city_code": "101210100"},
        "match": {"pass_score": 70},
        "concierge": {"resume_path": str(resume)},
        "workflow": {"require_first_apply_review": True},
        "storage": {"db_path": str(tmp_path / "job.db")},
        "logging": {"screenshot_dir": str(tmp_path / "shots")},
    }


def seed_profile(db):
    db.save_profile(
        "Python后端", "raw resume", {"skills": ["Python"], "facts": {"所在城市": "杭州"}}, ["Python后端"]
    )


class TestDoctor:
    def test_all_pass(self, db, tmp_path, monkeypatch):
        seed_profile(db)
        monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
        report = run_doctor(settings=make_settings(tmp_path), db=db, probe_llm=False)
        assert report["ok"] is True
        assert report["summary"] == {"pass": 8, "warn": 0, "fail": 0}
        names = [c["name"] for c in report["checks"]]
        assert names == ["配置", "大模型", "画像与简历", "登录态", "浏览器", "选择器配置", "数据库", "风控护栏"]

    def test_missing_llm_key_fails(self, db, tmp_path, monkeypatch):
        seed_profile(db)
        monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
        settings = make_settings(tmp_path)
        settings["llm"]["api_key"] = ""
        report = run_doctor(settings=settings, db=db, probe_llm=False)
        assert report["ok"] is False
        check = next(c for c in report["checks"] if c["name"] == "大模型")
        assert check["status"] == "fail"
        assert "JOBPILOT_LLM_API_KEY" in check["hint"]

    def test_llm_probe_success_and_failure(self, db, tmp_path, monkeypatch):
        seed_profile(db)
        monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
        settings = make_settings(tmp_path)

        class FakeLLM:
            def __init__(self, cfg):
                self.cfg = cfg

            def chat(self, system, user):
                return "OK"

        monkeypatch.setattr("core.llm.LLMClient", FakeLLM)
        report = run_doctor(settings=settings, db=db, probe_llm=True)
        check = next(c for c in report["checks"] if c["name"] == "大模型")
        assert check["status"] == "pass" and "调用成功" in check["message"]

        class BrokenLLM:
            def __init__(self, cfg):
                pass

            def chat(self, system, user):
                raise RuntimeError("401 invalid key")

        monkeypatch.setattr("core.llm.LLMClient", BrokenLLM)
        report = run_doctor(settings=settings, db=db, probe_llm=True)
        check = next(c for c in report["checks"] if c["name"] == "大模型")
        assert check["status"] == "fail" and "401" in check["message"]

    def test_missing_profile_fails(self, db, tmp_path, monkeypatch):
        monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
        report = run_doctor(settings=make_settings(tmp_path), db=db, probe_llm=False)
        check = next(c for c in report["checks"] if c["name"] == "画像与简历")
        assert check["status"] == "fail" and "--init" in check["hint"]

    def test_missing_resume_warns(self, db, tmp_path, monkeypatch):
        seed_profile(db)
        monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
        settings = make_settings(tmp_path)
        settings["concierge"]["resume_path"] = str(tmp_path / "missing.pdf")
        report = run_doctor(settings=settings, db=db, probe_llm=False)
        check = next(c for c in report["checks"] if c["name"] == "画像与简历")
        assert check["status"] == "warn"

    def test_login_warn_without_profile_dir(self, db, tmp_path, monkeypatch):
        seed_profile(db)
        monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
        settings = make_settings(tmp_path)
        settings["browser"]["user_data_dir"] = str(tmp_path / "no_such_dir")
        report = run_doctor(settings=settings, db=db, probe_llm=False)
        check = next(c for c in report["checks"] if c["name"] == "登录态")
        assert check["status"] == "warn"

    def test_missing_selector_fails(self, db, tmp_path, monkeypatch):
        seed_profile(db)
        monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
        monkeypatch.setattr(doctor, "load_selectors", lambda: {"chat": {"input_box": []}})
        report = run_doctor(settings=make_settings(tmp_path), db=db, probe_llm=False)
        check = next(c for c in report["checks"] if c["name"] == "选择器配置")
        assert check["status"] == "fail" and "chat.input_box" in check["message"]

    def test_broken_settings(self, monkeypatch):
        def boom():
            raise ValueError("bad yaml")

        monkeypatch.setattr(doctor, "load_settings", boom)
        report = run_doctor()
        assert report["ok"] is False
        assert report["checks"][0]["name"] == "配置"

    def test_format_report(self, db, tmp_path, monkeypatch):
        seed_profile(db)
        monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
        report = run_doctor(settings=make_settings(tmp_path), db=db, probe_llm=False)
        text = format_report(report)
        assert "系统体检报告" in text and "✅ 配置" in text and "全部通过" in text
