"""OKX exchange client via ccxt.

Every function takes an explicit ``account`` ("live" or "demo"). There is no
default on purpose: forgetting to pass it is a programming error, not a silent
trade on the wrong account.
"""

import logging

import ccxt
import urllib3

from app.config import decrypt_value
from app.models import SessionLocal, SystemConfig

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
logger = logging.getLogger(__name__)

LIVE = "live"
DEMO = "demo"
ACCOUNTS = (LIVE, DEMO)


class ExchangeError(Exception):
    """Raised when the exchange interaction failed in a way callers must see."""


class CredentialsMissing(ExchangeError):
    """Raised when the requested account has no usable API credentials."""


def _is_pos_side_error(error: Exception) -> bool:
    message = str(error)
    if "Parameter posSide error" in message or '"sCode":"51000"' in message:
        return True
    # ccxt wraps OKX errors differently across versions; keep the detection
    # broad enough to trigger the net-mode fallback for posSide parameter errors.
    lower = message.lower()
    return "posside" in lower and ("51000" in message or "posside error" in lower)


def _algo_error(resp) -> str:
    """Return an error description for a failed OKX algo-order response."""
    if not isinstance(resp, dict):
        return "交易所返回空响应"
    code = str(resp.get("code") or "")
    msg = str(resp.get("msg") or "")
    if code not in ("", "0"):
        data = resp.get("data") or []
        first = data[0] if data else {}
        detail = ""
        if isinstance(first, dict) and first:
            detail = f" sCode={first.get('sCode', '')} sMsg={first.get('sMsg', '')}"
        return f"code={code} msg={msg}{detail}".strip()
    data = resp.get("data") or []
    if not data:
        return f"响应没有 data（msg={msg or '-'}）"
    first = data[0] or {}
    s_code = str(first.get("sCode") or "")
    if s_code not in ("", "0"):
        return f"sCode={s_code} sMsg={first.get('sMsg') or first}"
    return ""


def _tp_sl_payload(inst_id: str, close_side: str, size: float,
                   tp_price: float, sl_price: float, *,
                   pos_side: str | None = None, reduce_only: bool = False) -> dict:
    """Build an OKX OCO algo payload for the matching position mode.

    OKX requires posSide=long/short in long/short (hedge) mode; reduceOnly is
    only valid for net mode (and is mandatory there). Sending reduceOnly in
    long/short mode makes the OCO request fail, leaving the just-opened
    position unprotected.
    """
    payload = {
        "instId": inst_id,
        "tdMode": "isolated",
        "side": close_side,
        "ordType": "oco",
        "sz": str(size),
        "tpTriggerPx": str(tp_price),
        "tpOrdPx": "-1",
        "slTriggerPx": str(sl_price),
        "slOrdPx": "-1",
    }
    if pos_side:
        payload["posSide"] = pos_side
    if reduce_only:
        payload["reduceOnly"] = True
    return payload


# ─────────────────────────── symbol helpers ───────────────────────────

def normalize_symbol(symbol: str) -> str:
    """Normalize any ccxt / OKX notation to OKX instId (BTC-USDT-SWAP)."""
    s = (symbol or "").upper().strip()
    if not s:
        return ""
    if "-" in s and s.endswith("-SWAP"):
        return s
    if "/" in s:
        base_quote = s.split(":", 1)[0].replace("/", "-")
        if base_quote.endswith("-SWAP"):
            return base_quote
        return f"{base_quote}-SWAP"
    return s


def _ccxt_symbol(symbol: str) -> str:
    """Convert OKX instId to the unified ccxt symbol (BTC/USDT:USDT)."""
    norm = normalize_symbol(symbol)
    if norm.endswith("-SWAP") and "-" in norm:
        parts = norm[:-len("-SWAP")].split("-")
        if len(parts) == 2:
            return f"{parts[0]}/{parts[1]}:{parts[1]}"
    return symbol


# ─────────────────────────── configuration ───────────────────────────

