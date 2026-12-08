"""管理者画面: 従業員管理・打刻修正・月次集計・CSV 出力・操作履歴・設定。"""
import csv
import io
import re
from functools import wraps

from flask import (Blueprint, Response, abort, flash, g, redirect, render_template, request,
                   session, url_for)

from .models import AdminUser, AuditLog, CorrectionRequest, Employee, Punch, audit, db, get_setting, set_setting
from .services import (REQUEST_STATUSES, apply_correction_request, employee_state, local_day_start,
                       month_timecard, parse_month, parse_local_dt, pending_request_count, punches_between,
                       regular_minutes, shift_month)
from .worktime import KIND_LABELS, KINDS, STATUS_LABELS, TZ, fmt_minutes, fmt_time, now_utc, to_local

bp = Blueprint("admin", __name__, url_prefix="/admin")

PIN_RE = re.compile(r"^\d{4,8}$")


def admin_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        user = db.session.get(AdminUser, session.get("admin_id") or 0)
        if user is None:
            if AdminUser.query.count() == 0:
                return redirect(url_for("admin.setup"))
            return redirect(url_for("admin.login", next=request.path))
        g.admin = user
        g.pending_requests = pending_request_count()
        return view(*args, **kwargs)

    return wrapper


def _get_employee(emp_id: int) -> Employee:
    emp = db.session.get(Employee, emp_id)
    if emp is None:
        abort(404)
    return emp


# ---------- 認証 ----------

@bp.route("/setup", methods=["GET", "POST"])
def setup():
    """初回のみ: 最初の管理者アカウントを作成する。"""
    if AdminUser.query.count() > 0:
        return redirect(url_for("admin.login"))
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        pw = request.form.get("password") or ""
        if not username or len(pw) < 8:
            flash("ユーザー名と 8 文字以上のパスワードを入力してください", "error")
        elif pw != request.form.get("password2"):
            flash("パスワードが一致しません", "error")
        else:
            user = AdminUser(username=username)
            user.set_password(pw)
            db.session.add(user)
            if request.form.get("company_name"):
                set_setting("company_name", request.form["company_name"].strip())
            audit(username, "admin_setup", "初期管理者を作成")
            db.session.commit()
            session["admin_id"] = user.id
            flash("管理者を作成しました。次に従業員を登録しましょう。", "success")
            return redirect(url_for("admin.employees"))
    return render_template("admin/setup.html")


@bp.route("/login", methods=["GET", "POST"])
def login():
    if AdminUser.query.count() == 0:
        return redirect(url_for("admin.setup"))
    if request.method == "POST":
        user = AdminUser.query.filter_by(username=(request.form.get("username") or "").strip()).first()
        if user and user.check_password(request.form.get("password") or ""):
            session.clear()
            session["admin_id"] = user.id
            nxt = request.args.get("next") or ""
            return redirect(nxt if nxt.startswith("/admin") else url_for("admin.dashboard"))
        flash("ユーザー名またはパスワードが違います", "error")
    return render_template("admin/login.html")


@bp.post("/logout")
def logout():
    session.pop("admin_id", None)
    return redirect(url_for("admin.login"))


# ---------- ダッシュボード ----------

@bp.get("/")
@admin_required
def dashboard():
    now = now_utc()
    rows = []
    counts = {k: 0 for k in STATUS_LABELS}
    for emp in Employee.query.filter_by(active=True).order_by(Employee.code).all():
        st = employee_state(emp, now)
        counts[st["status"]] += 1
        first_in = next((p.at for p in st["today_punches"] if p.kind == "in"), None)
        last_out = next((p.at for p in reversed(st["today_punches"]) if p.kind == "out"), None)
        rows.append(dict(emp=emp, status=st["status"], first_in=first_in, last_out=last_out))
    return render_template("admin/dashboard.html", rows=rows, counts=counts,
                           today=now.astimezone(TZ).date())


# ---------- 従業員 ----------

@bp.get("/employees")
@admin_required
def employees():
    emps = Employee.query.order_by(Employee.active.desc(), Employee.code).all()
    return render_template("admin/employees.html", employees=emps)


