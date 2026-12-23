"""Performance analytics for the account / strategy report pages.

Only closed trades (``Trade.action == "close"``) carry realized PnL. Rows are
aggregated in Python so the same helpers serve both the account-level report
and the single-strategy view. Equity-based metrics (drawdown, Sharpe, monthly
returns) come from ``equity_snapshots`` and are therefore account-level only.
"""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.models import EquitySnapshot, Position, Strategy, Trade

BJ_TZ = ZoneInfo("Asia/Shanghai")

# (value, label) pairs shown in the period selector.
PERIOD_OPTIONS = (
    (0, "全部"),
    (7, "近 7 天"),
    (30, "近 30 天"),
    (90, "近 90 天"),
    (180, "近 180 天"),
    (365, "近 365 天"),
)
PERIOD_DAYS = tuple(days for days, _ in PERIOD_OPTIONS)

ACCOUNT_LABELS = {"live": "实盘", "demo": "模拟盘"}
SYNC_STRATEGY_ID = 0
SYNC_STRATEGY_LABEL = "交易所同步"


# ─── helpers ────────────────────────────────────────────────────────────

def _as_float(value, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def strategy_label(strategy_id, names: dict | None = None) -> str:
    """Display name for a trade's strategy; None/0 means exchange sync."""
    if not strategy_id:
        return SYNC_STRATEGY_LABEL
    return (names or {}).get(strategy_id) or f"#{strategy_id}"


def fmt_price(value) -> str:
    """Format prices with sensible precision instead of raw float noise.

    Example: 44500.34909090909 -> "44500.35"; small alt-coin prices keep up to
    8 decimals and trailing zeros are trimmed ("68000.00" -> "68000").
    """
    if value is None or value == "":
        return "-"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if not math.isfinite(number):
        return "-"
    if number == 0:
        return "0"
    magnitude = abs(number)
    if magnitude >= 1000:
        digits = 2
    elif magnitude >= 1:
        digits = 4
    elif magnitude >= 0.01:
        digits = 6
    else:
        digits = 8
    text = f"{number:.{digits}f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _bj(dt: datetime | None) -> datetime | None:
    """Convert a stored UTC naive datetime to Beijing time."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(BJ_TZ)


def normalize_days(days: int | None) -> int:
    if days in PERIOD_DAYS:
        return int(days)
    return 0


def period_since(days: int | None) -> datetime | None:
    """UTC-naive cutoff for the selected period (None = all time)."""
    normalized = normalize_days(days)
    if normalized <= 0:
        return None
    return datetime.utcnow() - timedelta(days=normalized)


def trade_rows(db: Session, account: str, since: datetime | None = None,
               strategy_id: int | None = None) -> list[Trade]:
    q = db.query(Trade).filter(Trade.account == account)
    if since is not None:
        q = q.filter(Trade.created_at >= since)
    if strategy_id:
        q = q.filter(Trade.strategy_id == strategy_id)
    return q.order_by(Trade.created_at.asc(), Trade.id.asc()).all()


def _equity_rows(db: Session, account: str, since: datetime | None = None) -> list[EquitySnapshot]:
    q = db.query(EquitySnapshot).filter(EquitySnapshot.account == account)
    if since is not None:
        q = q.filter(EquitySnapshot.timestamp >= since)
    return q.order_by(EquitySnapshot.timestamp.asc(), EquitySnapshot.id.asc()).all()


def _downsample(rows: list, max_points: int = 240) -> list:
    if len(rows) <= max_points:
        return rows
    step = math.ceil(len(rows) / max_points)
    picked = rows[::step]
    if picked[-1] is not rows[-1]:
        picked.append(rows[-1])
    return picked


# ─── metric calculations ────────────────────────────────────────────────

def trade_stats(trades: list[Trade]) -> dict:
    """Aggregate the realized-PnL side of a set of trade rows."""
    closes = [t for t in trades if (t.action or "") == "close"]
    pnls = [_as_float(t.pnl) for t in closes]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    fees = sum(_as_float(t.fee) for t in trades)
    realized = sum(pnls)
    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))
    closed_count = len(closes)
    win_count = len(wins)
    loss_count = len(losses)

    avg_win = gross_profit / win_count if win_count else 0.0
    avg_loss = sum(losses) / loss_count if loss_count else 0.0
    payoff_ratio = (avg_win / abs(avg_loss)) if win_count and loss_count and avg_loss else None
    profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else None

    return {
        "trade_count": len(trades),
        "closed_count": closed_count,
        "win_count": win_count,
        "loss_count": loss_count,
        "win_rate": (win_count / closed_count * 100.0) if closed_count else 0.0,
        "realized_pnl": realized,
        "gross_profit": gross_profit,
        "gross_loss": gross_loss,
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "payoff_ratio": payoff_ratio,
        "profit_factor": profit_factor,
        "fees": fees,
        "net_pnl": realized - fees,
    }


def max_drawdown(values: list[float]) -> tuple[float, float]:
    """Return (largest absolute drop, largest drop as % of the running peak)."""
    if not values:
        return 0.0, 0.0
    peak = values[0]
    worst_abs = 0.0
    worst_pct = 0.0
    for value in values:
        if value > peak:
            peak = value
        drop = peak - value
        if drop > worst_abs:
            worst_abs = drop
        if peak > 0:
            pct = drop / peak * 100.0
            if pct > worst_pct:
                worst_pct = pct
    return worst_abs, worst_pct


def sharpe_ratio(daily_values: list[float]) -> float | None:
    """Annualized Sharpe from daily equity closes (risk-free rate = 0)."""
    returns = []
    for prev, cur in zip(daily_values, daily_values[1:]):
        if prev > 0:
            returns.append((cur - prev) / prev)
    if len(returns) < 2:
        return None
    mean = sum(returns) / len(returns)
    variance = sum((r - mean) ** 2 for r in returns) / (len(returns) - 1)
    std = math.sqrt(variance)
    if std == 0:
        return None
    return mean / std * math.sqrt(365.0)


def _daily_values(rows: list[EquitySnapshot]) -> list[float]:
    """One equity value per Beijing day (the last snapshot of that day)."""
    by_day: dict[str, float] = {}
    order: list[str] = []
    for row in rows:
        day = _bj(row.timestamp).date().isoformat()
        if day not in by_day:
            order.append(day)
        by_day[day] = _as_float(row.total_equity)
    return [by_day[day] for day in order]


def monthly_returns(rows: list[EquitySnapshot]) -> list[dict]:
    """First-vs-last equity snapshot of each month (Beijing time)."""
    months: dict[str, list[EquitySnapshot]] = {}
    for row in rows:
        key = _bj(row.timestamp).strftime("%Y-%m")
        if key not in months:
            months[key] = [row, row]
        else:
            months[key][1] = row
    out = []
    for key in sorted(months):
        first, last = months[key]
        start = _as_float(first.total_equity)
        end = _as_float(last.total_equity)
        pct = ((end - start) / start * 100.0) if start else 0.0
        out.append({
            "month": key,
            "start": start,
            "end": end,
            "return_pct": pct,
        })
    return out


def _cumulative_points(trades: list[Trade]) -> list[dict]:
    """Cumulative realized PnL after each close trade."""
    total = 0.0
    points = []
    for trade in trades:
        if (trade.action or "") != "close":
            continue
        total += _as_float(trade.pnl)
        points.append({
            "timestamp": trade.created_at,
            "label": _bj(trade.created_at).strftime("%Y-%m-%d %H:%M"),
            "value": total,
        })
    return points


# ─── breakdowns ─────────────────────────────────────────────────────────

def strategy_breakdown(db: Session, account: str,
                       since: datetime | None = None) -> list[dict]:
    """One row per strategy of the account, including zero-activity ones."""
    strategies = (
        db.query(Strategy).filter(Strategy.account == account).order_by(Strategy.id.asc()).all()
    )
    trades = trade_rows(db, account, since)
    positions = db.query(Position).filter(Position.account == account).all()

    by_strategy: dict[int, list[Trade]] = defaultdict(list)
    for trade in trades:
        # Manual closes / exchange-synced trades have no strategy_id.
        by_strategy[trade.strategy_id or SYNC_STRATEGY_ID].append(trade)

    pos_by_strategy: dict[int, list[Position]] = defaultdict(list)
    for pos in positions:
        if pos.strategy_id is not None:
            pos_by_strategy[pos.strategy_id].append(pos)

    known = {s.id for s in strategies}
    rows = []

    def build(sid: int, name: str, enabled: bool) -> dict:
        ts = by_strategy.get(sid, [])
        stats = trade_stats(ts)
        cumulative = _cumulative_points(ts)
        dd_abs, _ = max_drawdown([p["value"] for p in cumulative])
        pos = pos_by_strategy.get(sid, [])
        last_trade = max((t.created_at for t in ts), default=None)
        return {
            "strategy_id": sid,
            "name": name,
            "enabled": bool(enabled),
            **stats,
            "max_drawdown": dd_abs,
            "open_positions": len(pos),
            "unrealized": sum(_as_float(p.unrealized_pnl) for p in pos),
            "last_trade_at": last_trade,
        }

    for strategy in strategies:
        rows.append(build(strategy.id, strategy.name, strategy.enabled))
    # Trades whose strategy row is gone must still be visible in the totals.
    for sid, ts in by_strategy.items():
        if sid not in known:
            rows.append(build(sid, strategy_label(sid), False))

    rows.sort(key=lambda r: (r["closed_count"] == 0, -r["realized_pnl"], r["name"]))
    return rows


def symbol_breakdown(trades: list[Trade]) -> list[dict]:
    by_symbol: dict[str, list[Trade]] = defaultdict(list)
    for trade in trades:
        by_symbol[trade.symbol].append(trade)
    rows = []
    for symbol, ts in by_symbol.items():
        rows.append({"symbol": symbol, **trade_stats(ts)})
    rows.sort(key=lambda r: -r["realized_pnl"])
    return rows


def recent_closed_trades(trades: list[Trade], limit: int = 15) -> list[Trade]:
    closes = [t for t in trades if (t.action or "") == "close"]
    return list(reversed(closes[-limit:]))


# ─── report assembly ────────────────────────────────────────────────────

def build_report(db: Session, account: str, days: int = 0,
                 strategy_id: int | None = None) -> dict:
    days = normalize_days(days)
    since = period_since(days)

    strategy = None
    if strategy_id:
        strategy = (
            db.query(Strategy)
            .filter(Strategy.id == strategy_id, Strategy.account == account)
            .first()
        )

    trades = trade_rows(db, account, since, strategy.id if strategy else None)
    stats = trade_stats(trades)

    positions_q = db.query(Position).filter(Position.account == account)
    if strategy:
        positions_q = positions_q.filter(Position.strategy_id == strategy.id)
    positions = positions_q.all()
    stats.update({
        "open_positions": len(positions),
        "unrealized_pnl": sum(_as_float(p.unrealized_pnl) for p in positions),
        "margin": sum(_as_float(p.margin) for p in positions),
    })

    equity = _equity_rows(db, account, since)
    latest_row = (
        db.query(EquitySnapshot)
        .filter(EquitySnapshot.account == account)
        .order_by(EquitySnapshot.timestamp.desc(), EquitySnapshot.id.desc())
        .first()
    )
    latest_equity = _as_float(latest_row.total_equity) if latest_row else 0.0

    summary = {
        **stats,
        "drawdown_abs": 0.0,
        "drawdown_pct": 0.0,
        "latest_equity": latest_equity,
        "sharpe": None,
        "period_return": None,
    }

    if strategy:
        points = _cumulative_points(trades)
        values = [p["value"] for p in points]
        dd_abs, dd_pct = max_drawdown(values)
        sampled = _downsample(points)
        chart = {
            "labels": [p["label"] for p in sampled],
            "values": [round(p["value"], 2) for p in sampled],
            "label": f"{strategy.name} · 累计已实现盈亏 (USDT)",
        }
        monthly: list[dict] = []
        summary["drawdown_abs"] = dd_abs
        summary["drawdown_pct"] = dd_pct
    else:
        values = [_as_float(e.total_equity) for e in equity]
        dd_abs, dd_pct = max_drawdown(values)
        sampled = _downsample(equity)
        chart = {
            "labels": [_bj(e.timestamp).strftime("%Y-%m-%d %H:%M") for e in sampled],
            "values": [round(_as_float(e.total_equity), 2) for e in sampled],
            "label": f"{ACCOUNT_LABELS.get(account, account)}权益 (USDT)",
        }
        monthly = monthly_returns(equity)
        summary["drawdown_abs"] = dd_abs
        summary["drawdown_pct"] = dd_pct
        summary["sharpe"] = sharpe_ratio(_daily_values(equity))
        if len(values) >= 2 and values[0]:
            summary["period_return"] = (values[-1] - values[0]) / values[0] * 100.0

    return {
        "summary": summary,
        "chart": chart,
        "strategy": strategy,
        "strategy_rows": [] if strategy else strategy_breakdown(db, account, since),
        "symbol_rows": symbol_breakdown(trades),
        "monthly": monthly,
        "recent_closed": recent_closed_trades(trades),
        "has_equity": bool(equity),
        "equity_points": len(equity),
        "days": days,
    }
