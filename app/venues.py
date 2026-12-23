"""Unified trading-venue facade.

OKX keeps its dedicated implementation in ``app.exchange``; the additional
venues (Binance USDT-M futures and Bybit USDT perpetuals) are implemented here
on top of ccxt's unified API. Every function takes the account ("live"/"demo")
and the venue id, so strategies, ledgers and backtests can be scoped per venue.
"""

from __future__ import annotations

import logging

import ccxt

from app import exchange as _okx
from app.config import EXCHANGE_LABELS, SUPPORTED_EXCHANGES, decrypt_value
from app.exchange import ACCOUNTS, DEMO, LIVE, ExchangeError
from app.models import ExchangeCredential, SessionLocal, SystemConfig

logger = logging.getLogger(__name__)

_GENERIC_OPTIONS = {
    "binance": {"defaultType": "future"},
    "bybit": {"defaultType": "swap", "defaultSubType": "linear"},
}

_clients: dict[tuple[str, str], tuple[tuple, object]] = {}
_markets_loaded: dict[tuple[str, str], bool] = {}
_public_clients: dict[str, object] = {}
_public_markets_loaded: dict[str, bool] = {}


# ─── helpers ────────────────────────────────────────────────────────────

def _f(value, default: float = 0.0) -> float:
    try:
        if value is None or value == "":
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _is_supported(exchange: str) -> bool:
    return (exchange or "").lower() in SUPPORTED_EXCHANGES


def _label(exchange: str) -> str:
    return EXCHANGE_LABELS.get(exchange, exchange or "okx")


def exchange_label(exchange: str) -> str:
    return _label(exchange)


def _account_label(account: str) -> str:
    return "模拟" if account == DEMO else "实盘"


def _global_proxy() -> str:
    db = SessionLocal()
    try:
        cfg = db.query(SystemConfig).first()
        return (cfg.okx_proxy or "") if cfg else ""
    finally:
        db.close()


def _load_credentials(exchange: str, account: str) -> dict:
    """Resolve credentials for a non-OKX venue from the local table."""
    db = SessionLocal()
    try:
        row = (
            db.query(ExchangeCredential)
            .filter(ExchangeCredential.exchange == exchange,
                    ExchangeCredential.account == account)
            .first()
        )
        if not row:
            return {}
        return {
            "api_key": decrypt_value(row.api_key_enc) if row.api_key_enc else "",
            "secret": decrypt_value(row.secret_key_enc) if row.secret_key_enc else "",
            "passphrase": decrypt_value(row.passphrase_enc) if row.passphrase_enc else "",
            "proxy": row.proxy or "",
        }
    finally:
        db.close()


def normalize_symbol(symbol: str, exchange: str = "okx") -> str:
    """Normalize a symbol to the venue's canonical form.

    OKX uses instId (``BTC-USDT-SWAP``); Binance/Bybit use the ccxt unified
    linear-swap symbol (``BTC/USDT:USDT``). OKX-style symbols are converted for
    the generic venues so the same document can be copied across venues.
    """
    exchange = (exchange or "okx").lower()
    raw = (symbol or "").strip()
    if not raw:
        return ""
    if exchange == "okx":
        return _okx.normalize_symbol(raw)
    up = raw.upper()
    if "-" in up and up.endswith("-SWAP"):
        parts = up[:-len("-SWAP")].split("-")
        if len(parts) == 2:
            return f"{parts[0]}/{parts[1]}:{parts[1]}"
        return up
    if "/" in up:
        left, rest = up.split("/", 1)
        if ":" in rest:
            return f"{left}/{rest}"
        quote = rest.split(":", 1)[0]
        return f"{left}/{quote}:{quote}"
    return up


def _ccxt_symbol(symbol: str, exchange: str) -> str:
    if exchange == "okx":
        return _okx._ccxt_symbol(symbol)  # noqa: SLF001 - same package helper
    return normalize_symbol(symbol, exchange)


def credentials_configured(account: str, exchange: str = "okx") -> bool:
    exchange = (exchange or "okx").lower()
    if exchange == "okx":
        return _okx.credentials_configured(account)
    creds = _load_credentials(exchange, account)
    return bool(creds.get("api_key") and creds.get("secret"))