@bp.route("/employees/new", methods=["GET", "POST"])
@bp.route("/employees/<int:emp_id>/edit", methods=["GET", "POST"])
@admin_required
def employee_form(emp_id=None):
    emp = _get_employee(emp_id) if emp_id else None
    if request.method == "POST":
        code = (request.form.get("code") or "").strip()
        name = (request.form.get("name") or "").strip()
        pin = (request.form.get("pin") or "").strip()
        wage = (request.form.get("hourly_wage") or "").strip()
        errors = []
        if not re.fullmatch(r"[0-9A-Za-z\-_]{1,20}", code):
            errors.append("社員番号は英数字 20 文字以内で入力してください")
        elif Employee.query.filter(Employee.code == code, Employee.id != (emp.id if emp else 0)).first():
            errors.append("その社員番号は既に使われています")
        if not name:
            errors.append("氏名を入力してください")
        if (emp is None or pin) and not PIN_RE.match(pin):
            errors.append("PIN は 4〜8 桁の数字で入力してください")
        if wage and not wage.isdigit():
            errors.append("時給は数字で入力してください")
        if errors:
            for e in errors:
                flash(e, "error")
        else:
            is_new = emp is None
            if is_new:
                emp = Employee(code=code, name=name)
                db.session.add(emp)
            emp.code, emp.name = code, name
            emp.hourly_wage = int(wage) if wage else None
            emp.active = request.form.get("active", "1") == "1"
            if pin:
                emp.set_pin(pin)
                emp.failed_attempts, emp.locked_until = 0, None
            audit(g.admin.username, "employee_create" if is_new else "employee_update",
                  f"{code} {name}" + ("（PIN 変更）" if pin and not is_new else ""))
            db.session.commit()
            flash(f"{name} さんを{'登録' if is_new else '更新'}しました", "success")
            return redirect(url_for("admin.employees"))
    return render_template("admin/employee_form.html", emp=emp, form=request.form)


# ---------- タイムカード・打刻修正 ----------

@bp.get("/employees/<int:emp_id>/timecard")
@admin_required
def timecard(emp_id):
    emp = _get_employee(emp_id)
    first = parse_month(request.args.get("month"))
    card = month_timecard(emp, first)
    punches = punches_between(emp.id, local_day_start(first), local_day_start(shift_month(first, 1)))
    return render_template("admin/timecard.html", emp=emp, card=card, punches=punches,
                           prev=shift_month(first, -1), next=shift_month(first, 1), KINDS=KINDS)


def _punch_desc(p: Punch) -> str:
    return f"{p.employee.code} {p.employee.name} {KIND_LABELS[p.kind]} {to_local(p.at):%Y-%m-%d %H:%M}"


@bp.post("/employees/<int:emp_id>/punches")
@admin_required
def punch_add(emp_id):
    emp = _get_employee(emp_id)
    at = parse_local_dt(request.form.get("at"))
    kind = request.form.get("kind")
    note = (request.form.get("note") or "").strip()[:200]
    if at is None or kind not in KINDS:
        flash("日時と種類を正しく入力してください", "error")
    elif not note:
        flash("修正理由を入力してください", "error")
    else:
        p = Punch(employee=emp, kind=kind, at=at, source="admin", note=note)
        db.session.add(p)
        audit(g.admin.username, "punch_add", f"{_punch_desc(p)}／理由: {note}")
        db.session.commit()
        flash("打刻を追加しました", "success")
    return redirect(url_for("admin.timecard", emp_id=emp.id, month=request.form.get("month")))


@bp.post("/punches/<int:punch_id>")
@admin_required
def punch_update(punch_id):
    p = db.session.get(Punch, punch_id) or abort(404)
    at = parse_local_dt(request.form.get("at"))
    kind = request.form.get("kind")
    note = (request.form.get("note") or "").strip()[:200]
    if at is None or kind not in KINDS:
        flash("日時と種類を正しく入力してください", "error")
    elif not note:
        flash("修正理由を入力してください", "error")
    else:
        before = _punch_desc(p)
        p.at, p.kind, p.note, p.source = at, kind, note, "admin"
        audit(g.admin.username, "punch_update", f"{before} → {_punch_desc(p)}／理由: {note}")
        db.session.commit()
        flash("打刻を修正しました", "success")
    return redirect(url_for("admin.timecard", emp_id=p.employee_id, month=request.form.get("month")))


@bp.post("/punches/<int:punch_id>/delete")
@admin_required
def punch_delete(punch_id):
    p = db.session.get(Punch, punch_id) or abort(404)
    emp_id = p.employee_id
    note = (request.form.get("note") or "").strip()[:200] or "（理由未入力）"
    audit(g.admin.username, "punch_delete", f"{_punch_desc(p)}／理由: {note}")
    db.session.delete(p)
    db.session.commit()
    flash("打刻を削除しました", "success")
    return redirect(url_for("admin.timecard", emp_id=emp_id, month=request.form.get("month")))


# ---------- 打刻修正の申請 ----------

@bp.get("/requests")
@admin_required
def requests_list():
    status = request.args.get("status", "pending")
    q = CorrectionRequest.query
    if status in REQUEST_STATUSES:
        q = q.filter_by(status=status)
    order = CorrectionRequest.created_at.asc() if status == "pending" else CorrectionRequest.created_at.desc()
    return render_template("admin/requests.html", reqs=q.order_by(order).limit(300).all(), status=status)


def _safe_next() -> str:
    nxt = request.form.get("next") or ""
    return nxt if nxt.startswith("/admin") else url_for("admin.requests_list")


def _get_request(req_id: int) -> CorrectionRequest:
    req = db.session.get(CorrectionRequest, req_id)
    if req is None:
        abort(404)
    return req


@bp.post("/requests/<int:req_id>/approve")
@admin_required
def request_approve(req_id):
    req = _get_request(req_id)
    err = apply_correction_request(req, g.admin.username)
    if err:
        db.session.rollback()
        flash(err, "error")
    else:
        req.review_comment = (request.form.get("comment") or "").strip()[:200] or None
        db.session.commit()
        flash(f"{req.employee.name} さんの申請を承認し、打刻に反映しました", "success")
    return redirect(_safe_next())


