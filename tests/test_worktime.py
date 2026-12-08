from dataclasses import dataclass
from datetime import date, datetime, timedelta

from timecard.worktime import (BREAK_END, BREAK_START, IN, OUT, STATUS_OFF, STATUS_ON_BREAK,
                               STATUS_WORKING, TZ, build_shifts, current_status, summarize_month)


@dataclass
class P:
    kind: str
    at: datetime
    id: int = 0


def t(day, hh, mm=0, month=12):
    return datetime(2026, month, day, hh, mm, tzinfo=TZ)


NOW = t(31, 23, 59)


def test_normal_day():
    shifts = build_shifts([P(IN, t(1, 9)), P(BREAK_START, t(1, 12)), P(BREAK_END, t(1, 13)), P(OUT, t(1, 18))], NOW)
    assert len(shifts) == 1
    sh = shifts[0]
    assert sh.worked_minutes() == 8 * 60
    assert sh.break_minutes() == 60
    assert sh.night_minutes() == 0
    assert sh.issues == [] and sh.warnings() == []


def test_overnight_shift_counts_on_start_date_with_night_minutes():
    shifts = build_shifts([P(IN, t(5, 20)), P(OUT, t(6, 6))], NOW)
    sh = shifts[0]
    assert sh.work_date == date(2026, 12, 5)
    assert sh.worked_minutes() == 10 * 60
    assert sh.night_minutes() == 7 * 60  # 22:00〜05:00
    assert sh.warnings()  # 10 時間勤務で休憩なし


def test_break_excluded_from_night():
    shifts = build_shifts([P(IN, t(5, 21)), P(BREAK_START, t(5, 23)), P(BREAK_END, t(5, 23, 30)), P(OUT, t(6, 1))], NOW)
    assert shifts[0].night_minutes() == 150


def test_missing_out_is_flagged_when_next_in_arrives():
    shifts = build_shifts([P(IN, t(1, 9)), P(IN, t(2, 9)), P(OUT, t(2, 17))], NOW)
    assert "退勤打刻なし" in shifts[0].issues
    assert not shifts[0].complete
    assert shifts[1].worked_minutes() == 8 * 60


def test_status_transitions():
    now = t(1, 12, 30)
    assert current_status(build_shifts([], now)) == STATUS_OFF
    assert current_status(build_shifts([P(IN, t(1, 9))], now)) == STATUS_WORKING
    assert current_status(build_shifts([P(IN, t(1, 9)), P(BREAK_START, t(1, 12))], now)) == STATUS_ON_BREAK
    assert current_status(build_shifts([P(IN, t(1, 9)), P(OUT, t(1, 12))], now)) == STATUS_OFF


def test_stale_open_shift_becomes_off():
    shifts = build_shifts([P(IN, t(1, 9))], t(3, 9))
    assert current_status(shifts) == STATUS_OFF
    assert "退勤打刻なし" in shifts[0].issues


def test_month_summary_daily_overtime_across_two_shifts():
    punches = [
        P(IN, t(1, 6)), P(OUT, t(1, 11)),        # 5h
        P(IN, t(1, 13)), P(OUT, t(1, 18)),       # 5h → 1 日 10h → 残業 2h
        P(IN, t(2, 9)), P(BREAK_START, t(2, 12)), P(BREAK_END, t(2, 13)), P(OUT, t(2, 17)),  # 7h
    ]
    card = summarize_month(build_shifts(punches, NOW), date(2026, 12, 1), 480, hourly_wage=1000, now=NOW)
    tot = card["totals"]
    assert tot["days"] == 2
    assert tot["worked"] == 17 * 60
    assert tot["overtime"] == 2 * 60
    assert tot["wage"] == 17000 + 500  # 残業 2h × 1000 × 25%
    assert len(card["rows"]) == 31 + 1  # 12/1 は 2 行


def test_shift_from_previous_month_not_counted():
    punches = [P(IN, t(30, 22, month=11)), P(OUT, t(1, 6))]
    card = summarize_month(build_shifts(punches, NOW), date(2026, 12, 1), now=NOW)
    assert card["totals"]["worked"] == 0
