"""Page routes: render Jinja2 templates.

Live and demo share the same rendering helpers; only the ``account`` filter
differs. That keeps the two views visually identical and avoids a second copy
of every query.
"""

import json
import logging
import math
import os
import secrets
from datetime import datetime, timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import (
    EXCHANGE_LABELS, SUPPORTED_EXCHANGES, get_login_password, get_settings,
)
from app import backtest as backtest_service
from app import reports as report_service
from app import risk as risk_service
from app.models import (
    BacktestRun, EquitySnapshot, ExchangeCredential, Position, Strategy, StrategyLog,
    SystemConfig, Trade, get_db,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["pages"])

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))
templates.env.globals["fmt_price"] = report_service.fmt_price
templates.env.globals["strategy_label"] = report_service.strategy_label

LIVE = "live"
DEMO = "demo"


# ─── Template helpers ────────────────────────────────

def _action_badge_class(action: str) -> str:
    mapping = {
        "long": "badge badge-action-long",
        "short": "badge badge-action-short",
        "close_long": "badge badge-action-close_long",
        "close_short": "badge badge-action-close_short",
        "hold": "badge badge-action-hold",
    }
    return mapping.get(action, "badge bg-light text-dark")


def _action_label(action: str) -> str:
    mapping = {
        "long": "做多", "short": "做空",
        "close_long": "平多", "close_short": "平空",
        "hold": "持有",
    }
    return mapping.get(action, action or "-")


def _strategy_name_map(db: Session) -> dict:
    strategies = db.query(Strategy.id, Strategy.name).all()
    return {s.id: s.name for s in strategies}


def _default_prompt_text() -> str:
    """Prompt body a brand-new strategy starts with.

    The strategy documents under ``strategies/`` are the only prompt library:
    no separate template files are read. This built-in text is just the empty
    starting point, and the editor's "从策略文档选择" copies a real document over
    it when the operator prefers one of them.
    """
    from app.routers.strategies import DEFAULT_PROMPT_TEMPLATE

    return DEFAULT_PROMPT_TEMPLATE


def _fmt_bj_time(dt: datetime | None, fmt: str = "%m-%d %H:%M:%S") -> str:
    """Format a stored UTC datetime as Beijing time."""
    if not dt:
        return "-"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(ZoneInfo("Asia/Shanghai")).strftime(fmt)


def _safe_next(target: str, fallback: str = "/") -> str:
    """Only allow same-origin absolute paths (blocks //evil.com redirects)."""
    if not target or not target.startswith("/"):
        return fallback
    if target.startswith("//") or target.startswith("/\\"):
        return fallback
    parts = urlsplit(target)
    if parts.scheme or parts.netloc:
        return fallback
    return target


def _default_home_path(db: Session) -> str:
    """Home page for the configured default account (/demo or /overview)."""
    cfg = db.query(SystemConfig).first()
    default_account = (cfg.default_account if cfg else None) or DEMO
    return "/demo" if default_account == DEMO else "/overview"


def _account_from_scope(request: Request, account: str | None = None) -> str:
    """Resolve the account for a page: explicit query wins, else the path."""
    if account in (LIVE, DEMO):
        return account
    if request.url.path.startswith("/demo"):
        return DEMO
    return LIVE


def _equity_payload(db: Session, account: str, limit: int = 288) -> tuple[list, str]:
    rows = (
        db.query(EquitySnapshot)
        .filter(EquitySnapshot.account == account)
        .order_by(EquitySnapshot.timestamp.desc())
        .limit(limit)
        .all()
    )[::-1]
    payload = [
        {"timestamp": _fmt_bj_time(e.timestamp, "%Y-%m-%d %H:%M"), "total_equity": e.total_equity}
        for e in rows
    ]
    return rows, json.dumps(payload, ensure_ascii=False)


# ─── Auth ────────────────────────────────────────────

