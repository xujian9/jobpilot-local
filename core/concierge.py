"""Inbox Concierge：HR 消息意图分类 + 防幻觉自动回复（Phase 4）。

处理链路：
    未读会话 → 读最近消息 → 去重 → 意图分类 → 动作 → 落库 / 推送

意图三分支（SPEC 5.5）：
  ask_resume  HR 索要简历        → 自动发送附件简历（dry_run 下只落库不发送）
  routine_qa  事实库能回答的常规问题 → 依据 facts 生成短回复
  escalate    约面 / 谈薪 / 技术追问 / 事实库无答案 → 不回复，Webhook 推给人工接管

防幻觉底线（任何一条不满足就降级 escalate）：
  1. routine_qa 必须指明引用了事实库里的哪个键，且该键真实存在。
  2. 回复里的每个数字都必须在事实库 / 画像 / 简历原文里出现过。
  3. 回复不得出现承诺类词汇（没问题 / 随时 / 保证…），不得换行与 Markdown。
  4. 回复字数必须落在配置区间内。
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from loguru import logger
from pydantic import BaseModel, Field, field_validator

from core.llm import LLMClient, LLMError
from storage.db import Database
from utils.notifier import Notifier

INTENT_ASK_RESUME = "ask_resume"
INTENT_ROUTINE_QA = "routine_qa"
INTENT_ESCALATE = "escalate"
INTENT_REJECT = "reject"
VALID_INTENTS = (INTENT_ASK_RESUME, INTENT_ROUTINE_QA, INTENT_ESCALATE, INTENT_REJECT)

# 命中即升级人工的子类型，用于决定推送事件与岗位状态
ESCALATE_INTERVIEW = "interview"
ESCALATE_CONTACT = "contact"

MAX_MESSAGE_CHARS = 1000
MAX_CONTEXT_MESSAGES = 5

# 联系方式识别（自动回复里命中即删句；HR 消息命中即升级人工）
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?86[-\s]?)?1[3-9]\d(?:[-\s]?\d{4}){2}(?!\d)")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_CONTACT_ID_RE = re.compile(
    r"(?i)(?:微信|weixin|wechat|vx|v信|qq|扣扣)\s*(?:号|id)?\s*[:：]?\s*[A-Za-z0-9_-]{5,}"
)
_SENTENCE_RE = re.compile(r"[^。！？!?；;\n]+[。！？!?；;]?")
DEFAULT_CONTACT_WORDS = (
    "微信", "weixin", "wechat", "vx", "v信", "qq", "手机号", "电话", "邮箱",
    "联系方式", "加我", "私聊", "加个好友",
)

SYSTEM_PROMPT = """你是求职 Agent 的「收件箱管家」，负责判断 HR 的最新消息该怎么处理。

四种意图：
1. ask_resume：HR 索要简历 / 附件 / 作品集。
2. routine_qa：HR 问的是候选人事实库里能直接回答的常规问题（学历、所在城市、到岗时间、期望薪资、工作年限、是否用过某技术栈等）。
3. escalate：约面试、谈薪资、追问项目细节或技术原理、要求候选人做承诺、事实库里没有答案的问题、语气暧昧需要人判断的消息。
4. reject：HR 明确表示不合适、岗位已关闭、已招到等拒绝信号。

铁律：
- 只能依据事实库回答，禁止编造任何数字、经历、时间或承诺。
- 事实库没有答案就必须 escalate，不许猜、不许含糊带过。
- routine_qa 的 answer 只能是 {min_len}~{max_len} 字的口语短句，单段不换行，不用 Markdown 和表情符号。
- 严禁在回复中提供或索要手机号、微信号、邮箱等任何联系方式，也不得主动提出交换联系方式。
- 只输出一个 JSON 对象，不要任何解释。"""

USER_PROMPT_TEMPLATE = """候选人事实库（唯一事实来源）：
{facts_json}

补充信息：
- 核心技能：{skills}
- 工作年限：{years}
- 代表项目：{projects}

会话上下文（最近几条，仅供判断语气与话题）：
{context}

HR 最新消息：
---
{content}
---

