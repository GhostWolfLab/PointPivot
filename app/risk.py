"""Risk dashboard metrics for one trading account.

Everything is derived from the local snapshot tables (positions, trades,
equity snapshots) — no exchange calls happen on page load. The daily-loss
check mirrors the engine's ``_daily_loss_exceeded`` (UTC day start, first
equity snapshot of today as reference, falling back to the earliest snapshot
when today has none) so the dashboard never contradicts the automatic guard.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.models import EquitySnapshot, Position, Strategy, Trade

BJ_TZ = ZoneInfo("Asia/Shanghai")
ACCOUNT_LABELS = {"live": "实盘", "demo": "模拟盘"}


def _f(value, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _latest_snapshot(db: Session, account: str) -> EquitySnapshot | None:
    return (
        db.query(EquitySnapshot)
        .filter(EquitySnapshot.account == account)
        .order_by(EquitySnapshot.timestamp.desc(), EquitySnapshot.id.desc())
        .first()
    )


def _first_snapshot(db: Session, account: str,
                    since: datetime | None = None) -> EquitySnapshot | None:
    q = db.query(EquitySnapshot).filter(EquitySnapshot.account == account)
    if since is not None:
        q = q.filter(EquitySnapshot.timestamp >= since)
    return q.order_by(EquitySnapshot.timestamp.asc(), EquitySnapshot.id.asc()).first()


def _utc_day_start() -> datetime:
    return datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)


def _bj_time(dt: datetime | None, fmt: str = "%Y-%m-%d %H:%M") -> str:
    if not dt:
        return "-"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(BJ_TZ).strftime(fmt)


def build_risk_overview(db: Session, account: str) -> dict:
    positions = (
        db.query(Position).filter(Position.account == account).order_by(Position.id.asc()).all()
    )
    strategies = (
        db.query(Strategy).filter(Strategy.account == account).order_by(Strategy.id.desc()).all()
    )
    strategy_names = {s.id: s.name for s in strategies}

    latest = _latest_snapshot(db, account)
    # Today's first snapshot is the daily-loss reference; only fall back to
    # the earliest snapshot when today has none yet.
    first = (_first_snapshot(db, account, since=_utc_day_start())
             or _first_snapshot(db, account))
    equity = _f(latest.total_equity) if latest else 0.0
    available = _f(latest.available_balance) if latest else 0.0
    reference_equity = _f(first.total_equity) if first else 0.0

    position_rows = []
    total_margin = 0.0
    total_notional = 0.0
    total_unrealized = 0.0
    no_sl = 0
    no_tpsl = 0

    for pos in positions:
        size = _f(pos.size)
        contract_size = _f(pos.contract_size, 1.0) or 1.0
        avg_price = _f(pos.avg_price)
        upnl = _f(pos.unrealized_pnl)
        margin = _f(pos.margin)
        leverage = int(pos.leverage or 1)
        base_qty = size * contract_size
        # Mark price inferred from unrealized PnL (the exchange does not give
        # us a mark price column; this is exact for linear contracts).
        direction = 1.0 if (pos.side or "") == "long" else -1.0
        mark_price = avg_price + (upnl / base_qty * direction) if base_qty > 0 else avg_price
        price_for_notional = mark_price if mark_price > 0 else avg_price
        notional = base_qty * price_for_notional
        liq = _f(getattr(pos, "liquidation_price", 0.0))
        liq_distance_pct = (
            abs(liq - mark_price) / mark_price * 100.0
            if liq > 0 and mark_price > 0 else None
        )
        has_sl = bool(pos.sl_price)
        has_tp = bool(pos.tp_price)
        if not has_sl:
            no_sl += 1
        if not has_sl and not has_tp:
            no_tpsl += 1

        total_margin += margin
        total_notional += notional
        total_unrealized += upnl

        position_rows.append({
            "exchange": pos.exchange or "okx",
            "symbol": pos.symbol,
            "side": pos.side,
            "side_label": "多" if pos.side == "long" else "空",
            "size": size,
            "contract_size": contract_size,
            "avg_price": avg_price,
            "mark_price": mark_price,
            "leverage": leverage,
            "margin": margin,
            "notional": notional,
            "unrealized_pnl": upnl,
            "tp_price": pos.tp_price,
            "sl_price": pos.sl_price,
            "has_tp": has_tp,
            "has_sl": has_sl,
            "liquidation_price": liq,
            "liq_distance_pct": liq_distance_pct,
            "strategy_name": strategy_names.get(pos.strategy_id, "—") if pos.strategy_id else "—",
            "updated_at": pos.updated_at,
        })

    position_rows.sort(key=lambda r: r["notional"], reverse=True)

    day_start = _utc_day_start()
    today_trades = (
        db.query(Trade)
        .filter(Trade.account == account, Trade.created_at >= day_start)
        .all()
    )
    today_closed = [t for t in today_trades if (t.action or "") == "close"]
    today_realized = sum(_f(t.pnl) for t in today_closed)
    today_fees = sum(_f(t.fee) for t in today_trades)

    closed_by_strategy = defaultdict(list)
    for t in today_closed:
        closed_by_strategy[t.strategy_id].append(t)
    positions_by_strategy = defaultdict(list)
    for pos in positions:
        if pos.strategy_id is not None:
            positions_by_strategy[pos.strategy_id].append(pos)

    strategy_rows = []
    for s in strategies:
        realized = sum(_f(t.pnl) for t in closed_by_strategy.get(s.id, []))
        limit = _f(s.daily_loss_limit_pct)
        loss_pct = (
            abs(realized) / reference_equity * 100.0
            if realized < 0 and reference_equity > 0 else 0.0
        )
        exceeded = limit > 0 and realized < 0 and loss_pct >= limit
        pos_list = positions_by_strategy.get(s.id, [])
        strategy_rows.append({
            "id": s.id,
            "name": s.name,
            "exchange": s.exchange or "okx",
            "enabled": bool(s.enabled),
            "daily_loss_limit_pct": limit,
            "today_realized": realized,
            "today_closed": len(closed_by_strategy.get(s.id, [])),
            "today_loss_pct": loss_pct,
            "exceeded": exceeded,
            "open_positions": len(pos_list),
            "open_notional": sum(
                _f(p.size) * (_f(p.contract_size, 1.0) or 1.0)
                * (_f(p.avg_price))
                for p in pos_list
            ),
            "position_usdt": _f(s.position_usdt),
            "leverage": int(s.leverage or 1),
            "max_open_positions": int(s.max_open_positions or 0),
            "min_confidence": int(s.min_confidence or 0),
            "min_rr_ratio": _f(s.min_rr_ratio),
            "cooldown_minutes": int(s.cooldown_minutes or 0),
        })

    margin_ratio = (total_margin / equity * 100.0) if equity > 0 else 0.0
    account_leverage = (total_notional / equity) if equity > 0 else 0.0
    largest_notional = max((r["notional"] for r in position_rows), default=0.0)
    concentration_pct = (
        largest_notional / total_notional * 100.0 if total_notional > 0 else 0.0
    )

    alerts = []
    if latest is None:
        alerts.append({
            "level": "info",
            "message": "暂无权益快照，保证金占用率等指标可能不准确（系统每 5 分钟记录一次）",
        })
    if margin_ratio >= 100:
        alerts.append({
            "level": "danger",
            "message": f"保证金占用率 {margin_ratio:.1f}%，已超过账户权益",
        })
    elif margin_ratio >= 80:
        alerts.append({
            "level": "warning",
            "message": f"保证金占用率 {margin_ratio:.1f}%，接近上限",
        })
    if no_sl:
        alerts.append({
            "level": "warning",
            "message": f"{no_sl} 个持仓未设置止损单（其中 {no_tpsl} 个完全没有止盈止损）",
        })
    for row in strategy_rows:
        if row["exceeded"]:
            alerts.append({
                "level": "danger",
                "message": (
                    f"策略「{row['name']}」当日亏损 {abs(row['today_realized']):.2f} USDT，"
                    f"已达 {row['daily_loss_limit_pct']:.1f}% 日亏损上限"
                ),
            })
    if account_leverage >= 5:
        alerts.append({
            "level": "warning",
            "message": f"账户名义杠杆 {account_leverage:.2f} 倍，请注意仓位规模",
        })
    if not positions:
        alerts.append({"level": "info", "message": "当前无持仓"})

    summary = {
        "equity": equity,
        "available": available,
        "total_margin": total_margin,
        "margin_ratio": margin_ratio,
        "unrealized_pnl": total_unrealized,
        "notional_exposure": total_notional,
        "account_leverage": account_leverage,
        "position_count": len(positions),
        "unprotected_sl": no_sl,
        "unprotected_tpsl": no_tpsl,
        "largest_notional": largest_notional,
        "concentration_pct": concentration_pct,
        "today_realized": today_realized,
        "today_fees": today_fees,
        "today_closed": len(today_closed),
        "reference_equity": reference_equity,
    }

    return {
        "account": account,
        "account_label": ACCOUNT_LABELS.get(account, account),
        "is_demo": account == "demo",
        "summary": summary,
        "positions": position_rows,
        "strategy_rows": strategy_rows,
        "alerts": alerts,
        "has_equity": latest is not None,
        "equity_timestamp": latest.timestamp if latest else None,
        "today": {
            "realized": today_realized,
            "fees": today_fees,
            "closed": len(today_closed),
            "day_start_utc": day_start,
            "day_start_bj": _bj_time(day_start),
        },
    }