@router.get("/login")
def login_page(request: Request, next: str | None = None,
               db: Session = Depends(get_db)):
    home = _default_home_path(db)
    target = _safe_next(next or home, home)
    if request.session.get("user"):
        return RedirectResponse(url=target, status_code=303)
    return templates.TemplateResponse("login.html", {
        "request": request,
        "next": target,
        "error": "",
    })


@router.post("/login")
def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    next: str | None = Form(None),
    db: Session = Depends(get_db),
):
    settings = get_settings()
    expected_user = settings.app_username or "admin"
    expected_pass = get_login_password()
    home = _default_home_path(db)
    target = _safe_next(next or home, home)

    if username == expected_user and expected_pass and \
            secrets.compare_digest(password, expected_pass):
        request.session["user"] = expected_user
        return RedirectResponse(url=target, status_code=303)

    logger.warning("Failed login attempt for user %r from %s",
                   username, request.client.host if request.client else "?")
    return templates.TemplateResponse("login.html", {
        "request": request,
        "next": target,
        "error": "用户名或密码错误",
    }, status_code=400)


@router.get("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse(url="/login", status_code=303)


@router.get("/")
def index(db: Session = Depends(get_db)):
    return RedirectResponse(url=_default_home_path(db), status_code=303)


# ─── Strategies ──────────────────────────────────────

def _render_strategies(request: Request, db: Session, account: str):
    query = db.query(Strategy)
    if account:
        query = query.filter(Strategy.account == account)
    all_strategies = query.order_by(Strategy.id.desc()).all()

    return templates.TemplateResponse("strategies.html", {
        "request": request,
        "active_page": "strategies",
        "account": account,
        "strategies": all_strategies,
        "is_demo": account == DEMO,
    })


@router.get("/strategies")
def strategies_page(request: Request, db: Session = Depends(get_db)):
    return _render_strategies(request, db, LIVE)


@router.get("/demo/strategies")
def demo_strategies_page(request: Request, db: Session = Depends(get_db)):
    return _render_strategies(request, db, DEMO)


@router.get("/strategies/new")
def strategy_new_page(request: Request, db: Session = Depends(get_db),
                      account: str = LIVE):
    account = _account_from_scope(request, account)
    return templates.TemplateResponse("strategy_edit.html", {
        "request": request,
        "active_page": "strategies",
        "account": account,
        "is_demo": account == DEMO,
        "is_new": True,
        "strategy": None,
        "default_prompt": _default_prompt_text(),
    })


@router.get("/strategies/{strategy_id}/edit")
def strategy_edit_page(strategy_id: int, request: Request, db: Session = Depends(get_db)):
    s = db.query(Strategy).filter(Strategy.id == strategy_id).first()
    if not s:
        return RedirectResponse(url="/strategies")

    class StrategyView:
        pass

    sv = StrategyView()
    sv.id = s.id
    sv.slug = s.slug or ""
    sv.name = s.name
    sv.enabled = s.enabled
    sv.account = s.account or LIVE
    sv.exchange = s.exchange or "okx"
    sv.ai_provider = s.ai_provider or ""
    sv.ai_base_url = s.ai_base_url or ""
    sv.ai_model = s.ai_model or ""
    sv.has_api_key = bool(s.ai_api_key_enc)
    sv.prompt_template = s.prompt_template or _default_prompt_text()
    sv.symbols = s.symbols
    sv.interval_minutes = s.interval_minutes or 15
    sv.timeframe = s.timeframe or "15m"
    # These two were dropped before, so the edit form silently reset them to
    # the rule-mode defaults on every save.
    sv.position_usdt = s.position_usdt if s.position_usdt is not None else 100.0
    sv.use_ai = s.use_ai if s.use_ai is not None else True
    sv.max_position_pct = s.max_position_pct or 10.0
    sv.leverage = s.leverage or 3
    sv.take_profit_pct = s.take_profit_pct or 3.0
    sv.stop_loss_pct = s.stop_loss_pct or 2.0
    sv.min_confidence = s.min_confidence or 0
    sv.max_open_positions = s.max_open_positions or 0
    sv.cooldown_minutes = s.cooldown_minutes or 0
    sv.daily_loss_limit_pct = s.daily_loss_limit_pct or 0.0
    sv.min_rr_ratio = s.min_rr_ratio or 0.0
    sv.scan_enabled = s.scan_enabled or False
    sv.scan_top_n = s.scan_top_n or 5
    sv.scan_min_change_pct = s.scan_min_change_pct or 3.0
    sv.scan_min_volume_usdt = s.scan_min_volume_usdt or 500000
    sv.doc_path = s.doc_path or ""
    try:
        sv.scan_exclude_symbols = json.loads(s.scan_exclude_symbols or "[]")
    except (json.JSONDecodeError, TypeError):
        sv.scan_exclude_symbols = []

    # The document is the source of truth: if it was edited outside the UI
    # (git pull, text editor) the form must show the file, not the stale row.
    from app.strategy_docs import get_doc_for_strategy
    doc = None
    try:
        doc = get_doc_for_strategy(s)
    except Exception as e:  # a broken file must not break the edit page
        logger.warning("Could not load doc for strategy %s: %s", s.id, e)
    if doc is not None:
        sv.name = doc.name
        sv.enabled = doc.enabled
        sv.exchange = doc.exchange or "okx"
        sv.prompt_template = doc.body
        sv.symbols = list(doc.symbols)
        sv.interval_minutes = doc.schedule.interval_minutes
        sv.timeframe = doc.schedule.timeframe
        sv.position_usdt = doc.risk.position_usdt
        sv.leverage = doc.risk.leverage
        sv.min_confidence = doc.risk.min_confidence
        sv.max_open_positions = doc.risk.max_open_positions
        sv.cooldown_minutes = doc.risk.cooldown_minutes
        sv.daily_loss_limit_pct = doc.risk.daily_loss_limit_pct
        sv.min_rr_ratio = doc.risk.min_rr_ratio
        sv.scan_enabled = doc.scan.enabled
        sv.scan_top_n = doc.scan.top_n
        sv.scan_min_change_pct = doc.scan.min_change_pct
        sv.scan_min_volume_usdt = doc.scan.min_volume_usdt
        sv.scan_exclude_symbols = list(doc.scan.exclude)
        sv.use_ai = doc.use_ai
        sv.ai_provider = doc.ai.provider
        sv.ai_model = doc.ai.model
        sv.ai_base_url = doc.ai.base_url
        sv.doc_path = doc.rel_path or sv.doc_path

    return templates.TemplateResponse("strategy_edit.html", {
        "request": request,
        "active_page": "strategies",
        "account": sv.account,
        "is_demo": sv.account == DEMO,
        "is_new": False,
        "strategy": sv,
        "default_prompt": _default_prompt_text(),
    })


# ─── Logs ────────────────────────────────────────────

def _render_logs(request: Request, db: Session, account: str,
                 strategy_id: int | None, page: int):
    page_size = 20
    q = db.query(StrategyLog).filter(StrategyLog.account == account)
    if strategy_id:
        q = q.filter(StrategyLog.strategy_id == strategy_id)

    total = q.count()
    total_pages = max(1, math.ceil(total / page_size))
    page = min(page, total_pages)
    logs = q.order_by(StrategyLog.id.desc()).offset((page - 1) * page_size).limit(page_size).all()

    strategies = (
        db.query(Strategy).filter(Strategy.account == account).order_by(Strategy.id.desc()).all()
    )
    return templates.TemplateResponse("logs.html", {
        "request": request,
        "active_page": "logs",
        "account": account,
        "is_demo": account == DEMO,
        "logs": logs,
        "strategies": strategies,
        "strategy_names": _strategy_name_map(db),
        "filter_strategy_id": strategy_id,
        "page": page,
        "total_pages": total_pages,
        "total": total,
        "action_badge_class": _action_badge_class,
        "action_label": _action_label,
        "fmt_bj_time": _fmt_bj_time,
    })


@router.get("/logs")
def logs_page(request: Request, strategy_id: int | None = None,
              page: int = Query(1, ge=1), db: Session = Depends(get_db)):
    return _render_logs(request, db, LIVE, strategy_id, page)


@router.get("/demo/logs")
def demo_logs_page(request: Request, strategy_id: int | None = None,
                   page: int = Query(1, ge=1), db: Session = Depends(get_db)):
    return _render_logs(request, db, DEMO, strategy_id, page)


# ─── Positions ───────────────────────────────────────

def _render_positions(request: Request, db: Session, account: str):
    positions = (
        db.query(Position).filter(Position.account == account).order_by(Position.id.desc()).all()
    )
    equity_data, equity_json = _equity_payload(db, account)

    total_unrealized = sum(p.unrealized_pnl or 0 for p in positions)
    total_margin = sum(p.margin or 0 for p in positions)
    latest_equity = equity_data[-1].total_equity if equity_data else 0.0

    return templates.TemplateResponse("positions.html", {
        "request": request,
        "active_page": "positions",
        "account": account,
        "is_demo": account == DEMO,
        "positions": positions,
        "strategy_names": _strategy_name_map(db),
        "equity_data": equity_data,
        "equity_json": equity_json,
        "latest_equity": latest_equity,
        "total_unrealized": total_unrealized,
        "total_margin": total_margin,
    })


@router.get("/positions")
def positions_page(request: Request, db: Session = Depends(get_db)):
    return _render_positions(request, db, LIVE)


@router.get("/demo/positions")
def demo_positions_page(request: Request, db: Session = Depends(get_db)):
    return _render_positions(request, db, DEMO)


def _render_overview(request: Request, db: Session, account: str):
    """Account overview: equity, open positions and recent activity."""
    equity_data, equity_json = _equity_payload(db, account, limit=288)

    positions = (
        db.query(Position).filter(Position.account == account).order_by(Position.id.desc()).all()
    )
    trades = (
        db.query(Trade).filter(Trade.account == account).order_by(Trade.id.desc()).limit(10).all()
    )
    logs = (
        db.query(StrategyLog).filter(StrategyLog.account == account)
        .order_by(StrategyLog.id.desc()).limit(10).all()
    )
    strategies = (
        db.query(Strategy).filter(Strategy.account == account).order_by(Strategy.id.desc()).all()
    )

    closed = db.query(
        func.count(Trade.id),
        func.coalesce(func.sum(Trade.pnl), 0.0),
    ).filter(Trade.account == account, Trade.action == "close").one()
    closed_count, realized_pnl = int(closed[0] or 0), float(closed[1] or 0.0)

    wins = db.query(func.count(Trade.id)).filter(
        Trade.account == account, Trade.action == "close", Trade.pnl > 0
    ).scalar() or 0

    return templates.TemplateResponse("overview.html", {
        "request": request,
        "active_page": "demo" if account == DEMO else "overview",
        "account": account,
        "is_demo": account == DEMO,
        "equity_data": equity_data,
        "equity_json": equity_json,
        "latest_equity": equity_data[-1].total_equity if equity_data else 0.0,
        "positions": positions,
        "total_unrealized": sum(p.unrealized_pnl or 0 for p in positions),
        "total_margin": sum(p.margin or 0 for p in positions),
        "trades": trades,
        "logs": logs,
        "strategies": strategies,
        "running_count": sum(1 for s in strategies if s.enabled),
        "strategy_names": _strategy_name_map(db),
        "realized_pnl": realized_pnl,
        "closed_count": closed_count,
        "win_rate": (wins / closed_count * 100) if closed_count else 0.0,
        "action_badge_class": _action_badge_class,
        "action_label": _action_label,
        "fmt_bj_time": _fmt_bj_time,
    })


@router.get("/overview")
def overview_page(request: Request, db: Session = Depends(get_db)):
    return _render_overview(request, db, LIVE)


@router.get("/demo")
def demo_overview_page(request: Request, db: Session = Depends(get_db)):
    return _render_overview(request, db, DEMO)


# ─── Trades ──────────────────────────────────────────

def _render_trades(request: Request, db: Session, account: str,
                   strategy_id: int | None, page: int):
    page_size = 50
    q = db.query(Trade).filter(Trade.account == account)
    if strategy_id:
        q = q.filter(Trade.strategy_id == strategy_id)

    total = q.count()
    total_pages = max(1, math.ceil(total / page_size))
    page = min(page, total_pages)
    trades = q.order_by(Trade.id.desc()).offset((page - 1) * page_size).limit(page_size).all()

    # Summary must cover the whole filtered set, not just the visible page.
    agg = q.with_entities(
        func.coalesce(func.sum(Trade.pnl), 0.0),
        func.count(Trade.id),
    ).one()
    total_pnl = float(agg[0] or 0.0)

    win_count = q.filter(Trade.action == "close", Trade.pnl > 0).count()
    loss_count = q.filter(Trade.action == "close", Trade.pnl < 0).count()
    fee_total = q.with_entities(func.coalesce(func.sum(Trade.fee), 0.0)).scalar() or 0.0

    strategies = (
        db.query(Strategy).filter(Strategy.account == account).order_by(Strategy.id.desc()).all()
    )
    return templates.TemplateResponse("trades.html", {
        "request": request,
        "active_page": "trades",
        "account": account,
        "is_demo": account == DEMO,
        "trades": trades,
        "strategies": strategies,
        "strategy_names": _strategy_name_map(db),
        "filter_strategy_id": strategy_id,
        "page": page,
        "total_pages": total_pages,
        "total": total,
        "total_pnl": total_pnl,
        "win_count": win_count,
        "loss_count": loss_count,
        "fee_total": fee_total,
        "fmt_bj_time": _fmt_bj_time,
    })


@router.get("/trades")
def trades_page(request: Request, strategy_id: int | None = None,
                page: int = Query(1, ge=1), db: Session = Depends(get_db)):
    return _render_trades(request, db, LIVE, strategy_id, page)


@router.get("/demo/trades")
def demo_trades_page(request: Request, strategy_id: int | None = None,
                     page: int = Query(1, ge=1), db: Session = Depends(get_db)):
    return _render_trades(request, db, DEMO, strategy_id, page)


# ─── Reports ─────────────────────────────────────────

def _render_report(request: Request, db: Session, account: str,
                   days: int, strategy_id: int | None):
    days = report_service.normalize_days(days)
    strategies = (
        db.query(Strategy).filter(Strategy.account == account).order_by(Strategy.id.desc()).all()
    )
    strategy = None
    if strategy_id:
        strategy = next((s for s in strategies if s.id == strategy_id), None)

    report = report_service.build_report(db, account, days, strategy.id if strategy else None)
    return templates.TemplateResponse("report.html", {
        "request": request,
        "active_page": "report",
        "account": account,
        "is_demo": account == DEMO,
        "days": days,
        "period_options": report_service.PERIOD_OPTIONS,
        "strategies": strategies,
        "strategy": strategy,
        "report": report,
        "chart_json": json.dumps(report["chart"], ensure_ascii=False),
        "strategy_names": _strategy_name_map(db),
        "fmt_bj_time": _fmt_bj_time,
    })


@router.get("/report")
def report_page(request: Request, days: int = 0, strategy_id: int | None = None,
                db: Session = Depends(get_db)):
    return _render_report(request, db, LIVE, days, strategy_id)


@router.get("/demo/report")
def demo_report_page(request: Request, days: int = 0, strategy_id: int | None = None,
                     db: Session = Depends(get_db)):
    return _render_report(request, db, DEMO, days, strategy_id)


# ─── Backtest ────────────────────────────────────────

def _fmt_ms_date(ms: int | None) -> str:
    if not ms:
        return "-"
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).astimezone(
        ZoneInfo("Asia/Shanghai")
    ).strftime("%Y-%m-%d")