def configured_exchanges(account: str) -> list[str]:
    out = []
    for exchange in SUPPORTED_EXCHANGES:
        if credentials_configured(account, exchange):
            out.append(exchange)
    return out


# ─── clients ────────────────────────────────────────────────────────────

def _build_generic_client(exchange: str, account: str, creds: dict, *, public: bool = False):
    cls = getattr(ccxt, exchange, None)
    if cls is None:
        raise ExchangeError(f"ccxt 不支持交易所: {exchange}")
    config = {
        "options": dict(_GENERIC_OPTIONS.get(exchange, {"defaultType": "swap"})),
        "enableRateLimit": True,
    }
    if not public:
        config["apiKey"] = creds.get("api_key", "")
        config["secret"] = creds.get("secret", "")
        if creds.get("passphrase"):
            config["password"] = creds.get("passphrase")
    client = cls(config)
    client.has["fetchCurrencies"] = False
    if account == DEMO and not public:
        try:
            client.set_sandbox_mode(True)
        except Exception as e:
            logger.warning("%s 模拟盘沙盒模式设置失败: %s", exchange, e)
    proxy = creds.get("proxy") or _global_proxy()
    if proxy:
        client.session.proxies = {"http": proxy, "https": proxy}
        client.session.verify = False
    return client


def get_exchange_client(exchange: str, account: str, *, load_markets: bool = True):
    exchange = (exchange or "okx").lower()
    if exchange == "okx":
        return _okx.get_exchange(account, load_markets=load_markets)
    if not _is_supported(exchange):
        raise ExchangeError(f"不支持的交易所: {exchange}")
    creds = _load_credentials(exchange, account)
    if not creds.get("api_key") or not creds.get("secret"):
        raise ExchangeError(f"{_label(exchange)} {_account_label(account)}账户未配置 API 凭证")
    fingerprint = (
        exchange, account, creds.get("api_key"), creds.get("secret"),
        creds.get("passphrase", ""), creds.get("proxy", ""),
    )
    key = (exchange, account)
    cached = _clients.get(key)
    if cached is None or cached[0] != fingerprint:
        client = _build_generic_client(exchange, account, creds)
        _clients[key] = (fingerprint, client)
        _markets_loaded[key] = False
    else:
        client = cached[1]
    if load_markets and not _markets_loaded.get(key):
        try:
            client.load_markets()
        except Exception as e:
            raise ExchangeError(f"加载 {_label(exchange)} 市场失败: {e}") from e
        _markets_loaded[key] = True
    return client


def _get_public_client(exchange: str):
    exchange = (exchange or "okx").lower()
    if exchange == "okx":
        client = _okx._get_public_exchange()  # noqa: SLF001
        if not _okx._markets_loaded.get("public"):  # noqa: SLF001
            _okx._load_swap_markets("public", client)  # noqa: SLF001
        return client
    if not _is_supported(exchange):
        raise ExchangeError(f"不支持的交易所: {exchange}")
    client = _public_clients.get(exchange)
    if client is None:
        client = _build_generic_client(exchange, "public", {"proxy": _global_proxy()}, public=True)
        _public_clients[exchange] = client
        _public_markets_loaded[exchange] = False
    if not _public_markets_loaded.get(exchange):
        try:
            client.load_markets()
        except Exception as e:
            raise ExchangeError(f"加载 {_label(exchange)} 公共行情失败: {e}") from e
        _public_markets_loaded[exchange] = True
    return client


def invalidate_cache(exchange: str | None = None) -> None:
    """Drop cached clients after credentials or proxy changes."""
    _okx.invalidate_exchange_cache()
    if exchange is None:
        _clients.clear()
        _markets_loaded.clear()
        _public_clients.clear()
        _public_markets_loaded.clear()
        return
    exchange = exchange.lower()
    for key in [k for k in _clients if k[0] == exchange]:
        _clients.pop(key, None)
        _markets_loaded.pop(key, None)
    _public_clients.pop(exchange, None)
    _public_markets_loaded.pop(exchange, None)


