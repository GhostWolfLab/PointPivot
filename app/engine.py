"""Strategy execution engine and scheduler."""

import json
import logging
import random
import time
from datetime import datetime, timedelta

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger

from app.models import (
    SessionLocal, Strategy, StrategyLog, Trade, Position, EquitySnapshot, SystemEvent,
)
from app.exchange import ACCOUNTS, DEMO, LIVE, ExchangeError, normalize_symbol
from app import venues
from app.indicators import calc_indicators, format_klines
from app.ai_client import call_ai, get_ai_info
from app.strategy_docs import (
    DocError, StrategyDoc, get_doc_for_strategy, doc_from_row,
)

logger = logging.getLogger(__name__)

scheduler = BackgroundScheduler(daemon=True)


AI_TPSL_APPENDIX = """

【硬性输出要求（系统附加）】：
- 当 action 为 \"long\" 或 \"short\" 时，必须返回 tp_price 和 sl_price，且为数字。
- 当 action 为 \"close_long\"、\"close_short\" 或 \"hold\" 时，tp_price 和 sl_price 返回 null。
- 仅输出 JSON，不要输出其他文本。
"""

# Enough history for MA/MACD convergence plus the display window.
CANDLE_LIMIT = 200

# After an entry fill, wait briefly and retry TP/SL setup before declaring the
# position unprotected. Each delay is seconds between attempts (3 attempts).
TPSL_RETRY_DELAYS = (0.5, 1.0)

# Candles kept inside each log's market snapshot. The replay chart only needs a
# readable window; storing all 200 per run would bloat the logs table.
SNAPSHOT_CANDLE_LIMIT = 120


