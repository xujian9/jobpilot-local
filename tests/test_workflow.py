"""投递前人工审批闸门：档位判定、路由、审批卡片 payload。"""

from graph.workflow import PilotWorkflow

SETTINGS = {"dry_run": False, "workflow": {"apply_approval": "off"}}


def make_wf(apply_approval="off", dry_run=False, db=None):
    settings = {
        "dry_run": dry_run,
        "workflow": {"apply_approval": apply_approval, "checkpoint_db": "./data/_unused_ckpt.db"},
    }
    return PilotWorkflow(settings, db, None, None, None, None, profile={"skills": []})


class TestNeedApproval:
    def test_off(self, db):
        wf = make_wf("off", db=db)
        assert wf._need_approval() is False

    def test_dry_run_never(self, db):
        wf = make_wf("every", dry_run=True, db=db)
        assert wf._need_approval() is False

    def test_every(self, db):
        wf = make_wf("every", db=db)
        assert wf._need_approval() is True

    def test_once_first_only(self, db):
        wf = make_wf("once", db=db)
        assert wf._need_approval() is True
        db.set_flag("apply_approvals_done", "1")
        assert wf._need_approval() is False

    def test_unknown_falls_back_off(self, db):
        wf = make_wf("haha", db=db)
        assert wf.apply_approval == "off"
        assert wf._need_approval() is False


class TestRoutes:
    def test_match_routes_to_approve_when_real(self, db):
        wf = make_wf("every", db=db)
        assert wf._route_after_match({"current_decision": "approved"}) == "approve"

    def test_match_routes_to_nap_when_dry_run(self, db):
        wf = make_wf("every", dry_run=True, db=db)
        assert wf._route_after_match({"current_decision": "approved"}) == "nap"

    def test_match_routes_to_nap_when_rejected(self, db):
        wf = make_wf("every", db=db)
        assert wf._route_after_match({"current_decision": "skipped"}) == "nap"

    def test_approve_routes(self):
        wf = make_wf("every")
        assert wf._route_after_approve({"current_approval": "approved"}) == "apply"
        assert wf._route_after_approve({"current_approval": "skipped"}) == "nap"


class TestApprovalPayload:
    def test_payload_fields(self, db):
        wf = make_wf("every", db=db)
        payload = wf._approval_payload(
            {"job_id": "j1", "company_name": "A公司", "job_title": "后端", "greeting": "你好", "match_score": 88}
        )
        assert payload["reason"] == "apply_approval"
        assert payload["job_id"] == "j1" and payload["match_score"] == 88
        assert "greeting" in payload and "hint" in payload


class TestAuditTrail:
    def test_approve_writes_audit(self, db, monkeypatch):
        import graph.workflow as wf_mod

        monkeypatch.setattr(wf_mod, "interrupt", lambda payload: {"action": "approve", "actor": "web"})
        wf = make_wf("every", db=db)
        job = {"job_id": "ja", "company_name": "A公司", "job_title": "后端", "greeting": "你好"}
        out = wf._approve({"current": job})
        assert out["current_approval"] == "approved"
        rows = db.list_audit()
        assert rows[0]["action"] == "approve" and rows[0]["actor"] == "web"
        assert rows[0]["job_id"] == "ja" and rows[0]["greeting"] == "你好"

    def test_skip_writes_audit(self, db, monkeypatch):
        import graph.workflow as wf_mod

        monkeypatch.setattr(wf_mod, "interrupt", lambda payload: {"action": "skip", "actor": "cli"})
        wf = make_wf("every", db=db)
        db.save_job({"job_id": "jb", "company_name": "B公司", "status": "approved"})
        out = wf._approve({"current": {"job_id": "jb", "company_name": "B公司", "job_title": "后端"}})
        assert out["current_approval"] == "skipped"
        rows = db.list_audit()
        assert rows[0]["action"] == "skip" and rows[0]["actor"] == "cli"

    def test_review_confirm_and_reject_audit(self, db, monkeypatch):
        import graph.workflow as wf_mod

        wf = make_wf("off", db=db)
        job = {"job_id": "jc", "company_name": "C公司", "job_title": "后端", "greeting": "话术"}
        monkeypatch.setattr(wf_mod, "interrupt", lambda payload: {"action": "confirm", "actor": "web"})
        wf._review({"current": job})
        assert db.get_flag("first_apply_reviewed") == "1"
        assert db.list_audit()[0]["action"] == "confirm"

        db.set_flag("first_apply_reviewed", "")
        monkeypatch.setattr(wf_mod, "interrupt", lambda payload: {"action": "reject", "actor": "cli"})
        wf._review({"current": {**job, "job_id": "jd"}})
        rows = db.list_audit()
        assert rows[0]["action"] == "reject" and rows[0]["actor"] == "cli"
        assert rows[0]["job_id"] == "jd"


class TestApplyScreenshot:
    def test_failure_captures_screenshot(self, db):
        from browser.platform_adapter import ApplyError

        class FakeAdapter:
            def __init__(self):
                self.calls = []

            def apply(self, job, greeting):
                raise ApplyError("未找到按钮", stage="find_chat_button", code="button_missing")

            def capture_failure_screenshot(self, job, stage):
                self.calls.append((job.get("company_name"), stage))
                return "shot.png"

        adapter = FakeAdapter()
        wf = PilotWorkflow(
            {"dry_run": False, "workflow": {"checkpoint_db": "./data/_unused_ckpt.db"}},
            db, None, adapter, None, None, profile={},
        )
        db.save_job({"job_id": "js", "company_name": "S公司", "status": "approved"})
        job = {"job_id": "js", "company_name": "S公司", "job_title": "后端", "greeting": "你好"}
        out = wf._apply({"current": job, "applied": 0})
        assert out["current_decision"] == "apply_failed"
        assert adapter.calls == [("S公司", "find_chat_button")]
        rows = db.list_apply_failures(job_id="js")
        assert rows[0]["screenshot"] == "shot.png"
        row = db._conn.execute("SELECT fail_screenshot FROM applied_jobs WHERE job_id='js'").fetchone()
        assert row["fail_screenshot"] == "shot.png"
