"""打刻端末（キオスク）画面と打刻 API。共用タブレット/PC での利用を想定。"""
from datetime import timedelta

from flask import Blueprint, jsonify, render_template, request

from .models import Punch, db
from .services import authenticate_employee, employee_state
from .worktime import ALLOWED_ACTIONS, KIND_LABELS, KINDS, STATUS_LABELS, fmt_time, now_utc

bp = Blueprint("kiosk", __name__)


@bp.get("/")
def index():
    return render_template("kiosk.html")


def _state_payload(emp, state):
    return dict(
        name=emp.name,
        status=state["status"],
        status_label=STATUS_LABELS[state["status"]],
        allowed=ALLOWED_ACTIONS[state["status"]],
        today=[dict(kind=KIND_LABELS[p.kind], time=fmt_time(p.at)) for p in state["today_punches"]],
    )


@bp.post("/api/status")
def api_status():
    data = request.get_json(silent=True) or {}
    emp, err = authenticate_employee(data.get("code"), data.get("pin"))
    if err:
        return jsonify(ok=False, error=err), 401
    return jsonify(ok=True, **_state_payload(emp, employee_state(emp)))


@bp.post("/api/punch")
def api_punch():
    data = request.get_json(silent=True) or {}
    emp, err = authenticate_employee(data.get("code"), data.get("pin"))
    if err:
        return jsonify(ok=False, error=err), 401
    kind = data.get("kind")
    if kind not in KINDS:
        return jsonify(ok=False, error="不正な操作です"), 400

    now = now_utc().replace(second=0, microsecond=0)  # 打刻は分単位
    state = employee_state(emp, now)
    if kind not in ALLOWED_ACTIONS[state["status"]]:
        return jsonify(ok=False, error=f"現在「{STATUS_LABELS[state['status']]}」のため{KIND_LABELS[kind]}できません"), 409

    db.session.add(Punch(employee_id=emp.id, kind=kind, at=now, source="kiosk"))
    db.session.commit()
    state = employee_state(emp, now + timedelta(seconds=1))
    return jsonify(ok=True, message=f"{emp.name} さん　{KIND_LABELS[kind]} {fmt_time(now)}",
                   **_state_payload(emp, state))
