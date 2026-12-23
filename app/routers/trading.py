"""Trading, position, trade and log API routes.

Every endpoint is account-scoped: pass ``?account=demo`` for the simulated
account, omit it for live. The two accounts share tables but never share rows.
"""

import json
import logging
from datetime import timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.engine import sync_positions
from app.config import SUPPORTED_EXCHANGES
from app.exchange import ExchangeError
from app import venues
from app.models import EquitySnapshot, Position, Strategy, StrategyLog, SystemEvent, Trade, get_db
from app.schemas import (
    EquitySnapshotOut, ManualCloseRequest, PositionOut, StrategyLogOut, SystemEventOut, TradeOut,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["trading"])

ACCOUNTS = ("live", "demo")


def _to_float(value, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _fee_cost(order: dict) -> float:
    fee = _as_dict(_as_dict(order).get("fee"))
    return _to_float(fee.get("cost"), 0.0)


def _account(account: str | None) -> str:
    if account and account not in ACCOUNTS:
        raise HTTPException(400, f"未知账户类型: {account}")
    return account or "live"


def _exchange(exchange: str | None) -> str:
    ex = (exchange or "okx").lower()
    if ex not in SUPPORTED_EXCHANGES:
        raise HTTPException(400, f"不支持的交易所: {exchange}")
    return ex


# ──────────── Strategy Logs ────────────

@router.get("/logs", response_model=list[StrategyLogOut])
def list_logs(
    strategy_id: int | None = None,
    account: str | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
):
    acct = _account(account)
    q = db.query(StrategyLog).filter(StrategyLog.account == acct)
    if strategy_id:
        q = q.filter(StrategyLog.strategy_id == strategy_id)
    return q.order_by(StrategyLog.id.desc()).offset((page - 1) * page_size).limit(page_size).all()


@router.get("/logs/count")
def logs_count(strategy_id: int | None = None, account: str | None = None,
               db: Session = Depends(get_db)):
    acct = _account(account)
    q = db.query(StrategyLog).filter(StrategyLog.account == acct)
    if strategy_id:
        q = q.filter(StrategyLog.strategy_id == strategy_id)
    return {"count": q.count()}


@router.get("/logs/{log_id}")
def get_log_detail(log_id: int, db: Session = Depends(get_db)):
    """Full detail for the decision-replay modal, including the market snapshot."""
    log = db.query(StrategyLog).filter(StrategyLog.id == log_id).first()
    if not log:
        raise HTTPException(404, "日志不存在")
    strategy = db.query(Strategy).filter(Strategy.id == log.strategy_id).first()

    def _loads(text):
        if not text:
            return None
        try:
            return json.loads(text)
        except (TypeError, ValueError):
            return None

    snapshot = _loads(log.market_snapshot)
    return {
        "id": log.id,
        "strategy_id": log.strategy_id,
        "strategy_name": strategy.name if strategy else f"#{log.strategy_id}",
        "strategy_slug": (strategy.slug if strategy else "") or "",
        "symbol": log.symbol,
        "account": log.account or "live",
        "exchange": log.exchange or "okx",
        "doc_sha": log.doc_sha or "",
        "prompt_sent": log.prompt_sent or "",
        "ai_raw_response": log.ai_raw_response or "",
        "ai_result": _loads(log.ai_raw_response),
        "parsed_action": log.parsed_action or "",
        "parsed_confidence": log.parsed_confidence or 0,
        "parsed_reasoning": log.parsed_reasoning or "",
        "order_placed": bool(log.order_placed),
        "order_id": log.order_id or "",
        "error_message": log.error_message or "",
        "created_at": (log.created_at.replace(tzinfo=timezone.utc).isoformat()
                       if log.created_at else ""),
        "market_snapshot": snapshot,
        "has_snapshot": bool(snapshot),
    }


# ──────────── Trades ────────────

@router.get("/trades", response_model=list[TradeOut])
def list_trades(
    strategy_id: int | None = None,
    account: str | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
):
    acct = _account(account)
    q = db.query(Trade).filter(Trade.account == acct)
    if strategy_id:
        q = q.filter(Trade.strategy_id == strategy_id)
    return q.order_by(Trade.id.desc()).offset((page - 1) * page_size).limit(page_size).all()


@router.get("/trades/count")
def trades_count(strategy_id: int | None = None, account: str | None = None,
                 db: Session = Depends(get_db)):
    acct = _account(account)
    q = db.query(Trade).filter(Trade.account == acct)
    if strategy_id:
        q = q.filter(Trade.strategy_id == strategy_id)
    return {"count": q.count()}


# ──────────── Positions ────────────

@router.get("/positions", response_model=list[PositionOut])
def list_positions(account: str | None = None, db: Session = Depends(get_db)):
    acct = _account(account)
    return db.query(Position).filter(Position.account == acct).all()


@router.get("/positions/live", response_model=list[PositionOut])
def list_positions_live(account: str | None = None, db: Session = Depends(get_db)):
    """Refresh from the exchange, then return the stored snapshot."""
    acct = _account(account)
    for ex in venues.configured_exchanges(acct) or ["okx"]:
        try:
            sync_positions(acct, ex)
        except Exception as e:
            logger.warning("Sync positions (%s/%s) failed: %s", acct, ex, e)
    db.expire_all()
    return db.query(Position).filter(Position.account == acct).all()


@router.post("/positions/sync")
def sync_positions_now(account: str | None = None, exchange: str | None = None):
    acct = _account(account)
    ex_list = [_exchange(exchange)] if exchange else (venues.configured_exchanges(acct) or ["okx"])
    for ex in ex_list:
        try:
            sync_positions(acct, ex)
        except ExchangeError as e:
            raise HTTPException(502, f"同步失败: {e}") from e
    labels = " / ".join(venues.exchange_label(ex) for ex in ex_list)
    return {"message": f"{'模拟' if acct == 'demo' else '实盘'}持仓同步完成（{labels}）"}


def close_position_for_account(db: Session, acct: str, symbol: str, side: str,
                               exchange: str = "okx") -> dict:
    """Close one position, cancel its TP/SL orders and record the trade.

    Shared by the single-position endpoint and the one-click flatten action.
    Raises HTTPException on failure so callers can decide whether to continue.
    """
    exchange = (exchange or "okx").lower()
    pos = db.query(Position).filter(
        Position.account == acct,
        Position.exchange == exchange,
        Position.symbol == symbol,
        Position.side == side,
    ).first()

    strategy_id = None
    entry_price = 0.0
    contract_size = 1.0
    amount = 0.0

    if pos is None or _to_float(pos.size) <= 0:
        # Not in our table yet: read it straight from the exchange.
        try:
            exchange_positions = venues.fetch_positions(account=acct, exchange=exchange)
        except ExchangeError as e:
            raise HTTPException(502, f"读取持仓失败: {e}") from e

        target = next(
            (p for p in exchange_positions
             if p.get("symbol") == symbol and p.get("side") == side),
            None,
        )
        if target is None:
            raise HTTPException(404, "未找到该持仓")
        amount = _to_float(target.get("contracts"), 0.0)
        entry_price = _to_float(target.get("entryPrice"), 0.0)
        contract_size = _to_float(target.get("contractSize"), 1.0) or 1.0
    else:
        amount = _to_float(pos.size, 0.0)
        entry_price = _to_float(pos.avg_price, 0.0)
        contract_size = _to_float(pos.contract_size, 1.0) or 1.0
        strategy_id = pos.strategy_id

    if amount <= 0:
        raise HTTPException(400, "持仓数量无效，无法平仓")

    if strategy_id is None:
        matched = (
            db.query(Trade)
            .filter(Trade.action == "open", Trade.symbol == symbol,
                    Trade.account == acct, Trade.exchange == exchange, Trade.side == side)
            .order_by(Trade.created_at.desc())
            .first()
        )
        if matched is None:
            matched = (
                db.query(Trade)
                .filter(Trade.action == "open", Trade.symbol == symbol,
                        Trade.account == acct, Trade.exchange == exchange)
                .order_by(Trade.created_at.desc())
                .first()
            )
        if matched is not None:
            strategy_id = matched.strategy_id

    try:
        # Cancel TP/SL first: an orphaned conditional order can reopen a position.
        try:
            venues.cancel_algo_orders(symbol, account=acct, exchange=exchange)
        except ExchangeError as e:
            logger.warning("Failed to cancel algo orders for %s: %s", symbol, e)

        order = venues.close_position(symbol, side, amount, account=acct, exchange=exchange)
    except ExchangeError as e:
        db.rollback()
        raise HTTPException(502, f"平仓失败: {e}") from e

    order_dict = _as_dict(order)
    trade_recorded = False
    warning = ""

    close_price = (
        _to_float(order_dict.get("average"), 0.0)
        or _to_float(order_dict.get("price"), 0.0)
        or entry_price
    )

    info = _as_dict(order_dict.get("info"))
    pnl = _to_float(info.get("pnl"), 0.0)
    if pnl == 0.0 and close_price > 0 and entry_price > 0:
        # Contract multiplier is mandatory here: BTC-USDT-SWAP is 0.01 BTC
        # per contract, so ignoring ctVal overstated PnL by 100x.
        direction = 1 if side == "long" else -1
        pnl = (close_price - entry_price) * amount * contract_size * direction

    # Manual closes and exchange-synced positions may have no strategy. They
    # still belong in the ledger, attributed to "交易所同步" in reports.
    db.add(Trade(
        strategy_id=strategy_id,
        symbol=symbol,
        side=side,
        action="close",
        account=acct,
        exchange=exchange,
        price=close_price,
        quantity=amount,
        order_id=order_dict.get("id", ""),
        pnl=round(pnl, 6),
        fee=_fee_cost(order_dict),
    ))
    db.commit()
    trade_recorded = True

    sync_positions(acct, exchange)

    return {
        "message": f"已平仓 {symbol} {side}（{venues.exchange_label(exchange)}）",
        "order_id": order_dict.get("id", ""),
        "trade_recorded": trade_recorded,
        "warning": warning,
    }


@router.post("/positions/close")
def manual_close(data: ManualCloseRequest, db: Session = Depends(get_db)):
    """Close a position by hand and record it as a trade."""
    acct = _account(data.account)
    ex = _exchange(data.exchange)
    return close_position_for_account(db, acct, data.symbol, data.side, ex)


# ──────────── Equity ────────────

@router.get("/equity", response_model=list[EquitySnapshotOut])
def list_equity(
    account: str | None = None,
    limit: int = Query(288, ge=1, le=10000),
    db: Session = Depends(get_db),
):
    acct = _account(account)
    return db.query(EquitySnapshot).filter(
        EquitySnapshot.account == acct
    ).order_by(EquitySnapshot.timestamp.desc()).limit(limit).all()[::-1]


# ──────────── System events ────────────

@router.get("/events", response_model=list[SystemEventOut])
def list_events(
    limit: int = Query(100, ge=1, le=500),
    level: str | None = None,
    category: str | None = None,
    db: Session = Depends(get_db),
):
    q = db.query(SystemEvent)
    if level:
        q = q.filter(SystemEvent.level == level)
    if category:
        q = q.filter(SystemEvent.category == category)
    return q.order_by(SystemEvent.id.desc()).limit(limit).all()