def _load_okx_config(account: str) -> dict:
    """Load OKX credentials for one account (decrypted)."""
    if account not in ACCOUNTS:
        raise ExchangeError(f"未知账户类型: {account}")

    db = SessionLocal()
    try:
        cfg = db.query(SystemConfig).first()
        if not cfg:
            return {}

        if account == DEMO:
            api_key = decrypt_value(cfg.okx_sim_api_key_enc)
            secret = decrypt_value(cfg.okx_sim_secret_key_enc)
            password = decrypt_value(cfg.okx_sim_passphrase_enc)
            if not api_key:
                # Legacy installs stored a single credential pair.
                api_key = decrypt_value(cfg.okx_api_key_enc)
                secret = decrypt_value(cfg.okx_secret_key_enc)
                password = decrypt_value(cfg.okx_passphrase_enc)
            simulated = True
        else:
            api_key = decrypt_value(cfg.okx_api_key_enc)
            secret = decrypt_value(cfg.okx_secret_key_enc)
            password = decrypt_value(cfg.okx_passphrase_enc)
            simulated = False

        return {
            "api_key": api_key or "",
            "secret": secret or "",
            "password": password or "",
            "simulated": simulated,
            "proxy": cfg.okx_proxy or "",
        }
    finally:
        db.close()


def credentials_configured(account: str) -> bool:
    """True when the account has a full credential triple."""
    try:
        creds = _load_okx_config(account)
    except ExchangeError:
        return False
    return bool(creds.get("api_key") and creds.get("secret") and creds.get("password"))


def account_enabled(account: str) -> bool:
    """Both accounts are always considered enabled; only credentials gate use."""
    return credentials_configured(account)


# ─────────────────────────── exchange cache ───────────────────────────

# account -> (fingerprint, exchange). The fingerprint covers every input that
# would require rebuilding the client, so a settings change takes effect
# without an app restart, and two accounts never share a mutable instance.
_cache: dict[str, tuple[tuple, ccxt.okx]] = {}
_markets_loaded: dict[str, bool] = {}
# (account, instType) -> raw public instrument metadata (ctVal etc.). Loaded
# lazily only for position types that actually appear in the account.
_instrument_meta: dict[tuple[str, str], dict[str, dict]] = {}


def _build_exchange(creds: dict) -> ccxt.okx:
    headers = {}
    if creds.get("simulated"):
        headers["x-simulated-trading"] = "1"

    config = {
        "apiKey": creds.get("api_key", ""),
        "secret": creds.get("secret", ""),
        "password": creds.get("password", ""),
        "options": {"defaultType": "swap"},
        "headers": headers,
        "enableRateLimit": True,
    }
    exchange = ccxt.okx(config)
    # Skip the private currencies endpoint so load_markets works without keys.
    exchange.has["fetchCurrencies"] = False

    proxy = creds.get("proxy", "")
    if proxy:
        exchange.session.proxies = {"http": proxy, "https": proxy}
        # Clash-style MITM proxies break TLS verification.
        exchange.session.verify = False
    return exchange


def get_exchange(account: str, *, load_markets: bool = True) -> ccxt.okx:
    """Return a cached exchange client bound to ``account``."""
    creds = _load_okx_config(account)
    if not creds.get("api_key"):
        raise CredentialsMissing(
            f"{'模拟' if account == DEMO else '实盘'}账户未配置 API 凭证"
        )

    fingerprint = (
        creds.get("api_key"),
        creds.get("secret"),
        creds.get("password"),
        bool(creds.get("simulated")),
        creds.get("proxy", ""),
    )

    cached = _cache.get(account)
    if cached is None or cached[0] != fingerprint:
        exchange = _build_exchange(creds)
        _cache[account] = (fingerprint, exchange)
        _markets_loaded[account] = False
    else:
        exchange = cached[1]

    if load_markets and not _markets_loaded.get(account):
        _load_swap_markets(account, exchange)

    return exchange


_public_exchange: ccxt.okx | None = None


def _get_public_exchange() -> ccxt.okx:
    """Unauthenticated client for public market data."""
    global _public_exchange
    if _public_exchange is None:
        _public_exchange = ccxt.okx({
            "options": {"defaultType": "swap"},
            "enableRateLimit": True,
        })
        _public_exchange.has["fetchCurrencies"] = False

        db = SessionLocal()
        try:
            cfg = db.query(SystemConfig).first()
            proxy = (cfg.okx_proxy or "") if cfg else ""
        finally:
            db.close()

        if proxy:
            _public_exchange.session.proxies = {"http": proxy, "https": proxy}
            _public_exchange.session.verify = False
    return _public_exchange


def _load_swap_markets(account: str, exchange: ccxt.okx) -> None:
    """Load SWAP markets only (avoids ccxt's SPOT parsing crashes)."""
    try:
        resp = exchange.publicGetPublicInstruments({"instType": "SWAP"})
        parsed = []
        skipped = 0
        for item in resp.get("data", []) or []:
            try:
                parsed.append(exchange.parse_market(item))
            except Exception:
                skipped += 1
                continue
        exchange.set_markets(parsed)
        _markets_loaded[account] = True
        logger.info("Loaded %d SWAP markets for %s", len(parsed), account)
        if skipped:
            logger.warning("Skipped %d SWAP markets that ccxt could not parse for %s",
                           skipped, account)
    except Exception as e:
        logger.error("Failed to load SWAP markets for %s: %s", account, e)


