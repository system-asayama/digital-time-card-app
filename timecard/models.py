from datetime import datetime, timezone

from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import check_password_hash, generate_password_hash

db = SQLAlchemy()


def utcnow():
    return datetime.now(timezone.utc)


class Employee(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(20), unique=True, nullable=False)  # 社員番号
    name = db.Column(db.String(100), nullable=False)
    pin_hash = db.Column(db.String(255), nullable=False)
    hourly_wage = db.Column(db.Integer)  # 時給（任意・給与概算用）
    active = db.Column(db.Boolean, default=True, nullable=False)
    failed_attempts = db.Column(db.Integer, default=0, nullable=False)
    locked_until = db.Column(db.DateTime(timezone=True))
    created_at = db.Column(db.DateTime(timezone=True), default=utcnow, nullable=False)

    punches = db.relationship("Punch", back_populates="employee", cascade="all, delete-orphan")

    def set_pin(self, pin: str):
        self.pin_hash = generate_password_hash(pin)

    def check_pin(self, pin: str) -> bool:
        return check_password_hash(self.pin_hash, pin)


class Punch(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employee.id"), nullable=False, index=True)
    kind = db.Column(db.String(20), nullable=False)  # in / out / break_start / break_end
    at = db.Column(db.DateTime(timezone=True), nullable=False, index=True)
    source = db.Column(db.String(10), default="kiosk", nullable=False)  # kiosk / admin
    note = db.Column(db.String(200))
    created_at = db.Column(db.DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at = db.Column(db.DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    employee = db.relationship("Employee", back_populates="punches")


class AdminUser(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(50), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), default=utcnow, nullable=False)

    def set_password(self, pw: str):
        self.password_hash = generate_password_hash(pw)

    def check_password(self, pw: str) -> bool:
        return check_password_hash(self.password_hash, pw)


class AuditLog(db.Model):
    """打刻の修正・従業員の変更などの操作履歴（改ざん防止・説明責任のため）。"""

    id = db.Column(db.Integer, primary_key=True)
    at = db.Column(db.DateTime(timezone=True), default=utcnow, nullable=False, index=True)
    actor = db.Column(db.String(100), nullable=False)
    action = db.Column(db.String(50), nullable=False)
    detail = db.Column(db.Text)


class Setting(db.Model):
    key = db.Column(db.String(50), primary_key=True)
    value = db.Column(db.Text)


def get_setting(key: str, default=None):
    row = db.session.get(Setting, key)
    return row.value if row else default


def set_setting(key: str, value):
    row = db.session.get(Setting, key)
    if row is None:
        db.session.add(Setting(key=key, value=str(value)))
    else:
        row.value = str(value)


def audit(actor: str, action: str, detail: str = ""):
    db.session.add(AuditLog(actor=actor, action=action, detail=detail))


class CorrectionRequest(db.Model):
    """従業員からの打刻修正の申請。管理者が承認すると打刻に反映される。

    action: add（打刻の追加）/ update（既存打刻の変更）/ delete（既存打刻の削除）
    status: pending（承認待ち）/ approved（承認）/ rejected（却下）/ cancelled（取り下げ）
    """

    id = db.Column(db.Integer, primary_key=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employee.id"), nullable=False, index=True)
    action = db.Column(db.String(10), nullable=False)
    punch_id = db.Column(db.Integer, db.ForeignKey("punch.id", ondelete="SET NULL"))
    # 申請時点の元の打刻（変更・削除のとき。打刻がその後消えても内容を残すため）
    orig_kind = db.Column(db.String(20))
    orig_at = db.Column(db.DateTime(timezone=True))
    # 希望する打刻（追加・変更のとき）
    kind = db.Column(db.String(20))
    at = db.Column(db.DateTime(timezone=True))
    reason = db.Column(db.String(200), nullable=False)
    status = db.Column(db.String(10), default="pending", nullable=False, index=True)
    created_at = db.Column(db.DateTime(timezone=True), default=utcnow, nullable=False)
    reviewed_at = db.Column(db.DateTime(timezone=True))
    reviewer = db.Column(db.String(50))
    review_comment = db.Column(db.String(200))

    employee = db.relationship("Employee")
    punch = db.relationship("Punch")

    @property
    def moves_date(self) -> bool:
        """変更で打刻の日付が変わるか（対象の打刻を取り違えた申請に気づけるように）。"""
        from .worktime import to_local

        return (self.action == "update" and self.orig_at is not None and self.at is not None
                and to_local(self.orig_at).date() != to_local(self.at).date())
