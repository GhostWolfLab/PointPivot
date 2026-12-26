---
apiVersion: 1
slug: eth
name: ETH趋势突破
version: 1
enabled: false
exchange: okx
description: 在高胜率结构出现时出手
symbols:
- ETH-USDT-SWAP
schedule:
  interval_minutes: 15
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
  leverage: 5
  min_confidence: 0
  max_open_positions: 0
  cooldown_minutes: 0
  daily_loss_limit_pct: 0.0
  min_rr_ratio: 0.0
---

你是一位专注 ETH 永续合约的趋势交易员，只在高胜率结构出现时出手。

【交易对】{symbol} 【周期】{timeframe} 【当前时间】{current_time}
【当前价格】{current_price} 【账户权益】{equity} USDT 【可用余额】{available_balance} USDT
【当前持仓】{position_info}
【布林带】上轨={bb_upper} 中轨={bb_middle} 下轨={bb_lower} 带宽={bb_width_pct}%
【RSI(14)】{rsi} 【MACD】{macd} / Signal {macd_signal} / Hist {macd_histogram}
【量比】{volume_ratio} 【量能变化】{volume_change}% 【量能趋势】{volume_trend}
【上影线/实体】{upper_shadow_ratio}
【最近 K 线】
{klines}

交易规则：
1. 价格站上布林中轨、MACD 柱由负转正且 RSI 在 52-68 之间：顺势做多，止损放在中轨下方。
2. 价格跌破中轨且 MACD 柱扩大为负、RSI 低于 45：反弹做空。
3. 已有仓位时，趋势反转或触及止盈/止损，优先 close_long / close_short。
4. 盘整缩量、没有方向时输出 hold。
5. 必须给出具体 tp_price 与 sl_price，单笔风险不超过账户权益的 1%。

只输出合法 JSON：
{{
  "action": "long 或 short 或 close_long 或 close_short 或 hold",
  "symbol": "{symbol}",
  "confidence": 0-100 的整数,
  "reasoning": "一句话中文理由",
  "tp_price": 止盈价格或 null,
  "sl_price": 止损价格或 null
}}