def invalidate_exchange_cache(account: str | None = None) -> None:
    """Drop cached clients after credentials change."""
    if account is None:
        _cache.clear()
        _markets_loaded.clear()
        _instrument_meta.clear()
    else:
        _cache.pop(account, None)
        _markets_loaded.pop(account, None)
        for key in [k for k in _instrument_meta if k[0] == account]:
            _instrument_meta.pop(key, None)


# ─────────────────────────── read endpoints ───────────────────────────

def fetch_ohlcv(symbol: str, timeframe: str, limit: int, *, account: str) -> list:
    """Fetch OHLCV candles. Raises ExchangeError instead of returning []."""
    exchange = get_exchange(account)
    try:
        return exchange.fetch_ohlcv(symbol, timeframe=timeframe, limit=limit)
    except Exception as e:
        raise ExchangeError(f"获取 {symbol} K线失败: {e}") from e


def _ensure_public_swap_markets():
    """Load SWAP markets once on the unauthenticated client (public data)."""
    exchange = _get_public_exchange()
    if not _markets_loaded.get("public"):
        _load_swap_markets("public", exchange)
    return exchange


def fetch_ohlcv_history(symbol: str, timeframe: str, since_ms: int, until_ms: int,
                        *, max_bars: int = 30000) -> list:
    """Fetch historical candles from the public market API (no credentials).

    Returns ascending ``[ts, open, high, low, close, volume]`` rows with
    ``since_ms <= ts < until_ms``. Used by the backtest engine.
    """
    exchange = _ensure_public_swap_markets()
    ccxt_symbol = _ccxt_symbol(symbol)
    try:
        tf_ms = int(exchange.parse_timeframe(timeframe) * 1000)
    except Exception as e:
        raise ExchangeError(f"未知K线周期: {timeframe}") from e

    cursor = int(since_ms)
    until = int(until_ms)
    collected: dict[int, list] = {}
    for _ in range(400):
        if cursor >= until or len(collected) >= max_bars:
            break
        try:
            batch = exchange.fetch_ohlcv(
                ccxt_symbol, timeframe=timeframe, since=cursor, limit=100
            )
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


def fetch_ticker(symbol: str, *, account: str) -> dict:
    exchange = get_exchange(account)
    try:
        return exchange.fetch_ticker(symbol)
    except Exception as e:
        raise ExchangeError(f"获取 {symbol} 行情失败: {e}") from e


def fetch_balance(*, account: str) -> dict:
    """Fetch account balance. Raises so callers never trade on unknown equity."""
    exchange = get_exchange(account)
    try:
        return exchange.fetch_balance({"type": "swap"})
    except Exception as first:
        try:
            return exchange.fetch_balance()
        except Exception as second:
            raise ExchangeError(f"读取余额失败: {second}") from second


def _instrument_meta_for(account: str, exchange: ccxt.okx,
                         inst_type: str) -> dict[str, dict]:
    """Raw public instrument metadata for one OKX product type (cached)."""
    key = (account, inst_type)
    if key in _instrument_meta:
        return _instrument_meta[key]
    meta: dict[str, dict] = {}
    try:
        resp = exchange.publicGetPublicInstruments({"instType": inst_type})
        for item in (resp or {}).get("data", []) or []:
            inst_id = item.get("instId")
            if inst_id:
                meta[str(inst_id)] = item
    except Exception as e:
        logger.debug("Instrument metadata (%s/%s) failed: %s", account, inst_type, e)
    _instrument_meta[key] = meta
    return meta