# ─── read endpoints ─────────────────────────────────────────────────────

def fetch_ohlcv(symbol: str, timeframe: str, limit: int, *, account: str,
                exchange: str = "okx") -> list:
    exchange = (exchange or "okx").lower()
    symbol = normalize_symbol(symbol, exchange)
    if exchange == "okx":
        return _okx.fetch_ohlcv(symbol, timeframe, limit, account=account)
    client = get_exchange_client(exchange, account)
    try:
        return client.fetch_ohlcv(symbol, timeframe=timeframe, limit=limit)
    except Exception as e:
        raise ExchangeError(f"获取 {symbol} K线失败: {e}") from e


def fetch_ticker(symbol: str, *, account: str, exchange: str = "okx") -> dict:
    exchange = (exchange or "okx").lower()
    symbol = normalize_symbol(symbol, exchange)
    if exchange == "okx":
        return _okx.fetch_ticker(symbol, account=account)
    client = get_exchange_client(exchange, account)
    try:
        return client.fetch_ticker(symbol)
    except Exception as e:
        raise ExchangeError(f"获取 {symbol} 行情失败: {e}") from e


def fetch_balance(*, account: str, exchange: str = "okx") -> dict:
    exchange = (exchange or "okx").lower()
    if exchange == "okx":
        return _okx.fetch_balance(account=account)
    client = get_exchange_client(exchange, account)
    try:
        return client.fetch_balance()
    except Exception as e:
        raise ExchangeError(f"获取余额失败: {e}") from e


def fetch_positions(*, account: str, exchange: str = "okx") -> list:
    exchange = (exchange or "okx").lower()
    if exchange == "okx":
        return _okx.fetch_positions(account=account)
    client = get_exchange_client(exchange, account)
    try:
        raw_positions = client.fetch_positions()
    except Exception as e:
        raise ExchangeError(f"获取持仓失败: {e}") from e

    result = []
    for p in raw_positions or []:
        contracts = _f(p.get("contracts"))
        if contracts <= 0:
            continue
        info = p.get("info") or {}
        side = (p.get("side") or "").lower()
        if side not in ("long", "short"):
            info_side = str(info.get("positionSide") or info.get("posSide") or "").lower()
            if info_side in ("long", "short"):
                side = info_side
            elif side in ("buy", "sell"):
                side = "long" if side == "buy" else "short"
        item = dict(p)
        item["symbol"] = normalize_symbol(p.get("symbol") or "", exchange)
        item["side"] = side
        item["contracts"] = contracts
        if not item.get("entryPrice"):
            item["entryPrice"] = _f(info.get("avgPrice") or info.get("entryPrice"))
        if not item.get("contractSize"):
            item["contractSize"] = _f(info.get("contractSize") or info.get("ctVal"), 1.0) or 1.0
        if not item.get("liquidationPrice"):
            item["liquidationPrice"] = _f(info.get("liquidationPrice") or info.get("liqPrice"))
        if not item.get("initialMargin"):
            item["initialMargin"] = _f(info.get("positionInitialMargin") or info.get("initialMargin"))
        result.append(item)
    return result


def fetch_position_tpsl(symbol: str, side: str, *, account: str, exchange: str = "okx"):
    exchange = (exchange or "okx").lower()
    symbol = normalize_symbol(symbol, exchange)
    if exchange == "okx":
        return _okx.fetch_position_tpsl(symbol, side, account=account)
    try:
        client = get_exchange_client(exchange, account)
        orders = client.fetch_open_orders(symbol)
    except Exception as e:
        logger.debug("fetch_position_tpsl(%s) failed for %s: %s", exchange, symbol, e)
        return None, None

    tp_price = None
    sl_price = None
    close_side = "sell" if side == "long" else "buy"
    for o in orders or []:
        o_side = (o.get("side") or "").lower()
        if o_side and o_side != close_side:
            continue
        info = o.get("info") or {}
        trigger = (o.get("stopPrice") or o.get("triggerPrice")
                   or info.get("stopPrice") or info.get("triggerPrice"))
        if trigger in (None, ""):
            continue
        try:
            px = float(trigger)
        except (TypeError, ValueError):
            continue
        text = " ".join(str(x) for x in (
            o.get("type"), o.get("orderType"), info.get("type"),
            info.get("origType"), info.get("orderType"), info.get("stopOrderType"),
        ) if x).upper()
        if "TAKE_PROFIT" in text or "TAKEPROFIT" in text:
            tp_price = px
        elif "STOP" in text:
            sl_price = px
    return tp_price, sl_price


