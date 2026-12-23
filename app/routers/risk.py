"""Risk-control actions: one-click flatten and emergency strategy stop."""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.engine import sync_positions, update_strategy_job
from app.models import Position, Strategy, get_db
from app.routers.trading import close_position_for_account
from app import venues

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/risk", tags=["risk"])

ACCOUNTS = ("live", "demo")


class RiskActionRequest(BaseModel):
    account: str | None = None
    stop_strategies: bool = False


def _account(account: str | None) -> str:
    if account and account not in ACCOUNTS:
        raise HTTPException(400, f"未知账户类型: {account}")
    return account or "live"


def _stop_all_strategies(db: Session, account: str) -> list[int]:
    """Disable every running strategy of the account, in DB, document and scheduler."""
    strategies = (
        db.query(Strategy)
        .filter(Strategy.account == account, Strategy.enabled.is_(True))
        .order_by(Strategy.id.asc())
        .all()
    )
    stopped: list[int] = []
    if not strategies:
        return stopped

    # Local import: routers/strategies imports the engine, which imports models.
    from app.routers.strategies import _save_doc
    from app.strategy_docs import get_doc_for_strategy

    for s in strategies:
        s.enabled = False
        stopped.append(s.id)
        try:
            doc = get_doc_for_strategy(s)
        except Exception as e:
            logger.warning("Emergency stop: cannot load doc for %s: %s", s.slug, e)
            doc = None
        if doc is not None:
            doc.enabled = False
            try:
                saved = _save_doc(doc)
                s.doc_sha = saved.sha
            except Exception as e:
                logger.warning(
                    "Emergency stop: failed to persist disabled state to %s: %s", s.slug, e
                )

    db.commit()
    for sid in stopped:
        try:
            update_strategy_job(sid)
        except Exception as e:
            logger.warning("Emergency stop: failed to reschedule strategy %s: %s", sid, e)
    return stopped


@router.post("/stop-strategies")
def stop_strategies(data: RiskActionRequest, db: Session = Depends(get_db)):
    """Emergency stop: disable all running strategies of the account."""
    acct = _account(data.account)
    stopped = _stop_all_strategies(db, acct)
    label = "模拟盘" if acct == "demo" else "实盘"
    return {
        "account": acct,
        "stopped": len(stopped),
        "strategy_ids": stopped,
        "message": (f"{label}已停止 {len(stopped)} 个运行中的策略" if stopped
                    else f"{label}没有运行中的策略"),
    }


@router.post("/close-all")
def close_all_positions(data: RiskActionRequest, db: Session = Depends(get_db)):
    """One-click flatten: close every open position of the account.

    Optionally stops all running strategies first so they cannot immediately
    re-enter while the positions are being closed.
    """
    acct = _account(data.account)
    label = "模拟盘" if acct == "demo" else "实盘"

    stopped: list[int] = []
    if data.stop_strategies:
        stopped = _stop_all_strategies(db, acct)

    # Refresh from the configured exchanges first; fall back to local snapshots.
    for ex in venues.configured_exchanges(acct) or ["okx"]:
        try:
            sync_positions(acct, ex)
        except Exception as e:
            logger.warning("Flatten: pre-sync failed for %s/%s: %s", acct, ex, e)
    db.expire_all()
    positions = (
        db.query(Position).filter(Position.account == acct).order_by(Position.id.asc()).all()
    )
    targets = [(p.exchange or "okx", p.symbol, p.side) for p in positions]

    if not targets:
        return {
            "account": acct,
            "total": 0,
            "closed": 0,
            "failed": 0,
            "stopped_strategy_ids": stopped,
            "results": [],
            "message": f"{label}当前无持仓" + (
                f"，已停止 {len(stopped)} 个策略" if stopped else ""
            ),
        }

    results = []
    closed = 0
    failed = 0
    for exchange, symbol, side in targets:
        try:
            res = close_position_for_account(db, acct, symbol, side, exchange)
            closed += 1
            results.append({
                "exchange": exchange,
                "symbol": symbol,
                "side": side,
                "ok": True,
                "message": res.get("message", ""),
                "order_id": res.get("order_id", ""),
                "warning": res.get("warning", ""),
            })
        except HTTPException as e:
            failed += 1
            results.append({
                "exchange": exchange,
                "symbol": symbol, "side": side, "ok": False,
                "message": str(e.detail),
            })
        except Exception as e:
            failed += 1
            logger.exception("Flatten: closing %s %s failed", symbol, side)
            results.append({
                "exchange": exchange,
                "symbol": symbol, "side": side, "ok": False,
                "message": str(e),
            })

    for ex in venues.configured_exchanges(acct) or ["okx"]:
        try:
            sync_positions(acct, ex)
        except Exception as e:
            logger.warning("Flatten: final sync failed for %s/%s: %s", acct, ex, e)

    message = f"{label}全平完成：成功 {closed} 个"
    if failed:
        message += f"，失败 {failed} 个"
    if stopped:
        message += f"，同时停止 {len(stopped)} 个策略"

    return {
        "account": acct,
        "total": len(targets),
        "closed": closed,
        "failed": failed,
        "stopped_strategy_ids": stopped,
        "results": results,
        "message": message,
    }
