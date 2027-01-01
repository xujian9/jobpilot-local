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
