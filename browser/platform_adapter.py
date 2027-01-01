"""招聘平台操作适配层。

所有 DOM 选择器来自 config/selectors/platform.yaml，本文件只关心流程。
- 巡航（scan / fetch_detail）只读不写。
- 投递（apply）会真实点击「立即沟通」并发送话术，仅在 dry_run=false 时由状态机调用。
- 收件箱（open_chat / list_conversations / read_conversation / send_message / send_resume）
  供 Phase 4 的 Concierge 使用，同样只在 dry_run=false 时才会真正发送。
"""

from __future__ import annotations

import re
import json
import random
import time
import unicodedata
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin

from loguru import logger

from browser.driver import BrowserDriver, CaptchaDetectedError
from browser.platform_base import PlatformBase
from storage.db import Database
from utils.screenshots import (
    cleanup_old_screenshots,
    failure_screenshot_name,
    screenshot_dir,
    screenshot_keep_days,
)


class ApplyError(RuntimeError):
    """投递动作失败（按钮/输入框找不到、页面结构变化等），可跳过该岗位继续。

    stage/code/detail 用于把「卡在哪一步」落库诊断：
      stage 取值：validate / open_detail / find_chat_button / wait_conversation /
                  find_input / type_input / click_send / verify_bubble
    """

    def __init__(self, message: str, *, stage: str = "", code: str = "", detail: str = ""):
        super().__init__(message)
        self.stage = stage
        self.code = code
        self.detail = detail


class ChatError(RuntimeError):
    """聊天动作失败（会话/输入框/上传控件找不到），由 Concierge 降级为人工接管。"""

    def __init__(self, message: str, *, stage: str = "", code: str = "", detail: str = ""):
        super().__init__(message)
        self.stage = stage
        self.code = code
        self.detail = detail


JOB_ID_PATTERNS = (
    re.compile(r"/job_detail/([A-Za-z0-9]+)"),
    re.compile(r"[?&]jobId=([A-Za-z0-9]+)"),
    re.compile(r"/job/([A-Za-z0-9]+)"),
)

# 平台反爬会在 JD 正文里随机插入品牌词噪音（span 包裹或裸文本节点，每次加载随机），
# 如「岗位职<span class="随机串">xxx</span>责」/「xxx岗位职责」，读取后统一剔除
JD_NOISE_PATTERN = re.compile(r"(?i)(kanzhun|boss|直聘)")
# 页面字体反爬会把部分汉字替换成康熙部首/兼容表意字（如「⼯作」的 ⼯），只对这些码位做 NFKC 归一
_CJK_COMPAT_RANGES = ((0x2E80, 0x2FDF), (0xF900, 0xFAFF))
# 聊天气泡里附带的回执/状态文案（实测「已读」会并进 .message-content 的文本里）
_RECEIPT_TOKENS = {"已读", "未读", "送达", "已送达", "对方已读", "发送成功"}


def _clean_jd(text: str) -> str:
    text = JD_NOISE_PATTERN.sub("", text or "")
    out = []
    for ch in text:
        code = ord(ch)
        if any(lo <= code <= hi for lo, hi in _CJK_COMPAT_RANGES):
            out.append(unicodedata.normalize("NFKC", ch))
        else:
            out.append(ch)
    return "".join(out).strip()


def parse_job_id(href: str) -> str:
    for pattern in JOB_ID_PATTERNS:
        m = pattern.search(href or "")
        if m:
            return m.group(1)
    return ""