def _to_float(value, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _fee_cost(order) -> float:
    fee = _as_dict(_as_dict(order).get("fee"))
    return _to_float(fee.get("cost"), 0.0)


def _with_tpsl_instruction(prompt: str) -> str:
    """Append strict TP/SL output requirement for all strategies."""
    base = prompt or ""
    return f"{base.rstrip()}\n{AI_TPSL_APPENDIX}" if base.strip() else AI_TPSL_APPENDIX.strip()


def _extract_usdt_balance(balance: dict) -> tuple[float, float]:
    """Extract USDT total/free from different ccxt/OKX balance structures."""
    if not isinstance(balance, dict):
        return 0.0, 0.0

    total_candidates = [
        balance.get("total", {}).get("USDT"),
        balance.get("USDT", {}).get("total"),
    ]
    free_candidates = [
        balance.get("free", {}).get("USDT"),
        balance.get("USDT", {}).get("free"),
    ]

    info = balance.get("info", {})
    if isinstance(info, dict):
        data = info.get("data", [])
        if isinstance(data, list) and data:
            d0 = data[0] if isinstance(data[0], dict) else {}
            total_candidates.extend([d0.get("totalEq"), d0.get("adjEq")])
            free_candidates.extend([d0.get("adjEq")])

            details = d0.get("details", [])
            if isinstance(details, list):
                for d in details:
                    if not isinstance(d, dict):
                        continue
                    if d.get("ccy") == "USDT":
                        total_candidates.extend([d.get("eq"), d.get("eqUsd"), d.get("cashBal")])
                        free_candidates.extend([d.get("availEq"), d.get("availBal")])
                        break

                if not any(_to_float(x) > 0 for x in total_candidates):
                    usd_sum = 0.0
                    for d in details:
                        if isinstance(d, dict):
                            usd_sum += _to_float(d.get("eqUsd"), 0.0)
                    if usd_sum > 0:
                        total_candidates.append(usd_sum)

    equity = 0.0
    for item in total_candidates:
        v = _to_float(item)
        if v > 0:
            equity = v
            break

    available = 0.0
    for item in free_candidates:
        v = _to_float(item)
        if v > 0:
            available = v
            break

    return equity, available


def _normalize_symbol(symbol: str, exchange: str = "okx") -> str:
    return venues.normalize_symbol(symbol, exchange)


def _normalize_side(side: str) -> str:
    s = (side or "").lower().strip()
    if s in ("buy", "long"):
        return "long"
    if s in ("sell", "short"):
        return "short"
    return s


def _build_market_snapshot(*, symbol: str, timeframe: str, candles: list,
                           indicators: dict, current_price: float, pos_info: str,
                           use_ai: bool, ai_info: dict | None,
                           exchange: str = "okx") -> str:
    """Serialise the exact market context a decision was made on."""
    recent = []
    for c in (candles or [])[-SNAPSHOT_CANDLE_LIMIT:]:
        try:
            recent.append([
                int(c[0]), float(c[1]), float(c[2]),
                float(c[3]), float(c[4]), float(c[5]),
            ])
        except (TypeError, ValueError, IndexError):
            continue
    payload = {
        "version": 1,
        "exchange": exchange,
        "symbol": symbol,
        "timeframe": timeframe,
        "current_price": float(current_price or 0),
        "candles": recent,
        "indicators": indicators or {},
        "position_info": pos_info or "",
        "use_ai": bool(use_ai),
        "ai": ai_info or None,
    }
    try:
        return json.dumps(payload, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return ""


def _get_market_specs(account: str, symbol: str,
                      exchange: str = "okx") -> tuple[float, object, float]:
    """Return (min_amount, precision, contract_size) for a symbol."""
    return venues.market_specs(symbol, account=account, exchange=exchange)


def _get_price_tick_size(account: str, symbol: str, exchange: str = "okx") -> float:
    client = venues.get_exchange_client(exchange, account)
    tick_size = 0.0001

    try:
        market = client.market(symbol)
        if isinstance(market, dict):
            raw_precision = (market.get("precision", {}) or {}).get("price")
            if isinstance(raw_precision, int):
                tick_size = 10 ** (-raw_precision) if raw_precision >= 0 else tick_size
            else:
                precision_value = _to_float(raw_precision, 0.0)
                if precision_value > 0:
                    tick_size = precision_value if precision_value < 1 else 10 ** (-int(precision_value))
    except Exception:
        pass

    return tick_size if tick_size > 0 else 0.0001


def _adjust_tpsl_prices(account: str, symbol: str, side: str, current_price: float,
                        tp_price: float, sl_price: float,
                        exchange: str = "okx") -> tuple[float, float] | None:
    """Nudge borderline TP/SL. Returns None when the direction is wrong."""
    tick_size = _get_price_tick_size(account, symbol, exchange)
    boundary_tolerance = current_price * 0.005

    if side == "long":
        if tp_price < current_price - boundary_tolerance:
            return None
        if tp_price <= current_price:
            tp_price = current_price + tick_size
        if sl_price > current_price + boundary_tolerance:
            return None
        if sl_price >= current_price:
            sl_price = current_price - tick_size
    elif side == "short":
        if tp_price > current_price + boundary_tolerance:
            return None
        if tp_price >= current_price:
            tp_price = current_price - tick_size
        if sl_price < current_price - boundary_tolerance:
            return None
        if sl_price <= current_price:
            sl_price = current_price + tick_size

    try:
        tp_price = venues.price_to_precision(symbol, tp_price, account=account, exchange=exchange)
        sl_price = venues.price_to_precision(symbol, sl_price, account=account, exchange=exchange)
    except Exception:
        tp_price = round(tp_price, 8)
        sl_price = round(sl_price, 8)

    return tp_price, sl_price


def _normalize_order_amount(account: str, symbol: str, amount: float,
                           exchange: str = "okx"):
    min_amount, precision, _ = _get_market_specs(account, symbol, exchange)

    try:
        normalized = venues.amount_to_precision(symbol, amount, account=account, exchange=exchange)
    except Exception:
        normalized = round(amount, 8)

    return normalized, min_amount, precision


def _record_event(db, level: str, category: str, message: str, detail: str = "") -> None:
    try:
        db.add(SystemEvent(level=level, category=category, message=message, detail=detail))
        db.commit()
    except Exception as e:  # never break the caller for an event write
        logger.warning("Failed to record system event: %s", e)
        db.rollback()


# ─────────────────────────── scheduler ───────────────────────────

def start_scheduler():
    """Initialize the scheduler and load all enabled strategies."""
    if scheduler.running:
        return
    scheduler.start()
    reload_all_jobs()
    logger.info("Scheduler started")


def stop_scheduler():
    if scheduler.running:
        scheduler.shutdown(wait=False)


def reload_all_jobs():
    """Rebuild every job from the database."""
    for job in scheduler.get_jobs():
        job.remove()

    db = SessionLocal()
    try:
        strategies = db.query(Strategy).filter(Strategy.enabled == True).all()  # noqa: E712
        skipped = []
        for s in strategies:
            if not venues.credentials_configured(s.account or LIVE, s.exchange or "okx"):
                skipped.append(f"{s.slug or s.id}({s.account}/{s.exchange or 'okx'})")
                continue
            _add_strategy_job(s)
        logger.info("Loaded %d strategy jobs", len(strategies) - len(skipped))
        if skipped:
            logger.warning("Skipped strategies without credentials: %s", ", ".join(skipped))
    finally:
        db.close()

    for account in ACCOUNTS:
        configured = venues.configured_exchanges(account)
        if not configured:
            continue
        for ex in configured:
            scheduler.add_job(
                sync_positions,
                IntervalTrigger(seconds=30),
                id=f"sync_positions_{account}_{ex}",
                args=[account, ex],
                replace_existing=True,
                max_instances=1,
                # Sync once right after the scheduler starts, then every 30s.
                next_run_time=datetime.now(),
            )
        scheduler.add_job(
            record_equity_snapshot,
            IntervalTrigger(minutes=5),
            id=f"equity_snapshot_{account}",
            args=[account],
            replace_existing=True,
            max_instances=1,
            jitter=60,
        )
        logger.info("Scheduled position sync (%s) and equity snapshot for %s",
                    ", ".join(configured), account)


def _add_strategy_job(strategy: Strategy):
    """Register one strategy's interval job with a startup jitter."""
    job_id = f"strategy_{strategy.id}"
    interval = max(1, int(strategy.interval_minutes or 15))
    scheduler.add_job(
        run_strategy,
        IntervalTrigger(minutes=interval),
        id=job_id,
        args=[strategy.id],
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        # Spread strategies out so a restart does not fire them all at once.
        next_run_time=datetime.now() + timedelta(seconds=random.randint(5, interval * 60)),
    )
    logger.info("Added job %s every %d min (account=%s)", job_id, interval, strategy.account)


def update_strategy_job(strategy_id: int):
    """Add, refresh or drop a strategy's job."""
    db = SessionLocal()
    try:
        strategy = db.query(Strategy).filter(Strategy.id == strategy_id).first()
        job_id = f"strategy_{strategy_id}"
        existing = scheduler.get_job(job_id)

        if not strategy or not strategy.enabled:
            if existing:
                existing.remove()
                logger.info("Removed job %s", job_id)
            return

        if not venues.credentials_configured(strategy.account or LIVE, strategy.exchange or "okx"):
            if existing:
                existing.remove()
            logger.warning("Cannot schedule %s: %s/%s account has no credentials",
                           strategy.slug or strategy_id, strategy.account,
                           strategy.exchange or "okx")
            return

        _add_strategy_job(strategy)
    finally:
        db.close()


def reload_all_strategy_jobs():
    """Convenience wrapper used after a document sync."""
    reload_all_jobs()


# ─────────────────────────── strategy resolution ───────────────────────────

def _resolve_doc(db, strategy: Strategy) -> StrategyDoc | None:
    """Load the strategy document, falling back to mirrored DB columns."""
    try:
        doc = get_doc_for_strategy(strategy)
    except DocError as e:
        logger.error("Strategy doc invalid for %s: %s", strategy.slug, e)
        _record_event(db, "error", "docs",
                      f"策略文档无效: {strategy.slug or strategy.id}", str(e))
        return None

    if doc is not None:
        return doc

    if strategy.prompt_template:
        return doc_from_row(strategy)

    return None


# ─────────────────────────── execution ───────────────────────────

def run_strategy(strategy_id: int):
    """Execute one strategy: gather data, decide, trade."""
    db = SessionLocal()
    try:
        strategy = db.query(Strategy).filter(Strategy.id == strategy_id).first()
        if not strategy:
            logger.error("Strategy %s not found", strategy_id)
            return

        account = strategy.account or LIVE
        doc = _resolve_doc(db, strategy)
        if doc is None:
            logger.error("Strategy %s has no usable document", strategy_id)
            return

        exchange = (strategy.exchange or "okx").lower()
        if not venues.credentials_configured(account, exchange):
            log = StrategyLog(
                strategy_id=strategy.id, symbol="-", account=account, exchange=exchange,
                error_message=(
                    f"{venues.exchange_label(exchange)} {account} 账户未配置 API 凭证，已跳过"
                ),
            )
            db.add(log)
            db.commit()
            return

        # Which symbols to inspect this round.
        if doc.scan.enabled:
            symbols = _scan_symbols_for_strategy(doc, exchange, account=account)
            if symbols is None:
                logger.warning("Strategy %s: gainers scan failed, skipping round", strategy_id)
                return
            if not symbols:
                logger.info("Strategy %s: gainers scan returned nothing", strategy_id)
                return
        else:
            symbols = list(doc.symbols)
        symbols = [venues.normalize_symbol(s, exchange) for s in symbols if s and s.strip()]

        if not symbols:
            logger.warning("Strategy %s has no symbols configured", strategy_id)
            return

        # Include symbols we already hold so exits are always evaluated.
        try:
            all_positions = venues.fetch_positions(account=account, exchange=exchange)
        except ExchangeError as e:
            log = StrategyLog(
                strategy_id=strategy.id, symbol=", ".join(symbols[:3]), account=account,
                exchange=exchange,
                doc_sha=doc.sha, error_message=f"读取持仓失败，本轮跳过: {e}",
            )
            db.add(log)
            db.commit()
            return

        for pos in all_positions:
            sym = pos.get("symbol", "")
            if not sym or sym in symbols:
                continue
            # OKX returns non-SWAP positions (FUTURES/OPTION/MARGIN) for
            # display, but the strategy engine and its indicators trade
            # perpetual swaps only. Don't try to evaluate those symbols here.
            if exchange == "okx":
                inst_type = str(
                    pos.get("instType") or (pos.get("info") or {}).get("instType") or ""
                ).upper()
                if inst_type and inst_type != "SWAP":
                    continue
                if not inst_type and not sym.endswith("-SWAP"):
                    continue
            symbols.append(sym)

        # Equity / available balance, once per round.
        try:
            balance = venues.fetch_balance(account=account, exchange=exchange)
        except ExchangeError as e:
            for symbol in symbols:
                db.add(StrategyLog(
                    strategy_id=strategy.id, symbol=symbol, account=account, exchange=exchange,
                    doc_sha=doc.sha, error_message=f"读取账户权益失败: {e}",
                ))
            db.commit()
            logger.error("Strategy %s: balance fetch failed: %s", strategy_id, e)
            return

        equity, available = _extract_usdt_balance(balance)
        if equity <= 0:
            for symbol in symbols:
                db.add(StrategyLog(
                    strategy_id=strategy.id, symbol=symbol, account=account, exchange=exchange,
                    doc_sha=doc.sha,
                    error_message="账户权益为 0，请确认资金在合约账户",
                ))
            db.commit()
            logger.error("Strategy %s: extracted equity=0", strategy_id)
            return

        # Daily loss circuit breaker (only when configured). It blocks new
        # entries, not the whole round: existing positions must still be
        # evaluated so closing actions can reduce risk.
        daily_blocked = False
        if doc.risk.daily_loss_limit_pct > 0 and _daily_loss_exceeded(
            db, strategy, doc.risk.daily_loss_limit_pct
        ):
            daily_blocked = True
            log = StrategyLog(
                strategy_id=strategy.id, symbol="-", account=account, exchange=exchange,
                doc_sha=doc.sha,
                error_message=(
                    f"当日亏损已达 {doc.risk.daily_loss_limit_pct}% 上限，"
                    "本轮仅允许平仓，暂停开仓"
                ),
            )
            db.add(log)
            db.commit()

        for symbol in symbols:
            try:
                _run_strategy_for_symbol(
                    db, strategy, doc, symbol, equity, available, all_positions,
                    daily_blocked=daily_blocked,
                )
            except Exception as e:
                logger.error("Strategy %s error on %s: %s", strategy_id, symbol, e, exc_info=True)
                db.rollback()
                db.add(StrategyLog(
                    strategy_id=strategy.id, symbol=symbol, account=account, exchange=exchange,
                    doc_sha=doc.sha, error_message=str(e),
                ))
                db.commit()

    except Exception as e:
        logger.error("Strategy %s execution failed: %s", strategy_id, e, exc_info=True)
    finally:
        db.close()


def _daily_loss_exceeded(db, strategy: Strategy, limit_pct: float) -> bool:
    """True when realized PnL today is below -limit_pct% of start-of-day equity."""
    start = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    trades = db.query(Trade).filter(
        Trade.strategy_id == strategy.id,
        Trade.action == "close",
        Trade.created_at >= start,
    ).all()
    realized = sum(_to_float(t.pnl) for t in trades if t.pnl is not None)
    if realized >= 0:
        return False

    account = strategy.account or LIVE
    # Prefer the first snapshot of today as the daily-loss reference; older
    # history must not distort today's percentage. Fall back to the earliest
    # snapshot only when today has no snapshot yet.
    snapshot = (
        db.query(EquitySnapshot)
        .filter(EquitySnapshot.account == account,
                EquitySnapshot.timestamp >= start)
        .order_by(EquitySnapshot.timestamp.asc(), EquitySnapshot.id.asc())
        .first()
    ) or (
        db.query(EquitySnapshot)
        .filter(EquitySnapshot.account == account)
        .order_by(EquitySnapshot.timestamp.asc(), EquitySnapshot.id.asc())
        .first()
    )
    reference = _to_float(snapshot.total_equity) if snapshot else 0.0
    if reference <= 0:
        return False
    return abs(realized) / reference * 100 >= limit_pct


def _cooldown_active(db, strategy: Strategy, symbol: str, minutes: int) -> bool:
    if minutes <= 0:
        return False
    cutoff = datetime.utcnow() - timedelta(minutes=minutes)
    recent = db.query(Trade).filter(
        Trade.strategy_id == strategy.id,
        Trade.symbol == symbol,
        Trade.action == "open",
        Trade.created_at >= cutoff,
    ).first()
    return recent is not None


def _scan_symbols_for_strategy(doc: StrategyDoc, exchange: str = "okx",
                               account: str = LIVE) -> list[str] | None:
    """Return scan candidates merged with the document's fixed symbols."""
    exclude = [venues.normalize_symbol(s, exchange) for s in doc.scan.exclude]
    default_exclude = ["BTC-USDT-SWAP", "ETH-USDT-SWAP"]
    all_exclude = list(set(exclude + default_exclude))

    # Over-fetch candidates: demo accounts may not support every public
    # gainer. Filtering happens before taking the configured top_n so the
    # strategy still receives the requested number of tradeable symbols.
    wanted = doc.scan.top_n or 5
    gainers = venues.fetch_top_gainers(
        top_n=max(wanted * 6, 30),
        min_volume_usdt=doc.scan.min_volume_usdt or 500000,
        exclude_symbols=all_exclude,
        exchange=exchange,
    )
    if gainers is None:
        return None

    min_change = doc.scan.min_change_pct or 3.0
    candidates = [
        g["symbol"] for g in gainers
        if _to_float(g.get("change_pct")) >= min_change
    ]

    # The public OKX gainers board is mainnet-wide; demo accounts have a
    # smaller whitelist (e.g. WOO-USDT-SWAP may not be tradeable there).
    available = venues.available_symbols(account=account, exchange=exchange)
    if available is not None:
        candidates = [s for s in candidates if s in available]

    result: list[str] = []
    for symbol in candidates:
        if symbol not in result:
            result.append(symbol)
    result = result[:wanted]
    for s in doc.symbols:
        norm = venues.normalize_symbol(s, exchange)
        if norm not in result:
            result.append(norm)
    return result


def _rules_engine(doc: StrategyDoc, symbol: str, indicators: dict,
                  all_positions: list) -> dict:
    """Bollinger-band grid strategy driven by document thresholds."""
    rules = doc.rules
    bb_pos = _to_float(indicators.get("bb_position"), 50.0)
    rsi = _to_float(indicators.get("rsi"), 50.0)
    bb_upper = _to_float(indicators.get("bb_upper"), 0.0)
    bb_middle = _to_float(indicators.get("bb_middle"), 0.0)
    bb_lower = _to_float(indicators.get("bb_lower"), 0.0)

    cur_side = None
    for p in all_positions:
        if p.get("symbol") == symbol and abs(_to_float(p.get("contracts"), 0)) > 0:
            cur_side = _normalize_side(p.get("side", ""))
            break

    if cur_side == "long" and bb_pos >= rules.close_bb_pos_long:
        return {"action": "close_long", "confidence": 70,
                "reasoning": f"布林带位置 {bb_pos:.1f} 回到中轨上方，多单止盈平仓",
                "tp_price": None, "sl_price": None}
    if cur_side == "short" and bb_pos <= rules.close_bb_pos_short:
        return {"action": "close_short", "confidence": 70,
                "reasoning": f"布林带位置 {bb_pos:.1f} 回到中轨下方，空单止盈平仓",
                "tp_price": None, "sl_price": None}

    if cur_side is not None:
        return {"action": "hold", "confidence": 60,
                "reasoning": f"已有 {cur_side} 仓位，等待平仓信号",
                "tp_price": None, "sl_price": None}

    if bb_upper <= 0 or bb_lower <= 0 or bb_middle <= 0:
        return {"action": "hold", "confidence": 0,
                "reasoning": "布林带数据无效", "tp_price": None, "sl_price": None}

    band_width = bb_upper - bb_lower

    if bb_pos >= rules.bb_high and rsi >= rules.rsi_high:
        tp = round(bb_middle, 4)
        sl = round(bb_upper + band_width * 0.3, 4)
        return {"action": "short", "confidence": 75,
                "reasoning": f"布林带位置 {bb_pos:.1f} ≥ {rules.bb_high}，RSI={rsi:.1f} 超买，做空，TP={tp} SL={sl}",
                "tp_price": tp, "sl_price": sl}

    if bb_pos <= rules.bb_low and rsi <= rules.rsi_low:
        tp = round(bb_middle, 4)
        sl = round(bb_lower - band_width * 0.3, 4)
        return {"action": "long", "confidence": 75,
                "reasoning": f"布林带位置 {bb_pos:.1f} ≤ {rules.bb_low}，RSI={rsi:.1f} 超卖，做多，TP={tp} SL={sl}",
                "tp_price": tp, "sl_price": sl}

    return {"action": "hold", "confidence": 55,
            "reasoning": f"布林带位置 {bb_pos:.1f}，RSI={rsi:.1f}，无明确信号",
            "tp_price": None, "sl_price": None}


def build_decision_prompt(*, doc: StrategyDoc, symbol: str, candles: list, indicators: dict,
                          current_price: float, all_positions: list, equity: float,
                          available: float, current_time: str | None = None) -> tuple[str, str]:
    """Build the decision prompt for one symbol.

    Shared by the live loop and the backtester so both ask the model the same
    question. Returns ``(prompt, position_info)``.
    """
    pos_info = "无持仓"
    for p in all_positions:
        if p.get("symbol") == symbol:
            pos_info = (
                f"方向: {p.get('side', '')}, 数量: {p.get('contracts', 0)}, "
                f"均价: {p.get('entryPrice', 0)}, 未实现盈亏: {p.get('unrealizedPnl', 0)}"
            )
            break

    template_vars = {
        "symbol": symbol,
        "klines": format_klines(candles),
        "current_time": current_time or datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "current_price": str(current_price),
        "bb_upper": str(indicators.get("bb_upper", "N/A")),
        "bb_middle": str(indicators.get("bb_middle", "N/A")),
        "bb_lower": str(indicators.get("bb_lower", "N/A")),
        "bb_position": str(indicators.get("bb_position", "N/A")),
        "rsi": str(indicators.get("rsi", "N/A")),
        "macd": str(indicators.get("macd", "N/A")),
        "macd_signal": str(indicators.get("macd_signal", "N/A")),
        "macd_histogram": str(indicators.get("macd_histogram", "N/A")),
        "avg_volume": str(indicators.get("avg_volume", "N/A")),
        "last_volume": str(indicators.get("last_volume", "N/A")),
        "volume_change": str(indicators.get("volume_change", "N/A")),
        "volume_trend": str(indicators.get("volume_trend", "N/A")),
        "upper_shadow_ratio": str(indicators.get("upper_shadow_body_ratio", "N/A")),
        "equity": str(round(equity, 2)),
        "available_balance": str(round(available, 2)),
        "position_info": pos_info,
        "indicators": json.dumps(indicators, ensure_ascii=False),
        "bb_width_pct": _to_float(
            (indicators.get("bb_upper", 0) - indicators.get("bb_lower", 0))
            / indicators.get("bb_middle", 1) * 100
            if indicators.get("bb_middle") else 0,
            0.0,
        ),
        "volume_ratio": _to_float(
            indicators.get("last_volume", 0) / indicators.get("avg_volume", 1)
            if indicators.get("avg_volume") else 1.0,
            1.0,
        ),
        "account_balance": str(round(equity, 2)),
        "position_notional_usdt": str(round(doc.risk.position_usdt, 2)),
        "timeframe": doc.timeframe,
    }

    try:
        prompt = doc.body.format(**template_vars)
    except (KeyError, IndexError, ValueError):
        # Unknown placeholder or literal brace: fall back to plain substitution.
        prompt = doc.body
        for k, v in template_vars.items():
            prompt = prompt.replace("{" + k + "}", str(v))
    return _with_tpsl_instruction(prompt), pos_info


def _run_strategy_for_symbol(db, strategy: Strategy, doc: StrategyDoc, symbol: str,
                             equity: float, available: float, all_positions: list,
                             daily_blocked: bool = False):
    """Run the decision loop for a single symbol."""
    account = strategy.account or LIVE
    exchange = (strategy.exchange or "okx").lower()

    try:
        candles = venues.fetch_ohlcv(
            symbol, doc.timeframe, CANDLE_LIMIT, account=account, exchange=exchange
        )
    except ExchangeError as e:
        db.add(StrategyLog(strategy_id=strategy.id, symbol=symbol, account=account,
                           exchange=exchange,
                           doc_sha=doc.sha, error_message=str(e)))
        db.commit()
        return

    if not candles or len(candles) < 30:
        db.add(StrategyLog(
            strategy_id=strategy.id, symbol=symbol, account=account, exchange=exchange,
            doc_sha=doc.sha,
            error_message=f"K线数据不足（{len(candles) if candles else 0} 根），跳过",
        ))
        db.commit()
        return

    # Drop the still-forming candle: it would fake a reversal signal.
    candles = candles[:-1]

    indicators = calc_indicators(candles)
    current_price = _to_float(indicators.get("current_price"))
    if current_price <= 0:
        try:
            ticker = venues.fetch_ticker(symbol, account=account, exchange=exchange)
            current_price = _to_float(ticker.get("last"))
        except ExchangeError:
            current_price = 0.0
    if current_price <= 0:
        db.add(StrategyLog(strategy_id=strategy.id, symbol=symbol, account=account,
                           exchange=exchange,
                           doc_sha=doc.sha, error_message="无法获取当前价格"))
        db.commit()
        return

    prompt, pos_info = build_decision_prompt(
        doc=doc,
        symbol=symbol,
        candles=candles,
        indicators=indicators,
        current_price=current_price,
        all_positions=all_positions,
        equity=equity,
        available=available,
    )

    use_ai = doc.use_ai
    ai_info = None
    if not use_ai:
        ai_result = _rules_engine(doc, symbol, indicators, all_positions)
        prompt = ""
    else:
        try:
            ai_info = get_ai_info(strategy, doc)
        except Exception:  # metadata must never break a trading round
            ai_info = None
        ai_result = call_ai(strategy, prompt, doc=doc, account=account)

    snapshot_json = _build_market_snapshot(
        symbol=symbol,
        timeframe=doc.timeframe,
        candles=candles,
        indicators=indicators,
        current_price=current_price,
        pos_info=pos_info,
        use_ai=use_ai,
        ai_info=ai_info,
        exchange=exchange,
    )

    log = StrategyLog(
        strategy_id=strategy.id,
        symbol=symbol,
        account=account,
        exchange=exchange,
        doc_sha=doc.sha,
        prompt_sent=prompt,
        market_snapshot=snapshot_json,
    )

    if ai_result is None:
        log.error_message = "AI返回格式错误或超时"
        db.add(log)
        db.commit()
        return

    action = ai_result.get("action", "hold")
    confidence = int(_to_float(ai_result.get("confidence"), 0))
    log.ai_raw_response = json.dumps(ai_result, ensure_ascii=False)
    log.parsed_action = action
    log.parsed_confidence = confidence
    log.parsed_reasoning = ai_result.get("reasoning", "")

    if action == "hold":
        db.add(log)
        db.commit()
        return

    # Confidence gate (0 disables the check).
    if action in ("long", "short") and doc.risk.min_confidence > 0:
        if confidence < doc.risk.min_confidence:
            log.error_message = (
                f"置信度 {confidence} 低于门槛 {doc.risk.min_confidence}，未开仓"
            )
            db.add(log)
            db.commit()
            return

    # Daily-loss guard: block only new entries; close actions below still run.
    if action in ("long", "short") and daily_blocked:
        log.error_message = (
            f"当日亏损已达 {doc.risk.daily_loss_limit_pct}% 上限，"
            "仅允许平仓，未开仓"
        )
        db.add(log)
        db.commit()
        return

    try:
        if action in ("long", "short"):
            if _cooldown_active(db, strategy, symbol, doc.risk.cooldown_minutes):
                log.error_message = f"冷却期未结束（{doc.risk.cooldown_minutes} 分钟），未开仓"
                db.add(log)
                db.commit()
                return
            _execute_open(db, strategy, doc, symbol, action, current_price, equity,
                          all_positions, log,
                          ai_tp_price=ai_result.get("tp_price"),
                          ai_sl_price=ai_result.get("sl_price"))
        elif action in ("close_long", "close_short"):
            close_side = "long" if action == "close_long" else "short"
            _execute_close(db, strategy, doc, symbol, close_side, all_positions, log)
    except Exception as e:
        log.error_message = f"交易执行失败: {e}"
        logger.error("Trade execution error: %s", e, exc_info=True)

    db.add(log)
    db.commit()


def _execute_open(db, strategy: Strategy, doc: StrategyDoc, symbol: str, side: str,
                  current_price: float, equity: float, all_positions: list, log: StrategyLog,
                  ai_tp_price=None, ai_sl_price=None):
    """Open a position sized by notional amount."""
    account = strategy.account or LIVE
    exchange = (strategy.exchange or "okx").lower()

    if current_price <= 0 or equity <= 0:
        log.error_message = f"价格或权益数据无效: price={current_price}, equity={equity}"
        return

    # Max concurrent positions across the whole account.
    if doc.risk.max_open_positions > 0:
        open_symbols = {p.get("symbol") for p in all_positions if _to_float(p.get("contracts")) > 0}
        if symbol not in open_symbols and len(open_symbols) >= doc.risk.max_open_positions:
            log.error_message = (
                f"已达最大持仓数 {doc.risk.max_open_positions}，未开仓"
            )
            return

    # Close an opposite position on the same symbol first.
    for p in all_positions:
        if p.get("symbol") != symbol:
            continue
        p_side = _normalize_side(p.get("side", ""))
        p_contracts = _to_float(p.get("contracts"), 0.0)
        if p_contracts > 0 and p_side != side:
            logger.info("Closing opposite position: %s %s %s", symbol, p_side, p_contracts)
            try:
                venues.cancel_algo_orders(symbol, account=account, exchange=exchange)
                close_order = venues.close_position(
                    symbol, p_side, p_contracts, account=account, exchange=exchange
                )
            except ExchangeError as e:
                log.error_message = f"平掉反向仓位失败: {e}"
                return
            close_dict = _as_dict(close_order)
            db.add(Trade(
                strategy_id=strategy.id,
                symbol=symbol,
                side=p_side,
                action="close",
                account=account,
                exchange=exchange,
                price=current_price,
                quantity=p_contracts,
                order_id=close_dict.get("id", ""),
                pnl=_to_float(_as_dict(close_dict.get("info")).get("pnl"), 0.0),
                fee=_fee_cost(close_dict),
            ))

    position_usdt = doc.risk.position_usdt
    if position_usdt <= 0:
        log.error_message = "开仓名义金额无效"
        return

    _, _, contract_size = _get_market_specs(account, symbol, exchange)

    existing_notional = 0.0
    for p in all_positions:
        if p.get("symbol") == symbol and _normalize_side(p.get("side", "")) == side:
            existing_notional = _to_float(p.get("contracts")) * current_price * contract_size
            break

    remaining = position_usdt - existing_notional
    if remaining <= 0:
        log.error_message = f"已达到最大名义仓位限制 ({position_usdt:.2f} USDT)"
        return

    trade_notional = min(remaining, position_usdt)
    trade_margin = trade_notional / max(doc.risk.leverage, 1)
    denom = current_price * contract_size
    if denom <= 0:
        log.error_message = f"合约参数无效: price={current_price}, contract_size={contract_size}"
        return

    raw_quantity = trade_notional / denom
    quantity, min_amount, precision = _normalize_order_amount(
        account, symbol, raw_quantity, exchange
    )

    if quantity <= 0:
        log.error_message = "计算开仓数量为0"
        return

    if min_amount > 0 and quantity < min_amount:
        min_notional = min_amount * current_price * contract_size
        log.error_message = (
            f"下单数量过小: 名义金额={trade_notional:.2f}U, 预估保证金={trade_margin:.2f}U, "
            f"计算张数={quantity}, 最小张数={min_amount}, 合约面值={contract_size}, "
            f"最小名义约={min_notional:.2f}U, 精度={precision}; "
            f"请提高开仓名义金额或更换价格更低/面值更小的交易对"
        )
        return

    # TP/SL must be known before the order is sent.
    try:
        tp_price = round(float(ai_tp_price), 8)
        sl_price = round(float(ai_sl_price), 8)
    except (TypeError, ValueError):
        log.error_message = "AI未返回有效止盈止损价格，本次不开仓"
        return

    adjusted = _adjust_tpsl_prices(
        account, symbol, side, current_price, tp_price, sl_price, exchange
    )
    if adjusted is None:
        log.error_message = (
            f"止盈止损方向错误: {side} 现价={current_price}, TP={ai_tp_price}, SL={ai_sl_price}"
        )
        return
    tp_price, sl_price = adjusted

    if side == "long" and not (tp_price > current_price and sl_price < current_price):
        log.error_message = (
            f"止盈止损方向无效: long 需 TP>现价>SL，当前 TP={tp_price}, 现价={current_price}, SL={sl_price}"
        )
        return
    if side == "short" and not (tp_price < current_price and sl_price > current_price):
        log.error_message = (
            f"止盈止损方向无效: short 需 TP<现价<SL，当前 TP={tp_price}, 现价={current_price}, SL={sl_price}"
        )
        return

    # Risk/reward gate.
    if doc.risk.min_rr_ratio > 0:
        reward = abs(tp_price - current_price)
        risk = abs(current_price - sl_price)
        if risk <= 0:
            log.error_message = "止损距离为 0，未开仓"
            return
        rr = reward / risk
        if rr < doc.risk.min_rr_ratio:
            log.error_message = f"盈亏比 {rr:.2f} 低于要求 {doc.risk.min_rr_ratio}，未开仓"
            return

    try:
        order = venues.place_order(
            symbol, side, quantity, doc.risk.leverage, account=account, exchange=exchange
        )
    except ExchangeError as e:
        log.error_message = str(e)
        return

    order_dict = _as_dict(order)
    log.order_placed = True
    log.order_id = order_dict.get("id", "")

    # Verify the fill before claiming success (a rejected order still returns an id).
    filled = _to_float(_as_dict(order_dict.get("info")).get("accFillSz"), 0.0)
    if filled <= 0:
        filled = _to_float(order_dict.get("filled"), 0.0)
    if filled <= 0 and order_dict.get("status") not in ("closed", "filled"):
        log.error_message = "订单未被成交，已中止设置止盈止损"
        return

    tpsl = {}
    tpsl_error = None
    attempts = len(TPSL_RETRY_DELAYS) + 1
    for attempt in range(attempts):
        try:
            candidate = _as_dict(venues.place_tp_sl(
                symbol, side, filled, tp_price, sl_price, account=account, exchange=exchange
            ))
            if candidate.get("error"):
                raise ExchangeError(str(candidate.get("error")))
            if not (candidate.get("tp_order_id") and candidate.get("sl_order_id")):
                raise ExchangeError(f"止盈止损订单号为空: {candidate}")
            tpsl = candidate
            break
        except Exception as e:
            tpsl_error = e
            if attempt < len(TPSL_RETRY_DELAYS):
                logger.warning(
                    "TP/SL setup failed for %s %s (attempt %d/%d): %s; retrying",
                    side, symbol, attempt + 1, attempts, e,
                )
                time.sleep(TPSL_RETRY_DELAYS[attempt])

    if not tpsl:
        # The position exists but is unprotected: tell the user explicitly.
        log.error_message = (
            f"开仓成功但设置止盈止损失败（已尝试 {attempts} 次），请手动处理: {tpsl_error}"
        )
        db.add(Trade(
            strategy_id=strategy.id, symbol=symbol, side=side, action="open",
            account=account, exchange=exchange, price=current_price, quantity=filled,
            order_id=order_dict.get("id", ""),
            tp_price=tp_price, sl_price=sl_price,
            fee=_fee_cost(order_dict), status="filled",
        ))
        db.commit()
        _record_event(
            db, "error", "trading",
            f"开仓后设置止盈止损失败: {symbol} {side}",
            f"已尝试 {attempts} 次，请手动处理或平仓。最后错误: {tpsl_error}",
        )
        return

    db.add(Trade(
        strategy_id=strategy.id,
        symbol=symbol,
        side=side,
        action="open",
        account=account,
        exchange=exchange,
        price=current_price,
        quantity=filled,
        order_id=order_dict.get("id", ""),
        tp_price=tp_price,
        sl_price=sl_price,
        tp_order_id=tpsl.get("tp_order_id", ""),
        sl_order_id=tpsl.get("sl_order_id", ""),
        fee=_fee_cost(order_dict),
    ))
    db.commit()

    logger.info("Opened %s %s qty=%s price=%s TP=%s SL=%s", side, symbol, filled,
                current_price, tp_price, sl_price)

    try:
        from app.telegram_notify import send_open_notification
        send_open_notification(
            symbol=symbol,
            side=side,
            open_price=current_price,
            tp_price=tp_price,
            sl_price=sl_price,
            reason=log.parsed_reasoning or "",
            strategy_name=strategy.name,
            account=account,
            exchange=exchange,
        )
    except Exception as e:
        logger.warning("Telegram notification error: %s", e)


def _execute_close(db, strategy: Strategy, doc: StrategyDoc, symbol: str, side: str,
                   all_positions: list, log: StrategyLog):
    """Close an existing position and cancel its TP/SL orders."""
    account = strategy.account or LIVE
    exchange = (strategy.exchange or "okx").lower()

    target = None
    for p in all_positions:
        if p.get("symbol") == symbol and _normalize_side(p.get("side", "")) == side:
            target = p
            break

    if target is None:
        log.error_message = f"未找到 {symbol} {side} 持仓，无法平仓"
        return

    contracts = _to_float(target.get("contracts"), 0.0)
    entry_price = _to_float(target.get("entryPrice"), 0.0)
    if contracts <= 0:
        log.error_message = "持仓数量为 0，无法平仓"
        return

    try:
        venues.cancel_algo_orders(symbol, account=account, exchange=exchange)
        order = venues.close_position(symbol, side, contracts, account=account, exchange=exchange)
    except ExchangeError as e:
        log.error_message = str(e)
        return

    order_dict = _as_dict(order)
    log.order_placed = True
    log.order_id = order_dict.get("id", "")

    close_price = _to_float(order_dict.get("average"), 0.0) or _to_float(
        order_dict.get("price"), 0.0
    )
    if close_price <= 0:
        close_price = _to_float(_as_dict(order_dict.get("info")).get("avgPx"), 0.0)

    info = _as_dict(order_dict.get("info"))
    realized_pnl = _to_float(info.get("pnl"), 0.0)
    if realized_pnl == 0.0 and close_price > 0 and entry_price > 0:
        contract_size = _to_float(target.get("contractSize"), 1.0) or 1.0
        direction = 1 if side == "long" else -1
        realized_pnl = (close_price - entry_price) * contracts * contract_size * direction

    db.add(Trade(
        strategy_id=strategy.id,
        symbol=symbol,
        side=side,
        action="close",
        account=account,
        exchange=exchange,
        price=close_price or entry_price,
        quantity=contracts,
        order_id=order_dict.get("id", ""),
        pnl=round(realized_pnl, 6),
        fee=_fee_cost(order_dict),
    ))
    db.commit()

    logger.info("Closed %s %s qty=%s pnl=%s", side, symbol, contracts, realized_pnl)


# ─────────────────────────── position sync ───────────────────────────

def sync_positions(account: str = LIVE, exchange: str = "okx"):
    """Mirror exchange positions into the local table (per account + venue)."""
    db = SessionLocal()
    account = account or LIVE
    exchange = (exchange or "okx").lower()
    try:
        positions = venues.fetch_positions(account=account, exchange=exchange)
    except ExchangeError as e:
        logger.error("Sync positions (%s/%s) failed: %s", account, exchange, e)
        db.close()
        return
    except Exception as e:
        logger.error("Sync positions (%s/%s) unexpected error: %s", account, exchange, e,
                     exc_info=True)
        db.close()
        return

    try:
        # Hedge mode allows a long and a short position on the same symbol at
        # the same time (unique key: account + exchange + symbol + side).
        # Keep both by keying on (symbol, side), never on symbol alone.
        existing = {
            (p.symbol, _normalize_side(p.side)): p
            for p in db.query(Position)
            .filter(Position.account == account, Position.exchange == exchange)
            .all()
        }
        seen = set()

        for p in positions:
            symbol = p.get("symbol") or ""
            side = _normalize_side(p.get("side", "")) or "long"
            if not symbol:
                continue
            key = (symbol, side)
            seen.add(key)

            try:
                tp_price, sl_price = _fetch_tpsl_quiet(account, symbol, side, exchange)
            except Exception:
                tp_price, sl_price = None, None

            row = existing.get(key)
            if row is None:
                row = Position(account=account, exchange=exchange, symbol=symbol, side=side)
                db.add(row)

            row.size = _to_float(p.get("contracts"), 0.0)
            row.avg_price = _to_float(p.get("entryPrice"), 0.0)
            row.contract_size = _to_float(p.get("contractSize"), 1.0) or 1.0
            row.unrealized_pnl = _to_float(p.get("unrealizedPnl"), 0.0)
            row.leverage = int(_to_float(p.get("leverage"), 1) or 1)
            row.margin = _to_float(p.get("initialMargin"), 0.0)
            liq = p.get("liquidationPrice")
            if liq is None:
                liq = _as_dict(p.get("info")).get("liqPx")
            row.liquidation_price = _to_float(liq, 0.0)
            row.tp_price = tp_price
            row.sl_price = sl_price

            if not row.strategy_id:
                matched = db.query(Trade).filter(
                    Trade.action == "open",
                    Trade.symbol == symbol,
                    Trade.account == account,
                    Trade.exchange == exchange,
                    Trade.side == side,
                ).order_by(Trade.created_at.desc()).first()
                if matched:
                    row.strategy_id = matched.strategy_id

        # Positions gone from the exchange are removed locally.
        for key, row in existing.items():
            if key not in seen:
                db.delete(row)

        db.commit()
    except Exception as e:
        logger.error("Sync positions (%s/%s) DB error: %s", account, exchange, e, exc_info=True)
        db.rollback()
    finally:
        db.close()


def _fetch_tpsl_quiet(account: str, symbol: str, side: str, exchange: str = "okx"):
    return venues.fetch_position_tpsl(symbol, side, account=account, exchange=exchange)


def record_equity_snapshot(account: str = LIVE):
    """Record account equity for the chart (summed over configured venues)."""
    db = SessionLocal()
    account = account or LIVE
    try:
        exchanges = venues.configured_exchanges(account)
        if not exchanges:
            logger.error("Equity snapshot (%s): no configured exchange", account)
            return

        total_equity = 0.0
        total_available = 0.0
        for ex in exchanges:
            try:
                balance = venues.fetch_balance(account=account, exchange=ex)
            except Exception as e:
                logger.error("Equity snapshot (%s/%s) error: %s", account, ex, e)
                continue
            equity, available = _extract_usdt_balance(balance)
            if equity > 0:
                total_equity += equity
                total_available += available

        if total_equity > 0:
            db.add(EquitySnapshot(account=account, total_equity=total_equity,
                                  available_balance=total_available))
            db.commit()
    except Exception as e:
        logger.error("Equity snapshot (%s) error: %s", account, e)
        db.rollback()
    finally:
        db.close()