def fetch_top_gainers(top_n: int = 10, min_volume_usdt: float = 500_000,
                      exclude_symbols: list | None = None, *,
                      exchange: str = "okx") -> list[dict] | None:
    exchange = (exchange or "okx").lower()
    if exchange == "okx":
        return _okx.fetch_top_gainers(
            top_n=top_n, min_volume_usdt=min_volume_usdt,
            exclude_symbols=exclude_symbols,
        )
    try:
        client = _get_public_client(exchange)
        tickers = client.fetch_tickers()
    except Exception as e:
        logger.warning("Failed to fetch %s tickers: %s", exchange, e)
        return None

    exclude = {normalize_symbol(s, exchange) for s in (exclude_symbols or [])}
    results = []
    for symbol, ticker in (tickers or {}).items():
        try:
            market = client.market(symbol)
        except Exception:
            continue
        if not market:
            continue
        if not (market.get("swap") and market.get("linear")):
            continue
        if (market.get("quote") or "").upper() != "USDT":
            continue
        norm = normalize_symbol(symbol, exchange)
        if norm in exclude:
            continue
        last = _f(ticker.get("last"))
        pct = ticker.get("percentage")
        if pct in (None, ""):
            prev = _f(ticker.get("previousClose")) or _f(ticker.get("open"))
            pct = ((last - prev) / prev * 100.0) if prev > 0 and last > 0 else None
        try:
            pct = float(pct) if pct is not None else None
        except (TypeError, ValueError):
            pct = None
        volume = _f(ticker.get("quoteVolume"))
        if volume < min_volume_usdt or last <= 0 or pct is None or pct < 1.0:
            continue
        results.append({
            "symbol": norm,
            "price": last,
            "change_pct": round(pct, 2),
            "change_pct_1h": round(pct, 2),
            "bar": "24h",
            "volume_24h": round(volume, 2),
        })
    results.sort(key=lambda x: x["change_pct"], reverse=True)
    return results[:top_n]


def available_symbols(*, account: str, exchange: str = "okx") -> set[str] | None:
    """Symbols actually tradeable on this account's venue (canonical form).

    Public gainers lists (especially OKX mainnet) can contain instruments that
    a simulated/demo account does not offer. Scanning must be filtered against
    the account's own loaded market list before calling AI or fetching OHLCV.
    Returns ``None`` when the list cannot be loaded (caller skips filtering).
    """
    exchange = (exchange or "okx").lower()
    try:
        if exchange == "okx":
            client = _okx.get_exchange(account)
            markets = client.markets or {}
            result = set()
            for key, market in markets.items():
                item = market if isinstance(market, dict) else {}
                norm = normalize_symbol(item.get("id") or key, "okx")
                if norm:
                    result.add(norm)
            return result or None
        client = get_exchange_client(exchange, account)
        markets = client.markets or client.load_markets() or {}
        return {normalize_symbol(sym, exchange) for sym in markets.keys()} or None
    except Exception as e:
        logger.warning("available_symbols(%s/%s) failed: %s", exchange, account, e)
        return None