@bp.post("/requests/<int:req_id>/reject")
@admin_required
def request_reject(req_id):
    req = _get_request(req_id)
    comment = (request.form.get("comment") or "").strip()[:200]
    if req.status != "pending":
        flash("この申請は処理済みです", "error")
    elif not comment:
        flash("却下する場合は理由をコメントに入力してください", "error")
    else:
        req.status, req.reviewer, req.reviewed_at, req.review_comment = "rejected", g.admin.username, now_utc(), comment
        audit(g.admin.username, "request_reject",
              f"申請#{req.id} 却下: {req.employee.code} {req.employee.name}／コメント: {comment}")
        db.session.commit()
        flash(f"{req.employee.name} さんの申請を却下しました", "success")
    return redirect(_safe_next())


# ---------- 月次集計・CSV ----------

def _summary_rows(first):
    rows = []
    for emp in Employee.query.order_by(Employee.code).all():
        card = month_timecard(emp, first)
        if emp.active or card["totals"]["days"]:
            rows.append(dict(emp=emp, totals=card["totals"]))
    return rows


@bp.get("/summary")
@admin_required
def summary():
    first = parse_month(request.args.get("month"))
    return render_template("admin/summary.html", rows=_summary_rows(first), first=first,
                           prev=shift_month(first, -1), next=shift_month(first, 1))


def _csv_response(filename: str, header: list, rows: list) -> Response:
    buf = io.StringIO()
    buf.write("﻿")  # Excel で文字化けしないよう BOM 付き UTF-8
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(rows)
    return Response(buf.getvalue(), mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f"attachment; filename={filename}"})


@bp.get("/summary.csv")
@admin_required
def summary_csv():
    first = parse_month(request.args.get("month"))
    rows = [[r["emp"].code, r["emp"].name, r["totals"]["days"], fmt_minutes(r["totals"]["worked"]),
             fmt_minutes(r["totals"]["overtime"]), fmt_minutes(r["totals"]["night"]),
             fmt_minutes(r["totals"]["breaks"]), r["totals"]["issues"], r["totals"]["wage"] or ""]
            for r in _summary_rows(first)]
    return _csv_response(f"summary_{first:%Y-%m}.csv",
                         ["社員番号", "氏名", "出勤日数", "実働時間", "残業時間", "深夜時間", "休憩時間",
                          "要確認", "給与概算(円)"], rows)


@bp.get("/employees/<int:emp_id>/timecard.csv")
@admin_required
def timecard_csv(emp_id):
    emp = _get_employee(emp_id)
    first = parse_month(request.args.get("month"))
    card = month_timecard(emp, first)
    rows = []
    for r in card["rows"]:
        sh = r["shift"]
        rows.append([
            r["date"].isoformat(), r["weekday"],
            fmt_time(r.get("start"), r["date"]) if sh else "",
            ("勤務中" if r.get("is_open") else fmt_time(r.get("end"), r["date"])) if sh else "",
            fmt_minutes(r.get("breaks")), fmt_minutes(r.get("worked")),
            fmt_minutes(r.get("overtime")), fmt_minutes(r.get("night")),
            " / ".join(r.get("issues") or []),
        ])
    return _csv_response(f"timecard_{emp.code}_{first:%Y-%m}.csv",
                         ["日付", "曜日", "出勤", "退勤", "休憩", "実働", "残業", "深夜", "備考"], rows)


# ---------- 操作履歴・設定 ----------

@bp.get("/audit")
@admin_required
def audit_log():
    logs = AuditLog.query.order_by(AuditLog.at.desc()).limit(500).all()
    return render_template("admin/audit.html", logs=logs)


@bp.route("/settings", methods=["GET", "POST"])
@admin_required
def settings():
    if request.method == "POST":
        hours = request.form.get("regular_hours", "8")
        try:
            minutes = int(round(float(hours) * 60))
            assert 60 <= minutes <= 24 * 60
        except (ValueError, AssertionError):
            flash("所定労働時間は 1〜24 の数値で入力してください", "error")
            return redirect(url_for("admin.settings"))
        set_setting("company_name", (request.form.get("company_name") or "").strip())
        set_setting("regular_minutes", minutes)

        new_pw = request.form.get("new_password") or ""
        if new_pw:
            if len(new_pw) < 8:
                flash("新しいパスワードは 8 文字以上にしてください", "error")
                return redirect(url_for("admin.settings"))
            g.admin.set_password(new_pw)
            audit(g.admin.username, "admin_password", "管理者パスワードを変更")
        audit(g.admin.username, "settings_update", f"会社名/所定労働時間={minutes}分")
        db.session.commit()
        flash("設定を保存しました", "success")
        return redirect(url_for("admin.settings"))
    return render_template("admin/settings.html", company=get_setting("company_name", ""),
                           regular_hours=regular_minutes() / 60)
