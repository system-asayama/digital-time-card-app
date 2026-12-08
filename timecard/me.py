"""従業員本人が自分のタイムカードを確認する画面。"""
from functools import wraps

from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for

from .models import CorrectionRequest, Employee, Punch, db
from .services import (REQUEST_ACTIONS, authenticate_employee, create_correction_request, local_day_start,
                       month_timecard, parse_month, punches_between, shift_month)
from .worktime import KINDS

bp = Blueprint("me", __name__, url_prefix="/me")


def employee_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        emp = db.session.get(Employee, session.get("employee_id") or 0)
        if emp is None or not emp.active:
            session.pop("employee_id", None)
            return redirect(url_for("me.login"))
        return view(emp, *args, **kwargs)

    return wrapper


@bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        emp, err = authenticate_employee(request.form.get("code"), request.form.get("pin"))
        if err:
            flash(err, "error")
        else:
            session["employee_id"] = emp.id
            return redirect(url_for("me.timecard"))
    return render_template("me/login.html")


@bp.post("/logout")
def logout():
    session.pop("employee_id", None)
    return redirect(url_for("me.login"))


@bp.get("/")
@employee_required
def timecard(emp):
    first = parse_month(request.args.get("month"))
    card = month_timecard(emp, first)
    punches = punches_between(emp.id, local_day_start(first), local_day_start(shift_month(first, 1)))
    pending_ids = {r.punch_id for r in CorrectionRequest.query.filter_by(employee_id=emp.id, status="pending")}
    requests = (CorrectionRequest.query.filter_by(employee_id=emp.id)
                .order_by(CorrectionRequest.created_at.desc()).limit(20).all())
    return render_template("me/timecard.html", emp=emp, card=card, punches=punches, pending_ids=pending_ids,
                           requests=requests, prev=shift_month(first, -1), next=shift_month(first, 1))


@bp.route("/requests/new", methods=["GET", "POST"])
@employee_required
def request_new(emp):
    """打刻修正の申請（追加・変更・削除）。"""
    src = request.form if request.method == "POST" else request.args
    action = src.get("action", "add")
    if action not in REQUEST_ACTIONS:
        abort(400)
    punch = None
    if action != "add":
        punch_id = src.get("punch_id", "")
        punch = db.session.get(Punch, int(punch_id)) if punch_id.isdigit() else None
        if punch is None or punch.employee_id != emp.id:
            abort(404)
    month = src.get("month", "")
    if request.method == "POST":
        req, err = create_correction_request(emp, action, src.get("punch_id"), src.get("kind"),
                                             src.get("at"), src.get("reason"))
        if err:
            flash(err, "error")
        else:
            db.session.commit()
            flash("修正を申請しました。管理者の承認後に反映されます。", "success")
            return redirect(url_for("me.timecard", month=month or None))
    return render_template("me/request_form.html", emp=emp, action=action, punch=punch, month=month,
                           form=request.form, KINDS=KINDS, REQUEST_ACTIONS=REQUEST_ACTIONS)


@bp.post("/requests/<int:req_id>/cancel")
@employee_required
def request_cancel(emp, req_id):
    req = db.session.get(CorrectionRequest, req_id)
    if req is None or req.employee_id != emp.id:
        abort(404)
    if req.status == "pending":
        req.status = "cancelled"
        db.session.commit()
        flash("申請を取り下げました", "success")
    return redirect(url_for("me.timecard", month=request.form.get("month") or None))
