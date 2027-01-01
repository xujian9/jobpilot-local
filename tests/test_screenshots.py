"""投递失败截图留痕：文件命名、过期清理、适配器保存。"""

import os
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from browser.platform_adapter import PlatformAdapter
from utils.screenshots import cleanup_old_screenshots, failure_screenshot_name


class TestNaming:
    def test_sanitized_and_suffixed(self):
        name = failure_screenshot_name(
            {"company_name": 'A/B:C*D "公司" '}, "find/input", now=datetime(2026, 1, 2, 3, 4, 5)
        )
        assert name.startswith("20260102_030405_")
        assert name.endswith("_find_input.png")
        assert not any(ch in name for ch in '/\\:*?"<>| ')
        assert "公司" in name

    def test_empty_company_fallback(self):
        name = failure_screenshot_name({}, "")
        assert "_unknown_unknown.png" in name


class TestCleanup:
    def test_removes_expired_only(self, tmp_path):
        old = tmp_path / "old.png"
        new = tmp_path / "new.png"
        old.write_bytes(b"x")
        new.write_bytes(b"x")
        stale = time.time() - 10 * 86400
        os.utime(old, (stale, stale))
        assert cleanup_old_screenshots(tmp_path, keep_days=7) == 1
        assert not old.exists() and new.exists()

    def test_zero_days_disabled(self, tmp_path):
        f = tmp_path / "old.png"
        f.write_bytes(b"x")
        stale = time.time() - 10 * 86400
        os.utime(f, (stale, stale))
        assert cleanup_old_screenshots(f.parent, keep_days=0) == 0
        assert f.exists()


class TestAdapterCapture:
    def _adapter(self, tmp_path, tab):
        driver = SimpleNamespace(
            selectors={},
            settings={
                "scan": {},
                "logging": {"screenshot_dir": str(tmp_path / "shots"), "screenshot_keep_days": 7},
            },
            browser=None,
        )
        adapter = PlatformAdapter(driver=driver, db=object())
        adapter.chat_tab = tab
        return adapter

    def test_capture_saves_file(self, tmp_path):
        shots = tmp_path / "shots"

        class FakeTab:
            tab_id = "t1"

            def get_screenshot(self, path=None, name=None):
                Path(path).mkdir(parents=True, exist_ok=True)
                (Path(path) / name).write_bytes(b"\x89PNG fake")

        adapter = self._adapter(tmp_path, FakeTab())
        name = adapter.capture_failure_screenshot({"company_name": "示例公司"}, "find_input")
        assert name.endswith("_示例公司_find_input.png")
        assert (shots / name).is_file()

    def test_capture_failure_returns_empty(self, tmp_path):
        class BrokenTab:
            tab_id = "t2"

            def get_screenshot(self, path=None, name=None):
                raise RuntimeError("boom")

        adapter = self._adapter(tmp_path, BrokenTab())
        assert adapter.capture_failure_screenshot({"company_name": "X"}, "s") == ""

    def test_no_tab_returns_empty(self, tmp_path):
        adapter = self._adapter(tmp_path, None)
        assert adapter.capture_failure_screenshot({"company_name": "X"}, "s") == ""
