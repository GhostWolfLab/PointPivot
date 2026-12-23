"""Report exports: CSV downloads for trades and strategy performance."""

from __future__ import annotations

import csv
import io
from datetime import timezone

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app import reports as report_service
from app.models import Strategy, get_db

router = APIRouter(prefix="/api/reports", tags=["reports"])

ACCOUNTS = ("live", "demo")


def _account(account: str | None) -> str:
    if account and account not in ACCOUNTS:
        raise HTTPException(400, f"未知账户类型: {account}")
    return account or "live"


def _to_float(value, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _bj_time(dt) -> str:
    if not dt:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(report_service.BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _csv_response(filename: str, headers: list[str], rows: list[list]) -> Response:
    buf = io.StringIO()
    # utf-8-sig so Excel on Windows opens the Chinese headers correctly.
    buf.write("\ufeff")
    writer = csv.writer(buf)
    writer.writerow(headers)
    writer.writerows(rows)
    return Response(
        content=buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/trades.csv")
def export_trades_csv(
    account: str | None = None,
    days: int = 0,
    strategy_id: int | None = None,
    db: Session = Depends(get_db),
):
    """All trades of the selected period (open and close)."""
    acct = _account(account)
    days = report_service.normalize_days(days)
    since = report_service.period_since(days)
    trades = report_service.trade_rows(db, acct, since, strategy_id)
    names = {s.id: s.name for s in db.query(Strategy).all()}

    rows = [
        [
            _bj_time(t.created_at),
            report_service.strategy_label(t.strategy_id, names),
            t.symbol,
            "多" if (t.side or "") == "long" else "空",
            "开仓" if (t.action or "") == "open" else "平仓",
            report_service.fmt_price(t.price),
            f"{_to_float(t.quantity):.8f}",
            "" if t.pnl is None else f"{t.pnl:.6f}",
            f"{_to_float(t.fee):.6f}",
            t.order_id or "",
            t.status or "",
        ]
        for t in trades
    ]
    headers = ["时间(北京时间)", "策略", "交易对", "方向", "动作", "价格", "数量",
               "已实现盈亏(USDT)", "手续费(USDT)", "订单ID", "状态"]
    suffix = f"{days}d" if days else "all"
    return _csv_response(f"trades_{acct}_{suffix}.csv", headers, rows)


@router.get("/strategies.csv")
def export_strategies_csv(
    account: str | None = None,
    days: int = 0,
    db: Session = Depends(get_db),
):
    """Strategy leaderboard as CSV."""
    acct = _account(account)
    days = report_service.normalize_days(days)
    since = report_service.period_since(days)
    rows_data = report_service.strategy_breakdown(db, acct, since)

    rows = []
    for r in rows_data:
        rows.append([
            r["strategy_id"],
            r["name"],
            "运行中" if r["enabled"] else "已停止",
            r["trade_count"],
            r["closed_count"],
            f"{r['realized_pnl']:.6f}",
            f"{r['fees']:.6f}",
            f"{r['net_pnl']:.6f}",
            f"{r['win_rate']:.2f}",
            "" if r["payoff_ratio"] is None else f"{r['payoff_ratio']:.4f}",
            "" if r["profit_factor"] is None else f"{r['profit_factor']:.4f}",
            f"{r['max_drawdown']:.6f}",
            r["open_positions"],
            f"{r['unrealized']:.6f}",
            _bj_time(r["last_trade_at"]),
        ])
    headers = ["策略ID", "策略", "状态", "成交笔数", "平仓次数", "已实现盈亏(USDT)",
               "手续费(USDT)", "净盈亏(USDT)", "胜率(%)", "盈亏比", "盈利因子",
               "最大回撤(USDT)", "当前持仓数", "持仓浮盈(USDT)", "最近成交时间"]
    suffix = f"{days}d" if days else "all"
    return _csv_response(f"strategies_{acct}_{suffix}.csv", headers, rows)
