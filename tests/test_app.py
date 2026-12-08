import re

import pytest

from timecard import create_app
from timecard.models import AuditLog, Employee, Punch, db


@pytest.fixture
def app(tmp_path):
    app = create_app({"SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path}/t.db", "TESTING": True,
                      "SECRET_KEY": "test"})
    with app.app_context():
        emp = Employee(code="1001", name="山田太郎")
        emp.set_pin("1234")
        db.session.add(emp)
        db.session.commit()
    yield app


@pytest.fixture
def client(app):
    return app.test_client()


def csrf(client, path="/"):
    html = client.get(path).get_data(as_text=True)
    return re.search(r'name="csrf-token" content="([^"]+)"', html).group(1)


def api(client, url, token, **body):
    return client.post(url, json=body, headers={"X-CSRF-Token": token})


def test_kiosk_punch_flow(client):
    token = csrf(client)
    r = api(client, "/api/status", token, code="1001", pin="1234")
    assert r.json["allowed"] == ["in"]
    r = api(client, "/api/punch", token, code="1001", pin="1234", kind="in")
    assert r.json["ok"] and r.json["status"] == "working"
    # 出勤中にもう一度出勤はできない
    r = api(client, "/api/punch", token, code="1001", pin="1234", kind="in")
    assert r.status_code == 409
    r = api(client, "/api/punch", token, code="1001", pin="1234", kind="break_start")
    assert r.json["status"] == "on_break"


def test_wrong_pin_and_lockout(client):
    token = csrf(client)
    for _ in range(5):
        assert api(client, "/api/status", token, code="1001", pin="0000").status_code == 401
    r = api(client, "/api/status", token, code="1001", pin="1234")
    assert r.status_code == 401 and "ロック" in r.json["error"]


def test_csrf_required(client):
    assert client.post("/api/status", json={"code": "1001", "pin": "1234"}).status_code == 400


def test_admin_setup_edit_and_csv(app, client):
    assert client.get("/admin/").headers["Location"].endswith("/admin/setup")
    token = csrf(client, "/admin/setup")
    r = client.post("/admin/setup", data={"_csrf": token, "username": "boss", "password": "password1",
                                          "password2": "password1", "company_name": "テスト商店"})
    assert r.status_code == 302
    assert "山田太郎" in client.get("/admin/").get_data(as_text=True)

    with app.app_context():
        emp_id = Employee.query.first().id
    for at, kind in [("2026-12-01T09:00", "in"), ("2026-12-01T18:00", "out")]:
        client.post(f"/admin/employees/{emp_id}/punches",
                    data={"_csrf": token, "at": at, "kind": kind, "note": "打刻忘れ", "month": "2026-12"})
    page = client.get(f"/admin/employees/{emp_id}/timecard?month=2026-12").get_data(as_text=True)
    assert "<td>09:00</td>" in page and "<td>18:00</td>" in page  # 入力した時刻のまま表示される
    assert "<td>9:00</td>" in page  # 実働 9 時間（休憩なし）
    assert "休憩不足" in page

    csv_text = client.get(f"/admin/summary.csv?month=2026-12").get_data(as_text=True)
    assert "1001,山田太郎,1,9:00,1:00" in csv_text
    with app.app_context():
        assert Punch.query.count() == 2
        assert AuditLog.query.filter_by(action="punch_add").count() == 2


def test_me_page(client):
    token = csrf(client, "/me/login")
    r = client.post("/me/login", data={"_csrf": token, "code": "1001", "pin": "1234"})
    assert r.status_code == 302
    assert "山田太郎 さんのタイムカード" in client.get("/me/").get_data(as_text=True)