def _to_float(value, default: float = 0.0) -> float:
    try:
        if value in (None, ""):
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _parse_raw_position(exchange: ccxt.okx, account: str, raw: dict) -> dict | None:
    """Parse an OKX /account/positions row for SWAP, FUTURES, OPTION or MARGIN.

    ccxt's fetch_positions() filters the response against the loaded market
    map. We load only SWAP markets, so a FUTURES / OPTION / MARGIN position
    would disappear even though it is open on the account. Parsing the raw
    response keeps every product type visible on the positions page.
    The symbol is the raw OKX instId for all types (for SWAP this is exactly
    ``BTC-USDT-SWAP``, the same canonical form used everywhere else).
    """
    inst_id = str(raw.get("instId") or "").strip()
    if not inst_id:
        return None
    signed_pos = _to_float(raw.get("pos"), 0.0)
    contracts = abs(signed_pos)
    if contracts <= 0:
        return None
    inst_type = str(raw.get("instType") or "").upper()
    side = str(raw.get("posSide") or "").lower()
    if side not in ("long", "short"):
        # Net mode reports posSide=net; the sign of pos gives the direction.
        side = "long" if signed_pos > 0 else "short"

    contract_size = 1.0
    if inst_type in ("SWAP", "FUTURES", "OPTION"):
        meta = _instrument_meta_for(account, exchange, inst_type).get(inst_id) or {}
        contract_size = _to_float(meta.get("ctVal"), 1.0) or 1.0

    mgn_mode = str(raw.get("mgnMode") or "").lower()
    if mgn_mode == "cross":
        margin = _to_float(raw.get("imr"), 0.0) or _to_float(raw.get("margin"), 0.0)
    else:
        margin = _to_float(raw.get("margin"), 0.0) or _to_float(raw.get("imr"), 0.0)

    return {
        "symbol": inst_id,
        "side": side,
        "contracts": contracts,
        "entryPrice": _to_float(raw.get("avgPx") or raw.get("openAvgPx"), 0.0),
        "contractSize": contract_size,
        "unrealizedPnl": _to_float(raw.get("upl"), 0.0),
        "leverage": int(_to_float(raw.get("lever"), 1.0) or 1),
        "initialMargin": margin,
        "liquidationPrice": _to_float(raw.get("liqPx"), 0.0),
        "instType": inst_type,
        "info": dict(raw),
    }


def fetch_positions(*, account: str) -> list:
    """Return all open OKX positions (SWAP, FUTURES, OPTION, MARGIN).

    Uses the raw /account/positions response rather than ccxt's filtered
    ``fetch_positions()`` so positions in product types other than SWAP are
    not silently dropped. Symbols stay as OKX instId (e.g. BTC-USDT-SWAP),
    which is the canonical form strategy documents use.
    """
    exchange = get_exchange(account)
    try:
        resp = exchange.privateGetAccountPositions()
    except Exception as e:
        raise ExchangeError(f"获取持仓失败: {e}") from e
    rows = resp.get("data", []) if isinstance(resp, dict) else []
    result = []
    for raw in rows or []:
        item = _parse_raw_position(exchange, account, raw)
        if item is not None:
            result.append(item)
    return result


def fetch_position_tpsl(symbol: str, side: str, *, account: str):
    """Return (tp_price, sl_price) from pending algo orders, or (None, None)."""
    exchange = get_exchange(account, load_markets=False)
    inst_id = normalize_symbol(symbol)
    pos_side = (side or "").lower()
    try:
        resp = exchange.privateGetTradeOrdersAlgoPending({
            "instType": "SWAP",
            "instId": inst_id,
        })
    except Exception as e:
        logger.debug("fetch_position_tpsl failed for %s: %s", symbol, e)
        return None, None

    tp_price = None
    sl_price = None
    for order in resp.get("data", []) or []:
        order_pos_side = (order.get("posSide") or "").lower()
        order_side = (order.get("side") or "").lower()
        # net_mode reports posSide="net"; fall back to the order side.
        if order_pos_side not in ("", "net") and order_pos_side != pos_side:
            continue
        if order_pos_side in ("", "net"):
            expected = "sell" if pos_side == "long" else "buy"
            if order_side and order_side != expected:
                continue
        if order.get("tpTriggerPx"):
            tp_price = float(order["tpTriggerPx"])
        if order.get("slTriggerPx"):
            sl_price = float(order["slTriggerPx"])
    return tp_price, sl_price


