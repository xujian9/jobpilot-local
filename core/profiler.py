"""Profiler Agent：简历 PDF -> 结构化画像 + 搜索词。

流程：PyMuPDF 提取文本 -> LLM 输出 JSON -> pydantic 校验/兜底 -> 落库 user_profile
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

try:  # PyMuPDF 1.24+ 推荐 import pymupdf，fitz 仍兼容但会告警
    import pymupdf as fitz
except ImportError:  # pragma: no cover
    import fitz  # type: ignore[no-redef]
from loguru import logger
from pydantic import BaseModel, Field, field_validator

from core.llm import LLMClient
from storage.db import Database

DEFAULT_BLACKLIST = ["外包", "驻场", "劳务派遣", "人力外包"]
MAX_RESUME_CHARS = 12000  # 防止超长简历撑爆上下文

SYSTEM_PROMPT = """你是一名资深求职顾问与简历解析专家。
你的任务是把候选人的简历原文解析成结构化画像，供后续「岗位匹配打分」和「自动回复 HR」使用。

铁律：
1. 只能使用简历里真实出现的信息，禁止编造任何数字、项目、技术栈或成果。
2. facts 是后续自动回复 HR 的唯一事实来源，缺失的字段直接不写，禁止猜测。
3. 输出必须是单个 JSON 对象，字段名与下方 schema 完全一致。"""

USER_PROMPT_TEMPLATE = """目标职业：{target_role}

简历原文：
---
{resume_text}
---

请输出如下 JSON：
{{
  "skills": ["核心技术栈，8~15 个，按熟练度排序"],
  "projects": [
    {{
      "title": "项目名称",
      "pain_point": "项目要解决的痛点（一句话）",
      "outcome": "量化成果，必须来自简历原文，简历没写量化就写实际交付内容"
    }}
  ],
  "experience_years": 0,
  "facts": {{
    "学历": "如 本科/硕士/大专 + 学校（简历有才写）",
    "专业": "",
    "所在城市": "",
    "到岗时间": "",
    "期望薪资": "",
    "工作年限": "",
    "联系方式": ""
  }},
  "search_keywords": ["3~5 个招聘平台精准搜索词，贴合目标职业"],
  "blacklist_keywords": ["外包", "驻场", "劳务派遣", "人力外包"]
}}

补充要求：
- projects 保留 2~4 个最有代表性的项目。
- experience_years 为数字（工作年限 + 实习年限折算），无法判断填 0。
- search_keywords 要具体到岗位名（如「Python后端」「数据分析师」），不要写「开发」这种泛词。
- blacklist_keywords 固定为 ["外包", "驻场", "劳务派遣", "人力外包"]。
"""


class Project(BaseModel):
    title: str = ""
    pain_point: str = ""
    outcome: str = ""


class Profile(BaseModel):
    skills: list[str] = Field(default_factory=list)
    projects: list[Project] = Field(default_factory=list)
    experience_years: float = 0
    facts: dict[str, str] = Field(default_factory=dict)
    search_keywords: list[str] = Field(default_factory=list)
    blacklist_keywords: list[str] = Field(default_factory=lambda: list(DEFAULT_BLACKLIST))

    @field_validator("search_keywords")
    @classmethod
    def _clean_keywords(cls, v: list[str]) -> list[str]:
        seen, out = set(), []
        for item in v:
            kw = str(item).strip()
            if kw and kw not in seen:
                seen.add(kw)
                out.append(kw)
        return out[:5]

    @field_validator("blacklist_keywords")
    @classmethod
    def _merge_blacklist(cls, v: list[str]) -> list[str]:
        merged = list(DEFAULT_BLACKLIST)
        for item in v:
            kw = str(item).strip()
            if kw and kw not in merged:
                merged.append(kw)
        return merged

    @field_validator("facts")
    @classmethod
    def _drop_empty_facts(cls, v: dict[str, Any]) -> dict[str, str]:
        # 事实库宁可少，不可错：空值一律丢弃
        return {str(k): str(val).strip() for k, val in v.items() if str(val).strip()}


def extract_pdf_text(pdf_path: str | Path) -> str:
    path = Path(pdf_path)
    if not path.exists():
        raise FileNotFoundError(f"简历文件不存在: {path}")
    if path.suffix.lower() != ".pdf":
        raise ValueError(f"仅支持 PDF 简历，当前文件: {path.name}")

    chunks: list[str] = []
    with fitz.open(path) as doc:
        for page in doc:
            chunks.append(page.get_text("text"))
    text = "\n".join(chunks).strip()
    if len(text) < 30:
        raise ValueError(
            "PDF 提取到的文本过少，可能是纯图片简历。请先导出为文字版 PDF 再试。"
        )
    logger.info(f"简历文本提取完成：{len(text)} 字符 / {len(chunks)} 页")
    return text


def build_profile(resume_text: str, target_role: str, llm: LLMClient) -> Profile:
    user_prompt = USER_PROMPT_TEMPLATE.format(
        target_role=target_role, resume_text=resume_text[:MAX_RESUME_CHARS]
    )
    raw: dict[str, Any] = llm.chat_json(SYSTEM_PROMPT, user_prompt)
    profile = Profile.model_validate(raw)

    if not profile.search_keywords:
        # 兜底：模型没给关键词时用目标职业本身
        profile.search_keywords = [target_role]
        logger.warning("模型未返回 search_keywords，已用目标职业兜底")
    return profile


def run_init(resume_path: str, target_role: str, db: Database, llm: LLMClient) -> Profile:
    """--init 的完整流程：解析 -> 生成画像 -> 落库。"""
    resume_text = extract_pdf_text(resume_path)
    profile = build_profile(resume_text, target_role, llm)

    db.save_profile(
        target_role=target_role,
        raw_resume=resume_text,
        profile=profile.model_dump(),
        search_keywords=profile.search_keywords,
    )
    logger.success(
        f"画像已落库：{len(profile.skills)} 项技能 / {len(profile.projects)} 个项目 / "
        f"搜索词 {profile.search_keywords}"
    )
    return profile
