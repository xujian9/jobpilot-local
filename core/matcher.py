"""Matcher & Writer Agent：硬过滤（零 Token）→ LLM 打分 → 去 AI 味打招呼语。

三条底线：
1. 硬过滤在调 LLM 之前完成，黑名单/HR 不活跃/同公司冷却一律零成本淘汰。
2. 话术只能引用画像里的真实项目与数字，质检不通过就重写，重写仍不过直接淘汰。
3. 本模块只产出结论与话术并落库，绝不点击发送（真实投递在 Phase 3）。
"""

from __future__ import annotations

import json
import random
import re
from typing import Any

from loguru import logger
from pydantic import BaseModel, Field, field_validator, model_validator

from core.llm import LLMClient

DEFAULT_BANNED_WORDS = [
    "贵司", "贵公司", "深感荣幸", "荣幸之至", "诚挚", "期待与您",
    "综上所述", "赋能", "抓手", "闭环", "打法", "个人能力", "冒昧打扰", "在此", "我非常",
]

MAX_JD_CHARS = 4000

SYSTEM_PROMPT = """你是一名资深求职顾问，同时负责「岗位匹配评估」和「打招呼语撰写」。
你会拿到候选人画像（唯一事实来源）和一条岗位 JD。

铁律：
1. 只能使用候选人画像里真实存在的技能、项目、数字，禁止编造任何经历或数据。
2. 打招呼语要像真人随手发的消息：口语化、具体、不卑不亢，不写空话套话。
3. 严禁使用这些模板腔词汇：{banned}
4. 打招呼语 {min_len}~{max_len} 字（含标点），字数上限是硬约束：宁可贴近下限，绝不能超过 {max_len} 字；单段不换行，不用 Markdown 和表情符号。
5. 必须引用画像里至少一个具体项目或技术栈，并呼应 JD 里的具体要求或痛点。
6. 本次话术风格要求：{variant_instruction}
7. 只输出一个 JSON 对象，不要任何解释。"""

USER_PROMPT_TEMPLATE = """候选人画像（唯一事实来源）：
{profile_json}

岗位信息：
- 公司：{company}
- 岗位：{title}
- 薪资：{salary}
- HR 活跃状态：{hr_active}
- JD 原文：
---
{jd_text}
---

请输出 JSON：
{{
  "score": 0,
  "pass": false,
  "reason": "一句话理由，不超过 40 字",
  "greeting": "打招呼语"
}}

评分参考：技术栈重合度 40%、项目场景与 JD 契合度 35%、年限/学历/城市等硬条件 25%。
pass 判定：值得投递才 true；方向明显不符、要求年限远超、薪资与画像底线冲突则 false。
pass 为 false 时 greeting 填空字符串。"""

REWRITE_FEEDBACK = """

上一次生成的打招呼语不合格，问题如下：
{violations}

请重写，严格满足：{min_len}~{max_len} 字（含标点；超标时优先删掉形容词、客套和重复信息，只保留「一个具体项目/技术栈 + 呼应 JD 的一句话」，宁短勿长）、
单段不换行、不用禁用词、必须出现画像里的具体项目名或技术栈。只输出 JSON。"""


class MatchResult(BaseModel):
    score: int = 0
    passed: bool = False
    reason: str = ""
    greeting: str = ""
    greeting_ok: bool = True
    violations: list[str] = Field(default_factory=list)
    variant: str = ""

    @model_validator(mode="before")
    @classmethod
    def _map_pass_key(cls, data: Any) -> Any:
        # LLM 按 SPEC 输出的是 "pass"（Python 关键字），这里映射到字段 passed
        if isinstance(data, dict) and "pass" in data and "passed" not in data:
            data = {**data, "passed": data["pass"]}
        return data

    @field_validator("score", mode="before")
    @classmethod
    def _coerce_score(cls, v: Any) -> int:
        try:
            return max(0, min(100, int(float(v))))
        except (TypeError, ValueError):
            return 0

    @field_validator("greeting", "reason", mode="before")
    @classmethod
    def _strip_text(cls, v: Any) -> str:
        return str(v or "").strip()


