"""SQLite 存储层：迁移、投递时间、漏斗、话术归因、跟进候选、趋势、待接管。"""

from datetime import datetime, timedelta

from storage.db import Database, now_str


def seed_job(db, job_id, status="scanned", variant=None):
    db.save_job({"job_id": job_id, "company_name": "C" + job_id, "job_title": "T", "status": "scanned"})
    if status != "scanned":
        fields = {"status": status}
        if variant is not None:
            fields["greeting_variant"] = variant
        db.update_job(job_id, **fields)


class TestMigration:
    def test_new_columns_exist(self, db):
        cols = {r[1] for r in db._conn.execute("PRAGMA table_info(applied_jobs)").fetchall()}
        assert {"applied_at", "followed_up_at", "greeting_variant", "fail_stage", "fail_code"} <= cols

    def test_migration_on_existing_db(self, tmp_path):
        # 先建一个旧版库（无新列），再打开应自动补列
        import sqlite3

        path = tmp_path / "old.db"
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE applied_jobs (job_id TEXT PRIMARY KEY, detail_url TEXT, company_name TEXT,"
            " job_title TEXT, salary_range TEXT, hr_active_status TEXT, jd_text TEXT, match_score INTEGER,"
            " match_reason TEXT, greeting_sent TEXT, status TEXT NOT NULL DEFAULT 'scanned', created_at DATETIME)"
        )
        conn.execute("INSERT INTO applied_jobs (job_id, status) VALUES ('old1', 'applied')")
        conn.commit()
        conn.close()
        d = Database(path)
        cols = {r[1] for r in d._conn.execute("PRAGMA table_info(applied_jobs)").fetchall()}
        assert "greeting_variant" in cols and "applied_at" in cols
        row = d._conn.execute("SELECT status FROM applied_jobs WHERE job_id='old1'").fetchone()
        assert row["status"] == "applied"  # 旧数据保留
        d.close()


class TestAppliedAt:
    def test_auto_on_applied(self, db):
        seed_job(db, "j1")
        db.update_job("j1", status="applied")
        assert db._conn.execute("SELECT applied_at FROM applied_jobs WHERE job_id='j1'").fetchone()[0]

    def test_save_job_coalesce_keeps_applied_at(self, db):
        seed_job(db, "j2", status="applied")
        first = db._conn.execute("SELECT applied_at FROM applied_jobs WHERE job_id='j2'").fetchone()[0]
        db.save_job({"job_id": "j2", "company_name": "Cj2", "status": "scanned"})
        again = db._conn.execute("SELECT applied_at FROM applied_jobs WHERE job_id='j2'").fetchone()[0]
        assert first == again  # 重抓不会清掉投递时间


class TestGreetingStats:
    def test_aggregation(self, db):
        for jid, status, variant in [
            ("a1", "applied", "project"), ("a2", "replied", "project"), ("a3", "interview", "project"),
            ("a4", "rejected", "project"), ("a5", "applied", "concise"), ("a6", "skipped", "concise"),
            ("a7", "applied", ""),
        ]:
            seed_job(db, jid, status, variant)
        stats = {s["variant"]: s for s in db.greeting_stats()}
        assert stats["project"]["applied"] == 4 and stats["project"]["replied"] == 2
        assert stats["project"]["reply_rate"] == 50.0
        assert stats["concise"]["applied"] == 1
        assert stats["default"]["applied"] == 1


class TestFunnel:
    def test_counts(self, db):
        for jid, status in [("f1", "scanned"), ("f2", "skipped"), ("f3", "applied"), ("f4", "replied"), ("f5", "interview")]:
            seed_job(db, jid, status)
        f = db.funnel_stats()
        assert f["total"] == 5 and f["applied"] == 3 and f["replied"] == 2 and f["interview"] == 1


class TestFollowup:
    def test_candidates_and_mark(self, db):
        seed_job(db, "u1", "applied")
        old = (datetime.now() - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
        db.update_job("u1", applied_at=old)
        seed_job(db, "u2", "applied")  # 刚投递，不满 after_days
        seed_job(db, "u3", "replied")  # 已回复，不跟进

        cands = db.list_followup_candidates(after_days=2, max_days=7, limit=10)
        assert [c["job_id"] for c in cands] == ["u1"]

        db.mark_followed_up("u1")
        assert db.list_followup_candidates(after_days=2, max_days=7, limit=10) == []


class TestPendingMessages:
    def test_mark_all(self, db):
        ids = [db.save_message({"msg_key": f"k{i}", "content": f"m{i}", "needs_human": True}) for i in range(3)]
        db.save_message({"msg_key": "kx", "content": "已处理", "needs_human": True, "handled": True})
        db.save_message({"msg_key": "kn", "content": "普通消息", "needs_human": False})
        assert db.count_pending() == 3
        assert db.mark_all_handled() == 3
        assert db.count_pending() == 0
        assert db.mark_all_handled() == 0


class TestDailyTrend:
    def test_gap_filled_and_order(self, db):
        db.bump("scanned_count", 3)
        db.bump("applied_count", 1)
        # 手动补两天历史
        yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        ago3 = (datetime.now() - timedelta(days=3)).strftime("%Y-%m-%d")
        with db._tx() as cur:
            cur.execute(
                "INSERT INTO daily_stats (date, scanned_count) VALUES (?, 5) ON CONFLICT(date) DO UPDATE SET scanned_count = 5",
                (yesterday,),
            )
            cur.execute("INSERT OR IGNORE INTO daily_stats (date) VALUES (?)", (ago3,))

        trend = db.daily_trend(7)
        assert len(trend) == 7
        assert trend[-1]["date"] == datetime.now().strftime("%Y-%m-%d")
        assert trend[-1]["scanned"] == 3 and trend[-1]["applied"] == 1
        by_date = {t["date"]: t for t in trend}
        assert by_date[yesterday]["scanned"] == 5
        assert by_date[ago3]["scanned"] == 0  # 缺失字段补 0
        dates = [t["date"] for t in trend]
        assert dates == sorted(dates)  # 升序

    def test_days_clamped(self, db):
        assert len(db.daily_trend(100)) == 60
        assert len(db.daily_trend(0)) == 1