def fetch_ohlcv_history(symbol: str, timeframe: str, since_ms: int, until_ms: int,
                        *, exchange: str = "okx", max_bars: int = 30000) -> list:
    exchange = (exchange or "okx").lower()
    if exchange == "okx":
        return _okx.fetch_ohlcv_history(
            symbol, timeframe, since_ms, until_ms, max_bars=max_bars
        )
    client = _get_public_client(exchange)
    symbol = normalize_symbol(symbol, exchange)
    try:
        tf_ms = int(client.parse_timeframe(timeframe) * 1000)
    except Exception as e:
        raise ExchangeError(f"未知K线周期: {timeframe}") from e

    cursor = int(since_ms)
    until = int(until_ms)
    collected: dict[int, list] = {}
    for _ in range(400):
        if cursor >= until or len(collected) >= max_bars:
            break
        try:
            batch = client.fetch_ohlcv(symbol, timeframe=timeframe, since=cursor, limit=100)
        except Exception as e:
            if collected:
                break
            raise ExchangeError(f"获取历史K线失败: {e}") from e
        if not batch:
            break
        newest = cursor
        for c in batch:
            try:
                ts = int(c[0])
                row = [ts, float(c[1]), float(c[2]), float(c[3]),
                       float(c[4]), float(c[5])]
            except (TypeError, ValueError, IndexError):
                continue
            if ts < since_ms or ts >= until:
                continue
            collected[ts] = row
            if ts > newest:
                newest = ts
        next_cursor = max(newest + tf_ms, cursor + tf_ms)
        if next_cursor <= cursor:
            break
        cursor = next_cursor
    return [collected[k] for k in sorted(collected)][:max_bars]


# ─── market metadata ────────────────────────────────────────────────────

def market_specs(symbol: str, *, account: str, exchange: str = "okx"):
    """Return (min_amount, amount_precision, contract_size) for a symbol."""
    exchange = (exchange or "okx").lower()
    symbol = normalize_symbol(symbol, exchange)
    min_amount = 0.0
    precision = None
    contract_size = 1.0
    try:
        client = get_exchange_client(exchange, account)
        market = client.market(symbol)
        if isinstance(market, dict):
            min_amount = _f((((market.get("limits") or {}).get("amount") or {}).get("min")))
            precision = (market.get("precision") or {}).get("amount")
            contract_size = _f(
                market.get("contractSize") or (market.get("info") or {}).get("ctVal"),
                1.0,
            )
    except Exception as e:
        logger.debug("market_specs failed %s %s: %s", exchange, symbol, e)
    if contract_size <= 0:
        contract_size = 1.0
    return min_amount, precision, contract_size


def price_to_precision(symbol: str, price: float, *, account: str,
                       exchange: str = "okx") -> float:
    exchange = (exchange or "okx").lower()
    symbol = normalize_symbol(symbol, exchange)
    try:
        client = get_exchange_client(exchange, account)
        return float(client.price_to_precision(symbol, price))
    except Exception:
        return round(float(price), 8)


def amount_to_precision(symbol: str, amount: float, *, account: str,
                        exchange: str = "okx") -> float:
    exchange = (exchange or "okx").lower()
    symbol = normalize_symbol(symbol, exchange)
    try:
        client = get_exchange_client(exchange, account)
        return float(client.amount_to_precision(symbol, amount))
    except Exception:
        return round(float(amount), 8)


# ─── write endpoints ────────────────────────────────────────────────────

def set_leverage(symbol: str, leverage: int, side: str, *, account: str,
                 exchange: str = "okx") -> None:
    exchange = (exchange or "okx").lower()
    symbol = normalize_symbol(symbol, exchange)
    if exchange == "okx":
        _okx.set_leverage(symbol, leverage, side, account=account)
        return
    try:
        client = get_exchange_client(exchange, account)
        client.set_leverage(leverage, symbol)
    except Exception as e:
        logger.warning("set_leverage %s %s %s failed: %s", exchange, symbol, side, e)


def place_order(symbol: str, side: str, amount: float, leverage: int, *,
                account: str, exchange: str = "okx") -> dict:
    exchange = (exchange or "okx").lower()
    symbol = normalize_symbol(symbol, exchange)
    if exchange == "okx":
        return _okx.place_order(symbol, side, amount, leverage, account=account)
    client = get_exchange_client(exchange, account)
    set_leverage(symbol, leverage, side, account=account, exchange=exchange)
    order_side = "buy" if side == "long" else "sell"
    try:
        order = client.create_market_order(symbol, order_side, amount)
    except Exception as e:
        raise ExchangeError(
            f"开仓失败 {symbol} ({_label(exchange)}): {e}"
        ) from e
    logger.info("Order placed [%s] %s %s amount=%s -> %s",
                exchange, symbol, side, amount, order.get("id"))
    return order


