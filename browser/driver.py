"""DrissionPage 封装：真实 Chrome + 独立持久化目录 + 拟人化操作。

设计原则（保号优先）：
- 禁止 headless，禁止纯 HTTP 爬虫；一律走 CDP 接管真实 Chrome
- 所有等待用正态分布随机停顿，所有滚动/点击带随机抖动
- 每次页面跳转后强制做验证码检测，命中立即抛 CaptchaDetectedError
"""

from __future__ import annotations

import random
import socket
import time
from pathlib import Path
from typing import Any, Sequence

from loguru import logger

from utils.config import load_selectors, load_settings, resolve


class CaptchaDetectedError(RuntimeError):
    """命中滑块/安全验证/频率限制，需立即熔断并转人工处理。"""


class BrowserStartError(RuntimeError):
    """浏览器启动失败。"""


def normal_delay(low: float, high: float) -> float:
    """正态分布停顿：均值取中点，95% 落在 [low, high] 内，越界则截断。"""
    if high <= low:
        return low
    mean = (low + high) / 2
    std = (high - low) / 4
    return max(low, min(high, random.gauss(mean, std)))


class BrowserDriver:
    def __init__(self, settings: dict[str, Any] | None = None, selectors: dict[str, Any] | None = None):
        self.settings = settings or load_settings()
        self.selectors = selectors or load_selectors()
        self.browser_cfg = self.settings.get("browser", {})
        self.human_cfg = self.settings.get("humanize", {})
        self._debug = bool(self.settings.get("debug", False))
        self.browser = None
        self.tab = None

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def start(self):
        """启动（或接管）真实 Chrome。返回当前标签页。"""
        if self.browser is not None:
            return self.tab

        try:
            from DrissionPage import Chromium, ChromiumOptions
        except ImportError as exc:  # pragma: no cover
            raise BrowserStartError("未安装 DrissionPage，请先执行 pip install -r requirements.txt") from exc

        profile_dir = resolve(self.browser_cfg.get("user_data_dir", "./data/chrome_profile"))
        profile_dir.mkdir(parents=True, exist_ok=True)

        co = ChromiumOptions()
        co.set_user_data_path(str(profile_dir))
        chrome_path = self.browser_cfg.get("chrome_path") or self._detect_chrome()
        if chrome_path:
            co.set_browser_path(chrome_path)
        size = self.browser_cfg.get("window_size") or [1280, 900]
        co.set_argument(f"--window-size={int(size[0])},{int(size[1])}")
        co.headless(False)  # 铁律：禁止无头模式（即使本机 DrissionPage 配置里开了 headless 也强制关掉）
        # 实测目标平台页面（尤其登录后的搜索页）有挂起的长连接/慢脚本，load 事件迟迟不触发，
        # 用 normal/eager 模式 tab.get 会卡 1~2 分钟。改为 none：navigate 后立即返回，
        # 由 PlatformAdapter._settle() 轮询 document.readyState 就绪后复位加载状态，再按元素轮询。
        co.set_load_mode("none")
        co.set_timeouts(
            base=5,
            page_load=float(self.browser_cfg.get("page_load_timeout", 40)),
            script=30,
        )
        # 注意：不能用 co.auto_port()！它会把 user_data_path 覆盖成临时目录
        # （Temp/DrissionPage/autoPortData/<port>），data/chrome_profile 根本没被使用，
        # 结果每次运行都要重新扫码登录。这里自己挑一个空闲端口，保住持久化目录。
        co.set_local_port(self._pick_free_port())

        try:
            self.browser = Chromium(co)
            self.tab = self.browser.latest_tab
        except Exception as exc:  # noqa: BLE001
            raise BrowserStartError(
                f"Chrome 启动失败: {exc}。请确认本机已安装 Chrome，"
                f"且 data/chrome_profile 未被另一个 Chrome 进程占用。"
            ) from exc

        logger.info(f"Chrome 已启动（持久化目录: {profile_dir}）")
        return self.tab

    @staticmethod
    def _pick_free_port() -> int:
        """挑一个本机空闲端口给 Chrome 调试用（替代 auto_port，避免用户目录被换成临时目录）。"""
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return int(s.getsockname()[1])

    @staticmethod
    def _detect_chrome() -> str:
        """Windows 下常见 Chrome 安装路径探测。"""
        candidates = [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            str(Path.home() / "AppData/Local/Google/Chrome/Application/chrome.exe"),
        ]
        for path in candidates:
            if Path(path).exists():
                return path
        return ""

    def quit(self) -> None:
        if self.browser is not None:
            try:
                self.browser.quit()
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"关闭浏览器时出错（可忽略）: {exc}")
            finally:
                self.browser = None
                self.tab = None

    def __enter__(self) -> "BrowserDriver":
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.quit()

    # ------------------------------------------------------------------
    # 元素查找（支持候选选择器列表）
    # ------------------------------------------------------------------
    def find(self, scope, selector_list: Sequence[str] | str, timeout: float = 3.0):
        """在 scope（tab 或元素）内按候选列表查找，返回第一个命中的元素，否则 None。"""
        if not selector_list:
            return None
        if isinstance(selector_list, str):
            selector_list = [selector_list]

        deadline = time.time() + max(timeout, 0.1)
        while True:
            for sel in selector_list:
                try:
                    ele = scope.ele(sel, timeout=0.2)
                except Exception:  # noqa: BLE001 - 选择器非法/节点失效时继续试下一个
                    continue
                if ele:
                    return ele
            if time.time() >= deadline:
                return None
            time.sleep(0.3)

    def find_all(self, scope, selector_list: Sequence[str] | str):
        """返回命中的元素列表（取第一个有结果的选择器）。"""
        if isinstance(selector_list, str):
            selector_list = [selector_list]
        for sel in selector_list:
            try:
                eles = scope.eles(sel, timeout=0.5)
            except Exception:  # noqa: BLE001
                continue
            if eles:
                return list(eles)
        return []

    @staticmethod
    def text_of(scope, selector_list: Sequence[str] | str, timeout: float = 2.0) -> str:
        """便捷取文本：找不到返回空串。"""
        driver_scope = scope
        if isinstance(selector_list, str):
            selector_list = [selector_list]
        for sel in selector_list:
            try:
                ele = driver_scope.ele(sel, timeout=timeout)
            except Exception:  # noqa: BLE001
                continue
            if ele:
                return (ele.text or "").strip()
        return ""

    # ------------------------------------------------------------------
    # 拟人化动作
    # ------------------------------------------------------------------
    def pause(self, low: float, high: float) -> float:
        """正态分布停顿。debug 模式下压缩到 1/5，方便开发调试。"""
        if self._debug:
            low, high = low / 5, high / 5
        seconds = normal_delay(low, high)
        time.sleep(seconds)
        return seconds

    def action_pause(self) -> None:
        rng = self.human_cfg.get("action_delay", [0.6, 1.8])
        self.pause(float(rng[0]), float(rng[1]))

    def scroll_by(self, tab, distance: int) -> None:
        try:
            tab.run_js(f"window.scrollBy(0, {int(distance)});")
        except Exception:  # noqa: BLE001
            try:
                if distance >= 0:
                    tab.scroll.down(abs(int(distance)))
                else:
                    tab.scroll.up(abs(int(distance)))
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"滚动失败（忽略）: {exc}")

    def human_scroll(self, tab, total_seconds: float | None = None) -> None:
        """打开 JD 后模拟阅读：正态停顿 + 分段滚动 + 偶发小幅回滚。"""
        read_rng = self.human_cfg.get("jd_read_delay", [6, 15])
        step_rng = self.human_cfg.get("scroll_steps", [2, 4])
        stay = total_seconds if total_seconds is not None else normal_delay(
            float(read_rng[0]), float(read_rng[1])
        )
        if self._debug:
            stay = stay / 5
        steps = random.randint(int(step_rng[0]), int(step_rng[1]))
        interval = stay / max(steps, 1)

        for i in range(steps):
            distance = random.randint(260, 720)
            self.scroll_by(tab, distance)
            # 偶发回滚，模拟往回翻看
            if random.random() < 0.2:
                time.sleep(normal_delay(0.4, 1.0))
                self.scroll_by(tab, -random.randint(80, 220))
            time.sleep(max(interval, 0.2))

        logger.debug(f"拟人阅读停留 {stay:.1f}s，滚动 {steps} 次")

    def click(self, ele, offset: bool = True) -> None:
        """带随机偏移的点击，避免每次都点在元素正中心。

        DrissionPage 4.x 中 ele.click 是 Clicker 对象：
          ele.click()            -> 点击元素中心
          ele.click.at(x, y)     -> 以元素左上角为原点的偏移点击
        """
        self.action_pause()
        clicked = False
        if offset:
            try:
                w, h = ele.rect.size
                if w > 8 and h > 8:
                    jitter_x = random.randint(-int(w * 0.25), int(w * 0.25))
                    jitter_y = random.randint(-int(h * 0.25), int(h * 0.25))
                    ele.click.at(w // 2 + jitter_x, h // 2 + jitter_y)
                    clicked = True
            except Exception as exc:  # noqa: BLE001 - 偏移点击失败则退回中心点击
                logger.debug(f"偏移点击失败，回退中心点击: {exc}")
        if not clicked:
            try:
                ele.click()
            except Exception as exc:  # noqa: BLE001
                # 元素无位置信息（隐藏/未布局）时最后兜底走 JS 点击，并明确告警
                logger.warning(f"真实点击失败（{type(exc).__name__}），降级为 JS 点击")
                ele.click(by_js=True)
        self.action_pause()

    def type_text(self, ele, text: str) -> None:
        """逐字输入，字符间隔随机，模拟真人打字。"""
        rng = self.human_cfg.get("type_interval", [0.05, 0.18])
        self.action_pause()
        try:
            ele.clear(by_js=True)
        except Exception:  # noqa: BLE001
            pass
        for ch in text:
            ele.input(ch)
            time.sleep(random.uniform(float(rng[0]), float(rng[1])))
        self.action_pause()

    # ------------------------------------------------------------------
    # 风控检测
    # ------------------------------------------------------------------
    def check_captcha(self, tab) -> None:
        """检测滑块/安全验证/频率限制，命中立即抛 CaptchaDetectedError。"""
        cfg = self.selectors.get("captcha", {})
        url = (getattr(tab, "url", "") or "").lower()
        for kw in cfg.get("url_keywords", []):
            if kw.lower() in url:
                raise CaptchaDetectedError(f"命中风控 URL 特征: {kw} ({url})")

        for sel in cfg.get("elements", []):
            try:
                if tab.ele(sel, timeout=0.2):
                    raise CaptchaDetectedError(f"命中验证码元素: {sel}")
            except CaptchaDetectedError:
                raise
            except Exception:  # noqa: BLE001
                continue

        # 文本特征（频率限制提示）只扫可见 body，避免整页正则开销
        markers = cfg.get("blocked_text", [])
        if markers:
            try:
                body_text = tab.run_js("return document.body ? document.body.innerText : '';") or ""
            except Exception:  # noqa: BLE001
                body_text = ""
            for marker in markers:
                if marker in body_text:
                    raise CaptchaDetectedError(f"命中风控提示文案: {marker}")