def fetch_top_gainers(top_n: int = 10, min_volume_usdt: float = 500_000,
                      exclude_symbols: list | None = None) -> list[dict] | None:
    """Scan the OKX SWAP board (public, no credentials required)."""
    if exclude_symbols is None:
        exclude_symbols = []
    exclude = {normalize_symbol(s) for s in exclude_symbols}

    exchange = _get_public_exchange()
    request_url = "https://www.okx.com/api/v5/market/tickers"
    rows: list[dict] = []
    last_error = None

    for _ in range(3):
        try:
            response = exchange.session.get(
                request_url,
                params={"instType": "SWAP"},
                headers=exchange.headers,
                timeout=15,
            )
            payload = response.json()
            rows = payload.get("data", []) or []
            break
        except Exception as e:  # network / proxy / rate-limit
            last_error = e
            rows = []

    if not rows:
        logger.warning("Failed to fetch OKX tickers: %s", last_error)
        return None

    contract_values: dict[str, float] = {}
    if not _markets_loaded.get("public"):
        _load_swap_markets("public", exchange)
    try:
        for inst_id, market in (exchange.markets or {}).items():
            ct_val = (market.get("info") or {}).get("ctVal")
            if ct_val:
                try:
                    contract_values[normalize_symbol(inst_id)] = float(ct_val)
                except (TypeError, ValueError):
                    pass
    except Exception:
        pass

    results = []
    for t in rows:
        inst_id = normalize_symbol(t.get("instId", ""))
        if not inst_id.endswith("-USDT-SWAP"):
            continue
        if inst_id in exclude:
            continue

        try:
            open_price = float(t.get("open24h") or 0)
            last_price = float(t.get("last") or 0)
        except (TypeError, ValueError):
            continue
        if open_price <= 0 or last_price <= 0:
            continue

        # volCcy24h is base-currency volume for SWAP; convert to USDT notional.
        try:
            vol_ccy = float(t.get("volCcy24h") or 0)
        except (TypeError, ValueError):
            vol_ccy = 0.0
        try:
            vol_contracts = float(t.get("vol24h") or 0)
        except (TypeError, ValueError):
            vol_contracts = 0.0

        if vol_ccy > 0:
            quote_volume = vol_ccy * last_price
        elif vol_contracts > 0:
            quote_volume = vol_contracts * contract_values.get(inst_id, 1.0) * last_price
        else:
            quote_volume = 0.0

        if quote_volume < min_volume_usdt:
            continue

        change_pct = (last_price - open_price) / open_price * 100
        if change_pct < 1.0:
            continue

        results.append({
            "symbol": inst_id,
            "price": last_price,
            "change_pct": round(change_pct, 2),
            "change_pct_1h": round(change_pct, 2),  # legacy field name
            "bar": "24h",
            "volume_24h": round(quote_volume, 2),
        })

    results.sort(key=lambda x: x["change_pct"], reverse=True)
    return results[:top_n]


# ─────────────────────────── write endpoints ───────────────────────────

def set_leverage(symbol: str, leverage: int, side: str, *, account: str) -> None:
    exchange = get_exchange(account)
    try:
        exchange.set_leverage(leverage, symbol, params={"mgnMode": "isolated", "posSide": side})
        return
    except Exception as e:
        if not _is_pos_side_error(e):
            logger.warning("set_leverage %s %s failed: %s", symbol, side, e)
            return
    try:
        exchange.set_leverage(leverage, symbol, params={"mgnMode": "isolated"})
    except Exception as e2:
        logger.warning("set_leverage %s net-mode fallback failed: %s", symbol, e2)


def place_order(symbol: str, side: str, amount: float, leverage: int, *, account: str) -> dict:
    """Market order opening a position. ``side`` is long/short."""
    exchange = get_exchange(account)
    set_leverage(symbol, leverage, "long", account=account)
    set_leverage(symbol, leverage, "short", account=account)

    order_side = "buy" if side == "long" else "sell"
    params = {"tdMode": "isolated", "posSide": side}

    try:
        order = exchange.create_market_order(symbol, order_side, amount, params=params)
    except Exception as e:
        if not _is_pos_side_error(e):
            raise ExchangeError(f"开仓失败 {symbol}: {e}") from e
        try:
            order = exchange.create_market_order(
                symbol, order_side, amount, params={"tdMode": "isolated"}
            )
        except Exception as e2:
            raise ExchangeError(f"开仓失败 {symbol} (net 模式回退): {e2}") from e2

    logger.info("Order placed %s %s amount=%s -> %s", symbol, side, amount, order.get("id"))
    return order


def close_position(symbol: str, side: str, amount: float, *, account: str) -> dict:
    """Close a position with a reduce-only market order."""
    exchange = get_exchange(account)
    order_side = "sell" if side == "long" else "buy"
    params = {"tdMode": "isolated", "posSide": side, "reduceOnly": True}

    try:
        order = exchange.create_market_order(symbol, order_side, amount, params=params)
    except Exception as e:
        if not _is_pos_side_error(e):
            raise ExchangeError(f"平仓失败 {symbol}: {e}") from e
        try:
            order = exchange.create_market_order(
                symbol, order_side, amount, params={"tdMode": "isolated", "reduceOnly": True}
            )
        except Exception as e2:
            raise ExchangeError(f"平仓失败 {symbol} (net 模式回退): {e2}") from e2

    logger.info("Closed %s %s amount=%s -> %s", symbol, side, amount, order.get("id"))
    return order


