"""Historical backtest engine for strategy documents.

Decisions are taken on a closed candle and executed at the next candle's open
(no look-ahead). The simulation models fixed-USDT position sizing, fees,
slippage, TP/SL conditional orders, cooldown, confidence gate, min R:R gate and
the daily loss limit. It does not model liquidation or exchange minimum order
sizes — both are stated in the result's ``assumptions``.

Data comes from the local ``kline_cache`` first; missing history is fetched
from OKX's public market API (no credentials required).
"""

from __future__ import annotations

import json
import logging
import re
import threading
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app import reports as report_service
from app import venues
from app.ai_client import call_ai
from app.engine import CANDLE_LIMIT, _rules_engine, build_decision_prompt
from app.exchange import ExchangeError
from app.indicators import calc_indicators
from app.models import BacktestRun, KlineCache, SessionLocal, Strategy
from app.strategy_docs import get_doc_for_strategy

logger = logging.getLogger(__name__)

BJ_TZ = ZoneInfo("Asia/Shanghai")

WARMUP_BARS = 60
MAX_AI_BARS = 500
MAX_HISTORY_BARS = 30000
MAX_RANGE_BARS = 30000
MAX_CURVE_POINTS = 400
MAX_RESULT_TRADES = 2000
MAX_REJECTIONS = 300

DEFAULT_FEE_RATE = 0.0005       # 0.05% per side (OKX taker-ish)
DEFAULT_SLIPPAGE_PCT = 0.02     # 0.02% adverse slippage per fill

_TF_RE = re.compile(r"^(\d+)([mhdw])$", re.IGNORECASE)


class BacktestError(Exception):
    """User-facing backtest failure (bad dates, no data, AI quota...)."""


# ─── time helpers ───────────────────────────────────────────────────────

def timeframe_to_ms(timeframe: str) -> int:
    match = _TF_RE.match((timeframe or "").strip())
    if not match:
        raise BacktestError(f"不支持的K线周期: {timeframe!r}")
    n = int(match.group(1))
    if n <= 0:
        raise BacktestError(f"不支持的K线周期: {timeframe!r}")
    unit = match.group(2).lower()
    return n * {"m": 60_000, "h": 3_600_000, "d": 86_400_000, "w": 604_800_000}[unit]


def _date_to_ms(date_str: str, *, end_exclusive: bool = False) -> int:
    try:
        day = datetime.strptime((date_str or "").strip(), "%Y-%m-%d").replace(tzinfo=BJ_TZ)
    except ValueError as e:
        raise BacktestError(f"日期格式应为 YYYY-MM-DD: {date_str!r}") from e
    if end_exclusive:
        day = day + timedelta(days=1)
    return int(day.astimezone(timezone.utc).timestamp() * 1000)


def default_dates() -> tuple[str, str]:
    today = datetime.now(BJ_TZ).date()
    return (today - timedelta(days=29)).isoformat(), today.isoformat()


def parse_date_range(start_date: str | None, end_date: str | None) -> tuple[int, int]:
    default_start, default_end = default_dates()
    end_str = (end_date or default_end).strip()
    if start_date:
        start_str = start_date.strip()
    else:
        try:
            end_day = datetime.strptime(end_str, "%Y-%m-%d").date()
        except ValueError as e:
            raise BacktestError(f"日期格式应为 YYYY-MM-DD: {end_str!r}") from e
        start_str = (end_day - timedelta(days=29)).isoformat()
    start_ms = _date_to_ms(start_str)
    end_ms = _date_to_ms(end_str, end_exclusive=True)
    if end_ms <= start_ms:
        raise BacktestError("结束日期必须晚于开始日期")
    return start_ms, end_ms


def _fmt_bj(ts_ms: int, fmt: str = "%Y-%m-%d %H:%M") -> str:
    return (
        datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc)
        .astimezone(BJ_TZ).strftime(fmt)
    )


