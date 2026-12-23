"""Technical indicators calculation."""

import numpy as np
import pandas as pd


def _price_fmt(value: float) -> str:
    """Format a price with enough decimals for low-priced coins (SHIB, PEPE...)."""
    try:
        v = abs(float(value))
    except (TypeError, ValueError):
        return "—"
    if v == 0:
        return "0"
    if v >= 1000:
        return f"{value:,.2f}"
    if v >= 1:
        return f"{value:.4f}"
    if v >= 0.01:
        return f"{value:.6f}"
    return f"{value:.8f}"


def calc_indicators(candles: list) -> dict:
    """
    Calculate technical indicators from OHLCV candles.

    candles: list of [timestamp, open, high, low, close, volume]
    Returns a dict of indicator values ({} when there is not enough data).
    """
    if not candles or len(candles) < 5:
        return {}

    df = pd.DataFrame(candles, columns=["timestamp", "open", "high", "low", "close", "volume"])
    df = df.apply(pd.to_numeric, errors="coerce").dropna(subset=["close"])
    if len(df) < 5:
        return {}

    result = {}
    last_close = float(df["close"].iloc[-1])
    result["current_price"] = last_close

    # ── Bollinger Bands (20, 2σ) ──
    window = min(20, len(df))
    sma = df["close"].rolling(window=window).mean().iloc[-1]
    std = df["close"].rolling(window=window).std(ddof=0).iloc[-1]
    if pd.isna(sma) or pd.isna(std):
        std = 0.0
        sma = float(df["close"].mean())
    result["bb_upper"] = round(float(sma + 2 * std), 8)
    result["bb_middle"] = round(float(sma), 8)
    result["bb_lower"] = round(float(sma - 2 * std), 8)

    bb_range = result["bb_upper"] - result["bb_lower"]
    if bb_range > 0:
        result["bb_position"] = round((last_close - result["bb_lower"]) / bb_range * 100, 2)
        result["bb_width_pct"] = round(bb_range / float(sma) * 100, 3) if sma else 0.0
    else:
        result["bb_position"] = 50.0
        result["bb_width_pct"] = 0.0

    # ── RSI (14, Wilder smoothing) ──
    # Wilder's recursive average reacts faster than a plain SMA and matches
    # what most charting platforms show, so operator expectations align.
    rsi_period = 14 if len(df) > 14 else max(2, len(df) - 1)
    delta = df["close"].diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)

    avg_gain = gain.ewm(alpha=1 / rsi_period, adjust=False).mean().iloc[-1]
    avg_loss = loss.ewm(alpha=1 / rsi_period, adjust=False).mean().iloc[-1]

    if pd.isna(avg_gain) or pd.isna(avg_loss):
        result["rsi"] = 50.0
    elif avg_loss == 0:
        result["rsi"] = 100.0 if avg_gain > 0 else 50.0
    else:
        rs = avg_gain / avg_loss
        result["rsi"] = round(float(100 - (100 / (1 + rs))), 2)

    # ── MACD (12, 26, 9) ──
    if len(df) >= 12:
        ema12 = df["close"].ewm(span=12, adjust=False).mean()
        ema26 = df["close"].ewm(span=26, adjust=False).mean()
        macd_line = ema12 - ema26
        signal_line = macd_line.ewm(span=9, adjust=False).mean()
        histogram = macd_line - signal_line
        result["macd"] = round(float(macd_line.iloc[-1]), 8)
        result["macd_signal"] = round(float(signal_line.iloc[-1]), 8)
        result["macd_histogram"] = round(float(histogram.iloc[-1]), 8)
        prev_hist = float(histogram.iloc[-2]) if len(histogram) > 1 else 0.0
        cur_hist = result["macd_histogram"]
        if prev_hist <= 0 < cur_hist:
            result["macd_cross"] = "金叉"
        elif prev_hist >= 0 > cur_hist:
            result["macd_cross"] = "死叉"
        else:
            result["macd_cross"] = "无"
    else:
        result["macd"] = 0.0
        result["macd_signal"] = 0.0
        result["macd_histogram"] = 0.0
        result["macd_cross"] = "数据不足"

    # ── Volume ──
    avg_volume = float(df["volume"].mean())
    last_volume = float(df["volume"].iloc[-1])
    result["avg_volume"] = round(avg_volume, 4)
    result["last_volume"] = round(last_volume, 4)
    result["volume_ratio"] = round(last_volume / avg_volume, 3) if avg_volume > 0 else 0.0
    result["volume_change"] = (
        round((last_volume - avg_volume) / avg_volume * 100, 2) if avg_volume > 0 else 0.0
    )

    # ── Candlestick shape ──
    last = df.iloc[-1]
    high = float(last["high"])
    low = float(last["low"])
    hl_range = high - low
    if hl_range > 0:
        upper_shadow = high - max(float(last["open"]), last_close)
        lower_shadow = min(float(last["open"]), last_close) - low
        result["upper_shadow_ratio"] = round(upper_shadow / hl_range * 100, 2)
        result["lower_shadow_ratio"] = round(lower_shadow / hl_range * 100, 2)
    else:
        upper_shadow = 0.0
        result["upper_shadow_ratio"] = 0.0
        result["lower_shadow_ratio"] = 0.0

    body = abs(last_close - float(last["open"]))
    if body > 0:
        result["upper_shadow_body_ratio"] = round(upper_shadow / body, 2)
    else:
        result["upper_shadow_body_ratio"] = 99.0 if upper_shadow > 0 else 0.0

    # ── Volume trend over the last 3 candles ──
    if len(df) >= 3:
        v1, v2, v3 = (float(df["volume"].iloc[i]) for i in (-3, -2, -1))
        if v3 > v2 > v1:
            result["volume_trend"] = "放量"
        elif v3 < v2 < v1:
            result["volume_trend"] = "缩量"
        else:
            result["volume_trend"] = "持平"
    else:
        result["volume_trend"] = "数据不足"

    # ── Trend context ──
    if len(df) >= 20:
        recent = df["close"].iloc[-20:]
        result["trend_20"] = (
            "上升" if last_close > float(recent.iloc[0])
            else "下降" if last_close < float(recent.iloc[0])
            else "横盘"
        )
        result["change_20_pct"] = round(
            (last_close - float(recent.iloc[0])) / float(recent.iloc[0]) * 100, 2
        ) if float(recent.iloc[0]) else 0.0

    return result


def format_klines(candles: list, limit: int = 20) -> str:
    """Format OHLCV candles as a readable table for the AI prompt."""
    if not candles:
        return "无K线数据"

    lines = ["时间 | 开 | 高 | 低 | 收 | 量"]
    lines.append("-" * 72)
    for c in candles[-limit:]:
        try:
            ts = pd.Timestamp(int(c[0]), unit="ms", tz="UTC").tz_convert("Asia/Shanghai")
            stamp = ts.strftime("%m-%d %H:%M")
        except Exception:
            stamp = str(c[0])
        lines.append(
            f"{stamp} | {_price_fmt(c[1])} | {_price_fmt(c[2])} | "
            f"{_price_fmt(c[3])} | {_price_fmt(c[4])} | {float(c[5]):,.2f}"
        )
    return "\n".join(lines)
