"""SQLite 存储层：建表 + 轻量 DAO。

主表三张：user_profile / applied_jobs / daily_stats。
Phase 4 追加 hr_messages（HR 会话消息，供 Concierge 去重与 Web 面板展示待人工接管）。
不做 ORM 抽象，直接用 sqlite3 + dict，够用且好读。
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS user_profile (
    id              INTEGER PRIMARY KEY CHECK (id = 1),
    target_role     TEXT NOT NULL,
    raw_resume      TEXT,
    profile_json    TEXT,
    search_keywords TEXT,
    updated_at      DATETIME
);

CREATE TABLE IF NOT EXISTS applied_jobs (
    job_id           TEXT PRIMARY KEY,
    detail_url       TEXT,
    company_name     TEXT,
    job_title        TEXT,
    salary_range     TEXT,
    hr_active_status TEXT,
    jd_text          TEXT,
    match_score      INTEGER,
    match_reason     TEXT,
    greeting_sent    TEXT,
    status           TEXT NOT NULL DEFAULT 'scanned',
    created_at       DATETIME
);

CREATE INDEX IF NOT EXISTS idx_jobs_status  ON applied_jobs(status);
CREATE INDEX IF NOT EXISTS idx_jobs_company ON applied_jobs(company_name);
CREATE INDEX IF NOT EXISTS idx_jobs_created ON applied_jobs(created_at);

CREATE TABLE IF NOT EXISTS daily_stats (
    date          TEXT PRIMARY KEY,
    scanned_count INTEGER NOT NULL DEFAULT 0,
    applied_count INTEGER NOT NULL DEFAULT 0,
    replied_count INTEGER NOT NULL DEFAULT 0,
    state         TEXT NOT NULL DEFAULT 'idle',
    round_count   INTEGER NOT NULL DEFAULT 0,  -- 今日已启动的真实投递轮次
    last_round_at DATETIME,                    -- 最近一轮启动时间（轮间冷却用）
    captcha_hit_at DATETIME                    -- 今日命中验证码时间（命中即当日冻结）
);

-- Phase 4：HR 会话消息（Concierge 落库 + Web 面板展示待人工接管）
CREATE TABLE IF NOT EXISTS hr_messages (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    msg_key         TEXT NOT NULL,           -- 去重指纹（会话+方向+内容）
    conversation_id TEXT NOT NULL,
    job_id          TEXT,
    company_name    TEXT,
    hr_name         TEXT,
    job_title       TEXT,
    direction       TEXT NOT NULL,           -- inbound(HR) / outbound(我方)
    content         TEXT NOT NULL,
    intent          TEXT,                    -- ask_resume / routine_qa / escalate
    escalate_type   TEXT,                    -- interview / salary / tech_deep / other
    reply           TEXT,                    -- 生成的回复（或 dry_run 下拟回复）
    action          TEXT,                    -- resume_sent / auto_replied / escalated / dry_run / skipped
    needs_human     INTEGER NOT NULL DEFAULT 0,
    handled         INTEGER NOT NULL DEFAULT 0,
    created_at      DATETIME
);

CREATE INDEX IF NOT EXISTS idx_msg_conv    ON hr_messages(conversation_id, id);
CREATE INDEX IF NOT EXISTS idx_msg_pending ON hr_messages(needs_human, handled);
CREATE INDEX IF NOT EXISTS idx_msg_key     ON hr_messages(msg_key, created_at);

-- 投递失败诊断：每次失败记一条，定位卡在哪一步（stage/code/detail）
CREATE TABLE IF NOT EXISTS apply_failures (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id       TEXT,
    company_name TEXT,
    stage        TEXT,
    code         TEXT,
    message      TEXT,
    detail       TEXT,
    screenshot   TEXT,               -- 失败现场截图文件名（logs/screenshots 下），无则为空
    created_at   DATETIME
);

CREATE INDEX IF NOT EXISTS idx_fail_job ON apply_failures(job_id, id);

-- 人工闸门审计：审批放行/跳过、首次投递验收确认/回滚都留痕
CREATE TABLE IF NOT EXISTS audit_log (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    action       TEXT NOT NULL,      -- approve / skip / confirm / reject
    job_id       TEXT,
    company_name TEXT,
    job_title    TEXT,
    greeting     TEXT,               -- 当时的话术快照
    actor        TEXT,               -- 操作来源：web / cli
    note         TEXT,
    created_at   DATETIME
);

CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_log(id);

-- 通用键值标记（例如 first_apply_reviewed：首次真实投递是否已通过人工验收）
CREATE TABLE IF NOT EXISTS app_flags (
    key        TEXT PRIMARY KEY,
    value      TEXT,
    updated_at DATETIME
);
"""

