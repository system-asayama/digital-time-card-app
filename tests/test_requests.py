"""打刻修正の申請と承認のテスト。"""
import re
from datetime import datetime, timezone

import pytest

from timecard import create_app
from timecard.models import AdminUser, AuditLog, CorrectionRequest, Employee, Punch, db


@pytest.fixture
def app(tmp_path):
    app = create_app({"SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path}/t.db", "TESTING": True,
                      "SECRET_KEY": "test"})
    with app.app_context():
        for code, name in [("1001", "山田太郎"), ("1002", "佐藤花子")]:
            e = Employee(code=code, name=name)
            e.set_pin("1234")
            db.session.add(e)
        admin = AdminUser(username="boss")
        admin.set_password("password1")
        db.session.add(admin)
        # 12/1 09:00 JST の出勤（= 00:00 UTC）だけ打刻済み、退勤を忘れた想定
        db.session.add(Punch(employee_id=1, kind="in", at=datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)))
        db.session.commit()
    yield app


def token(client, path):
    return re.search(r'name="csrf-token" content="([^"]+)"', client.get(path).get_data(as_text=True)).group(1)


def login_employee(client, code="1001"):
    t = token(client, "/me/login")
    client.post("/me/login", data={"_csrf": t, "code": code, "pin": "1234"})
    return t


def login_admin(client):
    t = token(client, "/admin/login")
    client.post("/admin/login", data={"_csrf": t, "username": "boss", "password": "password1"})
    return token(client, "/admin/")  # ログイン時にセッションを作り直すのでトークンも新しくなる


def test_add_request_approved_is_reflected(app):
    emp, adm = app.test_client(), app.test_client()
    t = login_employee(emp)
    r = emp.post("/me/requests/new", data={"_csrf": t, "action": "add", "kind": "out",
                                          "at": "2026-12-01T18:00", "reason": "退勤打刻忘れ"})
    assert r.status_code == 302
    page = emp.get("/me/?month=2026-12").get_data(as_text=True)
    assert "承認待ち" in page and "退勤打刻なし" in page  # 承認されるまでは反映されない

    at = login_admin(adm)
    assert '<span class="nav-count">1</span>' in adm.get("/admin/").get_data(as_text=True)
    with app.app_context():
        req_id = CorrectionRequest.query.one().id
    adm.post(f"/admin/requests/{req_id}/approve", data={"_csrf": at, "comment": ""})

    page = emp.get("/me/?month=2026-12").get_data(as_text=True)
    assert "承認済み" in page and "退勤打刻なし" not in page
    assert "<td>9:00</td>" in page  # 9:00〜18:00 の実働
    with app.app_context():
        assert Punch.query.filter_by(kind="out", source="request").count() == 1
        assert AuditLog.query.filter_by(action="request_approve").count() == 1


def test_update_and_delete_requests(app):
    emp, adm = app.test_client(), app.test_client()
    t = login_employee(emp)
    emp.post("/me/requests/new", data={"_csrf": t, "action": "update", "punch_id": "1", "kind": "in",
                                       "at": "2026-12-01T08:30", "reason": "打刻が遅れた"})
    # 同じ打刻に二重申請はできない
    r = emp.post("/me/requests/new", data={"_csrf": t, "action": "delete", "punch_id": "1", "reason": "x"},
                 follow_redirects=True)
    assert "承認待ちの申請があります" in r.get_data(as_text=True)

    at = login_admin(adm)
    adm.post("/admin/requests/1/approve", data={"_csrf": at})
    with app.app_context():
        p = db.session.get(Punch, 1)
        assert p.at.replace(tzinfo=timezone.utc) == datetime(2026, 11, 30, 23, 30, tzinfo=timezone.utc)

    emp.post("/me/requests/new", data={"_csrf": t, "action": "delete", "punch_id": "1", "reason": "誤打刻"})
    adm.post("/admin/requests/2/approve", data={"_csrf": at})
    with app.app_context():
        assert Punch.query.count() == 0
        req = db.session.get(CorrectionRequest, 2)
        assert req.status == "approved" and req.orig_kind == "in"  # 元の内容は申請に残る


def test_reject_requires_comment_and_cancel(app):
    emp, adm = app.test_client(), app.test_client()
    t = login_employee(emp)
    emp.post("/me/requests/new", data={"_csrf": t, "action": "add", "kind": "out",
                                       "at": "2026-12-01T22:00", "reason": "残業"})
    at = login_admin(adm)
    adm.post("/admin/requests/1/reject", data={"_csrf": at, "comment": ""})
    with app.app_context():
        assert db.session.get(CorrectionRequest, 1).status == "pending"
    adm.post("/admin/requests/1/reject", data={"_csrf": at, "comment": "残業の指示がありません"})
    page = emp.get("/me/").get_data(as_text=True)
    with app.app_context():
        assert db.session.get(CorrectionRequest, 1).status == "rejected"
        assert Punch.query.count() == 1

    # 取り下げ
    emp.post("/me/requests/new", data={"_csrf": t, "action": "add", "kind": "out",
                                       "at": "2026-12-01T18:00", "reason": "退勤忘れ"})
    emp.post("/me/requests/2/cancel", data={"_csrf": t})
    adm.post("/admin/requests/2/approve", data={"_csrf": at})  # 取り下げ済みは承認できない
    with app.app_context():
        assert db.session.get(CorrectionRequest, 2).status == "cancelled"
        assert Punch.query.count() == 1


def test_validation_and_ownership(app):
    emp = app.test_client()
    t = login_employee(emp, "1002")
    # 他人の打刻は申請できない
    assert emp.get("/me/requests/new?action=update&punch_id=1").status_code == 404
    r = emp.post("/me/requests/new", data={"_csrf": t, "action": "add", "kind": "out",
                                           "at": "2099-01-01T09:00", "reason": "x"}, follow_redirects=True)
    assert "未来の日時" in r.get_data(as_text=True)
    r = emp.post("/me/requests/new", data={"_csrf": t, "action": "add", "kind": "out",
                                           "at": "2026-12-01T09:00", "reason": ""}, follow_redirects=True)
    assert "理由を入力" in r.get_data(as_text=True)
    with app.app_context():
        assert CorrectionRequest.query.count() == 0
        # 他人の申請は取り下げられない
        db.session.add(CorrectionRequest(employee_id=1, action="add", kind="out",
                                         at=datetime(2026, 12, 1, 9, tzinfo=timezone.utc), reason="x"))
        db.session.commit()
    assert emp.post("/me/requests/1/cancel", data={"_csrf": t}).status_code == 404


def test_approve_when_punch_already_deleted(app):
    emp, adm = app.test_client(), app.test_client()
    t = login_employee(emp)
    emp.post("/me/requests/new", data={"_csrf": t, "action": "delete", "punch_id": "1", "reason": "誤打刻"})
    at = login_admin(adm)
    adm.post("/admin/punches/1/delete", data={"_csrf": at, "note": "管理者が先に削除"})
    r = adm.post("/admin/requests/1/approve", data={"_csrf": at}, follow_redirects=True)
    assert "既に削除" in r.get_data(as_text=True)
    with app.app_context():
        assert db.session.get(CorrectionRequest, 1).status == "pending"


def test_admin_warned_when_update_moves_date(app):
    emp, adm = app.test_client(), app.test_client()
    t = login_employee(emp)
    emp.post("/me/requests/new", data={"_csrf": t, "action": "update", "punch_id": "1", "kind": "in",
                                       "at": "2026-12-02T09:00", "reason": "日付違い"})
    login_admin(adm)
    assert "日付が変わります" in adm.get("/admin/requests").get_data(as_text=True)
