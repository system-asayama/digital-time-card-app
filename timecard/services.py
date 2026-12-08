"""DB と計算ロジックをつなぐ処理。"""
from datetime import date, datetime, time, timedelta

from .models import Employee, Punch, db, get_setting
from .worktime import TZ, aware, build_shifts, current_status, now_utc, summarize_month, to_utc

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