# 允许自增的计数字段，防止 SQL 注入式拼接
_COUNT_FIELDS = {"scanned_count", "applied_count", "replied_count"}


def today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class Database:
    """sqlite3 的薄封装，所有方法返回普通 dict / list。"""

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self.init_schema()

    # ------------------------------------------------------------------
    # 基础
    # ------------------------------------------------------------------
    def init_schema(self) -> None:
        self._conn.executescript(SCHEMA)
        # 轻量迁移：老库补 detail_url 列（真实投递需要详情页链接，不能只靠 job_id 拼）
        cols = {row[1] for row in self._conn.execute("PRAGMA table_info(applied_jobs)")}
        if "detail_url" not in cols:
            self._conn.execute("ALTER TABLE applied_jobs ADD COLUMN detail_url TEXT")
        # 轻量迁移：投递失败诊断字段（面板岗位列表直接可看卡在哪一步）
        for col, ddl in (
            ("fail_stage", "TEXT"),
            ("fail_code", "TEXT"),
            ("fail_detail", "TEXT"),
            ("fail_count", "INTEGER NOT NULL DEFAULT 0"),
            ("applied_at", "DATETIME"),
            ("followed_up_at", "DATETIME"),
            ("greeting_variant", "TEXT"),
            ("fail_screenshot", "TEXT"),
        ):
            if col not in cols:
                self._conn.execute(f"ALTER TABLE applied_jobs ADD COLUMN {col} {ddl}")
        # 轻量迁移：失败诊断截图字段
        fail_cols = {row[1] for row in self._conn.execute("PRAGMA table_info(apply_failures)")}
        if "screenshot" not in fail_cols:
            self._conn.execute("ALTER TABLE apply_failures ADD COLUMN screenshot TEXT")
        # 轻量迁移：频率护栏字段（每日轮次 / 轮间冷却 / 验证码当日冻结）
        daily_cols = {row[1] for row in self._conn.execute("PRAGMA table_info(daily_stats)")}
        for col, ddl in (
            ("round_count", "INTEGER NOT NULL DEFAULT 0"),
            ("last_round_at", "DATETIME"),
            ("captcha_hit_at", "DATETIME"),
        ):
            if col not in daily_cols:
                self._conn.execute(f"ALTER TABLE daily_stats ADD COLUMN {col} {ddl}")
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Cursor]:
        cur = self._conn.cursor()
        try:
            yield cur
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise
        finally:
            cur.close()

    @staticmethod
    def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
        return dict(row) if row is not None else None

    @staticmethod
    def _rows(rows: Iterable[sqlite3.Row]) -> list[dict[str, Any]]:
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # user_profile
    # ------------------------------------------------------------------
    def save_profile(
        self,
        target_role: str,
        raw_resume: str,
        profile: dict[str, Any],
        search_keywords: list[str],
    ) -> None:
        with self._tx() as cur:
            cur.execute(
                """
                INSERT INTO user_profile
                    (id, target_role, raw_resume, profile_json, search_keywords, updated_at)
                VALUES (1, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    target_role     = excluded.target_role,
                    raw_resume      = excluded.raw_resume,
                    profile_json    = excluded.profile_json,
                    search_keywords = excluded.search_keywords,
                    updated_at      = excluded.updated_at
                """,
                (
                    target_role,
                    raw_resume,
                    json.dumps(profile, ensure_ascii=False),
                    json.dumps(search_keywords, ensure_ascii=False),
                    now_str(),
                ),
            )

    def get_profile(self) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM user_profile WHERE id = 1").fetchone()
        if row is None:
            return None
        data = dict(row)
        data["profile"] = json.loads(data.get("profile_json") or "{}")
        data["keywords"] = json.loads(data.get("search_keywords") or "[]")
        return data

    # ------------------------------------------------------------------
    # applied_jobs
    # ------------------------------------------------------------------
    def job_exists(self, job_id: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM applied_jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
        return row is not None

    def save_job(self, job: dict[str, Any]) -> bool:
        """插入或更新一条岗位记录。返回是否为新记录。"""
        job_id = str(job["job_id"])
        is_new = not self.job_exists(job_id)
        payload = {
            "job_id": job_id,
            "detail_url": job.get("detail_url"),
            "company_name": job.get("company_name"),
            "job_title": job.get("job_title"),
            "salary_range": job.get("salary_range"),
            "hr_active_status": job.get("hr_active_status"),
            "jd_text": job.get("jd_text"),
            "match_score": job.get("match_score"),
            "match_reason": job.get("match_reason"),
            "greeting_sent": job.get("greeting_sent"),
            "status": job.get("status", "scanned"),
            "applied_at": job.get("applied_at")
            or (now_str() if job.get("status") == "applied" else None),
        }
        with self._tx() as cur:
            cur.execute(
                """
                INSERT INTO applied_jobs
                    (job_id, detail_url, company_name, job_title, salary_range, hr_active_status,
                     jd_text, match_score, match_reason, greeting_sent, status, applied_at, created_at)
                VALUES (:job_id, :detail_url, :company_name, :job_title, :salary_range, :hr_active_status,
                        :jd_text, :match_score, :match_reason, :greeting_sent, :status, :applied_at, :created_at)
                ON CONFLICT(job_id) DO UPDATE SET
                    detail_url       = COALESCE(excluded.detail_url, applied_jobs.detail_url),
                    company_name     = COALESCE(excluded.company_name, applied_jobs.company_name),
                    job_title        = COALESCE(excluded.job_title, applied_jobs.job_title),
                    salary_range     = COALESCE(excluded.salary_range, applied_jobs.salary_range),
                    hr_active_status = COALESCE(excluded.hr_active_status, applied_jobs.hr_active_status),
                    jd_text          = COALESCE(excluded.jd_text, applied_jobs.jd_text),
                    match_score      = COALESCE(excluded.match_score, applied_jobs.match_score),
                    match_reason     = COALESCE(excluded.match_reason, applied_jobs.match_reason),
                    greeting_sent    = COALESCE(excluded.greeting_sent, applied_jobs.greeting_sent),
                    applied_at       = COALESCE(applied_jobs.applied_at, excluded.applied_at),
                    status           = excluded.status
                """,
                {**payload, "created_at": now_str()},
            )
        return is_new

    def update_job(self, job_id: str, **fields: Any) -> None:
        if not fields:
            return
        allowed = {
            "detail_url", "company_name", "job_title", "salary_range", "hr_active_status",
            "jd_text", "match_score", "match_reason", "greeting_sent", "status",
            "fail_stage", "fail_code", "fail_detail", "fail_screenshot",
            "applied_at", "followed_up_at", "greeting_variant",
        }
        bad = set(fields) - allowed
        if bad:
            raise ValueError(f"不允许的字段: {bad}")
        # 投递成功时自动记录投递时间（自动跟进的计时起点）
        if fields.get("status") == "applied" and "applied_at" not in fields:
            fields["applied_at"] = now_str()
        assignments = ", ".join(f"{k} = ?" for k in fields)
        with self._tx() as cur:
            cur.execute(
                f"UPDATE applied_jobs SET {assignments} WHERE job_id = ?",
                [*fields.values(), job_id],
            )

    def list_jobs(self, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        if status:
            rows = self._conn.execute(
                "SELECT * FROM applied_jobs WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                (status, limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM applied_jobs ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return self._rows(rows)

    def count_jobs(self, status: str | None = None) -> int:
        if status:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM applied_jobs WHERE status = ?", (status,)
            ).fetchone()
        else:
            row = self._conn.execute("SELECT COUNT(*) AS n FROM applied_jobs").fetchone()
        return int(row["n"])

    def funnel_stats(self) -> dict[str, int]:
        """阶段漏斗：浏览 → 硬过滤淘汰 → 匹配淘汰 → 通过匹配 → 真实投递 → 回复 → 约面。"""

        def count(sql: str) -> int:
            return int(self._conn.execute(sql).fetchone()[0])

        return {
            "total": count("SELECT COUNT(*) FROM applied_jobs"),
            "hard_filtered": count(
                "SELECT COUNT(*) FROM applied_jobs WHERE status = 'skipped' AND match_score IS NULL"
            ),
            "llm_rejected": count(
                "SELECT COUNT(*) FROM applied_jobs WHERE status = 'skipped' AND match_score IS NOT NULL"
            ),
            "matched": count(
                "SELECT COUNT(*) FROM applied_jobs WHERE status IN "
                "('dry_run', 'applied', 'apply_failed', 'replied', 'interview', 'rejected')"
            ),
            "applied": count(
                "SELECT COUNT(*) FROM applied_jobs WHERE status IN "
                "('applied', 'replied', 'interview', 'rejected')"
            ),
            "replied": count(
                "SELECT COUNT(*) FROM applied_jobs WHERE status IN ('replied', 'interview')"
            ),
            "interview": count("SELECT COUNT(*) FROM applied_jobs WHERE status = 'interview'"),
            "rejected": count("SELECT COUNT(*) FROM applied_jobs WHERE status = 'rejected'"),
        }

    def greeting_stats(self) -> list[dict[str, Any]]:
        """话术 A/B 归因：按变体统计真实投递数、回复数、约面数、拒绝数与回复率。"""
        rows = self._conn.execute(
            """
            SELECT COALESCE(NULLIF(greeting_variant, ''), 'default') AS variant,
                   SUM(CASE WHEN status IN ('applied','replied','interview','rejected') THEN 1 ELSE 0 END) AS applied,
                   SUM(CASE WHEN status IN ('replied','interview') THEN 1 ELSE 0 END) AS replied,
                   SUM(CASE WHEN status = 'interview' THEN 1 ELSE 0 END) AS interview,
                   SUM(CASE WHEN status = 'rejected' THEN 1 ELSE 0 END) AS rejected
            FROM applied_jobs
            GROUP BY variant
            ORDER BY applied DESC, variant
            """
        ).fetchall()
        stats: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            applied = int(item.get("applied") or 0)
            replied = int(item.get("replied") or 0)
            item["applied"] = applied
            item["replied"] = replied
            item["interview"] = int(item.get("interview") or 0)
            item["rejected"] = int(item.get("rejected") or 0)
            item["reply_rate"] = round(replied / applied * 100, 1) if applied else 0.0
            stats.append(item)
        return stats

    # ------------------------------------------------------------------
    # 自动跟进
    # ------------------------------------------------------------------
    def list_followup_candidates(
        self, after_days: int = 2, max_days: int = 7, limit: int = 20
    ) -> list[dict[str, Any]]:
        """投递后 N 天仍无 HR 回复、且未跟进过的岗位（status=applied 且无 inbound 消息）。"""
        now = datetime.now()
        cutoff = (now - timedelta(days=after_days)).strftime("%Y-%m-%d %H:%M:%S")
        floor = (
            (now - timedelta(days=max_days)).strftime("%Y-%m-%d %H:%M:%S")
            if max_days and max_days > 0
            else None
        )
        sql = (
            "SELECT * FROM applied_jobs WHERE status = 'applied' AND followed_up_at IS NULL "
            "AND COALESCE(applied_at, created_at) <= ?"
        )
        params: list[Any] = [cutoff]
        if floor:
            sql += " AND COALESCE(applied_at, created_at) >= ?"
            params.append(floor)
        sql += " ORDER BY COALESCE(applied_at, created_at) ASC LIMIT ?"
        params.append(limit)
        rows = self._rows(self._conn.execute(sql, params).fetchall())
        return [row for row in rows if not self._followup_blocked(row)]

    def _followup_blocked(self, job: dict[str, Any]) -> bool:
        """HR 已有来消息（含待接管）时不自动跟进，避免打扰。"""
        row = self._conn.execute(
            "SELECT 1 FROM hr_messages WHERE direction = 'inbound' "
            "AND (job_id = ? OR (company_name = ? AND company_name <> '')) LIMIT 1",
            (job.get("job_id") or "", job.get("company_name") or ""),
        ).fetchone()
        return row is not None

    def mark_followed_up(self, job_id: str) -> None:
        with self._tx() as cur:
            cur.execute(
                "UPDATE applied_jobs SET followed_up_at = ? WHERE job_id = ?",
                (now_str(), job_id),
            )

    def company_contacted_within(self, company_name: str, days: int = 30) -> bool:
        """同公司 N 天内是否已投过（防重复打扰）。"""
        if not company_name:
            return False
        since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        row = self._conn.execute(
            """
            SELECT 1 FROM applied_jobs
            WHERE company_name = ? AND created_at >= ?
              AND status IN ('applied', 'replied', 'interview', 'dry_run')
            LIMIT 1
            """,
            (company_name, since),
        ).fetchone()
        return row is not None

    def latest_job_by_company(self, company_name: str) -> dict[str, Any] | None:
        """聊天会话里没带 job_id 时，用公司名反查最近一条岗位记录。"""
        if not company_name:
            return None
        row = self._conn.execute(
            "SELECT * FROM applied_jobs WHERE company_name = ? ORDER BY created_at DESC LIMIT 1",
            (company_name,),
        ).fetchone()
        return self._row(row)

    # ------------------------------------------------------------------
    # 投递失败诊断 & 通用标记
    # ------------------------------------------------------------------
    def record_apply_failure(
        self,
        job_id: str | None,
        stage: str,
        code: str,
        message: str,
        detail: str = "",
        company_name: str | None = None,
        screenshot: str = "",
    ) -> int:
        """记录一次投递失败（卡在哪一步），并累加该岗位的失败次数。返回记录 id。"""
        with self._tx() as cur:
            cur.execute(
                """
                INSERT INTO apply_failures
                    (job_id, company_name, stage, code, message, detail, screenshot, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (job_id, company_name, stage, code, message, detail, screenshot or None, now_str()),
            )
            failure_id = int(cur.lastrowid or 0)
            if job_id:
                cur.execute(
                    """
                    UPDATE applied_jobs
                    SET fail_count = COALESCE(fail_count, 0) + 1,
                        fail_stage = ?, fail_code = ?, fail_detail = ?,
                        fail_screenshot = CASE WHEN ? <> '' THEN ? ELSE fail_screenshot END
                    WHERE job_id = ?
                    """,
                    (stage, code, detail, screenshot or "", screenshot or "", job_id),
                )
        return failure_id

    def list_apply_failures(
        self, job_id: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        if job_id:
            rows = self._conn.execute(
                "SELECT * FROM apply_failures WHERE job_id = ? ORDER BY id DESC LIMIT ?",
                (job_id, limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM apply_failures ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return self._rows(rows)

    # ------------------------------------------------------------------
    # 人工闸门审计（审批放行/跳过、首次投递验收确认/回滚）
    # ------------------------------------------------------------------
    def add_audit(
        self,
        action: str,
        job_id: str | None = None,
        company_name: str | None = None,
        job_title: str | None = None,
        greeting: str = "",
        actor: str = "",
        note: str = "",
    ) -> int:
        """写一条人工闸门审计记录（审批/验收动作留痕），返回自增 id。"""
        with self._tx() as cur:
            cur.execute(
                """
                INSERT INTO audit_log
                    (action, job_id, company_name, job_title, greeting, actor, note, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (action, job_id, company_name, job_title, greeting or "", actor or "", note or "", now_str()),
            )
            return int(cur.lastrowid or 0)

    def list_audit(self, limit: int = 20) -> list[dict[str, Any]]:
        """最近 N 条审计记录，新的在前。"""
        rows = self._conn.execute(
            "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (max(1, int(limit)),)
        ).fetchall()
        return self._rows(rows)

    def get_flag(self, key: str, default: str | None = None) -> str | None:
        row = self._conn.execute("SELECT value FROM app_flags WHERE key = ?", (key,)).fetchone()
        return row["value"] if row is not None else default

    def set_flag(self, key: str, value: str) -> None:
        with self._tx() as cur:
            cur.execute(
                """
                INSERT INTO app_flags (key, value, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, value, now_str()),
            )

    # ------------------------------------------------------------------
    # hr_messages（Phase 4）
    # ------------------------------------------------------------------
    def message_seen(self, msg_key: str, within_minutes: int = 30) -> bool:
        """同一指纹在窗口期内是否已处理过（避免轮询重复回复）。"""
        if not msg_key:
            return False
        since = (datetime.now() - timedelta(minutes=within_minutes)).strftime("%Y-%m-%d %H:%M:%S")
        row = self._conn.execute(
            "SELECT 1 FROM hr_messages WHERE msg_key = ? AND created_at >= ? LIMIT 1",
            (msg_key, since),
        ).fetchone()
        return row is not None

    def save_message(self, msg: dict[str, Any]) -> int:
        """写入一条 HR 消息记录，返回自增 id。"""
        payload = {
            "msg_key": msg.get("msg_key") or "",
            "conversation_id": msg.get("conversation_id") or "",
            "job_id": msg.get("job_id"),
            "company_name": msg.get("company_name"),
            "hr_name": msg.get("hr_name"),
            "job_title": msg.get("job_title"),
            "direction": msg.get("direction") or "inbound",
            "content": msg.get("content") or "",
            "intent": msg.get("intent"),
            "escalate_type": msg.get("escalate_type"),
            "reply": msg.get("reply"),
            "action": msg.get("action"),
            "needs_human": 1 if msg.get("needs_human") else 0,
            "handled": 1 if msg.get("handled") else 0,
            "created_at": now_str(),
        }
        with self._tx() as cur:
            cur.execute(
                """
                INSERT INTO hr_messages
                    (msg_key, conversation_id, job_id, company_name, hr_name, job_title,
                     direction, content, intent, escalate_type, reply, action,
                     needs_human, handled, created_at)
                VALUES (:msg_key, :conversation_id, :job_id, :company_name, :hr_name, :job_title,
                        :direction, :content, :intent, :escalate_type, :reply, :action,
                        :needs_human, :handled, :created_at)
                """,
                payload,
            )
            return int(cur.lastrowid or 0)

    def list_messages(
        self, conversation_id: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        if conversation_id:
            rows = self._conn.execute(
                "SELECT * FROM hr_messages WHERE conversation_id = ? ORDER BY id ASC LIMIT ?",
                (conversation_id, limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM hr_messages ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return self._rows(rows)

    def list_pending(self, limit: int = 50) -> list[dict[str, Any]]:
        """待人工接管的消息（未处理），新的在前。"""
        rows = self._conn.execute(
            """
            SELECT * FROM hr_messages
            WHERE needs_human = 1 AND handled = 0
            ORDER BY id DESC LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return self._rows(rows)

    def count_pending(self) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM hr_messages WHERE needs_human = 1 AND handled = 0"
        ).fetchone()
        return int(row["n"])

    def mark_handled(self, message_id: int, handled: bool = True) -> None:
        with self._tx() as cur:
            cur.execute(
                "UPDATE hr_messages SET handled = ? WHERE id = ?",
                (1 if handled else 0, int(message_id)),
            )

    def mark_all_handled(self) -> int:
        """把所有待人工接管的消息标记为已处理，返回处理条数。"""
        with self._tx() as cur:
            cur.execute(
                "UPDATE hr_messages SET handled = 1 WHERE needs_human = 1 AND handled = 0"
            )
            return int(cur.rowcount or 0)

    # ------------------------------------------------------------------
    # daily_stats
    # ------------------------------------------------------------------
    def ensure_today(self) -> dict[str, Any]:
        date = today_str()
        with self._tx() as cur:
            cur.execute(
                "INSERT INTO daily_stats (date) VALUES (?) ON CONFLICT(date) DO NOTHING",
                (date,),
            )
        row = self._conn.execute(
            "SELECT * FROM daily_stats WHERE date = ?", (date,)
        ).fetchone()
        return dict(row)

    def bump(self, field: str, amount: int = 1) -> dict[str, Any]:
        """自增今日某个计数字段。"""
        if field not in _COUNT_FIELDS:
            raise ValueError(f"不支持的计数字段: {field}")
        self.ensure_today()
        date = today_str()
        with self._tx() as cur:
            cur.execute(
                f"UPDATE daily_stats SET {field} = {field} + ? WHERE date = ?",
                (amount, date),
            )
        return self.ensure_today()

    def set_state(self, state: str) -> None:
        self.ensure_today()
        with self._tx() as cur:
            cur.execute(
                "UPDATE daily_stats SET state = ? WHERE date = ?", (state, today_str())
            )

    def start_round(self) -> dict[str, Any]:
        """记录新一轮启动：轮次 +1 并刷新最近启动时间（轮间冷却从此刻算起）。"""
        self.ensure_today()
        with self._tx() as cur:
            cur.execute(
                "UPDATE daily_stats SET round_count = round_count + 1, last_round_at = ? "
                "WHERE date = ?",
                (now_str(), today_str()),
            )
        return self.ensure_today()

    def mark_captcha_hit(self) -> dict[str, Any]:
        """记录今日命中验证码（用于当日冻结，避免频繁重试加速封号）。"""
        self.ensure_today()
        with self._tx() as cur:
            cur.execute(
                "UPDATE daily_stats SET captcha_hit_at = ? WHERE date = ?",
                (now_str(), today_str()),
            )
        return self.ensure_today()

    def daily_trend(self, days: int = 7) -> list[dict[str, Any]]:
        """近 N 天（按日期升序，含今天）的浏览/投递/回复趋势，缺失日期补 0。"""
        days = max(1, min(int(days), 60))
        today = datetime.now().date()
        start = today - timedelta(days=days - 1)
        rows = self._conn.execute(
            "SELECT date, scanned_count, applied_count, replied_count, state "
            "FROM daily_stats WHERE date >= ? ORDER BY date ASC",
            (start.strftime("%Y-%m-%d"),),
        ).fetchall()
        by_date = {str(row["date"]): dict(row) for row in rows}
        trend: list[dict[str, Any]] = []
        for offset in range(days):
            date = (start + timedelta(days=offset)).strftime("%Y-%m-%d")
            row = by_date.get(date) or {}
            trend.append(
                {
                    "date": date,
                    "scanned": int(row.get("scanned_count") or 0),
                    "applied": int(row.get("applied_count") or 0),
                    "replied": int(row.get("replied_count") or 0),
                    "state": row.get("state") or "idle",
                }
            )
        return trend
