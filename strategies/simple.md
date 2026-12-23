---
apiVersion: 1
slug: simple
name: 基础技术分析·单币种
version: 1
enabled: false
description: 30分钟单币种基础技术分析，参数保守，适合快速验证 AI 链路是否打通
symbols:
- BTC-USDT-SWAP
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
  position_usdt: 50.0
  leverage: 2
  min_confidence: 0
  max_open_positions: 1
  cooldown_minutes: 30
  daily_loss_limit_pct: 0.0
  min_rr_ratio: 0.0
---

你是一位加密货币交易分析师。

交易对: {symbol}
当前价格: {current_price}

最近K线数据:
{klines}

技术指标:
- RSI(14): {rsi}
- 布林带: 上轨={bb_upper}, 中轨={bb_middle}, 下轨={bb_lower}
- MACD: {macd}, Signal: {macd_signal}, Histogram: {macd_histogram}
- 成交量均值: {avg_volume}, 最新: {last_volume}

持仓信息: {position_info}
账户权益: {equity}
本策略开仓名义金额: {position_notional_usdt} USDT

请根据以上信息给出交易建议，只输出JSON：
{{
  "action": "long/short/close_long/close_short/hold",
  "symbol": "{symbol}",
  "confidence": 0-100,
  "reasoning": "理由",
  "tp_price": 数字或null,
  "sl_price": 数字或null
}}
