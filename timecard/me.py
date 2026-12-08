"""従業員本人が自分のタイムカードを確認する画面。"""
from functools import wraps

from flask import Blueprint, flash, redirect, render_template, request, session, url_for

from .models import Employee, db
from .services import authenticate_employee, month_timecard, parse_month, shift_month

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
    return render_template("me/timecard.html", emp=emp, card=card,
                           prev=shift_month(first, -1), next=shift_month(first, 1))