def close_position(symbol: str, side: str, amount: float, *,
                   account: str, exchange: str = "okx") -> dict:
    exchange = (exchange or "okx").lower()
    symbol = normalize_symbol(symbol, exchange)
    if exchange == "okx":
        return _okx.close_position(symbol, side, amount, account=account)
    client = get_exchange_client(exchange, account)
    order_side = "sell" if side == "long" else "buy"
    try:
        order = client.create_market_order(
            symbol, order_side, amount, params={"reduceOnly": True}
        )
    except Exception as e:
        raise ExchangeError(f"平仓失败 {symbol} ({_label(exchange)}): {e}") from e
    logger.info("Closed [%s] %s %s amount=%s -> %s",
                exchange, symbol, side, amount, order.get("id"))
    return order


def place_tp_sl(symbol: str, side: str, size: float, tp_price: float,
                sl_price: float, *, account: str, exchange: str = "okx") -> dict:
    exchange = (exchange or "okx").lower()
    symbol = normalize_symbol(symbol, exchange)
    if exchange == "okx":
        return _okx.place_tp_sl(symbol, side, size, tp_price, sl_price, account=account)
    client = get_exchange_client(exchange, account)
    close_side = "sell" if side == "long" else "buy"
    result = {"tp_order_id": "", "sl_order_id": "", "algo_id": "", "error": ""}
    tp_order = None
    try:
        tp_order = client.create_order(
            symbol, "market", close_side, size, None,
            {"reduceOnly": True, "takeProfitPrice": tp_price},
        )
    except Exception as e:
        raise ExchangeError(
            f"设置止盈失败 {symbol} ({_label(exchange)}): {e}"
        ) from e
    try:
        sl_order = client.create_order(
            symbol, "market", close_side, size, None,
            {"reduceOnly": True, "stopLossPrice": sl_price},
        )
    except Exception as e:
        # Do not leave a naked take-profit behind when the stop failed.
        try:
            if tp_order and tp_order.get("id"):
                client.cancel_order(tp_order["id"], symbol)
        except Exception:
            logger.warning("Failed to cancel orphan take-profit for %s", symbol)
        raise ExchangeError(
            f"设置止损失败 {symbol} ({_label(exchange)}): {e}"
        ) from e
    result["tp_order_id"] = tp_order.get("id", "") if tp_order else ""
    result["sl_order_id"] = sl_order.get("id", "") if sl_order else ""
    return result


def cancel_algo_orders(symbol: str, *, account: str, exchange: str = "okx") -> int:
    exchange = (exchange or "okx").lower()
    symbol = normalize_symbol(symbol, exchange)
    if exchange == "okx":
        return _okx.cancel_algo_orders(symbol, account=account)
    try:
        client = get_exchange_client(exchange, account)
        orders = client.fetch_open_orders(symbol)
    except Exception as e:
        logger.debug("cancel_algo_orders list failed for %s: %s", symbol, e)
        return 0

    canceled = 0
    for o in orders or []:
        info = o.get("info") or {}
        text = " ".join(str(x) for x in (
            o.get("type"), info.get("type"), info.get("origType"),
            info.get("stopOrderType"),
        ) if x).upper()
        is_protective = bool(
            o.get("reduceOnly")
            or str(info.get("reduceOnly")).lower() == "true"
            or "STOP" in text or "TAKE_PROFIT" in text or "TAKEPROFIT" in text
        )
        if not is_protective or not o.get("id"):
            continue
        try:
            client.cancel_order(o["id"], symbol)
            canceled += 1
        except Exception as e:
            logger.warning("Failed to cancel order %s on %s: %s", o.get("id"), symbol, e)
    return canceled


def get_contract_size(symbol: str, *, account: str, exchange: str = "okx") -> float:
    _, _, contract_size = market_specs(symbol, account=account, exchange=exchange)
    return contract_size