# ----------------------------------------------------------------------
# 硬过滤（零 Token）
# ----------------------------------------------------------------------
# 否定前缀：关键词前面紧跟这些词时视为「被否定」，不判命中（如「非外包」「不驻场」「无需驻场」）
NEGATION_WORDS = (
    "并非", "不是", "不接受", "不涉及", "不包含", "不包括", "不做", "不搞",
    "不含", "无需", "无须", "没有", "拒绝", "避免", "非", "不", "无", "免", "没",
)
_SENTENCE_BREAKS = re.compile(r"[，,。；;！!？?\n]")


def _negated(text_before: str) -> bool:
    """判断关键词前面的文本是否构成否定（只看同一句内、紧邻的否定前缀）。"""
    # 标点隔开则否定不作用于本词（如「不加班，外包勿扰」里的外包仍然命中）
    stripped = text_before.rstrip(" \t　:：/、-")
    if not stripped or _SENTENCE_BREAKS.search(stripped[-1:]):
        return False
    seg = _SENTENCE_BREAKS.split(stripped)[-1][-8:]
    for neg in NEGATION_WORDS:
        idx = seg.rfind(neg)
        if idx < 0:
            continue
        # 否定词紧邻关键词（或只隔 1~2 个字，如「非人力外包」「不接受人力外包」）
        gap = seg[idx + len(neg):]
        if len(gap) <= 2 and "的" not in gap:
            return True
    return False


def keyword_hit(text: str, keyword: str) -> bool:
    """关键词是否命中：跳过被否定的出现，ASCII 关键词要求词边界。"""
    if not text or not keyword:
        return False
    text_l = str(text).lower()
    kw_l = str(keyword).lower()
    ascii_kw = bool(re.fullmatch(r"[a-z0-9+#._-]+", kw_l))
    start = 0
    while True:
        idx = text_l.find(kw_l, start)
        if idx < 0:
            return False
        end = idx + len(kw_l)
        if ascii_kw:
            before = text_l[idx - 1] if idx > 0 else ""
            after = text_l[end] if end < len(text_l) else ""
            if (before and re.match(r"[a-z0-9]", before)) or (after and re.match(r"[a-z0-9]", after)):
                start = idx + 1
                continue
        if _negated(text_l[:idx]):
            start = end
            continue
        return True


def hard_filter(job: dict[str, Any], scan_cfg: dict[str, Any]) -> str | None:
    """命中黑名单或 HR 长期不活跃则返回淘汰原因，否则返回 None。

    黑名单支持否定词（「非外包」「不驻场」不误杀）与 ASCII 词边界（避免短词误伤）。
    """
    blacklist = scan_cfg.get("blacklist_keywords", [])
    inactive = scan_cfg.get("inactive_hr_markers", [])

    company = job.get("company_name") or ""
    jd_text = job.get("jd_text") or ""
    hr_active = job.get("hr_active_status") or ""

    for kw in blacklist:
        if keyword_hit(company, kw):
            return f"公司名命中黑名单「{kw}」"
    for kw in blacklist:
        if keyword_hit(jd_text, kw):
            return f"JD 命中黑名单「{kw}」"
    for marker in inactive:
        if marker and marker in hr_active:
            return f"HR 长期不活跃（{hr_active}）"
    return None


# ----------------------------------------------------------------------
# 话术质检
# ----------------------------------------------------------------------
def _resume_terms(profile: dict[str, Any]) -> set[str]:
    """从画像里抽出可用于「是否引用了简历」的关键词。"""
    terms: set[str] = set()
    for skill in profile.get("skills", []):
        s = str(skill).strip()
        if len(s) >= 2:
            terms.add(s.lower())
    for project in profile.get("projects", []):
        for field in ("title", "pain_point", "outcome"):
            text = str(project.get(field, "")).strip()
            if field == "title" and len(text) >= 2:
                terms.add(text.lower())
            for token in re.findall(r"[A-Za-z][A-Za-z0-9+#.\-]{2,}", text):
                terms.add(token.lower())
    return terms