请输出 JSON：
{{
  "intent": "ask_resume | routine_qa | escalate | reject",
  "escalate_type": "interview | salary | tech_deep | contact | other",
  "fact_key": "routine_qa 时必须给出事实库里的键名，其他情况留空",
  "answer": "routine_qa 时的回复，其他情况留空字符串",
  "reason": "一句话判断依据，不超过 30 字"
}}"""


class IntentResult(BaseModel):
    intent: str = INTENT_ESCALATE
    escalate_type: str = "other"
    fact_key: str = ""
    answer: str = ""
    reason: str = ""
    violations: list[str] = Field(default_factory=list)
    sanitized: list[str] = Field(default_factory=list)

    @field_validator("intent", mode="before")
    @classmethod
    def _normalize_intent(cls, v: Any) -> str:
        text = str(v or "").strip().lower()
        return text if text in VALID_INTENTS else INTENT_ESCALATE

    @field_validator("escalate_type", mode="before")
    @classmethod
    def _normalize_type(cls, v: Any) -> str:
        text = str(v or "").strip().lower()
        return text if text in {"interview", "salary", "tech_deep", "contact", "other"} else "other"

    @field_validator("fact_key", "answer", "reason", mode="before")
    @classmethod
    def _strip(cls, v: Any) -> str:
        return str(v or "").strip()


# ----------------------------------------------------------------------
# 零 Token 规则
# ----------------------------------------------------------------------
def classify_by_rules(text: str, cfg: dict[str, Any]) -> tuple[str | None, str]:
    """关键词规则判定。返回 (intent, escalate_type)；无法判定时 intent 为 None。"""
    content = (text or "").strip().lower()
    if not content:
        return INTENT_ESCALATE, "other"

    # 明确拒绝优先：不回复、不打扰，直接标记岗位状态
    for kw in cfg.get("reject_keywords", []) or []:
        if kw and str(kw).lower() in content:
            return INTENT_REJECT, ""

    # 升级优先：约面/谈薪/技术追问命中即不自动回复
    for kw in cfg.get("escalate_keywords", []) or []:
        if kw and str(kw).lower() in content:
            esc_type = "interview" if _looks_like_interview(content) else "other"
            return INTENT_ESCALATE, esc_type

    # 联系方式：HR 主动提出交换 → 升级人工（不自动答应也不自动拒绝）
    for kw in cfg.get("contact_keywords", []) or []:
        if kw and str(kw).lower() in content:
            return INTENT_ESCALATE, ESCALATE_CONTACT

    for kw in cfg.get("resume_keywords", []) or []:
        if kw and str(kw).lower() in content:
            return INTENT_ASK_RESUME, "other"

    # 纯打招呼：固定话术，不耗 Token
    for kw in cfg.get("greeting_markers", []) or []:
        if content == str(kw).lower():
            return INTENT_ROUTINE_QA, "greeting"

    return None, ""


def _looks_like_interview(content: str) -> bool:
    markers = ("面试", "约面", "视频面", "电话面", "腾讯会议", "zoom", "几点", "约个时间")
    return any(m in content for m in markers)


def is_system_message(text: str, markers: list[str]) -> bool:
    """系统提示类消息（已读 / 撤回 / 打招呼模板回显）不作为 HR 提问处理。"""
    content = (text or "").strip()
    if not content:
        return True
    return any(marker and marker in content for marker in markers or [])


# ----------------------------------------------------------------------
# 防幻觉校验
# ----------------------------------------------------------------------
def _allowed_number_text(profile: dict[str, Any], resume_text: str = "") -> str:
    parts: list[str] = [json.dumps(profile.get("facts", {}) or {}, ensure_ascii=False)]
    parts += [str(s) for s in profile.get("skills", []) or []]
    for project in profile.get("projects", []) or []:
        parts.append(json.dumps(project, ensure_ascii=False))
    parts.append(str(profile.get("experience_years", "")))
    if resume_text:
        parts.append(resume_text)
    return " ".join(parts)


def unknown_numbers(answer: str, profile: dict[str, Any], resume_text: str = "") -> list[str]:
    """回复里出现、但事实库/画像/简历里没有的数字。

    注意按「完整数字 token」比对，不能用子串包含判断：
    事实库里有 18-25K 时，回复里的 5 不应被当成已知数字。
    """
    allowed = _allowed_number_text(profile, resume_text)
    allowed_numbers = set(re.findall(r"\d+(?:\.\d+)?", allowed))
    return sorted(
        {tok for tok in re.findall(r"\d+(?:\.\d+)?", answer or "") if tok not in allowed_numbers}
    )


def reply_length(text: str) -> int:
    return len(re.sub(r"\s+", "", text or ""))


def has_contact(text: str, contact_words: list[str] | tuple[str, ...] | None = None) -> bool:
    """是否包含手机号/邮箱/微信号/QQ号，或出现交换联系方式的措辞。"""
    content = text or ""
    if not content:
        return False
    if _PHONE_RE.search(content) or _EMAIL_RE.search(content) or _CONTACT_ID_RE.search(content):
        return True
    words = contact_words if contact_words is not None else DEFAULT_CONTACT_WORDS
    low = content.lower()
    return any(w and str(w).lower() in low for w in words)


def sanitize_outbound(
    text: str, contact_words: list[str] | tuple[str, ...] | None = None
) -> tuple[str, list[str]]:
    """自动回复脱敏：删掉包含联系方式的整句，返回 (清理后文本, 被删句子列表)。"""
    raw = (text or "").strip()
    if not raw:
        return "", []
    kept: list[str] = []
    removed: list[str] = []
    for sentence in _SENTENCE_RE.findall(raw):
        if has_contact(sentence, contact_words):
            removed.append(sentence.strip())
        else:
            kept.append(sentence)
    if not removed:
        return raw, []
    return "".join(kept).strip(), removed


def verify_answer(
    answer: str, profile: dict[str, Any], cfg: dict[str, Any], resume_text: str = ""
) -> list[str]:
    """返回违规项列表，空列表表示可以自动回复。"""
    text = (answer or "").strip()
    if not text:
        return ["回复为空"]

    violations: list[str] = []
    low, high = cfg.get("reply_length", [20, 80])
    length = reply_length(text)
    if length < int(low):
        violations.append(f"字数过少（{length} 字，要求 {low}~{high}）")
    elif length > int(high):
        violations.append(f"字数过多（{length} 字，要求 {low}~{high}）")

    if "\n" in text or "\r" in text:
        violations.append("包含换行")
    if re.search(r"(\*\*|##|```)", text):
        violations.append("包含 Markdown 符号")

    if has_contact(text, cfg.get("outbound_contact_words")):
        violations.append("包含联系方式（手机号/邮箱/微信号等）")

    hit = [w for w in cfg.get("promise_words", []) or [] if w and w in text]
    if hit:
        violations.append(f"出现越权承诺词：{'、'.join(hit)}")

    unknown = unknown_numbers(text, profile, resume_text)
    if unknown:
        violations.append(f"出现事实库中没有的数字：{'、'.join(unknown)}")

    return violations


def message_key(conversation_id: str, direction: str, content: str) -> str:
    raw = f"{conversation_id}|{direction}|{content}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:20]


# ----------------------------------------------------------------------
# Concierge
# ----------------------------------------------------------------------
class Concierge:
    def __init__(
        self,
        settings: dict[str, Any],
        db: Database,
        llm: LLMClient,
        adapter: Any,
        notifier: Notifier,
        profile: dict[str, Any],
        resume_text: str = "",
    ):
        self.settings = settings
        self.db = db
        self.llm = llm
        self.adapter = adapter
        self.notifier = notifier
        self.profile = profile or {}
        self.resume_text = resume_text or ""
        self.cfg = settings.get("concierge", {}) or {}
        self.dry_run = bool(settings.get("dry_run", True))
        self.facts: dict[str, str] = {
            str(k): str(v) for k, v in (self.profile.get("facts") or {}).items() if str(v).strip()
        }
        # 系统消息特征放在 selectors 里（属于页面结构），配置里也允许覆盖
        selectors = getattr(adapter, "sel", {}) or {}
        self.system_markers: list[str] = list(
            self.cfg.get("system_markers")
            or selectors.get("chat", {}).get("system_markers", [])
            or []
        )

    # ------------------------------------------------------------------
    # 分类
    # ------------------------------------------------------------------
    def classify(self, content: str, context: list[dict[str, Any]]) -> IntentResult:
        """规则优先，规则判不了再走 LLM；LLM 失败一律升级人工。"""
        intent, esc_type = classify_by_rules(content, self.cfg)
        if intent is not None:
            result = IntentResult(intent=intent, escalate_type=esc_type, reason="命中关键词规则")
            if esc_type == "greeting":
                result.answer = str(self.cfg.get("greeting_reply", "")).strip()
                result.answer, result.sanitized = sanitize_outbound(
                    result.answer, self.cfg.get("outbound_contact_words")
                )
                result.fact_key = "__greeting__"
                result.violations = verify_answer(
                    result.answer, self.profile, self.cfg, self.resume_text
                )
            return result

        # 标准问答库：命中关键词直接用标准口径（不耗 Token，也避免编造）
        qa = self._qa_match(content)
        if qa is not None:
            topic, answer = qa
            result = IntentResult(
                intent=INTENT_ROUTINE_QA,
                fact_key=f"__qa__:{topic}",
                answer=answer,
                reason=f"命中问答库：{topic}",
            )
            result.answer, result.sanitized = sanitize_outbound(
                result.answer, self.cfg.get("outbound_contact_words")
            )
            result.violations = verify_answer(
                result.answer, self.profile, self.cfg, self.resume_text
            )
            return result

        low, high = self.cfg.get("reply_length", [20, 80])
        user_prompt = USER_PROMPT_TEMPLATE.format(
            facts_json=json.dumps(self.facts, ensure_ascii=False, indent=2),
            skills="、".join(str(s) for s in self.profile.get("skills", []) or []) or "（未提供）",
            years=self.profile.get("experience_years", "未知"),
            projects="、".join(
                str(p.get("title", "")) for p in self.profile.get("projects", []) or []
            )
            or "（未提供）",
            context=self._format_context(context),
            content=(content or "")[:MAX_MESSAGE_CHARS],
        )
        system = SYSTEM_PROMPT.format(min_len=low, max_len=high)

        try:
            result = IntentResult.model_validate(self.llm.chat_json(system, user_prompt))
        except (LLMError, ValueError) as exc:
            logger.warning(f"意图分类失败，降级人工接管：{exc}")
            return IntentResult(
                intent=INTENT_ESCALATE,
                escalate_type="other",
                reason=f"意图分类失败：{type(exc).__name__}",
            )

        if result.intent == INTENT_ROUTINE_QA:
            # 先删掉含联系方式的句子，再做防幻觉校验（删后字数不达标会自然降级人工）
            result.answer, result.sanitized = sanitize_outbound(
                result.answer, self.cfg.get("outbound_contact_words")
            )
            if result.sanitized:
                logger.info(f"回复含联系方式，已删除 {len(result.sanitized)} 句：{result.sanitized}")
            result.violations = self._check_grounding(result)
        return result

    def _check_grounding(self, result: IntentResult) -> list[str]:
        """routine_qa 的防幻觉校验：必须指明事实库键，且键真实存在。"""
        violations: list[str] = []
        if result.fact_key != "__greeting__":
            if not result.fact_key:
                violations.append("未指明引用的事实库字段")
            elif result.fact_key not in self.facts:
                violations.append(f"事实库中不存在字段「{result.fact_key}」")
        violations += verify_answer(result.answer, self.profile, self.cfg, self.resume_text)
        return violations

    def _qa_match(self, content: str) -> tuple[str, str] | None:
        """匹配标准问答库，用 facts 填充模板；缺字段或模板为空则跳过。"""
        low = (content or "").strip().lower()
        if not low:
            return None
        for item in self.cfg.get("qa_library", []) or []:
            if not isinstance(item, dict):
                continue
            topic = str(item.get("topic") or "").strip()
            template = str(item.get("template") or "").strip()
            if not topic or not template:
                continue
            if not any(kw and str(kw).lower() in low for kw in item.get("keywords", []) or []):
                continue
            missing: list[str] = []

            def _fill(match: re.Match[str]) -> str:
                key = match.group(1).strip()
                value = str(self.facts.get(key, "")).strip()
                if not value:
                    missing.append(key)
                return value

            answer = re.sub(r"\{([^{}]+)\}", _fill, template).strip()
            if missing:
                logger.debug(f"问答库「{topic}」缺少事实字段 {missing}，回退 LLM 分类")
                continue
            return topic, answer
        return None

    @staticmethod
    def _format_context(context: list[dict[str, Any]]) -> str:
        if not context:
            return "（无历史消息）"
        lines = []
        for msg in context[-MAX_CONTEXT_MESSAGES:]:
            who = "HR" if msg.get("direction") == "inbound" else "我方"
            lines.append(f"{who}：{str(msg.get('content', ''))[:200]}")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # 动作
    # ------------------------------------------------------------------
    def _resolve_job_id(self, conv: dict[str, Any]) -> str:
        job_id = conv.get("job_id") or ""
        if job_id:
            return str(job_id)
        row = self.db.latest_job_by_company(conv.get("company_name") or "")
        return str(row["job_id"]) if row else ""

    def _resume_path(self):
        from utils.config import resolve

        return resolve(self.cfg.get("resume_path", "./data/uploads/resume.pdf"))

    def _escalate(
        self,
        conv: dict[str, Any],
        record: dict[str, Any],
        reason: str,
        escalate_type: str = "other",
        context: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        record.update(
            {
                "intent": INTENT_ESCALATE,
                "escalate_type": escalate_type,
                "action": "escalated",
                "needs_human": True,
                "reason": reason,
            }
        )
        job_id = record.get("job_id")
        if job_id and escalate_type == ESCALATE_INTERVIEW:
            self.db.update_job(job_id, status="interview")

        event = "interview" if escalate_type == ESCALATE_INTERVIEW else "escalate"
        title = f"{conv.get('company_name') or '未知公司'} · {record.get('hr_name') or 'HR'} 需要你接管"
        body = (
            f"岗位：{record.get('job_title') or '-'}\n"
            f"HR 消息：{record['content']}\n"
            f"原因：{reason}\n"
            f"最近对话：\n{self._format_context(context or [])}"
        )
        self.notifier.send(event, title, body)
        logger.warning(f"升级人工接管（{escalate_type}）：{conv.get('company_name')} | {reason}")
        return record

    def _handle(
        self, conv: dict[str, Any], msg: dict[str, Any], context: list[dict[str, Any]]
    ) -> dict[str, Any]:
        content = str(msg.get("content", "")).strip()
        record: dict[str, Any] = {
            "conversation_id": conv.get("conversation_id"),
            "company_name": conv.get("company_name"),
            "hr_name": conv.get("hr_name"),
            "job_title": conv.get("job_title"),
            "job_id": self._resolve_job_id(conv),
            "direction": "inbound",
            "content": content,
            "intent": "",
            "escalate_type": "",
            "reply": "",
            "action": "",
            "needs_human": False,
            "reason": "",
        }

        result = self.classify(content, context)

        # 0) HR 明确拒绝：不回复、不升级，直接标记岗位状态
        if result.intent == INTENT_REJECT:
            record.update(
                {
                    "intent": INTENT_REJECT,
                    "action": "marked_rejected",
                    "needs_human": False,
                    "reason": result.reason or "HR 明确拒绝",
                }
            )
            job_id = record.get("job_id")
            if job_id:
                self.db.update_job(job_id, status="rejected")
            logger.info(
                f"HR 明确拒绝，岗位标记 rejected：{conv.get('company_name') or '-'} | {content[:40]}"
            )
            return record

        # 1) 升级人工
        if result.intent == INTENT_ESCALATE:
            return self._escalate(
                conv,
                record,
                result.reason or "需要人工判断",
                result.escalate_type,
                context,
            )

        # 2) 索要简历
        if result.intent == INTENT_ASK_RESUME:
            if not self.cfg.get("auto_send_resume", True):
                return self._escalate(conv, record, "配置关闭了自动发简历", "other", context)
            path = self._resume_path()
            if not path.exists():
                return self._escalate(
                    conv, record, f"附件简历不存在：{path.name}（请重新 --init 或在面板上传）", "other", context
                )
            record["intent"] = INTENT_ASK_RESUME
            if self.dry_run:
                record["action"] = "dry_run"
                record["reply"] = f"[演习] 拟发送附件简历：{path.name}"
                logger.info(f"[dry_run] 不发送简历：{conv.get('company_name')} | {path.name}")
                return record
            try:
                self.adapter.send_resume(conv, path)
            except Exception as exc:  # noqa: BLE001 - ChatError / 结构变化一律转人工
                if type(exc).__name__ == "CaptchaDetectedError":
                    raise  # 验证码交给上层冻结，不降级为普通失败
                return self._escalate(conv, record, f"发送简历失败：{exc}", "other", context)
            record["action"] = "resume_sent"
            record["reply"] = f"[已发送附件简历] {path.name}"
            self._after_send(record)
            return record

        # 3) 常规问答（防幻觉校验不通过 → 降级人工）
        if result.violations:
            return self._escalate(
                conv,
                record,
                "回复未通过防幻觉校验：" + "；".join(result.violations),
                "other",
                context,
            )

        record["intent"] = INTENT_ROUTINE_QA
        record["reply"] = result.answer
        record["reason"] = result.reason
        if result.sanitized:
            note = f"已删除含联系方式的句子 {len(result.sanitized)} 句"
            record["reason"] = f"{result.reason}；{note}" if result.reason else note
        if self.dry_run:
            record["action"] = "dry_run"
            logger.info(f"[dry_run] 不发送回复：{conv.get('company_name')} | {result.answer}")
            return record
        try:
            self.adapter.send_message(conv, result.answer)
        except Exception as exc:  # noqa: BLE001
            if type(exc).__name__ == "CaptchaDetectedError":
                raise
            return self._escalate(conv, record, f"发送回复失败：{exc}", "other", context)
        record["action"] = "auto_replied"
        self._after_send(record)
        return record

    def _after_send(self, record: dict[str, Any]) -> None:
        """真实发送成功后更新岗位状态与今日计数。"""
        self.db.bump("replied_count")
        job_id = record.get("job_id")
        if job_id:
            self.db.update_job(job_id, status="replied")

    # ------------------------------------------------------------------
    # 主流程
    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    # 自动跟进（投递后长期无回复的 HR，同岗位仅一次）
    # ------------------------------------------------------------------
    @staticmethod
    def _norm_company(name: Any) -> str:
        return re.sub(r"\s+", "", str(name or "")).lower()

    def _match_conversation(
        self, job: dict[str, Any], conversations: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        """按 job_id 或公司名把岗位匹配到聊天会话。"""
        job_id = str(job.get("job_id") or "")
        if job_id:
            for conv in conversations:
                if str(conv.get("job_id") or "") == job_id:
                    return conv
        company = self._norm_company(job.get("company_name"))
        if not company:
            return None
        for conv in conversations:
            if self._norm_company(conv.get("company_name")) == company:
                return conv
        for conv in conversations:
            other = self._norm_company(conv.get("company_name"))
            if other and (company in other or other in company):
                return conv
        return None

    def run_followups(self, limit: int | None = None) -> list[dict[str, Any]]:
        """给投递后 N 天仍无回复的岗位发一条跟进（dry_run 下只记录不发送）。"""
        cfg = self.settings.get("followup", {}) or {}
        if not cfg.get("enabled", True):
            logger.info("自动跟进已关闭（followup.enabled=false）")
            return []
        after_days = int(cfg.get("after_days", 2))
        max_days = int(cfg.get("max_days", 7))
        cfg_limit = int(cfg.get("limit", 5) or 5)
        limit = int(min(limit, cfg_limit)) if limit else cfg_limit
        template = str(cfg.get("message") or "").strip()
        if not template:
            logger.warning("followup.message 为空，跳过自动跟进")
            return []

        candidates = self.db.list_followup_candidates(after_days, max_days, limit)
        if not candidates:
            logger.info(f"没有需要跟进的岗位（投递后 {after_days} 天无回复且未跟进）")
            return []

        self.adapter.open_chat()
        conversations = self.adapter.list_conversations(only_unread=False, limit=100)
        records: list[dict[str, Any]] = []
        for job in candidates:
            conv = self._match_conversation(job, conversations)
            if not conv:
                logger.info(
                    f"未找到岗位对应会话，跳过跟进：{job.get('company_name') or '-'} | {job.get('job_title') or '-'}"
                )
                continue

            message = (
                template.replace("{job_title}", str(job.get("job_title") or "该"))
                .replace("{company_name}", str(job.get("company_name") or ""))
                .strip()
            )
            message, _removed = sanitize_outbound(message, self.cfg.get("outbound_contact_words"))
            violations = verify_answer(message, self.profile, self.cfg, self.resume_text)
            if violations:
                logger.warning(
                    f"跟进话术未通过校验，跳过 {job.get('company_name') or '-'}：{violations}"
                )
                continue

            record: dict[str, Any] = {
                "conversation_id": conv.get("conversation_id"),
                "job_id": job.get("job_id"),
                "company_name": job.get("company_name"),
                "hr_name": conv.get("hr_name"),
                "job_title": job.get("job_title"),
                "direction": "outbound",
                "content": message,
                "intent": "followup",
                "action": "followup_dry_run" if self.dry_run else "followup_sent",
                "needs_human": False,
                "reason": f"投递后 {after_days} 天无回复，自动跟进（同岗位仅一次）",
            }
            if self.dry_run:
                logger.info(f"[dry_run] 不发送跟进：{job.get('company_name') or '-'} | {message}")
                records.append(record)
                continue

            try:
                self.adapter.send_message(conv, message)
            except Exception as exc:  # noqa: BLE001
                if type(exc).__name__ == "CaptchaDetectedError":
                    raise
                logger.warning(f"跟进发送失败 {job.get('company_name') or '-'}: {exc}")
                record["action"] = "followup_failed"
                record["reason"] = f"发送失败：{exc}"
                records.append(record)
                continue

            self.db.mark_followed_up(job.get("job_id"))
            record["msg_key"] = message_key(
                str(conv.get("conversation_id") or ""), "outbound", message
            )
            self.db.save_message(record)
            logger.success(f"已跟进：{job.get('company_name') or '-'} | {job.get('job_title') or '-'}")
            records.append(record)
            try:
                self.adapter.driver.pause(2.0, 4.5)
            except Exception:  # noqa: BLE001
                pass

        logger.info(f"自动跟进完成：候选 {len(candidates)} 个 | 已处理 {len(records)} 条")
        return records

    def run_once(self, max_conversations: int | None = None) -> list[dict[str, Any]]:
        """处理一轮未读消息，返回处理记录列表。"""
        limit = int(max_conversations or self.cfg.get("max_conversations", 10))
        max_inbound = int(self.cfg.get("max_inbound_per_conv", 3))
        dedupe_minutes = int(self.cfg.get("dedupe_minutes", 30))

        self.adapter.open_chat()
        conversations = self.adapter.list_conversations(only_unread=True, limit=limit)
        if not conversations:
            logger.info("没有未读会话")
            return []

        records: list[dict[str, Any]] = []
        for conv in conversations:
            try:
                messages = self.adapter.read_conversation(conv)
            except Exception as exc:  # noqa: BLE001 - 读不到会话就跳过，不影响其他会话
                if type(exc).__name__ == "CaptchaDetectedError":
                    raise
                logger.warning(f"读取会话失败 {conv.get('conversation_id')}: {exc}")
                continue

            inbound = [
                m
                for m in messages
                if m.get("direction") == "inbound"
                and not is_system_message(m.get("content", ""), self.system_markers)
            ]
            for msg in inbound[-max_inbound:]:
                key = message_key(
                    str(conv.get("conversation_id") or ""), "inbound", str(msg.get("content", ""))
                )
                if self.db.message_seen(key, within_minutes=dedupe_minutes):
                    logger.debug(f"消息已处理过，跳过：{msg.get('content', '')[:30]}")
                    continue

                record = self._handle(conv, msg, messages)
                record["msg_key"] = key
                self.db.save_message(record)
                records.append(record)

            self.adapter.driver.pause(2.0, 4.5)

        logger.info(
            f"收件箱处理完成：{len(records)} 条新消息 | "
            f"自动处理 {sum(1 for r in records if not r['needs_human'])} 条 | "
            f"待人工接管 {sum(1 for r in records if r['needs_human'])} 条"
        )
        return records