def _backtest_run_rows(db: Session, runs: list[BacktestRun]) -> list[dict]:
    names = _strategy_name_map(db)
    rows = []
    for run in runs:
        result = {}
        if run.result_json:
            try:
                result = json.loads(run.result_json)
            except (TypeError, ValueError):
                result = {}
        summary = result.get("summary") or {}
        rows.append({
            "id": run.id,
            "created_at": run.created_at,
            "strategy_name": names.get(run.strategy_id, f"#{run.strategy_id}"),
            "exchange": result.get("exchange") or run.exchange or "okx",
            "symbol": run.symbol,
            "timeframe": run.timeframe,
            "mode": result.get("mode") or run.mode,
            "status": run.status,
            "start_date": result.get("start_date") or _fmt_ms_date(run.start_ms),
            "end_date": result.get("end_date") or _fmt_ms_date(run.end_ms),
            "return_pct": summary.get("total_return_pct"),
            "error": run.error,
        })
    return rows


@router.get("/backtest")
def backtest_page(request: Request, strategy_id: int | None = None,
                  db: Session = Depends(get_db)):
    strategies = db.query(Strategy).order_by(Strategy.id.desc()).all()
    meta = []
    for s in strategies:
        meta.append({
            "id": s.id,
            "name": s.name,
            "account": s.account or LIVE,
            "exchange": s.exchange or "okx",
            "symbols": list(s.symbols or []),
            "timeframe": s.timeframe or "15m",
            "use_ai": bool(s.use_ai),
        })
    selected = next((s for s in strategies if s.id == strategy_id), None)
    if selected is None and strategies:
        selected = strategies[0]

    runs = db.query(BacktestRun).order_by(BacktestRun.id.desc()).limit(20).all()
    default_start, default_end = backtest_service.default_dates()
    return templates.TemplateResponse("backtest.html", {
        "request": request,
        "active_page": "backtest",
        "is_demo": False,
        "account": LIVE,
        "strategies": strategies,
        "strategy_meta_json": json.dumps(meta, ensure_ascii=False),
        "selected_strategy_id": selected.id if selected else None,
        "runs": _backtest_run_rows(db, runs),
        "default_start": default_start,
        "default_end": default_end,
        "max_ai_bars": backtest_service.MAX_AI_BARS,
        "warmup_bars": backtest_service.WARMUP_BARS,
        "fmt_bj_time": _fmt_bj_time,
    })