def greeting_length(text: str) -> int:
    """字数统计：忽略空白字符，含标点。"""
    return len(re.sub(r"\s+", "", text))


def check_greeting(
    text: str, profile: dict[str, Any], match_cfg: dict[str, Any]
) -> list[str]:
    """返回违规项列表，空列表表示合格。"""
    violations: list[str] = []
    text = (text or "").strip()
    if not text:
        return ["话术为空"]

    low, high = match_cfg.get("greeting_length", [60, 90])
    length = greeting_length(text)
    if length < int(low):
        violations.append(f"字数过少（{length} 字，要求 {low}~{high}）")
    elif length > int(high):
        violations.append(f"字数过多（{length} 字，要求 {low}~{high}）")

    banned = match_cfg.get("banned_words") or DEFAULT_BANNED_WORDS
    hit = [w for w in banned if w and w in text]
    if hit:
        violations.append(f"出现模板腔禁用词：{'、'.join(hit)}")

    if "\n" in text or "\r" in text:
        violations.append("包含换行")
    if re.search(r"(\*\*|##|```|^\s*[-*]\s)", text, re.M):
        violations.append("包含 Markdown 符号")

    terms = _resume_terms(profile)
    if terms and not any(term in text.lower() for term in terms):
        violations.append("未引用简历中的具体项目或技术栈")

    return violations


# ----------------------------------------------------------------------
# LLM 打分 + 话术
# ----------------------------------------------------------------------
def _build_user_prompt(
    profile: dict[str, Any], job: dict[str, Any], match_cfg: dict[str, Any]
) -> str:
    low, high = match_cfg.get("greeting_length", [60, 90])
    return USER_PROMPT_TEMPLATE.format(
        profile_json=json.dumps(profile, ensure_ascii=False, indent=2),
        company=job.get("company_name") or "未知",
        title=job.get("job_title") or "未知",
        salary=job.get("salary_range") or "未知",
        hr_active=job.get("hr_active_status") or "未知",
        jd_text=(job.get("jd_text") or "（未抓到 JD 文本）")[:MAX_JD_CHARS],
        min_len=low,
        max_len=high,
    )


def pick_variant(match_cfg: dict[str, Any]) -> dict[str, str]:
    """随机挑一个话术变体（A/B 测试）；未配置时返回 default。"""
    variants = [
        v for v in (match_cfg.get("greeting_variants") or []) if isinstance(v, dict) and v.get("name")
    ]
    if not variants:
        return {"name": "default", "instruction": "无额外要求，按铁律自然表达。"}
    chosen = random.choice(variants)
    return {
        "name": str(chosen.get("name") or "default"),
        "instruction": str(chosen.get("instruction") or "无额外要求，按铁律自然表达。"),
    }


def _system_prompt(match_cfg: dict[str, Any], variant_instruction: str = "") -> str:
    low, high = match_cfg.get("greeting_length", [60, 90])
    banned = match_cfg.get("banned_words") or DEFAULT_BANNED_WORDS
    return SYSTEM_PROMPT.format(
        banned="、".join(banned),
        min_len=low,
        max_len=high,
        variant_instruction=variant_instruction or "无额外要求，按铁律自然表达。",
    )


def score_job(
    profile: dict[str, Any],
    job: dict[str, Any],
    llm: LLMClient,
    match_cfg: dict[str, Any],
    variant: dict[str, str] | None = None,
) -> MatchResult:
    """调用 LLM 完成打分与话术；话术质检不过则带着问题反馈重写。"""
    variant = variant or pick_variant(match_cfg)
    system = _system_prompt(match_cfg, variant.get("instruction", ""))
    user_prompt = _build_user_prompt(profile, job, match_cfg)
    result = MatchResult.model_validate(llm.chat_json(system, user_prompt))
    result.variant = variant.get("name", "default")

    retries = int(match_cfg.get("greeting_retries", 2))
    attempt = 0
    while result.passed:
        result.violations = check_greeting(result.greeting, profile, match_cfg)
        if not result.violations:
            break
        if attempt >= retries:
            break
        attempt += 1
        logger.warning(f"话术质检不通过（第 {attempt}/{retries} 次重写）：{result.violations}")
        feedback = REWRITE_FEEDBACK.format(
            violations="\n".join(f"- {v}" for v in result.violations),
            min_len=match_cfg.get("greeting_length", [60, 90])[0],
            max_len=match_cfg.get("greeting_length", [60, 90])[1],
        )
        result = MatchResult.model_validate(llm.chat_json(system, user_prompt + feedback))
        result.variant = variant.get("name", "default")

    result.greeting_ok = result.passed and not result.violations
    return result