class PlatformAdapter(PlatformBase):
    """招聘平台适配器：实现 PlatformBase 声明的全部能力。"""

    def __init__(self, driver: BrowserDriver, db: Database):
        self.driver = driver
        self.db = db
        self.sel = driver.selectors
        self.scan_cfg = driver.settings.get("scan", {})
        self.detail_tab = None
        self.chat_tab = None

    # ------------------------------------------------------------------
    # 导航
    # ------------------------------------------------------------------
    def _goto(self, tab, url: str) -> None:
        logger.info(f"打开 {url}")
        # retry=1 + 显式超时：即使个别资源加载超时也不反复重试卡死，后续按元素轮询兜底
        timeout = float(self.driver.browser_cfg.get("page_load_timeout", 40))
        tab.get(url, retry=1, timeout=min(timeout, 20))
        self._settle(tab)
        self.driver.check_captcha(tab)

    @staticmethod
    def _settle(tab, max_wait: float = 12.0) -> None:
        """等待 DOM 就绪并复位 DrissionPage 的加载状态。

        实测搜索页在登录态下存在挂起的长连接/慢脚本，`load` 事件迟迟不触发，
        DrissionPage 会一直认为页面在加载中：之后每个 ele()/find() 都要先白等
        timeouts.base（默认 10s），整体像卡死。这里直接用 JS 轮询 readyState，
        就绪后复位内部加载标志（不中止页面加载，避免打断 SPA 初始化），后续元素查找立即生效。
        """
        deadline = time.time() + max_wait
        state = None
        while time.time() < deadline:
            try:
                state = tab.run_js("return document.readyState")
            except Exception:  # noqa: BLE001 - 页面跳转瞬间执行上下文可能失效
                state = None
            if state in ("interactive", "complete"):
                break
            time.sleep(0.3)
        if state in ("interactive", "complete"):
            try:
                if getattr(tab, "_is_loading", False):
                    # 只复位标志，不调用 stop_loading()：中止加载会打断 SPA 后续 JS 资源，
                    # 聊天页这类纯前端渲染页面会永远停在「加载中，请稍候」
                    tab._is_loading = False
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"复位页面加载状态失败（忽略）: {exc}")

    # ------------------------------------------------------------------
    # 登录
    # ------------------------------------------------------------------
    def is_logged_in(self, tab=None) -> bool:
        tab = tab or self.driver.tab
        login_sel = self.sel.get("login", {})

        # 1) DOM 特征优先
        for sel in login_sel.get("logged_out", []):
            try:
                if tab.ele(sel, timeout=0.2):
                    return False
            except Exception:  # noqa: BLE001
                continue
        for sel in login_sel.get("logged_in", []):
            try:
                if tab.ele(sel, timeout=0.2):
                    return True
            except Exception:  # noqa: BLE001
                continue

        # 2) Cookie 兜底：登录后会有 wt2 / zp_token（匿名访问也会带 bst，不能作为登录依据）
        return bool(self._cookie_names(tab) & {"wt2", "zp_token"})

    @staticmethod
    def _cookie_names(tab) -> set[str]:
        names: set[str] = set()
        try:
            for cookie in tab.cookies():
                name = (
                    cookie.get("name")
                    if isinstance(cookie, dict)
                    else getattr(cookie, "name", None)
                )
                if name:
                    names.add(str(name))
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"读取 Cookie 失败（忽略）: {exc}")
        return names

    def ensure_login(self, wait_seconds: int = 180) -> bool:
        """检测登录态；未登录则提示手动扫码并轮询等待。"""
        tab = self.driver.start()
        self._goto(tab, self.sel["urls"]["home"])

        if self.is_logged_in(tab):
            logger.success("登录态有效（复用持久化 Cookie）")
            return True

        logger.warning("检测到未登录，请在已打开的 Chrome 窗口中手动扫码登录招聘平台")
        # 未登录时尝试点一下右上角「登录/注册」，把扫码弹窗唤出来
        entry = self.driver.find(tab, self.sel.get("login", {}).get("login_entry", []), timeout=2)
        if entry:
            try:
                self.driver.click(entry)
                self.driver.pause(1.0, 2.0)
            except Exception as exc:  # noqa: BLE001 - 点击失败不影响后续手动登录
                logger.debug(f"点击登录入口失败（忽略）: {exc}")
        deadline = time.time() + wait_seconds
        while time.time() < deadline:
            time.sleep(3)
            self.driver.check_captcha(tab)
            if self.is_logged_in(tab):
                logger.success("扫码登录成功，Cookie 已持久化到 data/chrome_profile")
                time.sleep(2)
                return True

        logger.error(f"等待扫码超时（{wait_seconds}s），可重新执行命令后再次扫码")
        return False

    # ------------------------------------------------------------------
    # 搜索与列表
    # ------------------------------------------------------------------
    def _cities(self) -> list[str]:
        """城市码列表：优先 scan.city_codes，回退 scan.city_code，并限制 guardian.max_cities。"""
        codes = [str(c).strip() for c in (self.scan_cfg.get("city_codes") or []) if str(c).strip()]
        if not codes:
            code = str(self.scan_cfg.get("city_code") or "").strip()
            codes = [code] if code else []
        guardian_cfg = self.driver.settings.get("guardian", {}) or {}
        max_cities = int(guardian_cfg.get("max_cities", 5) or 0)
        if max_cities > 0 and len(codes) > max_cities:
            logger.warning(f"配置了 {len(codes)} 个城市码，超过上限 {max_cities}，只使用前 {max_cities} 个")
            codes = codes[:max_cities]
        return codes

    def search(self, keyword: str, city: str | None = None) -> None:
        """按关键词打开搜索结果页。直接走 URL，行为与用户复制链接一致。"""
        tab = self.driver.tab
        city = city or self.scan_cfg.get("city_code", "100010000")
        url = self.sel["urls"]["search"].format(query=quote(keyword), city=city)
        self._goto(tab, url)

        ready = self.driver.find(tab, self.sel["search"]["result_ready"], timeout=15)
        if not ready:
            if self.driver.find(tab, self.sel["list"].get("empty", []), timeout=2):
                logger.warning(f"关键词「{keyword}」无搜索结果")
                return
            logger.warning(f"关键词「{keyword}」结果列表未在 15s 内渲染，尝试继续解析")

        # 列表懒加载：先拟人化滚两屏，把卡片都加载出来
        for _ in range(2):
            self.driver.scroll_by(tab, random.randint(600, 1100))
            self.driver.pause(0.8, 1.6)

    def collect_cards(self, max_cards: int | None = None) -> list[dict[str, Any]]:
        """解析当前搜索结果页的岗位卡片（max_cards 限制最多解析几张，避免无谓等待）。"""
        tab = self.driver.tab
        list_sel = self.sel["list"]
        cards = self.driver.find_all(tab, list_sel["card"])
        if max_cards:
            cards = cards[:max_cards]
        jobs: list[dict[str, Any]] = []

        for card in cards:
            href = ""
            link = self.driver.find(card, list_sel["card_link"], timeout=0.5)
            if link:
                href = link.attr("href") or ""
            job_id = parse_job_id(href)
            if not job_id:
                continue

            detail_url = urljoin(self.sel["urls"]["home"], href) if href else ""
            # 卡片已渲染完成，字段缺失时不要按默认 2s 干等：15 张卡 × 多个缺失字段会拖到几分钟
            ft = 0.35
            jobs.append(
                {
                    "job_id": job_id,
                    "detail_url": detail_url,
                    "job_title": self.driver.text_of(card, list_sel["job_title"], timeout=ft),
                    "salary_range": self.driver.text_of(card, list_sel["salary"], timeout=ft),
                    "company_name": self.driver.text_of(card, list_sel["company_name"], timeout=ft),
                    "job_tags": [
                        (e.text or "").strip()
                        for e in self.driver.find_all(card, list_sel["job_tags"])
                        if (e.text or "").strip()
                    ],
                    "company_tags": [
                        (e.text or "").strip()
                        for e in self.driver.find_all(card, list_sel["company_tags"])
                        if (e.text or "").strip()
                    ],
                    "hr_name": self.driver.text_of(card, list_sel["hr_name"], timeout=ft),
                    "hr_title": self.driver.text_of(card, list_sel["hr_title"], timeout=ft),
                    "hr_active_status": self.driver.text_of(card, list_sel["hr_active"], timeout=ft),
                    "job_location": self.driver.text_of(card, list_sel["job_location"], timeout=ft),
                    "jd_text": "",
                }
            )

        logger.info(f"当前页解析到 {len(jobs)} 条岗位卡片")
        return jobs

    # ------------------------------------------------------------------
    # 详情
    # ------------------------------------------------------------------
    def _ensure_detail_tab(self):
        if self.detail_tab is None:
            self.detail_tab = self.driver.browser.new_tab()
        return self.detail_tab

    def _read_jd_text(self, tab, selector_list: list[str]) -> str:
        """读取 JD 正文。

        实测平台会在正文里随机插入 `<span class="随机串">xxx</span>` 或裸文本噪音做反爬混淆，
        也会把正常字包进随机 class 的 span（如「岗位职<span class="随机串">责</span>」），
        所以不能删 span（会误删正常字），而是保留全部文本后按品牌词过滤；
        未登录时还会盖一层「登录查看完整内容」遮罩，JS 克隆节点时一并剔除。
        """
        for sel in selector_list or []:
            try:
                if not tab.ele(sel, timeout=0.5):
                    continue
            except Exception:  # noqa: BLE001
                continue
            if sel.startswith("css:"):
                css = json.dumps(sel[len("css:"):])
                js = (
                    "return (function(){"  # DrissionPage 的 run_js 以函数体方式执行，必须带顶层 return
                    f"var el=document.querySelector({css});"
                    "if(!el)return '';"
                    "var c=el.cloneNode(true);"
                    "c.querySelectorAll('.zp-more-info-layer-wrapper,.zp-more-info-layer').forEach(function(n){n.remove();});"
                    "return (c.innerText||'').trim();"
                    "})();"
                )
                try:
                    text = tab.run_js(js)
                    if text:
                        return _clean_jd(text)
                except Exception as exc:  # noqa: BLE001
                    logger.debug(f"JS 提取 JD 失败，回退普通取文本: {exc}")
            return _clean_jd(self.driver.text_of(tab, [sel], timeout=2))
        return ""

    def fetch_detail(self, job: dict[str, Any]) -> dict[str, Any]:
        """打开详情页，拟人阅读后补全 JD / HR 信息。"""
        url = job.get("detail_url")
        if not url:
            logger.warning(f"岗位 {job['job_id']} 缺少详情链接，跳过")
            return job

        tab = self._ensure_detail_tab()
        self._goto(tab, url)
        self.driver.human_scroll(tab)

        detail_sel = self.sel["detail"]
        jd_text = self._read_jd_text(tab, detail_sel["jd_text"])
        if not jd_text:
            logger.warning(
                f"岗位 {job['job_id']} 未抓到 JD 文本，可能选择器失效或页面结构变化"
            )

        # 详情页字段优先，缺失时保留列表页数据
        field_map = {
            "job_title": "job_title",
            "salary_range": "salary",
            "company_name": "company_name",
            "hr_name": "hr_name",
            "hr_title": "hr_title",
        }
        for job_key, sel_key in field_map.items():
            value = self.driver.text_of(tab, detail_sel.get(sel_key, []), timeout=1)
            if value:
                job[job_key] = value
        hr_active = self.driver.text_of(tab, detail_sel["hr_active"], timeout=1)
        if hr_active:
            job["hr_active_status"] = hr_active
            # 实测 .job-boss-info .name 会把活跃状态一起带出来（如「艾女士刚刚活跃」），去掉后缀
            if job.get("hr_name") and job["hr_name"].endswith(hr_active):
                job["hr_name"] = job["hr_name"][: -len(hr_active)].strip()
        # 实测 .boss-info-attr 文本形如「公司名·人事招聘专员」，只保留职位部分
        if job.get("hr_title") and "·" in job["hr_title"]:
            job["hr_title"] = job["hr_title"].split("·")[-1].strip()
        # 未登录时详情页薪资只显示占位符「元」，不要覆盖列表页已有值
        if job.get("salary_range") == "元":
            job["salary_range"] = ""
        address = self.driver.text_of(tab, detail_sel.get("address", []), timeout=1)
        if address:
            job["job_location"] = address

        job["jd_text"] = jd_text
        return job

    # ------------------------------------------------------------------
    # 真实投递（Phase 3，仅 dry_run=false 时调用）
    # ------------------------------------------------------------------
    def apply(self, job: dict[str, Any], greeting: str) -> bool:
        """详情页点击「立即沟通」→ 拟人输入话术 → 发送。

        任何一步命中验证码都会抛 CaptchaDetectedError，由状态机挂起并推送通知。
        页面结构变化导致按钮/输入框找不到时抛 ApplyError，由状态机跳过该岗位。
        """
        if not greeting:
            raise ApplyError("打招呼语为空，拒绝发送", stage="validate", code="empty_greeting")

        tab = self._ensure_detail_tab()
        self._goto(tab, job["detail_url"])
        self.driver.human_scroll(tab)  # 先读 JD，再沟通

        btn = self.driver.find(tab, self.sel["detail"]["chat_button"], timeout=5)
        if not btn:
            raise ApplyError(
                "未找到「立即沟通」按钮（可能已沟通过或选择器失效）",
                stage="find_chat_button",
                code="button_missing",
                detail=str(job.get("detail_url") or ""),
            )

        tabs_before = self.driver.browser.tabs_count
        self.driver.click(btn)
        self.driver.pause(1.5, 3.0)
        # 点击后可能新开聊天标签页，也可能当前页跳转
        chat_tab = self.driver.browser.latest_tab if self.driver.browser.tabs_count > tabs_before else tab
        self.driver.check_captcha(chat_tab)

        # 实测：点「立即沟通」后平台会自动发出一条默认招呼语，但新开聊天页初始可能还没选中会话，
        # 此时模板里的 .chat-input 虽然存在却发不出消息 —— 必须等会话头部渲染出来再输入
        if not self._wait_conversation_ready(chat_tab, timeout=15):
            raise ApplyError(
                "聊天会话未就绪（新开聊天页未加载完 / 会话未选中 / 选择器失效），已中止发送",
                stage="wait_conversation",
                code="conversation_not_ready",
            )

        self._send_text_in_chat(chat_tab, greeting, ApplyError)
        self.driver.pause(1.0, 2.0)
        self.driver.check_captcha(chat_tab)

        logger.success(f"已向 {job.get('company_name')} / {job.get('job_title')} 发送打招呼语")
        return True

    # ------------------------------------------------------------------
    # 失败留痕：截图当前活动标签页（投递/发消息失败时由状态机调用）
    # ------------------------------------------------------------------
    def _active_tab(self):
        """当前最可能承载失败现场的标签页（聊天页 > 详情页 > 最新标签页）。"""
        candidates = [self.chat_tab, self.detail_tab]
        try:
            if self.driver.browser is not None:
                candidates.append(self.driver.browser.latest_tab)
        except Exception:  # noqa: BLE001
            pass
        for tab in candidates:
            if tab is None:
                continue
            try:
                if getattr(tab, "tab_id", None):
                    return tab
            except Exception:  # noqa: BLE001
                continue
        return None

    def capture_failure_screenshot(self, job: dict[str, Any], stage: str) -> str:
        """失败留痕：截当前标签页存到 logs/screenshots，返回文件名（不含目录）；失败返回空串。

        任何异常都被吞掉并记日志——截图只是辅助诊断，不能影响主流程。
        """
        settings = self.driver.settings
        directory = screenshot_dir(settings)
        name = failure_screenshot_name(job, stage)
        target = directory / name
        try:
            directory.mkdir(parents=True, exist_ok=True)
            tab = self._active_tab()
            if tab is None:
                return ""
            try:
                tab.get_screenshot(path=str(directory), name=name)
            except (AttributeError, TypeError):
                tab.screenshot(str(target))
            cleanup_old_screenshots(directory, screenshot_keep_days(settings))
            if target.exists():
                logger.info(f"失败现场截图已保存：{target}")
                return target.name
            logger.warning(f"失败现场截图未生成文件：{target}")
            return ""
        except Exception as exc:  # noqa: BLE001 - 截图失败不影响主流程
            logger.warning(f"失败现场截图保存失败（忽略）：{exc}")
            return ""

    # ------------------------------------------------------------------
    # 聊天页通用：等待会话就绪 / 输入并发送 / 校验消息真的发出
    # ------------------------------------------------------------------
    @staticmethod
    def _norm_text(text: str) -> str:
        return re.sub(r"\s+", "", text or "")

    def _wait_conversation_ready(self, tab, timeout: float = 12.0) -> bool:
        """等待聊天页真正打开某个会话（头部出现 HR 信息），避免往未激活的模板输入框里打字。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if tab.ele("css:.chat-conversation .user-info", timeout=0.4):
                    return True
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.5)
        logger.warning("聊天会话头部未在预期时间内出现，仍尝试发送")
        return False

    def _outbound_contains(self, tab, text: str) -> bool:
        """会话里我方最近几条消息中是否已出现指定文本（校验发送是否真的生效）。"""
        target = self._norm_text(text)
        if not target:
            return False
        try:
            items = tab.eles("css:.message-item.item-myself", timeout=0.5)
        except Exception:  # noqa: BLE001
            return False
        for el in list(items)[-3:]:
            try:
                content = el.ele("css:.message-content", timeout=0.3) or el
                bubble = self._norm_text(getattr(content, "text", "") or "")
            except Exception:  # noqa: BLE001
                continue
            if target in bubble:
                return True
        return False

    def _wait_outbound(self, tab, text: str, timeout: float = 5.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._outbound_contains(tab, text):
                return True
            time.sleep(0.4)
        return False

    def _send_text_in_chat(self, tab, text: str, error_cls) -> None:
        """在当前会话输入并发送文本，发送后校验气泡出现，失败抛 error_cls。

        每个失败点都带 stage/code，方便落库后看清「卡在哪一步」。
        """
        chat_sel = self._chat_scope()
        box = self.driver.find(tab, chat_sel.get("input_box", []), timeout=10)
        if not box:
            raise error_cls(
                "未找到聊天输入框（会话未打开或选择器失效）",
                stage="find_input",
                code="input_missing",
            )

        self.driver.type_text(box, text)
        try:
            typed = box.text or ""
        except Exception:  # noqa: BLE001
            typed = ""
        if self._norm_text(text) not in self._norm_text(typed):
            # 兜底：直接写 DOM 并派发 input 事件，让前端框架感知（contenteditable 逐字输入偶发丢字）
            logger.warning("输入框内容与待发送文本不一致，改用 JS 写入并派发 input 事件")
            try:
                tab.run_js(
                    "var e=document.querySelector('.chat-input'); if(e){"
                    "e.focus(); e.innerText=arguments[0];"
                    "e.dispatchEvent(new InputEvent('input',{bubbles:true,inputType:'insertText',data:arguments[0]}));"
                    "} return 1;",
                    text,
                )
                time.sleep(0.5)
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"JS 兜底输入失败: {exc}")
            try:
                typed = box.text or ""
            except Exception:  # noqa: BLE001
                typed = ""
            if self._norm_text(text) not in self._norm_text(typed):
                raise error_cls(
                    "输入框内容与待发送文本不一致（逐字输入与 JS 兜底均未生效）",
                    stage="type_input",
                    code="type_mismatch",
                    detail=f"期望 {len(text)} 字，输入框实际 {len(typed)} 字",
                )

        send = self.driver.find(tab, chat_sel.get("send_button", []), timeout=3)
        if send:
            self.driver.click(send)
        else:
            box.input("\n")  # 兜底：回车发送
        if self._wait_outbound(tab, text, timeout=5):
            return
        # 兜底再按一次回车（发送按钮可能处于 disabled 或被浮层挡住）
        try:
            box.input("\n")
        except Exception:  # noqa: BLE001
            pass
        if self._wait_outbound(tab, text, timeout=4):
            return
        try:
            residual = (box.text or "").strip()
        except Exception:  # noqa: BLE001
            residual = ""
        raise error_cls(
            "消息发送后未出现在会话气泡中（发送未生效）",
            stage="verify_bubble",
            code="bubble_not_found",
            detail=f"输入框残留文本 {len(residual)} 字（空=已发出但未渲染，非空=未触发发送）",
        )

    # ------------------------------------------------------------------
    # 收件箱（Phase 4：未读轮询 / 读会话 / 发消息 / 发简历）
    # ------------------------------------------------------------------
    def _chat_scope(self) -> dict[str, Any]:
        return self.sel.get("chat", {}) or {}

    def _ensure_chat_tab(self):
        if self.chat_tab is None:
            self.chat_tab = self.driver.browser.new_tab()
        return self.chat_tab

    def open_chat(self):
        """打开聊天页并等待会话列表渲染。"""
        tab = self._ensure_chat_tab()
        self._goto(tab, self.sel["urls"]["chat"])
        self.driver.pause(2.0, 4.0)
        chat_sel = self._chat_scope()
        if not self.driver.find(tab, chat_sel.get("conversation_item", []), timeout=15):
            raise ChatError("聊天会话列表未渲染（可能未登录或 chat 选择器失效）")
        return tab

    @staticmethod
    def _attr_of(ele, attr_names: list[str]) -> str:
        """取属性值：先看元素自身，再看其子孙（实测 d-c 挂在 li 内部的 .friend-content 上）。"""
        for name in attr_names or []:
            try:
                value = ele.attr(name)
            except Exception:  # noqa: BLE001
                value = ""
            if value:
                return str(value).strip()
            try:
                child = ele.ele(f"css:[{name}]", timeout=0.2)
            except Exception:  # noqa: BLE001
                child = None
            if child is not None:
                try:
                    value = child.attr(name)
                except Exception:  # noqa: BLE001
                    value = ""
                if value:
                    return str(value).strip()
        return ""

    @staticmethod
    def _parse_unread(text: str) -> int:
        digits = re.findall(r"\d+", text or "")
        if not digits:
            return 0
        try:
            return int(digits[0])
        except ValueError:
            return 0

    def list_conversations(self, only_unread: bool = True, limit: int = 20) -> list[dict[str, Any]]:
        """解析会话列表。only_unread=True 时只返回带未读角标的会话。"""
        tab = self._ensure_chat_tab()
        chat_sel = self._chat_scope()
        items = self.driver.find_all(tab, chat_sel.get("conversation_item", []))
        conversations: list[dict[str, Any]] = []

        for item in items:
            conv_id = self._attr_of(item, chat_sel.get("conversation_id_attrs", []))
            hr_name = self.driver.text_of(item, chat_sel.get("conversation_hr_name", []), timeout=0.4)
            company = self.driver.text_of(item, chat_sel.get("conversation_company", []), timeout=0.4)
            job_title = self.driver.text_of(item, chat_sel.get("conversation_job_title", []), timeout=0.4)
            preview = self.driver.text_of(item, chat_sel.get("conversation_preview", []), timeout=0.4)
            unread_text = self.driver.text_of(item, chat_sel.get("conversation_unread", []), timeout=0.3)
            unread = self._parse_unread(unread_text)

            if not conv_id:
                conv_id = f"{hr_name}|{company}".strip("|")
            if not conv_id:
                continue

            job_id = ""
            link = self.driver.find(item, chat_sel.get("conversation_job_link", []), timeout=0.3)
            if link:
                job_id = parse_job_id(link.attr("href") or "")

            if only_unread and unread <= 0:
                continue

            conversations.append(
                {
                    "conversation_id": conv_id,
                    "job_id": job_id,
                    "hr_name": hr_name,
                    "company_name": company,
                    "job_title": job_title,
                    "preview": preview,
                    "unread": unread,
                }
            )
            if len(conversations) >= limit:
                break

        logger.info(f"会话列表解析到 {len(conversations)} 个{'未读' if only_unread else ''}会话")
        return conversations

    def _find_conversation_item(self, conv: dict[str, Any]):
        tab = self._ensure_chat_tab()
        chat_sel = self._chat_scope()
        items = self.driver.find_all(tab, chat_sel.get("conversation_item", []))
        target_id = str(conv.get("conversation_id") or "")
        for item in items:
            if self._attr_of(item, chat_sel.get("conversation_id_attrs", [])) == target_id:
                return item
        # 属性拿不到时退化为「HR 名 + 公司名」匹配
        for item in items:
            hr_name = self.driver.text_of(item, chat_sel.get("conversation_hr_name", []), timeout=0.3)
            company = self.driver.text_of(item, chat_sel.get("conversation_company", []), timeout=0.3)
            if target_id == f"{hr_name}|{company}".strip("|"):
                return item
        return None

    def _open_conversation(self, conv: dict[str, Any]) -> None:
        tab = self._ensure_chat_tab()
        item = self._find_conversation_item(conv)
        if item is None:
            # 列表虚拟滚动/未渲染时可能已经在目标会话里，交给后续输入框检测兜底
            logger.debug(f"未在列表中定位到会话 {conv.get('conversation_id')}，沿用当前会话")
            return
        self.driver.click(item)
        self.driver.pause(1.2, 2.5)
        self.driver.check_captcha(tab)

    def read_conversation(self, conv: dict[str, Any], max_messages: int = 20) -> list[dict[str, Any]]:
        """进入会话并读取最近若干条消息（direction: inbound=HR / outbound=我方）。"""
        tab = self._ensure_chat_tab()
        chat_sel = self._chat_scope()
        self._open_conversation(conv)

        bubbles = self.driver.find_all(tab, chat_sel.get("message_item", []))
        messages: list[dict[str, Any]] = []
        for bubble in bubbles[-max_messages:]:
            text = self.driver.text_of(bubble, chat_sel.get("message_text", []), timeout=0.3)
            if not text:
                try:
                    text = (bubble.text or "").strip()
                except Exception:  # noqa: BLE001
                    text = ""
            text = text.strip()
            if not text:
                continue
            # 气泡里常混入「已读/送达」等回执行，读正文前先剥掉
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            lines = [ln for ln in lines if ln not in _RECEIPT_TOKENS]
            text = "\n".join(lines).strip()
            if not text:
                continue
            try:
                cls = str(bubble.attr("class") or "").lower()
            except Exception:  # noqa: BLE001
                cls = ""
            mine = any(marker in cls for marker in chat_sel.get("mine_class_markers", []))
            messages.append({"direction": "outbound" if mine else "inbound", "content": text})
        return messages

    def send_message(self, conv: dict[str, Any], text: str) -> bool:
        """在指定会话里发送一条文本消息。"""
        if not (text or "").strip():
            raise ChatError("回复内容为空，拒绝发送")

        tab = self._ensure_chat_tab()
        self._open_conversation(conv)
        self._wait_conversation_ready(tab, timeout=10)
        self._send_text_in_chat(tab, text, ChatError)
        self.driver.pause(1.0, 2.0)
        self.driver.check_captcha(tab)
        logger.success(f"已回复 {conv.get('company_name') or conv.get('hr_name') or conv.get('conversation_id')}")
        return True

    def _count_outbound(self, tab) -> int:
        """当前会话里我方消息气泡数量（用于判断发送后是否新增了气泡）。"""
        chat_sel = self._chat_scope()
        markers = chat_sel.get("mine_class_markers", [])
        count = 0
        for item in self.driver.find_all(tab, chat_sel.get("message_item", [])):
            try:
                cls = str(item.attr("class") or "").lower()
            except Exception:  # noqa: BLE001
                cls = ""
            if any(marker in cls for marker in markers):
                count += 1
        return count

    def _wait_resume_sent(self, tab, before_count: int, timeout: float = 8.0) -> bool:
        """发送简历后确认：出现简历卡片/文件标记，或我方消息气泡数量增加。"""
        chat_sel = self._chat_scope()
        markers = chat_sel.get("resume_sent_marker", [])
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if markers and self.driver.find(tab, markers, timeout=0.3):
                    return True
                if self._count_outbound(tab) > before_count:
                    return True
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.5)
        return False

    def send_resume(self, conv: dict[str, Any], resume_path: str | Path) -> bool:
        """发送附件简历：点「发送简历」→ 上传文件 →（可选）确认发送 → 校验气泡/卡片出现。

        任何一步失败抛 ChatError（带 stage/code），由 Concierge 降级为人工接管；
        发送后若未确认到简历卡片或新气泡，同样视为失败，绝不谎报成功。
        """
        path = Path(resume_path)
        if not path.exists():
            raise ChatError(f"简历文件不存在: {path}", stage="validate", code="file_missing")

        tab = self._ensure_chat_tab()
        chat_sel = self._chat_scope()
        self._open_conversation(conv)
        self._wait_conversation_ready(tab, timeout=10)
        before_count = self._count_outbound(tab)

        btn = self.driver.find(tab, chat_sel.get("resume_button", []), timeout=5)
        if not btn:
            raise ChatError(
                "未找到「发送简历」按钮（选择器失效或该会话不支持）",
                stage="find_resume_button",
                code="button_missing",
            )
        self.driver.click(btn)
        self.driver.pause(1.5, 3.0)
        self.driver.check_captcha(tab)

        file_input = self.driver.find(tab, chat_sel.get("resume_file_input", []), timeout=8)
        if not file_input:
            raise ChatError(
                "未找到文件上传控件（简历弹窗未打开或选择器失效）",
                stage="find_file_input",
                code="input_missing",
            )
        file_input.input(str(path.resolve()))
        self.driver.pause(2.0, 4.0)

        confirm = self.driver.find(tab, chat_sel.get("resume_confirm", []), timeout=3)
        if confirm:
            self.driver.click(confirm)
            self.driver.pause(1.5, 3.0)
        self.driver.check_captcha(tab)

        if not self._wait_resume_sent(tab, before_count, timeout=8):
            raise ChatError(
                "发送简历后未确认到简历卡片或新气泡（可能未发出）",
                stage="verify_resume",
                code="resume_not_confirmed",
                detail=f"outbound_before={before_count}",
            )
        logger.success(f"已向 {conv.get('company_name') or conv.get('hr_name')} 发送附件简历（已确认气泡）")
        return True

    def close_extra_tabs(self) -> None:
        """关闭详情页 / 聊天页标签页，保留主标签页。"""
        for attr in ("detail_tab", "chat_tab"):
            tab = getattr(self, attr, None)
            if tab is None:
                continue
            try:
                tab.close()
            except Exception:  # noqa: BLE001
                pass
            setattr(self, attr, None)

    # ------------------------------------------------------------------
    # 巡航主流程
    # ------------------------------------------------------------------
    def _page_signature(self, tab) -> str:
        """当前结果页特征（首张卡片链接 + 卡片数），用于判断翻页是否生效。"""
        try:
            return str(
                tab.run_js(
                    "return (function(){"
                    "var a=document.querySelector('.job-card-wrap a.job-name, .job-card-wrap a[href*=\"job_detail\"]');"
                    "var n=document.querySelectorAll('.job-card-wrap').length;"
                    "return (a?(a.getAttribute('href')||''):'')+'|'+n;"
                    "})();"
                )
                or ""
            )
        except Exception:  # noqa: BLE001
            return ""

    def _goto_next_page(self) -> bool:
        """点击「下一页」。找不到可用的下一页、或翻页后列表未变化时返回 False。"""
        tab = self.driver.tab
        before = self._page_signature(tab)
        clicked = False

        # 1) 配置里的候选选择器
        for sel in self.sel.get("search", {}).get("next_page", []) or []:
            try:
                ele = tab.ele(sel, timeout=0.5)
            except Exception:  # noqa: BLE001
                ele = None
            if ele is None:
                continue
            try:
                cls = str(ele.attr("class") or "").lower()
                disabled = (
                    "disabled" in cls
                    or ele.attr("aria-disabled") == "true"
                    or ele.attr("disabled") is not None
                )
            except Exception:  # noqa: BLE001
                disabled = False
            if disabled:
                continue
            try:
                self.driver.click(ele)
                clicked = True
                break
            except Exception:  # noqa: BLE001
                continue

        # 2) JS 兜底：优先明确 next 类名，再按「下一页」文案查找
        if not clicked:
            try:
                clicked = bool(
                    tab.run_js(
                        "return (function(){"
                        "var cands=[];"
                        "var q='a[ka=\"page-next\"], .options-pages .next, .options-pages a[class*=\"next\"], [class*=\"page\"] a[class*=\"next\"]';"
                        "var explicit=document.querySelectorAll(q);"
                        "for(var i=0;i<explicit.length;i++)cands.push(explicit[i]);"
                        "var all=document.querySelectorAll('.options-pages a, [class*=\"pagination\"] a, [class*=\"page\"] a');"
                        "for(var j=0;j<all.length;j++){var t=(all[j].innerText||'').trim(); if(t==='下一页'||t==='下页')cands.push(all[j]);}"
                        "for(var k=0;k<cands.length;k++){"
                        "var el=cands[k];var cls=String(el.className||'').toLowerCase();"
                        "if(cls.indexOf('disabled')>=0||el.getAttribute('aria-disabled')==='true'||el.hasAttribute('disabled'))continue;"
                        "el.click();return true;}"
                        "return false;"
                        "})();"
                    )
                )
            except Exception:  # noqa: BLE001
                clicked = False
        if not clicked:
            return False

        self.driver.pause(1.5, 3.0)
        self._settle(tab)
        self.driver.check_captcha(tab)

        # 等列表刷新（首卡链接或卡片数变化）
        deadline = time.time() + 8
        changed = False
        while time.time() < deadline:
            if self._page_signature(tab) != before:
                changed = True
                break
            time.sleep(0.4)
        if not changed:
            logger.info("翻页后列表未变化，视为没有下一页")
            return False

        for _ in range(2):
            self.driver.scroll_by(tab, random.randint(600, 1100))
            self.driver.pause(0.6, 1.2)
        return True

    def scan(self, keywords: list[str], limit: int = 10) -> list[dict[str, Any]]:
        """按关键词巡航，抓够 limit 条新岗位即停（status=scanned）。

        多城市时按关键词轮换城市码，避免单城市高频访问；城市数量受 guardian.max_cities 限制。
        每个关键词最多翻 scan.max_pages 页（默认 1，翻页失败自动停止，不影响原流程）。
        """
        saved: list[dict[str, Any]] = []
        seen_in_run: set[str] = set()
        cities = self._cities()
        max_pages = max(1, int(self.scan_cfg.get("max_pages", 1) or 1))

        for index, keyword in enumerate(keywords):
            if len(saved) >= limit:
                break
            city = cities[index % len(cities)] if cities else None
            logger.info(f"=== 搜索关键词：{keyword} | 城市：{city or '默认'} | 最多 {max_pages} 页 ===")
            self.search(keyword, city=city)

            for page in range(1, max_pages + 1):
                if len(saved) >= limit:
                    break
                cards = self.collect_cards(max_cards=max(limit - len(saved), 1))

                for job in cards:
                    if len(saved) >= limit:
                        break
                    job_id = job["job_id"]
                    if job_id in seen_in_run or self.db.job_exists(job_id):
                        logger.debug(f"跳过已存在岗位 {job_id}")
                        continue
                    seen_in_run.add(job_id)

                    try:
                        job = self.fetch_detail(job)
                    except CaptchaDetectedError:
                        raise  # 交给上层熔断
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(f"抓取详情失败 {job_id}: {exc}")
                        continue

                    job["status"] = "scanned"
                    is_new = self.db.save_job(job)
                    self.db.bump("scanned_count")
                    if is_new:
                        saved.append(job)
                        logger.success(
                            f"[{len(saved)}/{limit}] {job['company_name']} | {job['job_title']} | "
                            f"{job['salary_range']} | HR:{job.get('hr_active_status') or '未知'} | "
                            f"JD {len(job.get('jd_text') or '')} 字"
                        )
                    # 岗位之间留出停顿，避免节奏过于机械
                    self.driver.pause(2.0, 4.5)

                if len(saved) >= limit or page >= max_pages:
                    break
                if not self._goto_next_page():
                    logger.info(f"关键词「{keyword}」第 {page} 页后没有更多结果")
                    break

            # 关键词之间稍作休整
            if len(saved) < limit:
                self.driver.pause(3.0, 6.0)

        if len(saved) < limit:
            logger.warning(f"仅抓到 {len(saved)}/{limit} 条新岗位（可能关键词太少或结果已全部入库）")

        self.close_extra_tabs()
        return saved
