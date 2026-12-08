"""DB と計算ロジックをつなぐ処理。"""
from datetime import date, datetime, time, timedelta

from .models import CorrectionRequest, Employee, Punch, audit, db, get_setting
from .worktime import (KIND_LABELS, KINDS, TZ, aware, build_shifts, current_status, now_utc, summarize_month,
                       to_local, to_utc)

LOCK_THRESHOLD = 5
LOCK_MINUTES = 5


def regular_minutes() -> int:
    try:
        return int(get_setting("regular_minutes", 480))
    except (TypeError, ValueError):
        return 480


def company_name() -> str:
    return get_setting("company_name", "") or "デジタルタイムカード"


def local_day_start(d: date) -> datetime:
    return datetime.combine(d, time(0), TZ)


def parse_month(value: str | None) -> date:
    """'2026-12' → date(2026, 12, 1)。不正値は今月。"""
    if value:
        try:
            y, m = value.split("-")
            return date(int(y), int(m), 1)
        except ValueError:
            pass
    today = now_utc().astimezone(TZ).date()
    return today.replace(day=1)


def shift_month(first: date, delta: int) -> date:
    idx = first.year * 12 + first.month - 1 + delta
    return date(idx // 12, idx % 12 + 1, 1)


def punches_between(employee_id: int, start: datetime, end: datetime):
    return (
        Punch.query.filter(Punch.employee_id == employee_id, Punch.at >= to_utc(start), Punch.at < to_utc(end))
        .order_by(Punch.at, Punch.id)
        .all()
    )


def employee_shifts(employee_id: int, start_date: date, end_date: date, now=None):
    # 日付をまたぐ勤務を正しく組み立てるため前後 2 日分を余分に読む
    start = local_day_start(start_date - timedelta(days=2))
    end = local_day_start(end_date + timedelta(days=2))
    return build_shifts(punches_between(employee_id, start, end), now)


def month_timecard(employee: Employee, first: date, now=None) -> dict:
    next_first = shift_month(first, 1)
    shifts = employee_shifts(employee.id, first, next_first, now)
    return summarize_month(shifts, first, regular_minutes(), employee.hourly_wage, now)


def employee_state(employee: Employee, now=None) -> dict:
    now = now or now_utc()
    today = now.astimezone(TZ).date()
    shifts = employee_shifts(employee.id, today - timedelta(days=1), today + timedelta(days=1), now)
    status = current_status(shifts)
    today_punches = punches_between(employee.id, local_day_start(today), local_day_start(today + timedelta(days=1)))
    return dict(status=status, shifts=shifts, today_punches=today_punches)


def authenticate_employee(code: str, pin: str):
    """社員番号と PIN で認証。連続失敗でロックする。戻り値: (employee or None, エラーメッセージ)"""
    emp = Employee.query.filter_by(code=(code or "").strip()).first()
    if emp is None or not emp.active:
        return None, "社員番号または PIN が違います"
    now = now_utc()
    locked_until = emp.locked_until
    if locked_until is not None and aware(locked_until) > now:
        return None, f"PIN の入力ミスが続いたためロック中です（{LOCK_MINUTES}分後に再試行）"
    if not emp.check_pin(pin or ""):
        emp.failed_attempts += 1
        if emp.failed_attempts >= LOCK_THRESHOLD:
            emp.locked_until = now + timedelta(minutes=LOCK_MINUTES)
            emp.failed_attempts = 0
        db.session.commit()
        return None, "社員番号または PIN が違います"
    if emp.failed_attempts or emp.locked_until:
        emp.failed_attempts = 0
        emp.locked_until = None
        db.session.commit()
    return emp, None


# ---------- 打刻修正の申請 ----------

REQUEST_ACTIONS = {"add": "追加", "update": "変更", "delete": "削除"}
REQUEST_STATUSES = {"pending": "承認待ち", "approved": "承認済み", "rejected": "却下", "cancelled": "取り下げ"}


def parse_local_dt(value: str | None):
    """フォームの 'YYYY-MM-DDTHH:MM'（アプリのタイムゾーン）を UTC の日時に変換。"""
    try:
        return to_utc(datetime.strptime(value or "", "%Y-%m-%dT%H:%M").replace(tzinfo=TZ))
    except ValueError:
        return None


def pending_request_count() -> int:
    return CorrectionRequest.query.filter_by(status="pending").count()


def create_correction_request(emp: Employee, action: str, punch_id, kind, at_value, reason):
    """申請を作成する。戻り値: (CorrectionRequest or None, エラーメッセージ)"""
    reason = (reason or "").strip()[:200]
    if action not in REQUEST_ACTIONS:
        return None, "申請の種類が不正です"
    if not reason:
        return None, "理由を入力してください"

    req = CorrectionRequest(employee_id=emp.id, action=action, reason=reason)
    if action in ("update", "delete"):
        punch = db.session.get(Punch, int(punch_id)) if str(punch_id or "").isdigit() else None
        if punch is None or punch.employee_id != emp.id:
            return None, "対象の打刻が見つかりません"
        if CorrectionRequest.query.filter_by(punch_id=punch.id, status="pending").first():
            return None, "この打刻には承認待ちの申請があります"
        req.punch_id, req.orig_kind, req.orig_at = punch.id, punch.kind, punch.at
    if action in ("add", "update"):
        at = parse_local_dt(at_value)
        if at is None or kind not in KINDS:
            return None, "日時と種類を正しく入力してください"
        if at > now_utc():
            return None, "未来の日時は申請できません"
        if action == "update" and kind == req.orig_kind and at == aware(req.orig_at):
            return None, "変更内容が元の打刻と同じです"
        req.kind, req.at = kind, at
    db.session.add(req)
    return req, None


def apply_correction_request(req, reviewer: str):
    """承認して打刻に反映する。戻り値: エラーメッセージ（成功時 None）"""
    if req.status != "pending":
        return "この申請は処理済みです"
    who = f"{req.employee.code} {req.employee.name}"
    note = f"申請#{req.id}: {req.reason}"[:200]
    if req.action == "add":
        punch = Punch(employee_id=req.employee_id, kind=req.kind, at=req.at, source="request", note=note)
        db.session.add(punch)
        db.session.flush()
        req.punch_id = punch.id
        detail = f"{who} {KIND_LABELS[req.kind]} {to_local(req.at):%Y-%m-%d %H:%M} を追加"
    else:
        punch = req.punch
        if punch is None:
            return "対象の打刻が既に削除されています。却下してください"
        before = f"{KIND_LABELS[punch.kind]} {to_local(punch.at):%Y-%m-%d %H:%M}"
        if req.action == "update":
            punch.kind, punch.at, punch.source, punch.note = req.kind, req.at, "request", note
            detail = f"{who} {before} → {KIND_LABELS[req.kind]} {to_local(req.at):%Y-%m-%d %H:%M}"
        else:
            req.punch_id = None
            db.session.delete(punch)
            detail = f"{who} {before} を削除"
    req.status, req.reviewer, req.reviewed_at = "approved", reviewer, now_utc()
    audit(reviewer, "request_approve", f"申請#{req.id} 承認: {detail}／理由: {req.reason}")
    return None