def final_pass(result: MatchResult, match_cfg: dict[str, Any]) -> bool:
    """LLM 说 pass 还不够，分数也要过线。"""
    return result.passed and result.score >= int(match_cfg.get("pass_score", 70))


# ----------------------------------------------------------------------
# 单条岗位的完整处理
# ----------------------------------------------------------------------
def process_job(
    job: dict[str, Any],
    profile: dict[str, Any],
    llm: LLMClient,
    settings: dict[str, Any],
    db,
    dry_run: bool = True,
) -> dict[str, Any]:
    """硬过滤 → 打分 → 话术质检 → 落库。返回用于终端展示的记录。

    dry_run=True ：通过的岗位落 status=dry_run（只生成话术，不发送）。
    dry_run=False：通过的岗位返回 decision=approved，状态保持 scanned，由状态机投递后再写 applied。
    """
    scan_cfg = settings.get("scan", {})
    match_cfg = settings.get("match", {})
    job_id = job["job_id"]

    record = {
        "job_id": job_id,
        "company_name": job.get("company_name"),
        "job_title": job.get("job_title"),
        "salary_range": job.get("salary_range"),
        "hr_active_status": job.get("hr_active_status"),
        "decision": "skipped",
        "stage": "hard_filter",
        "reason": "",
        "score": None,
        "greeting": "",
        "greeting_len": 0,
        "variant": "",
    }

    # 1) 零 Token 硬过滤
    reason = hard_filter(job, scan_cfg)
    if reason is None:
        cooldown = int(match_cfg.get("same_company_cooldown_days", 30) or 0)
        if cooldown and db.company_contacted_within(job.get("company_name") or "", cooldown):
            reason = f"同公司 {cooldown} 天内已处理过"
    if reason:
        record["reason"] = reason
        db.update_job(job_id, status="skipped", match_reason=reason)
        return record

    # 2) LLM 打分 + 话术
    result = score_job(profile, job, llm, match_cfg)
    record["stage"] = "llm_score"
    record["score"] = result.score
    record["reason"] = result.reason

    if not final_pass(result, match_cfg):
        record["reason"] = result.reason or f"匹配分 {result.score} 未过线"
        db.update_job(
            job_id,
            status="skipped",
            match_score=result.score,
            match_reason=record["reason"],
        )
        return record

    if not result.greeting_ok:
        record["stage"] = "greeting_qc"
        record["reason"] = "话术质检未通过：" + "；".join(result.violations)
        db.update_job(
            job_id,
            status="skipped",
            match_score=result.score,
            match_reason=record["reason"],
        )
        return record

    # 3) 落库（演习直接定稿；真实模式等投递节点回写 applied）
    record["stage"] = "passed"
    record["greeting"] = result.greeting
    record["greeting_len"] = greeting_length(result.greeting)
    record["variant"] = result.variant
    if dry_run:
        record["decision"] = "dry_run"
        db.update_job(
            job_id,
            status="dry_run",
            match_score=result.score,
            match_reason=result.reason,
            greeting_sent=result.greeting,
            greeting_variant=result.variant,
        )
    else:
        record["decision"] = "approved"
        db.update_job(
            job_id,
            match_score=result.score,
            match_reason=result.reason,
            greeting_sent=result.greeting,
            greeting_variant=result.variant,
        )
    return record
