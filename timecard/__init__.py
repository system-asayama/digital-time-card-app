import logging
import os
import secrets
import time

from flask import Flask, abort, request, session
from sqlalchemy.exc import OperationalError

from .models import db, get_setting, set_setting
from .worktime import KIND_LABELS, STATUS_LABELS, TZ, fmt_minutes, fmt_time, to_local

log = logging.getLogger(__name__)


def _database_url() -> str:
    url = os.environ.get("DATABASE_URL", "sqlite:///timecard.db")
    # Heroku 等の古い表記に対応
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    # ドライバ未指定時、SQLAlchemy 2.1 以降は psycopg(3) を使うため、同梱の psycopg2 を明示する
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg2://" + url[len("postgresql://"):]
    return url


def _init_db(app, retries: int = 30):
    """DB コンテナの起動を待ちながらテーブルを作成する。"""
    for attempt in range(1, retries + 1):
        try:
            with app.app_context():
                db.create_all()
            return
        except OperationalError:
            if attempt == retries:
                raise
            log.warning("DB not ready (attempt %d/%d), retrying...", attempt, retries)
            time.sleep(1)


def _secret_key(app) -> str:
    key = os.environ.get("SECRET_KEY")
    if key:
        return key
    # 未設定なら DB に生成して保存（再起動してもログインが切れないように）
    with app.app_context():
        key = get_setting("secret_key")
        if not key:
            key = secrets.token_urlsafe(48)
            set_setting("secret_key", key)
            db.session.commit()
    return key


def csrf_token() -> str:
    if "_csrf" not in session:
        session["_csrf"] = secrets.token_urlsafe(32)
    return session["_csrf"]


def create_app(config: dict | None = None) -> Flask:
    app = Flask(__name__)
    app.config.update(
        SQLALCHEMY_DATABASE_URI=_database_url(),
        SQLALCHEMY_ENGINE_OPTIONS={"pool_pre_ping": True},
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("SESSION_COOKIE_SECURE", "0") == "1",
    )
    if config:
        app.config.update(config)

    db.init_app(app)
    _init_db(app)
    if not app.config.get("SECRET_KEY"):
        app.config["SECRET_KEY"] = _secret_key(app)

    @app.before_request
    def _check_csrf():
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            token = request.form.get("_csrf") or request.headers.get("X-CSRF-Token") or ""
            expected = session.get("_csrf") or ""
            if not expected or not secrets.compare_digest(token, expected):
                abort(400, "セッションの有効期限が切れました。ページを再読み込みしてください。")

    @app.context_processor
    def _inject():
        from .services import REQUEST_ACTIONS, REQUEST_STATUSES, company_name

        return dict(csrf_token=csrf_token, company_name=company_name(),
                    KIND_LABELS=KIND_LABELS, STATUS_LABELS=STATUS_LABELS, APP_TZ=TZ.key,
                    REQUEST_ACTIONS=REQUEST_ACTIONS, REQUEST_STATUSES=REQUEST_STATUSES)

    app.add_template_filter(fmt_minutes, "hm")
    app.add_template_filter(fmt_time, "hhmm")
    app.add_template_filter(lambda dt: to_local(dt).strftime("%Y-%m-%d %H:%M") if dt else "", "localdt")
    app.add_template_filter(lambda dt: to_local(dt).strftime("%Y-%m-%dT%H:%M") if dt else "", "inputdt")
    app.add_template_filter(lambda n: f"{n:,}" if n is not None else "", "yen")
    app.add_template_filter(lambda dt: to_local(dt).strftime("%Y-%m") if dt else None, "ym")

    from .admin import bp as admin_bp
    from .kiosk import bp as kiosk_bp
    from .me import bp as me_bp

    app.register_blueprint(kiosk_bp)
    app.register_blueprint(me_bp)
    app.register_blueprint(admin_bp)

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    return app
