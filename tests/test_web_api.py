"""面板 API：趋势、验收闸门校验、CSV 导出、待接管批量处理。"""

import pytest
from fastapi.testclient import TestClient

from web.app import app, get_db


@pytest.fixture()
def client(db):
    def override():
        yield db
    app.dependency_overrides[get_db] = override
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


class TestState:
    def test_state_fields(self, client):
        r = client.get("/api/state")
        assert r.status_code == 200
        s = r.json()
        assert len(s["trend"]) == 7
        assert s["greeting_stats"] == []
        assert s["awaiting_review"] is False


class TestReview:
    def test_no_pending_review_conflict(self, client):
        r = client.post("/api/review", json={"action": "confirm"})
        assert r.status_code == 409

    def test_bad_action(self, client, db):
        # 无挂起任务：先撞 409
        assert client.post("/api/review", json={"action": "haha"}).status_code == 409
        # 有挂起任务但 action 不匹配当前状态：400
        db.set_state("awaiting_review")
        assert client.post("/api/review", json={"action": "haha"}).status_code == 400

    def test_start_resume_blocked(self, client):
        r = client.post("/api/start", json={"mode": "resume"})
        assert r.status_code == 400
        assert "/api/review" in r.json()["detail"]

    def test_unknown_mode(self, client):
        assert client.post("/api/start", json={"mode": "nope"}).status_code == 400

    def test_awaiting_review_actions(self, client, db, monkeypatch):
        db.set_state("awaiting_review")
        calls = []
        monkeypatch.setattr("web.app.runner.start", lambda mode, limit=None: calls.append(mode) or {"ok": True})
        assert client.post("/api/review", json={"action": "confirm"}).status_code == 200
        assert client.post("/api/review", json={"action": "reject"}).status_code == 200
        # 验收状态下不能走审批动作
        assert client.post("/api/review", json={"action": "approve"}).status_code == 400
        assert calls == ["resume", "resume_reject"]

    def test_awaiting_approval_actions(self, client, db, monkeypatch):
        db.set_state("awaiting_approval")
        calls = []
        monkeypatch.setattr("web.app.runner.start", lambda mode, limit=None: calls.append(mode) or {"ok": True})
        assert client.post("/api/review", json={"action": "approve"}).status_code == 200
        assert client.post("/api/review", json={"action": "skip"}).status_code == 200
        # 审批状态下不能走验收动作
        assert client.post("/api/review", json={"action": "confirm"}).status_code == 400
        assert calls == ["resume", "resume_skip"]

    def test_approval_card_in_state(self, client, db):
        import json as _json

        card = {"reason": "apply_approval", "job_id": "j9", "company_name": "X公司", "greeting": "你好"}
        db.set_flag("pending_approval", _json.dumps(card, ensure_ascii=False))
        s = client.get("/api/state").json()
        assert s["pending_approval"]["job_id"] == "j9"
        db.set_flag("pending_approval", "")
        assert client.get("/api/state").json()["pending_approval"] is None


class TestExport:
    def test_csv_export(self, client, db):
        db.save_job({"job_id": "j1", "company_name": "示例公司", "job_title": "后端", "status": "applied", "match_score": 85})
        db.update_job("j1", greeting_variant="project")
        r = client.get("/api/jobs/export")
        assert r.status_code == 200
        assert "text/csv" in r.headers["content-type"]
        assert "attachment" in r.headers["content-disposition"]
        text = r.content.decode("utf-8-sig")
        lines = text.strip().splitlines()
        assert lines[0].startswith("job_id,company_name")
        assert "示例公司" in text and "project" in text

    def test_csv_formula_injection_escaped(self, client, db):
        db.save_job({"job_id": "j2", "company_name": "=SUM(A1)", "job_title": "T", "status": "scanned"})
        text = client.get("/api/jobs/export").content.decode("utf-8-sig")
        assert "'=SUM(A1)" in text

    def test_csv_by_status(self, client, db):
        db.save_job({"job_id": "j3", "company_name": "A公司", "status": "applied"})
        db.save_job({"job_id": "j4", "company_name": "B公司", "status": "scanned"})
        text = client.get("/api/jobs/export?status=applied").content.decode("utf-8-sig")
        assert "A公司" in text and "B公司" not in text

    def test_bad_status(self, client):
        assert client.get("/api/jobs/export?status=haha").status_code == 400


class TestMessages:
    def test_handle_all(self, client, db):
        db.save_message({"msg_key": "k1", "content": "m", "needs_human": True})
        db.save_message({"msg_key": "k2", "content": "m", "needs_human": True})
        r = client.post("/api/messages/handle_all")
        assert r.status_code == 200
        body = r.json()
        assert body["handled"] == 2 and body["pending_count"] == 0


class TestJobs:
    def test_list_and_filter(self, client, db):
        db.save_job({"job_id": "j5", "company_name": "C公司", "status": "applied"})
        assert client.get("/api/jobs").json()["jobs"][0]["job_id"] == "j5"
        jobs = client.get("/api/jobs?status=scanned").json()["jobs"]
        assert jobs == []
        assert client.get("/api/jobs?status=haha").status_code == 400


class TestDoctor:
    def test_doctor_endpoint(self, client):
        r = client.get("/api/doctor?probe=false")
        assert r.status_code == 200
        body = r.json()
        assert "checks" in body and "summary" in body and "ok" in body
        names = [c["name"] for c in body["checks"]]
        assert "配置" in names and "数据库" in names


class TestScreenshot:
    def test_missing_404(self, client):
        assert client.get("/api/screenshot/nope.png").status_code == 404

    def test_reject_traversal(self, client):
        # 编码斜杠会被路由拦掉（404）或命中文件名校验（400），都不能读到目录外文件
        assert client.get("/api/screenshot/a%2Fb.png").status_code in (400, 404)
        assert client.get("/api/screenshot/..%2F..%2Fsettings.yaml").status_code in (400, 404)

    def test_serve_file(self, client, tmp_path, monkeypatch):
        import web.app as web_app

        shots = tmp_path / "shots"
        shots.mkdir()
        (shots / "x.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
        monkeypatch.setattr(web_app, "screenshot_dir", lambda settings: shots)
        r = client.get("/api/screenshot/x.png")
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("image/png")