def _utc_day(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def _bj_day(ts_ms: int) -> str:
    return (
        datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc)
        .astimezone(BJ_TZ).strftime("%Y-%m-%d")
    )


def _downsample_points(points: list[dict], max_points: int = MAX_CURVE_POINTS) -> list[dict]:
    if len(points) <= max_points:
        return points
    step = max(1, len(points) // max_points)
    sampled = points[::step]
    if sampled[-1] is not points[-1]:
        sampled.append(points[-1])
    return sampled


# ─── data layer ─────────────────────────────────────────────────────────

def _cached_candles(db: Session, symbol: str, timeframe: str,
                    start_ms: int, end_ms: int, exchange: str = "okx") -> list:
    rows = (
        db.query(KlineCache)
        .filter(
            KlineCache.exchange == exchange,
            KlineCache.symbol == symbol,
            KlineCache.timeframe == timeframe,
            KlineCache.timestamp >= start_ms,
            KlineCache.timestamp < end_ms,
        )
        .order_by(KlineCache.timestamp.asc())
        .all()
    )
    return [
        [r.timestamp, r.open, r.high, r.low, r.close, r.volume]
        for r in rows
    ]


def ensure_history(db: Session, symbol: str, timeframe: str, start_ms: int, end_ms: int,
                   *, fetch: bool = True, exchange: str = "okx") -> tuple[list, dict]:
    """Return cached candles, fetching missing history from the exchange."""
    tf_ms = timeframe_to_ms(timeframe)
    expected = max(0, (end_ms - start_ms) // tf_ms)
    cached = _cached_candles(db, symbol, timeframe, start_ms, end_ms, exchange)
    meta = {"cached": len(cached), "fetched": 0, "added": 0, "warnings": []}

    if fetch and expected - len(cached) > 2:
        try:
            fetched = venues.fetch_ohlcv_history(
                symbol, timeframe, start_ms, end_ms, exchange=exchange,
                max_bars=MAX_HISTORY_BARS,
            )
        except ExchangeError as e:
            meta["warnings"].append(f"无法从交易所补充历史K线（{e}），仅使用本地缓存")
            fetched = []
        if fetched:
            meta["fetched"] = len(fetched)
            existing = {int(c[0]) for c in cached}
            new_rows = []
            for c in fetched:
                ts = int(c[0])
                if ts in existing or ts < start_ms or ts >= end_ms:
                    continue
                existing.add(ts)
                new_rows.append(KlineCache(
                    exchange=exchange, symbol=symbol, timeframe=timeframe, timestamp=ts,
                    open=float(c[1]), high=float(c[2]), low=float(c[3]),
                    close=float(c[4]), volume=float(c[5] or 0.0),
                ))
            if new_rows:
                try:
                    db.add_all(new_rows)
                    db.commit()
                    meta["added"] = len(new_rows)
                except Exception as e:
                    db.rollback()
                    meta["warnings"].append(f"写入K线缓存失败: {e}")
            cached = _cached_candles(db, symbol, timeframe, start_ms, end_ms, exchange)

    if expected > 2 and len(cached) < expected - 2:
        meta["warnings"].append(
            f"K线数量少于预期（预期约 {expected} 根，实际 {len(cached)} 根），可能存在数据缺失"
        )
    meta["bars"] = len(cached)
    return cached, meta


# ─── simulation ─────────────────────────────────────────────────────────

def simulate(*, doc, strategy, candles: list, decision_start_idx: int, symbol: str,
             timeframe: str, mode: str, initial_equity: float, fee_rate: float,
             slippage_pct: float, warnings: list | None = None) -> dict:
    risk = doc.risk
    position_usdt = float(risk.position_usdt or 0)
    if position_usdt <= 0:
        raise BacktestError("策略未配置有效的开仓名义金额（position_usdt）")
    leverage = max(int(risk.leverage or 1), 1)
    min_confidence = int(risk.min_confidence or 0)
    cooldown_min = int(risk.cooldown_minutes or 0)
    daily_limit_pct = float(risk.daily_loss_limit_pct or 0.0)
    min_rr = float(risk.min_rr_ratio or 0.0)
    slip = float(slippage_pct or 0.0) / 100.0
    fee_rate = float(fee_rate or 0.0)

    n = len(candles)
    equity = float(initial_equity)
    position = None
    trades: list[dict] = []
    rejections: list[dict] = []
    decisions = {"long": 0, "short": 0, "close_long": 0, "close_short": 0, "hold": 0}
    equity_curve: list[dict] = []
    pending = None
    last_open_ts = None
    day_key = None
    day_start_equity = equity
    day_gross = 0.0
    ai_attempts = ai_failures = ai_successes = 0

    def record_rejection(ts: int, action: str, reason: str) -> None:
        if len(rejections) < MAX_REJECTIONS:
            rejections.append({
                "time": ts, "time_label": _fmt_bj(ts),
                "action": action, "reason": reason,
            })

    def current_unrealized(price: float) -> float:
        if not position:
            return 0.0
        direction = 1.0 if position["side"] == "long" else -1.0
        return (price - position["entry_price"]) * position["quantity"] * direction

    def close_position(price_raw: float, ts: int, reason: str) -> None:
        nonlocal position, equity, day_gross
        pos = position
        side = pos["side"]
        exit_price = price_raw * (1.0 - slip) if side == "long" else price_raw * (1.0 + slip)
        if exit_price <= 0:
            exit_price = price_raw
        qty = pos["quantity"]
        notional = exit_price * qty
        fee = notional * fee_rate
        direction = 1.0 if side == "long" else -1.0
        gross = (exit_price - pos["entry_price"]) * qty * direction
        equity += gross - fee
        day_gross += gross
        trades.append({
            "time": ts, "time_label": _fmt_bj(ts), "action": "close", "side": side,
            "price": round(exit_price, 8), "quantity": round(qty, 8),
            "notional": round(notional, 6), "pnl": round(gross, 6),
            "fee": round(fee, 6), "reason": reason,
        })
        position = None

    def open_position(side: str, price_raw: float, ts: int, tp: float, sl: float,
                      reason: str) -> bool:
        nonlocal position, equity
        entry = price_raw * (1.0 + slip) if side == "long" else price_raw * (1.0 - slip)
        if entry <= 0:
            record_rejection(ts, side, "执行价格无效，未开仓")
            return False
        if side == "long" and not (tp > entry and sl < entry):
            record_rejection(
                ts, side,
                f"执行后止盈止损方向无效（入场={entry:.4f}, TP={tp}, SL={sl}），未开仓",
            )
            return False
        if side == "short" and not (tp < entry and sl > entry):
            record_rejection(
                ts, side,
                f"执行后止盈止损方向无效（入场={entry:.4f}, TP={tp}, SL={sl}），未开仓",
            )
            return False
        qty = position_usdt / entry
        if qty <= 0:
            record_rejection(ts, side, "计算开仓数量为 0，未开仓")
            return False
        fee = position_usdt * fee_rate
        equity -= fee
        position = {
            "side": side, "quantity": qty, "entry_price": entry,
            "tp_price": tp, "sl_price": sl, "opened_ts": ts,
            "leverage": leverage,
        }
        trades.append({
            "time": ts, "time_label": _fmt_bj(ts), "action": "open", "side": side,
            "price": round(entry, 8), "quantity": round(qty, 8),
            "notional": round(position_usdt, 6), "pnl": None,
            "fee": round(fee, 6), "reason": reason,
        })
        return True

    for i in range(decision_start_idx, n):
        ts = int(candles[i][0])
        o = float(candles[i][1])
        h = float(candles[i][2])
        low = float(candles[i][3])
        c = float(candles[i][4])

        key = _utc_day(ts)
        if key != day_key:
            day_key = key
            day_gross = 0.0
            day_start_equity = equity + current_unrealized(o)
            if day_start_equity <= 0:
                day_start_equity = equity

        # 1) execute the decision made on the previous closed candle at this open
        if pending is not None:
            action = pending["action"]
            if action in ("close_long", "close_short"):
                want = "long" if action == "close_long" else "short"
                if position and position["side"] == want:
                    close_position(o, ts, pending["reason"] or "决策平仓")
                else:
                    record_rejection(ts, action, "无对应持仓可平")
            elif action in ("long", "short"):
                side = action
                if position and position["side"] == side:
                    record_rejection(ts, side, "已有同方向持仓，忽略重复开仓信号")
                else:
                    if position:
                        close_position(o, ts, "反向开仓前平仓")
                    if open_position(side, o, ts, pending["tp"], pending["sl"],
                                     pending["reason"]):
                        last_open_ts = ts
            pending = None

        # 2) TP/SL conditional orders (conservative: stop-loss wins ties)
        if position:
            if position["side"] == "long":
                if low <= position["sl_price"]:
                    close_position(position["sl_price"], ts, "止损")
                elif h >= position["tp_price"]:
                    close_position(position["tp_price"], ts, "止盈")
            else:
                if h >= position["sl_price"]:
                    close_position(position["sl_price"], ts, "止损")
                elif low <= position["tp_price"]:
                    close_position(position["tp_price"], ts, "止盈")

        # 3) end of data: realize any open position at the last close
        if i == n - 1 and position:
            close_position(c, ts, "期末平仓")

        # 4) mark-to-market equity at the close of this candle
        mark_equity = equity + current_unrealized(c)
        equity_curve.append({"timestamp": ts, "equity": round(mark_equity, 4)})

        if i >= n - 1:
            break

        # 5) decision on this closed candle
        window = candles[max(0, i - CANDLE_LIMIT + 1): i + 1]
        indicators = calc_indicators(window)
        if not indicators:
            decisions["hold"] += 1
            record_rejection(ts, "hold", "技术指标计算失败，跳过")
            continue

        position_info = [{
            "symbol": symbol,
            "side": position["side"],
            "contracts": position["quantity"],
            "entryPrice": position["entry_price"],
            "unrealizedPnl": current_unrealized(c),
        }] if position else []

        if mode == "rules":
            decision = _rules_engine(doc, symbol, indicators, position_info)
        else:
            prompt, _ = build_decision_prompt(
                doc=doc, symbol=symbol, candles=window, indicators=indicators,
                current_price=c, all_positions=position_info,
                equity=mark_equity, available=mark_equity,
                current_time=_fmt_bj(ts, "%Y-%m-%d %H:%M:%S"),
            )
            ai_attempts += 1
            decision = call_ai(
                strategy, prompt, doc=doc,
                account=(getattr(strategy, "account", None) or "live"),
            )
            if decision is None:
                ai_failures += 1
                record_rejection(ts, "ai_error", "AI 调用失败或返回格式错误")
                if ai_successes == 0 and ai_failures >= 3:
                    raise BacktestError("AI 模型连续调用失败，请检查模型配置与网络后重试")
                continue
            ai_successes += 1

        if not isinstance(decision, dict):
            decisions["hold"] += 1
            record_rejection(ts, "hold", "决策结果格式错误")
            continue

        action = str(decision.get("action", "hold"))
        confidence = int(decision.get("confidence") or 0)
        reason = str(decision.get("reasoning") or "")
        if action not in decisions:
            decisions["hold"] += 1
            record_rejection(ts, action, "未知决策动作")
            continue
        decisions[action] += 1

        if action == "hold":
            continue

        if action in ("close_long", "close_short"):
            want = "long" if action == "close_long" else "short"
            if not (position and position["side"] == want):
                record_rejection(ts, action, "无对应持仓可平，忽略平仓信号")
                continue
            pending = {"action": action, "reason": reason or "决策平仓"}
            continue

        # opening decision — gates mirror the live engine
        side = action
        if min_confidence > 0 and confidence < min_confidence:
            record_rejection(ts, side, f"置信度 {confidence} 低于门槛 {min_confidence}")
            continue
        if cooldown_min > 0 and last_open_ts is not None and \
                (ts - last_open_ts) < cooldown_min * 60_000:
            record_rejection(ts, side, f"冷却期未结束（{cooldown_min} 分钟）")
            continue
        if daily_limit_pct > 0 and day_gross < 0 and day_start_equity > 0:
            loss_pct = abs(day_gross) / day_start_equity * 100.0
            if loss_pct >= daily_limit_pct:
                record_rejection(
                    ts, side,
                    f"当日亏损 {loss_pct:.2f}% 已达上限 {daily_limit_pct}%",
                )
                continue
        if position and position["side"] == side:
            record_rejection(ts, side, "已有同方向持仓")
            continue
        if not position and mark_equity <= 0:
            record_rejection(ts, side, "账户权益不足，未能开仓")
            continue

        try:
            tp = float(decision.get("tp_price"))
            sl = float(decision.get("sl_price"))
        except (TypeError, ValueError):
            record_rejection(ts, side, "决策未返回有效的止盈止损价格，未开仓")
            continue
        if side == "long" and not (tp > c and sl < c):
            record_rejection(
                ts, side,
                f"止盈止损方向无效: long 需 TP>现价>SL（TP={tp}, 现价={c}, SL={sl}）",
            )
            continue
        if side == "short" and not (tp < c and sl > c):
            record_rejection(
                ts, side,
                f"止盈止损方向无效: short 需 TP<现价<SL（TP={tp}, 现价={c}, SL={sl}）",
            )
            continue
        if min_rr > 0:
            reward = abs(tp - c)
            risk_distance = abs(c - sl)
            rr = reward / risk_distance if risk_distance > 0 else 0.0
            if rr < min_rr:
                record_rejection(ts, side, f"盈亏比 {rr:.2f} 低于要求 {min_rr}")
                continue

        pending = {
            "action": side, "tp": tp, "sl": sl,
            "reason": reason, "decision_price": c,
        }

    # ── metrics ────────────────────────────────────────────────────
    opens = [t for t in trades if t["action"] == "open"]
    closes = [t for t in trades if t["action"] == "close"]
    pnls = [float(t["pnl"] or 0.0) for t in closes]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    fees = sum(float(t["fee"]) for t in trades)
    realized = sum(pnls)
    final_equity = equity
    net_pnl = final_equity - float(initial_equity)

    values = [p["equity"] for p in equity_curve]
    dd_abs, dd_pct = report_service.max_drawdown(values)

    daily_values: list[float] = []
    last_day = None
    for point in equity_curve:
        day = _bj_day(point["timestamp"])
        if day != last_day:
            daily_values.append(point["equity"])
            last_day = day
        else:
            daily_values[-1] = point["equity"]
    sharpe = report_service.sharpe_ratio(daily_values)

    avg_win = sum(wins) / len(wins) if wins else 0.0
    avg_loss = sum(losses) / len(losses) if losses else 0.0
    profit_factor = (sum(wins) / abs(sum(losses))) if losses and abs(sum(losses)) > 0 else None
    payoff_ratio = (avg_win / abs(avg_loss)) if wins and losses and avg_loss else None

    loss_streak = max_streak = 0
    for p in pnls:
        if p < 0:
            loss_streak += 1
            max_streak = max(max_streak, loss_streak)
        else:
            loss_streak = 0

    first_close = float(candles[decision_start_idx][4])
    last_close = float(candles[-1][4])
    buy_hold = (last_close / first_close - 1) * 100.0 if first_close > 0 else 0.0

    curve = [
        {"timestamp": p["timestamp"], "time": _fmt_bj(p["timestamp"]),
         "equity": round(p["equity"], 2)}
        for p in equity_curve
    ]
    sampled_curve = _downsample_points(curve, MAX_CURVE_POINTS)

    summary = {
        "initial_equity": round(float(initial_equity), 2),
        "final_equity": round(final_equity, 2),
        "net_pnl": round(net_pnl, 2),
        "realized_pnl": round(realized, 6),
        "fees": round(fees, 6),
        "total_return_pct": round(net_pnl / float(initial_equity) * 100.0, 2)
            if initial_equity else 0.0,
        "trade_count": len(opens),
        "closed_count": len(closes),
        "win_count": len(wins),
        "loss_count": len(losses),
        "win_rate": round(len(wins) / len(closes) * 100.0, 2) if closes else 0.0,
        "avg_win": round(avg_win, 2),
        "avg_loss": round(avg_loss, 2),
        "payoff_ratio": round(payoff_ratio, 2) if payoff_ratio is not None else None,
        "profit_factor": round(profit_factor, 2) if profit_factor is not None else None,
        "max_drawdown_abs": round(dd_abs, 2),
        "max_drawdown_pct": round(dd_pct, 2),
        "max_loss_streak": max_streak,
        "sharpe": round(sharpe, 2) if sharpe is not None else None,
        "buy_hold_return_pct": round(buy_hold, 2),
        "leverage": leverage,
        "position_usdt": position_usdt,
    }

    return {
        "symbol": symbol,
        "timeframe": timeframe,
        "mode": mode,
        "bars": n,
        "decision_bars": n - 1 - decision_start_idx,
        "warmup_bars": decision_start_idx,
        "summary": summary,
        "equity_curve": sampled_curve,
        "trades": trades[:MAX_RESULT_TRADES],
        "trades_truncated": len(trades) > MAX_RESULT_TRADES,
        "decisions": decisions,
        "ai": (
            {"attempts": ai_attempts, "successes": ai_successes, "failures": ai_failures}
            if mode == "ai" else None
        ),
        "rejections": rejections,
        "assumptions": {
            "execution": "收盘K线产生信号，下一根K线开盘价成交（买入加滑点、卖出减滑点）",
            "fee_rate": fee_rate,
            "slippage_pct": slippage_pct,
            "position_sizing": f"每笔固定名义金额 {position_usdt:g} USDT，按成交价换算数量",
            "tp_sl": "用K线高低点判断止盈止损；同一根K线同时触及时按止损优先（保守估计）",
            "daily_loss": "按 UTC 自然日统计已实现毛盈亏；日初权益为当日第一根K线开盘时的权益",
            "liquidation": "未模拟强平、资金费率与最小下单张数",
            "warmup": f"前 {WARMUP_BARS} 根K线只用于预热指标，不产生交易",
        },
        "warnings": list(warnings or []),
    }


# ─── runner ─────────────────────────────────────────────────────────────

def execute_backtest(db: Session, strategy: Strategy, doc, run: BacktestRun) -> dict:
    exchange = (strategy.exchange or "okx").lower()
    symbol = venues.normalize_symbol(run.symbol, exchange)
    if not symbol:
        raise BacktestError("交易对不能为空")
    timeframe = (run.timeframe or doc.timeframe or "15m").strip()
    timeframe_to_ms(timeframe)

    requested_mode = (run.mode or "auto").lower()
    if requested_mode not in ("auto", "rules", "ai"):
        raise BacktestError(f"未知回测模式: {requested_mode}")
    mode = "ai" if requested_mode == "ai" or (
        requested_mode == "auto" and doc.use_ai
    ) else "rules"

    start_ms = int(run.start_ms or 0)
    end_ms = int(run.end_ms or 0)
    tf_ms = timeframe_to_ms(timeframe)
    if end_ms <= start_ms:
        raise BacktestError("回测时间范围无效")

    total_bars = (end_ms - start_ms) // tf_ms
    if total_bars > MAX_RANGE_BARS:
        raise BacktestError(
            f"时间范围过长（约 {total_bars} 根K线，最多 {MAX_RANGE_BARS} 根），请缩短日期范围"
        )

    history_start = start_ms - (CANDLE_LIMIT + 5) * tf_ms
    candles, data_meta = ensure_history(
        db, symbol, timeframe, history_start, end_ms, exchange=exchange
    )
    if not candles:
        raise BacktestError(
            "所选时间范围内没有K线数据，且无法从交易所获取。"
            "请检查交易对、日期范围以及网络/代理设置。"
        )

    decision_start_idx = next(
        (i for i, c in enumerate(candles) if int(c[0]) >= start_ms), None
    )
    if decision_start_idx is None:
        raise BacktestError("所选时间范围内没有K线数据")
    if len(candles) - decision_start_idx < 2:
        raise BacktestError("所选时间范围内的K线过少，无法回测")
    if decision_start_idx < 30:
        raise BacktestError(
            f"起始日期之前可用的历史K线不足（需要至少 30 根预热K线，"
            f"当前 {decision_start_idx} 根）。请选择更晚的开始日期。"
        )

    decision_bars = len(candles) - 1 - decision_start_idx
    if mode == "ai" and decision_bars > MAX_AI_BARS:
        raise BacktestError(
            f"AI 模式最多回测 {MAX_AI_BARS} 根决策K线（当前 {decision_bars} 根）。"
            "请缩短日期范围、改用规则模式，或换用更长周期的策略。"
        )

    warnings = list(data_meta.get("warnings") or [])

    result = simulate(
        doc=doc,
        strategy=strategy,
        candles=candles,
        decision_start_idx=decision_start_idx,
        symbol=symbol,
        timeframe=timeframe,
        mode=mode,
        initial_equity=float(run.initial_equity or 1000.0),
        fee_rate=float(run.fee_rate if run.fee_rate is not None else DEFAULT_FEE_RATE),
        slippage_pct=float(run.slippage_pct if run.slippage_pct is not None
                           else DEFAULT_SLIPPAGE_PCT),
        warnings=warnings,
    )

    result.update({
        "strategy_id": strategy.id,
        "strategy_name": strategy.name,
        "exchange": exchange,
        "start_ms": start_ms,
        "end_ms": end_ms,
        "start_date": _fmt_bj(start_ms, "%Y-%m-%d"),
        "end_date": _fmt_bj(end_ms - 1, "%Y-%m-%d"),
        "requested_mode": requested_mode,
        "data": data_meta,
    })
    return result


def run_backtest(run_id: int) -> None:
    """Background entry point: execute a BacktestRun and persist its result."""
    db = SessionLocal()
    try:
        run = db.query(BacktestRun).filter(BacktestRun.id == run_id).first()
        if not run:
            return
        run.status = "running"
        run.error = ""
        db.commit()
        try:
            strategy = db.query(Strategy).filter(Strategy.id == run.strategy_id).first()
            if not strategy:
                raise BacktestError("策略不存在")
            doc = get_doc_for_strategy(strategy)
            if doc is None:
                raise BacktestError("策略文档不可用（可能是文档已丢失的孤立记录）")
            result = execute_backtest(db, strategy, doc, run)
            run.result_json = json.dumps(result, ensure_ascii=False)
            run.bars = int(result.get("bars") or 0)
            run.mode = result.get("mode", run.mode)
            run.exchange = result.get("exchange", run.exchange)
            run.status = "done"
            run.finished_at = datetime.utcnow()
            db.commit()
        except BacktestError as e:
            db.rollback()
            run = db.query(BacktestRun).filter(BacktestRun.id == run_id).first()
            if run:
                run.status = "failed"
                run.error = str(e)
                run.finished_at = datetime.utcnow()
                db.commit()
        except Exception as e:
            logger.exception("Backtest %s failed", run_id)
            db.rollback()
            run = db.query(BacktestRun).filter(BacktestRun.id == run_id).first()
            if run:
                run.status = "failed"
                run.error = f"回测执行失败: {e}"
                run.finished_at = datetime.utcnow()
                db.commit()
    finally:
        db.close()


def start_backtest(run_id: int) -> None:
    thread = threading.Thread(target=run_backtest, args=(run_id,), daemon=True,
                              name=f"backtest-{run_id}")
    thread.start()
