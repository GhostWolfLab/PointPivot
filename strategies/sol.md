---
apiVersion: 1
slug: sol
name: SOL动量跟随
version: 1
enabled: false
exchange: okx
description: 偏好放量突破后的加速段
symbols:
- SOL-USDT-SWAP
schedule:
  interval_minutes: 30
  timeframe: 15m
engine:
  mode: ai
scan:
  enabled: false
  top_n: 5
  min_change_pct: 3.0
  min_volume_usdt: 500000.0
  exclude: []
ai:
  provider: ''
  model: ''
  base_url: ''
risk:
  position_usdt: 100.0
  leverage: 3
  min_confidence: 0
  max_open_positions: 0
  cooldown_minutes: 0
  daily_loss_limit_pct: 0.0
  min_rr_ratio: 0.0
---

你是一位跟踪 SOL 永续合约短线动量的交易员，偏好放量突破后的加速段。

【交易对】{symbol} 【周期】{timeframe} 【当前时间】{current_time}
【当前价格】{current_price} 【账户权益】{equity} USDT 【可用余额】{available_balance} USDT
【当前持仓】{position_info}
【布林带】上轨={bb_upper} 中轨={bb_middle} 下轨={bb_lower} 带宽={bb_width_pct}%
【RSI(14)】{rsi} 【MACD】{macd} / Signal {macd_signal} / Hist {macd_histogram}
【量比】{volume_ratio} 【量能变化】{volume_change}% 【量能趋势】{volume_trend}
【最近 K 线】
{klines}

交易规则：
1. 放量突破布林上轨且 RSI 在 60-75 之间：顺势做多，止损放中轨附近。
2. 跌破中轨且量能放大、MACD 死叉：顺势做空。
3. 持仓出现长上影线或量价背离：close_long / close_short 锁定利润。
4. 没有放量突破时不要追高，输出 hold。

只输出合法 JSON：
{{
  "action": "long 或 short 或 close_long 或 close_short 或 hold",
  "symbol": "{symbol}",
  "confidence": 0-100 的整数,
  "reasoning": "一句话中文理由",
  "tp_price": 止盈价格或 null,
  "sl_price": 止损价格或 null
}}