@router.get("/backtest/{run_id}")
def backtest_result_page(run_id: int, request: Request, db: Session = Depends(get_db)):
    run = db.query(BacktestRun).filter(BacktestRun.id == run_id).first()
    if not run:
        return RedirectResponse(url="/backtest")
    strategy = db.query(Strategy).filter(Strategy.id == run.strategy_id).first()
    result = None
    if run.result_json:
        try:
            result = json.loads(run.result_json)
        except (TypeError, ValueError):
            result = None
    chart_json = json.dumps({
        "labels": [p.get("time", "") for p in (result or {}).get("equity_curve", [])],
        "values": [p.get("equity", 0) for p in (result or {}).get("equity_curve", [])],
        "label": "回测权益 (USDT)",
    }, ensure_ascii=False)
    return templates.TemplateResponse("backtest_result.html", {
        "request": request,
        "active_page": "backtest",
        "is_demo": False,
        "account": LIVE,
        "run": run,
        "strategy": strategy,
        "result": result,
        "chart_json": chart_json,
        "fmt_bj_time": _fmt_bj_time,
        "fmt_ms_date": _fmt_ms_date,
    })


# ─── Risk dashboard ──────────────────────────────────

def _render_risk(request: Request, db: Session, account: str):
    data = risk_service.build_risk_overview(db, account)
    return templates.TemplateResponse("risk.html", {
        "request": request,
        "active_page": "risk",
        "account": account,
        "is_demo": account == DEMO,
        "risk": data,
        "fmt_bj_time": _fmt_bj_time,
    })


