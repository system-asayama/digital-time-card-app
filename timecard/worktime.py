"""打刻データから勤務（シフト）を組み立て、労働時間を計算する。

DB に依存しない純粋なロジックだけを置き、単体テストしやすくしている。
打刻は kind（in / out / break_start / break_end）と at（日時）を持つ任意のオブジェクト。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

TZ = ZoneInfo(os.environ.get("APP_TIMEZONE", "Asia/Tokyo"))

IN = "in"
OUT = "out"
BREAK_START = "break_start"
BREAK_END = "break_end"
KINDS = (IN, OUT, BREAK_START, BREAK_END)
KIND_LABELS = {IN: "出勤", OUT: "退勤", BREAK_START: "休憩開始", BREAK_END: "休憩終了"}

STATUS_OFF = "off"
STATUS_WORKING = "working"
STATUS_ON_BREAK = "on_break"
STATUS_LABELS = {STATUS_OFF: "勤務外", STATUS_WORKING: "勤務中", STATUS_ON_BREAK: "休憩中"}
ALLOWED_ACTIONS = {
    STATUS_OFF: [IN],
    STATUS_WORKING: [BREAK_START, OUT],
    STATUS_ON_BREAK: [BREAK_END],
}

# 深夜労働（労基法37条4項）: 22:00〜翌5:00
NIGHT_START_HOUR = 22
NIGHT_END_HOUR = 5
# これより長く開いたままの勤務は「退勤打刻漏れ」とみなす
MAX_OPEN_SHIFT = timedelta(hours=int(os.environ.get("MAX_SHIFT_HOURS", "24")))

WEEKDAYS = "月火水木金土日"


def aware(dt: datetime | None) -> datetime | None:
    """tz 情報のない日時は UTC とみなす（SQLite はタイムゾーンを保持しないため）。"""
    if dt is None or dt.tzinfo is not None:
        return dt
    return dt.replace(tzinfo=timezone.utc)


def to_utc(dt: datetime) -> datetime:
    """DB へ保存・検索する日時は必ず UTC に揃える（SQLite はタイムゾーンを捨てて保存するため）。"""
    return aware(dt).astimezone(timezone.utc)


def to_local(dt: datetime) -> datetime:
    return aware(dt).astimezone(TZ)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class Shift:
    """出勤〜退勤の 1 回分の勤務。"""

    start: datetime | None = None
    end: datetime | None = None
    breaks: list[list] = field(default_factory=list)  # [[開始, 終了 or None], ...]
    issues: list[str] = field(default_factory=list)
    is_open: bool = False  # 現在進行中の勤務か

    @property
    def anchor(self) -> datetime:
        if self.start:
            return self.start
        if self.breaks:
            return self.breaks[0][0]
        return self.end

    @property
    def work_date(self) -> date:
        """勤務日 = 出勤した日（日付をまたぐ夜勤も出勤日に計上）。"""
        return to_local(self.anchor).date()

    @property
    def complete(self) -> bool:
        return self.start is not None and self.end is not None

    @property
    def on_break(self) -> bool:
        return bool(self.breaks) and self.breaks[-1][1] is None

    def _until(self, now: datetime | None) -> datetime | None:
        if self.end:
            return self.end
        if self.is_open:
            return now or now_utc()
        return None

    def work_intervals(self, now: datetime | None = None) -> list[tuple[datetime, datetime]]:
        end = self._until(now)
        if self.start is None or end is None:
            return []
        intervals = []
        cur = self.start
        for b_start, b_end in sorted(self.breaks, key=lambda b: b[0]):
            b_end = b_end or end
            b_start, b_end = max(b_start, cur), min(b_end, end)
            if b_end <= b_start:
                continue
            intervals.append((cur, b_start))
            cur = b_end
        if end > cur:
            intervals.append((cur, end))
        return [(s, e) for s, e in intervals if e > s]

    def worked_minutes(self, now: datetime | None = None) -> int:
        return int(sum((e - s).total_seconds() for s, e in self.work_intervals(now)) // 60)

    def break_minutes(self, now: datetime | None = None) -> int:
        end = self._until(now)
        total = 0.0
        for b_start, b_end in self.breaks:
            b_end = b_end or end
            if b_end and b_end > b_start:
                total += (b_end - b_start).total_seconds()
        return int(total // 60)

    def night_minutes(self, now: datetime | None = None) -> int:
        total = 0.0
        for s, e in self.work_intervals(now):
            ls, le = to_local(s), to_local(e)
            d = ls.date() - timedelta(days=1)
            while d <= le.date():
                ns = datetime.combine(d, time(NIGHT_START_HOUR), TZ)
                ne = datetime.combine(d + timedelta(days=1), time(NIGHT_END_HOUR), TZ)
                overlap = (min(le, ne) - max(ls, ns)).total_seconds()
                if overlap > 0:
                    total += overlap
                d += timedelta(days=1)
        return int(total // 60)

    def warnings(self) -> list[str]:
        """労基法34条の休憩時間チェック（完了した勤務のみ）。"""
        if not self.complete:
            return []
        worked, brk = self.worked_minutes(), self.break_minutes()
        if worked > 8 * 60 and brk < 60:
            return ["休憩不足（8時間超は60分以上）"]
        if worked > 6 * 60 and brk < 45:
            return ["休憩不足（6時間超は45分以上）"]
        return []


def build_shifts(punches, now: datetime | None = None) -> list[Shift]:
    """打刻を時刻順に並べ、状態遷移で勤務に組み立てる。打刻漏れは issues に記録する。"""
    now = now or now_utc()
    shifts: list[Shift] = []
    cur: Shift | None = None

    def ensure_shift() -> Shift:
        nonlocal cur
        if cur is None:
            cur = Shift(issues=["出勤打刻なし"])
            shifts.append(cur)
        return cur

    for p in sorted(punches, key=lambda p: (aware(p.at), getattr(p, "id", 0) or 0)):
        at = aware(p.at)
        if p.kind == IN:
            if cur is not None:
                cur.issues.append("退勤打刻なし")
            cur = Shift(start=at)
            shifts.append(cur)
        elif p.kind == BREAK_START:
            sh = ensure_shift()
            if sh.on_break:
                sh.breaks[-1][1] = at
                sh.issues.append("休憩終了打刻なし")
            sh.breaks.append([at, None])
        elif p.kind == BREAK_END:
            sh = ensure_shift()
            if sh.on_break:
                sh.breaks[-1][1] = at
            else:
                sh.issues.append("休憩開始打刻なし")
        elif p.kind == OUT:
            if cur is None:
                shifts.append(Shift(end=at, issues=["出勤打刻なし"]))
                continue
            if cur.on_break:
                cur.breaks[-1][1] = at
                cur.issues.append("休憩終了打刻なし")
            cur.end = at
            cur = None

    if cur is not None:
        if cur.start is not None and now - cur.start <= MAX_OPEN_SHIFT:
            cur.is_open = True
        else:
            cur.issues.append("退勤打刻なし")
    return shifts


def current_status(shifts: list[Shift]) -> str:
    if shifts and shifts[-1].is_open:
        return STATUS_ON_BREAK if shifts[-1].on_break else STATUS_WORKING
    return STATUS_OFF


def summarize_month(shifts: list[Shift], first: date, regular_minutes: int = 480,
                    hourly_wage: int | None = None, now: datetime | None = None) -> dict:
    """月次タイムカード（日ごとの行と合計）を作る。

    残業は 1 日単位で所定労働時間を超えた分。1 日に複数勤務がある場合は合算して判定する。
    """
    year, month = first.year, first.month
    next_first = date(year + (month == 12), month % 12 + 1, 1)
    by_date: dict[date, list[Shift]] = {}
    for sh in shifts:
        if first <= sh.work_date < next_first:
            by_date.setdefault(sh.work_date, []).append(sh)

    rows = []
    totals = dict(days=0, worked=0, overtime=0, night=0, breaks=0, issues=0)
    d = first
    while d < next_first:
        day_shifts = by_date.get(d, [])
        day_worked = 0
        if any(s.complete for s in day_shifts):
            totals["days"] += 1
        for i, sh in enumerate(day_shifts or [None]):
            row = dict(date=d, weekday=WEEKDAYS[d.weekday()], first_of_day=(i == 0), shift=sh)
            if sh is not None:
                counted = sh.complete
                worked = sh.worked_minutes(now) if (counted or sh.is_open) else None
                overtime = None
                if counted:
                    before = max(0, day_worked - regular_minutes)
                    day_worked += worked
                    overtime = max(0, day_worked - regular_minutes) - before
                issues = sh.issues + sh.warnings()
                row.update(
                    start=sh.start, end=sh.end, is_open=sh.is_open,
                    worked=worked, overtime=overtime,
                    breaks=sh.break_minutes(now) if (counted or sh.is_open) else None,
                    night=sh.night_minutes(now) if counted else None,
                    issues=issues,
                )
                if counted:
                    totals["worked"] += worked
                    totals["overtime"] += overtime
                    totals["night"] += row["night"]
                    totals["breaks"] += row["breaks"]
                totals["issues"] += len(issues)
            rows.append(row)
        d += timedelta(days=1)

    wage = None
    if hourly_wage:
        base = totals["worked"] * hourly_wage / 60
        premium = (totals["overtime"] + totals["night"]) * hourly_wage * 0.25 / 60
        wage = int(round(base + premium))
    totals["wage"] = wage
    return dict(rows=rows, totals=totals, first=first, next_first=next_first)


def fmt_minutes(m: int | None) -> str:
    if m is None:
        return ""
    return f"{m // 60}:{m % 60:02d}"


def fmt_time(dt: datetime | None, base: date | None = None) -> str:
    """HH:MM 表示。勤務日の翌日以降なら「翌」を付ける。"""
    if dt is None:
        return ""
    lt = to_local(dt)
    prefix = ""
    if base is not None and lt.date() > base:
        days = (lt.date() - base).days
        prefix = "翌" if days == 1 else f"+{days}日 "
    return prefix + lt.strftime("%H:%M")