def place_tp_sl(symbol: str, side: str, size: float,
                tp_price: float, sl_price: float, *, account: str) -> dict:
    """Place a single OCO algo order carrying both TP and SL triggers.

    Using one OCO order (instead of two independent conditionals) means the
    exchange cancels the sibling automatically: a triggered TP can no longer
    leave a dangling stop-loss that later reopens the opposite side.

    Position modes need different parameters:
      * long/short (hedge): posSide=long/short, do NOT send reduceOnly;
      * net mode: omit posSide and send reduceOnly=True.
    We try long/short first (matching place_order), then fall back to net mode
    when OKX rejects posSide. No reduceOnly is ever sent in long/short mode.
    """
    exchange = get_exchange(account)
    inst_id = normalize_symbol(symbol)
    close_side = "sell" if side == "long" else "buy"
    result = {"tp_order_id": "", "sl_order_id": "", "algo_id": "", "error": ""}

    hedge_payload = _tp_sl_payload(
        inst_id, close_side, size, tp_price, sl_price, pos_side=side
    )
    # Net fallback: both posSide omitted and reduceOnly=True.
    net_payload = _tp_sl_payload(
        inst_id, close_side, size, tp_price, sl_price, reduce_only=True
    )

    resp = None
    try:
        resp = exchange.privatePostTradeOrderAlgo(hedge_payload)
    except Exception as e:
        if not _is_pos_side_error(e):
            raise ExchangeError(f"设置止盈止损失败 {symbol}: {e}") from e
        try:
            resp = exchange.privatePostTradeOrderAlgo(net_payload)
        except Exception as e2:
            raise ExchangeError(f"设置止盈止损失败 {symbol} (net 模式回退): {e2}") from e2
    else:
        # Some ccxt/OKX combinations return the parameter error inside the JSON
        # response instead of raising. Handle that path with the same fallback.
        algo_err = _algo_error(resp)
        if algo_err and _is_pos_side_error(ExchangeError(algo_err)):
            try:
                resp = exchange.privatePostTradeOrderAlgo(net_payload)
            except Exception as e2:
                raise ExchangeError(f"设置止盈止损失败 {symbol} (net 模式回退): {e2}") from e2

    algo_err = _algo_error(resp)
    if algo_err:
        raise ExchangeError(f"设置止盈止损被拒绝 {symbol}: {algo_err}")

    data = (resp or {}).get("data") or []
    first = data[0] if data else {}
    algo_id = str(first.get("algoId") or "")
    if not algo_id:
        # A successful code/sCode without an algo id is not a usable protection
        # order; treat it as failure so the engine records/retries it.
        raise ExchangeError(f"设置止盈止损未返回 algoId {symbol}: {first or resp}")

    result["algo_id"] = algo_id
    result["tp_order_id"] = algo_id
    result["sl_order_id"] = algo_id
    return result


def cancel_algo_orders(symbol: str, *, account: str) -> int:
    """Cancel every pending algo (TP/SL) order for a symbol. Returns count."""
    exchange = get_exchange(account, load_markets=False)
    inst_id = normalize_symbol(symbol)
    try:
        pending = exchange.privateGetTradeOrdersAlgoPending({
            "instType": "SWAP",
            "instId": inst_id,
        })
    except Exception as e:
        logger.debug("cancel_algo_orders list failed for %s: %s", symbol, e)
        return 0

    algo_ids = [
        o.get("algoId")
        for o in (pending.get("data") or [])
        if o.get("algoId")
    ]
    if not algo_ids:
        return 0

    for algo_id in algo_ids:
        try:
            exchange.privatePostTradeCancelAlgos([{"instId": inst_id, "algoId": algo_id}])
        except Exception as e:
            logger.warning("Failed to cancel algo %s on %s: %s", algo_id, symbol, e)
    return len(algo_ids)


def get_contract_size(symbol: str, *, account: str) -> float:
    """Contract multiplier (ctVal) for a symbol; 1.0 when unknown."""
    try:
        exchange = get_exchange(account)
        market = exchange.market(symbol)
        if isinstance(market, dict):
            value = market.get("contractSize") or (market.get("info") or {}).get("ctVal")
            if value:
                return float(value)
    except Exception:
        pass
    return 1.0