@router.get("/risk")
def risk_page(request: Request, db: Session = Depends(get_db)):
    return _render_risk(request, db, LIVE)


@router.get("/demo/risk")
def demo_risk_page(request: Request, db: Session = Depends(get_db)):
    return _render_risk(request, db, DEMO)


# ─── Strategy library & settings ─────────────────────

@router.get("/strategy-docs")
def strategy_docs_page(request: Request, db: Session = Depends(get_db)):
    cfg = db.query(SystemConfig).first()
    return templates.TemplateResponse("strategy_docs.html", {
        "request": request,
        "active_page": "strategy_docs",
        "repo": (cfg.strategy_repo or "") if cfg else "",
        "repo_path": (cfg.strategy_repo_path or "strategies") if cfg else "strategies",
        "repo_ref": (cfg.strategy_repo_ref or "main") if cfg else "main",
    })


@router.get("/settings")
def settings_page(request: Request, db: Session = Depends(get_db)):
    cfg = db.query(SystemConfig).first()
    if not cfg:
        cfg = SystemConfig(id=1)
        db.add(cfg)
        db.commit()
        db.refresh(cfg)

    class ConfigView:
        pass

    cv = ConfigView()
    cv.okx_live_api_key_set = bool(cfg.okx_api_key_enc)
    cv.okx_live_secret_key_set = bool(cfg.okx_secret_key_enc)
    cv.okx_live_passphrase_set = bool(cfg.okx_passphrase_enc)
    cv.okx_sim_api_key_set = bool(cfg.okx_sim_api_key_enc)
    cv.okx_sim_secret_key_set = bool(cfg.okx_sim_secret_key_enc)
    cv.okx_sim_passphrase_set = bool(cfg.okx_sim_passphrase_enc)
    cv.okx_simulated = cfg.okx_simulated
    cv.okx_proxy = cfg.okx_proxy or ""
    cv.ai_default_provider = cfg.ai_default_provider or "deepseek"
    cv.ai_default_api_key_set = bool(cfg.ai_default_api_key_enc)
    cv.ai_default_base_url = cfg.ai_default_base_url or ""
    cv.ai_default_model = cfg.ai_default_model or "deepseek-chat"
    cv.tg_bot_token_set = bool(cfg.tg_bot_token_enc)
    cv.tg_chat_id = cfg.tg_chat_id or ""
    cv.tg_proxy = cfg.tg_proxy or ""
    cv.default_account = cfg.default_account or DEMO
    cv.strategy_repo = cfg.strategy_repo or ""
    cv.strategy_repo_path = cfg.strategy_repo_path or "strategies"
    cv.strategy_repo_ref = cfg.strategy_repo_ref or "main"
    cv.strategy_sync_on_start = bool(cfg.strategy_sync_on_start)

    extra_credentials = []
    for row in (
        db.query(ExchangeCredential)
        .order_by(ExchangeCredential.exchange, ExchangeCredential.account)
        .all()
    ):
        extra_credentials.append({
            "id": row.id,
            "exchange": row.exchange,
            "exchange_label": EXCHANGE_LABELS.get(row.exchange, row.exchange),
            "account": row.account,
            "api_key_set": bool(row.api_key_enc),
            "secret_key_set": bool(row.secret_key_enc),
            "passphrase_set": bool(row.passphrase_enc),
            "proxy": row.proxy or "",
        })
    extra_exchange_options = [
        (ex, EXCHANGE_LABELS.get(ex, ex)) for ex in SUPPORTED_EXCHANGES if ex != "okx"
    ]

    return templates.TemplateResponse("settings.html", {
        "request": request,
        "active_page": "settings",
        "config": cv,
        "extra_credentials": extra_credentials,
        "extra_exchange_options": extra_exchange_options,
    })
