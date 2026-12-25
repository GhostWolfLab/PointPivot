# PointPivot 合约AI量化系统

> ⚠️ 免责声明
本项目仅用于技术学习和研究，不构成任何投资建议。加密货币交易存在极高风险，可能导致全部本金损失。使用者应自行遵守所在国家/地区的法律法规，因使用本项目产生的任何后果由使用者自行承担。严禁用于非法金融活动。

支持 OKX / Binance USDT-M / Bybit 的多交易所加密货币 AI 量化交易 Web 应用。

## 功能特点

- **会话登录**：内置用户认证，所有页面和 API 受登录保护
- **左侧导航布局**：实盘 / 模拟盘 / 策略库 / 系统四组菜单，固定在左侧，可折叠
- **策略文档库与交易策略分离**：`strategies/` 目录统一管理 Markdown 策略文档（YAML 参数 + 提示词），同步或新建文档只进入文档库，**不会自动出现在模拟盘/实盘策略列表**；需要交易时在「新建策略」里从文档库选择加载
- **GitHub 策略同步**：在策略库页面一键扫描仓库里新增的策略文档，逐条预览、勾选后再拉取；只新增、不覆盖本地同名文档，也不会自动创建交易策略
- **AI 策略管理**：创建、编辑、启停多个 AI 交易策略，支持定时调度
- **多模型支持**：支持 DeepSeek、Qwen 及任何 OpenAI 兼容接口，可按策略单独配置
- **提示词即文档**：每个策略文档的 Markdown 正文就是提示词，任意一篇文档都能当模板用——新建交易策略时「从策略文档选择」复制它的正文与参数，复制后各自独立演化
- **涨幅榜扫描**：策略可开启自动扫描所选交易所的涨幅榜，按涨幅/成交额筛选交易对后让 AI 决策
- **自动交易**：定时执行策略，AI 分析 K 线和技术指标后自动下单（多/空/平仓/持仓）
- **AI 止盈止损**：AI 返回具体止盈止损价格，系统自动挂单（OCO），不再依赖固定百分比
- **固定 USDT 仓位**：每笔交易使用固定 USDT 名义金额（自动换算合约张数），控制风险敞口
- **持仓模式切换**：支持单向持仓 / 双向持仓切换
- **持仓管理**：实时同步所选交易所的持仓及止盈止损状态，支持手动平仓
- **风险控制**：风险仪表盘汇总保证金占用率、名义敞口、账户杠杆、单一持仓集中度、未保护持仓与策略日内亏损，支持一键全平（可选同时停止策略）与紧急停止全部策略
- **完整日志**：记录每次策略执行的 prompt、AI 响应和交易结果
- **AI 决策回放**：每条日志同时保存决策时刻的行情快照（K 线、技术指标、持仓状态、使用的 AI 模型/供应商），在「运行日志」点击「回放」即可看到当时的 K 线、指标、止盈止损线、下单结果与完整 Prompt
- **净值曲线**：账户净值快照图表展示
- **业绩报告**：按时间区间和策略统计已实现盈亏、胜率、盈亏比、盈利因子、最大回撤、夏普比率、月度收益、按币种拆分，支持单策略报告和 CSV 导出
- **策略回测**：用历史K线回放策略文档的决策逻辑（规则引擎或 AI 模式），模拟手续费、滑点、止盈止损、冷却、置信度门槛、日亏损上限，输出收益曲线、成交明细和被拒绝信号；历史K线缓存在本地 `kline_cache`
- **实盘与模拟盘并行**：两个账户各有一套 API 密钥、策略、持仓、成交、日志和净值，同时运行互不影响
- **多交易所**：支持 OKX、Binance USDT-M 合约、Bybit 永续合约；每个策略通过文档的 `exchange` 字段绑定交易所，持仓/成交按交易所隔离，Binance/Bybit 凭证按「交易所 + 账户」分别保存
- **代理支持**：可为交易所连接配置 HTTP/SOCKS 代理

![](/images/1.png)
![](/images/2.png)
![](/images/3.png)

## 技术栈

- **后端**: Python 3.10+, FastAPI, Jinja2, SQLite (WAL), APScheduler, ccxt
- **前端**: Jinja2 模板 + Bootstrap 5 + 自写 Canvas 折线图
- **AI**: OpenAI 兼容接口 (DeepSeek / Qwen 等)

> **完全离线可用**：Bootstrap / Bootstrap Icons 已经放在 `vendor/` 目录，随项目一起分发；
> 图表使用仓库内的 `static/chart-lite.js`，字体使用系统字体。
> 页面不再请求任何 CDN 或 Google Fonts，断网、内网、国内网络都能正常渲染。

## 快速开始

### 1. 安装依赖

```bash
cd PointPivot
pip install -r requirements.txt
```

### 2. 配置环境变量

```bash
cp .env.example .env
# 编辑 .env 文件，至少填写 ENCRYPTION_KEY
```

生成 `ENCRYPTION_KEY`（用于加密存储 API 密钥）：

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

> 如果 `.env` 中未设置 `ENCRYPTION_KEY`，系统会在首次启动时自动生成并写入，但建议手动配置以便备份。

`.env` 完整示例（参见 [.env.example](.env.example)）：

```dotenv
# OKX 实盘凭证（可在 Web 界面配置，此处可留空）
OKX_API_KEY=
OKX_SECRET_KEY=
OKX_PASSPHRASE=
OKX_SIMULATED=true

# 默认 AI 配置
AI_DEFAULT_PROVIDER=deepseek
AI_DEFAULT_API_KEY=your_ai_api_key_here
AI_DEFAULT_BASE_URL=https://api.deepseek.com/v1

# 数据库加密密钥（必填）
ENCRYPTION_KEY=

# Web 会话密钥（可选，不填则使用内置默认值）
APP_SESSION_SECRET=your_session_secret_here

# 服务监听地址
HOST=0.0.0.0
PORT=8000
```

### 3. 启动系统

```bash
python run.py
```

访问 http://localhost:8000，使用默认账号登录。

## 使用流程

页面分为两组账户视图，左侧导航固定可见：

| 分组 | 页面 | 说明 |
|------|------|------|
| 实盘交易 | `/overview` `/strategies` `/positions` `/trades` `/logs` `/report` `/risk` | 使用实盘账户 |
| 模拟盘 | `/demo` `/demo/strategies` `/demo/positions` `/demo/trades` `/demo/logs` `/demo/report` `/demo/risk` | 使用所选交易所的模拟/测试账户 |
| 策略库 | `/strategy-docs` `/backtest` | 策略文档增删改查、扫描、GitHub 同步；策略历史回测 |
| 系统 | `/settings` | 密钥、模型、仓库配置 |

1. **登录**：访问 `/login` 页面登录系统
   - 用户名由 `.env` 的 `APP_USERNAME` 决定（默认 `admin`）
   - 密码由 `.env` 的 `APP_PASSWORD` 决定；留空时首次启动自动生成并打印在控制台
2. **系统配置**：进入"系统配置"页面
   - 分别填写**模拟盘**和**实盘** OKX API 密钥（互不影响，可同时启用）
   - 在「其他交易所凭证」区填写 Binance / Bybit 的 API Key / Secret（按交易所 + 账户保存）
   - 填写默认 AI API 密钥和模型
   - 按需配置代理地址、默认账户
   - 填写策略仓库（`owner/repo`），用于"检查 GitHub 更新"
3. **管理策略文档库**：进入"策略文档库"（`/strategy-docs`）新建、编辑、删除文档，或点击「检查 GitHub 更新」新增文档
   - 文档库只负责管理文档；在这里新建、编辑或同步的文档**不会自动创建交易策略**，也不会自动出现在模拟盘/实盘策略列表
   - 删除文档时，如果已经用该文档创建过交易策略，对应策略也会一并删除并停止调度
4. **创建交易策略**：进入"策略管理"（实盘/模拟盘）点击新建策略
   - 填写策略名称和执行间隔
   - 选择运行账户和交易所（OKX / Binance 合约 / Bybit 合约）
   - 选择 AI 模型（不填则使用全局配置）
   - 手动添加交易对，或开启**涨幅榜扫描**自动筛选
   - 设置每笔仓位 USDT 金额、杠杆和风控门槛
   - 点击「从策略文档选择」从文档库加载任意一篇已有文档的正文（可选同时套用其参数）；只有点击保存后才会创建真正的交易策略
   - 不选也可以：新策略默认带系统内置的默认提示词，「载入默认提示词」可随时恢复
5. **启动策略**：在策略卡片上点击"启动"（模拟盘策略与实盘策略独立启停）
6. **监控**：
   - "实盘总览"（`/overview`）/ "模拟盘总览"（`/demo`）汇总对应账户的权益、持仓、胜率
   - "运行日志"查看每次执行详情（prompt / AI 响应 / 下单结果），点击「回放」可查看决策时刻的 K 线与技术指标
   - "持仓管理"查看当前持仓、止盈止损价及净值曲线
   - "交易记录"查看历史成交
   - "业绩报告"（`/report` / `/demo/report`）按时间区间统计策略盈亏、胜率、最大回撤等指标，可下钻到单策略报告并导出 CSV
   - "风险控制"（`/risk` / `/demo/risk`）查看保证金占用、名义敞口、强平距离、无止损持仓和策略日亏损上限，支持一键全平与紧急停止策略
7. **回测**：进入「策略回测」（`/backtest`），选择策略、交易对、日期区间和模式（规则引擎 / AI 模型）后运行；信号在收盘产生、下一根开盘成交，结果页可查看权益曲线、成交明细、决策分布和被拒绝信号

## 策略文档格式

`strategies/` 目录是**策略文档库**，每个文档是一个 Markdown 文件，**YAML front matter 存参数，正文就是提示词**。
文档库和交易策略是两层概念：

- 文档库页面管理 `strategies/*.md` 文件本身（新建/编辑/删除/同步），文档可以只作为模板存在，不需要绑定交易策略；
- 数据库 `strategies` 表保存用户**明确创建的交易策略**（用于调度、日志/成交归属）：只有在「新建策略」页面保存，或调用 `POST /api/strategies` 时才会创建行；文档库的新建或 GitHub 同步不会自动创建交易策略；
- 新建策略时从文档库选择一篇文档，会复制它的正文和参数到新策略自己的 `<slug>.md` 中，之后两者独立演化。

```markdown
---
apiVersion: 1
slug: boll-reversal-short
name: 布林带反转做空
version: 1
enabled: false
exchange: okx             # okx | binance | bybit，默认 okx
description: 震荡市超买回落做空
symbols:
  - BTC-USDT-SWAP
  - ETH-USDT-SWAP
schedule:
  interval_minutes: 15
  timeframe: 15m          # 1m 3m 5m 15m 30m 1h 2h 4h 6h 12h 1d
engine:
  mode: ai                # ai = 调用大模型；rules = 纯规则网格
scan:                     # symbols 留空时启用涨幅榜扫描
  enabled: false
  top_n: 5
  min_change_pct: 3.0
  min_volume_usdt: 500000
  exclude: []
ai:                       # 留空则用系统配置里的全局模型
  provider: ""
  model: ""
  base_url: ""
risk:
  position_usdt: 100      # 每笔名义金额
  leverage: 3
  min_confidence: 0       # AI 置信度门槛，0 = 不限制
  max_open_positions: 0   # 0 = 不限制
  cooldown_minutes: 0     # 同一交易对冷却时间
  daily_loss_limit_pct: 0 # 当日亏损达该百分比后停止开仓
  min_rr_ratio: 0         # 最低盈亏比
---

在这里写提示词，可使用下方变量表中的占位符。
```

约定：

- `slug` 只允许 `小写字母/数字/连字符`，文件名与 slug 一致（`<slug>.md`）。
- **文档里不存放任何 API Key**，也**不记录账户归属**：账户是运行期状态，在页面上选择。
- `exchange` 指定策略运行的交易所（默认 `okx`）。OKX 使用 `BTC-USDT-SWAP` 这类 instId 符号；
  Binance / Bybit 也可以用同一写法或 ccxt 统一合约符号（如 `BTC/USDT:USDT`），系统会按交易所自动转换。
  持仓模式切换目前仅 OKX 支持；Binance / Bybit 的止盈止损通过条件单实现，持仓列表中的止盈止损价按交易所返回的挂单尽力识别。
- 以 `_` 或 `.` 开头的文件/目录被保留，不会被当成策略（`_archive/`、`.git/`）。
- **没有单独的"模板文件"这一层**：`strategies/` 下的每篇文档本身就是可复制的模板。
  新建策略时选一篇，正文与默认参数会**复制**进新策略的 `<slug>.md`，之后两者各自独立演化；
  不带选择时新策略使用代码内置的默认提示词。
- 单个文档校验失败时整份文档被拒绝并记录错误，其他策略不受影响。
- 本地文件被删除后索引行会被标记为"孤儿"并保留，历史日志与成交不会丢失。

## GitHub 策略同步

在"策略文档库"页面点击 **检查 GitHub 更新**：

1. 系统读取 `系统配置 → 策略仓库` 指定的仓库目录（默认 `strategies/`）；
2. **只列出本地 `strategies/` 中尚不存在的 `.md` 文档**：同名本地策略会直接跳过、不显示，也不会被覆盖或归档，你自行调整过的策略不会被同步重置；
3. 列出的新增文档默认勾选，确认后点击 **应用选中文档** 才会下载；
4. 下载优先请求 `raw.githubusercontent.com`；如果该地址连接失败/被重置，会自动回退到 GitHub Contents API（`api.github.com`，base64 内容）。下载失败时面板会显示具体原因；
5. 拉取的文档一律 `enabled: false` 并归属模拟盘，确认参数后再手动启用；仓库中已删除的文档**不会**被本地删除。

GitHub 同步是**纯新增**模式，不提供覆盖/更新本地已有文档的操作；拉取的文档只进入策略文档库，**不会自动创建交易策略**，需要时在新建策略页面选择加载。若在系统配置中打开"启动时自动拉取"，每次启动也只自动拉取新增文档，本地同名策略会跳过。

## AI 响应格式

策略提示词需引导 AI 返回以下 JSON 格式（系统会自动在提示词末尾附加强制格式说明）：

```json
{
  "action": "long | short | close_long | close_short | hold",
  "confidence": 0-100,
  "reasoning": "简短的决策理由",
  "tp_price": 68000.0,
  "sl_price": 64000.0
}
```

- `action` 为 `long` / `short` 时，`tp_price` 和 `sl_price` 必须为数字，且方向正确（多单 TP > 现价 > SL，空单相反）；
- `action` 为 `close_long` / `close_short` / `hold` 时，两者返回 `null`；
- `confidence` 低于策略的 `risk.min_confidence` 时不会开仓，日志中会记录被拦下的原因。

## 提示词变量

策略文档的 Markdown 正文就是提示词。在正文中使用 `{变量名}` 即可引用实时数据，共 **26 个直接占位符**：

```text
【交易对】{symbol} 【周期】{timeframe} 【当前价格】{current_price}

最近 K 线：
{klines}

RSI(14): {rsi}
布林带：上轨={bb_upper} 中轨={bb_middle} 下轨={bb_lower}

请只输出 JSON：
{{"action": "hold", "symbol": "{symbol}"}}
```

使用说明：

- 这些变量在 **AI 模式**（策略文档 `engine.mode: ai`）下生效，实时执行和 AI 回测共用同一套变量；规则模式（`engine.mode: rules`）不调用模型，不使用提示词变量。
- 变量名都是小写，外面使用**单个大括号**；正文里的 JSON 示例请把字面大括号写成 `{{` 和 `}}`（内置策略文档就是这么写的）。
- 各占位符直接输出字符串/数值文本；如果需要原始数值或额外指标字段，可读取 `{indicators}` 的 JSON。
- K 线窗口：每次执行最多拉取 200 根 K 线，去掉最后一根未收盘的 K 线后，指标基于最多 199 根已收盘 K 线计算；`{klines}` 表格只展示最近 **20 根**（日志回放另存最近 120 根，不进入提示词）。

### 行情、时间与 K 线

| 变量 | 说明 |
|------|------|
| `{symbol}` | 当前评估的交易对（已按交易所规范化，如 OKX `BTC-USDT-SWAP`、Binance/Bybit `BTC/USDT:USDT`） |
| `{timeframe}` | 当前策略的 K 线周期，如 `15m`、`1h` |
| `{current_time}` | 当前时间，格式 `YYYY-MM-DD HH:MM:SS`；实时执行取服务器当前时间，回测取当前回放 K 线的北京时间 |
| `{current_price}` | 当前价格（最新一根已收盘 K 线的收盘价） |
| `{klines}` | 最近 20 根已收盘 K 线的格式化表格，列为 `时间 \| 开 \| 高 \| 低 \| 收 \| 量`；时间显示为北京时间 `MM-DD HH:MM` |

`{klines}` 示例（实际会按策略周期给出最近 20 行）：

```text
时间 | 开 | 高 | 低 | 收 | 量
------------------------------------------------------------------------
12-23 17:15 | 68,000.00 | 68,120.00 | 67,900.00 | 68,100.00 | 1,234.50
12-23 17:30 | 68,100.00 | 68,200.00 | 68,000.00 | 68,150.00 | 1,180.00
```

### 技术指标

| 变量 | 说明 |
|------|------|
| `{bb_upper}` | 布林带上轨（20 期，2 倍标准差） |
| `{bb_middle}` | 布林带中轨（20 期均线） |
| `{bb_lower}` | 布林带下轨（20 期，2 倍标准差） |
| `{bb_position}` | 价格在布林带中的位置：下轨=0，上轨=100；价格在轨道外时可能小于 0 或大于 100 |
| `{bb_width_pct}` | 布林带带宽占中轨的百分比：`(上轨 - 下轨) / 中轨 × 100`，单位 % |
| `{rsi}` | RSI(14)，Wilder 平滑算法 |
| `{macd}` | MACD 值（12 / 26 期 EMA 的差值） |
| `{macd_signal}` | MACD 信号线（9 期 EMA） |
| `{macd_histogram}` | MACD 柱状值：`MACD - 信号线` |

### 成交量与 K 线形态

| 变量 | 说明 |
|------|------|
| `{avg_volume}` | 当前指标窗口内（最多 199 根已收盘 K 线）的平均成交量 |
| `{last_volume}` | 最新一根已收盘 K 线的成交量 |
| `{volume_ratio}` | 量比：最新成交量 / 平均成交量 |
| `{volume_change}` | 最新成交量相对平均成交量的百分比变化：`(最新 - 平均) / 平均 × 100`，单位 % |
| `{volume_trend}` | 最近 3 根成交量趋势：逐根递增=`放量`，逐根递减=`缩量`，否则=`持平`；数据不足时为 `数据不足` |
| `{upper_shadow_ratio}` | 最新 K 线上影线 / 实体之比（取指标 `upper_shadow_body_ratio`；实体为 0 时，有上影线为 `99`，否则为 `0`） |

### 账户、持仓与策略

| 变量 | 说明 |
|------|------|
| `{equity}` | 账户总权益（USDT，保留 2 位小数） |
| `{available_balance}` | 可用余额（USDT，保留 2 位小数） |
| `{account_balance}` | 当前执行账户权益（USDT）；与 `{equity}` 值相同（兼容旧版变量） |
| `{position_notional_usdt}` | 本策略每笔开仓名义金额（USDT，来自文档 `risk.position_usdt`，保留 2 位小数） |
| `{position_info}` | 当前交易对的持仓摘要；无持仓为 `无持仓`，格式如：`方向: long, 数量: 2, 均价: 68000, 未实现盈亏: 12.5`（同交易对有多条持仓时目前取第一条） |
| `{indicators}` | 全部技术指标字典的 JSON 字符串（`ensure_ascii=False`），包含下面列出的所有字段 |

> 回测（AI 模式）中，`{equity}`、`{available_balance}`、`{account_balance}` 都是回测当时的模拟权益，`{position_info}` 来自回测的模拟持仓。

### `{indicators}` JSON 中包含的字段

`{indicators}` 返回一个扁平 JSON 对象，包含 21 个字段。其中部分字段已有上面的直接变量，另外还有 **仅提供在 JSON 里、没有单独占位符** 的字段：

| JSON 字段 | 含义 |
|-----------|------|
| `current_price` | 最新收盘价 |
| `bb_upper` / `bb_middle` / `bb_lower` | 布林带上 / 中 / 下轨 |
| `bb_position` | 价格位于布林带的位置（0–100，可能超出范围） |
| `bb_width_pct` | 布林带带宽占中轨的百分比（%） |
| `rsi` | RSI(14) |
| `macd` / `macd_signal` / `macd_histogram` | MACD 值 / 信号线 / 柱状值 |
| `macd_cross` | 最近一次 MACD 穿越：`金叉` / `死叉` / `无` / `数据不足`（没有单独占位符） |
| `avg_volume` / `last_volume` | 平均成交量 / 最新成交量 |
| `volume_ratio` | 最新成交量 / 平均成交量 |
| `volume_change` | 最新成交量相对平均值的百分比变化（%） |
| `upper_shadow_ratio` | 上影线占整根 K 线高低范围的比例（%）（没有单独占位符） |
| `lower_shadow_ratio` | 下影线占整根 K 线高低范围的比例（%）（没有单独占位符） |
| `upper_shadow_body_ratio` | 上影线 / 实体之比；直接变量 `{upper_shadow_ratio}` 取的就是它 |
| `volume_trend` | 最近 3 根成交量趋势：`放量` / `缩量` / `持平` / `数据不足` |
| `trend_20` | 最近 20 根收盘价趋势：`上升` / `下降` / `横盘`（没有单独占位符） |
| `change_20_pct` | 最近 20 根收盘价相对第一根的变化百分比（%）（没有单独占位符） |

> **注意命名差异**：直接占位符 `{upper_shadow_ratio}` 输出的是 **上影线 / 实体**（即 JSON 里的 `upper_shadow_body_ratio`）；而 `{indicators}` JSON 里的 `upper_shadow_ratio` 是 **上影线 / 高低范围（%）**。如果要读取 JSON 里的字段，建议用 `{indicators}` 并在提示词中说明需要的字段。

## 更新历史

### 2026-12-23

- **GitHub 策略同步改为纯新增**：同名本地策略不再显示为「有冲突」，同步面板只列出仓库中新增的文档，下载逻辑也拒绝覆盖本地已有文件
- **GitHub 下载回退**：`raw.githubusercontent.com` 连接失败或被重置时，自动改用 GitHub Contents API（`api.github.com`）获取 base64 内容；同步失败时前端显示具体错误原因
- **策略文档库与交易策略解耦**：文档库只管理 `strategies/*.md`；新建文档、扫描目录和 GitHub 同步不再自动创建交易策略行，文档卡片对未绑定策略的文档显示「文档模板」。新建策略时仍可从策略文档库选择加载正文与参数，保存后才生成交易策略。文档库删除文档会一并删除绑定该文档的交易策略，不再留下「文件丢失」孤儿卡片。
- **提示词变量文档**：README 的「提示词变量」章节补齐全部 26 个占位符、`{indicators}` 的 21 个 JSON 字段、`{klines}` 格式和命名差异说明

### 2026-12-17

- **双向持仓同步**：`sync_positions` 改按 `(symbol, side)` 同步，同一合约的多单和空单可同时保留；一侧平仓只移除对应方向
- **空仓页面刷新**：持仓页空状态在同步或后台轮询发现有持仓后自动刷新，不再停留在「当前无持仓」
- **持仓覆盖范围与延迟**：OKX 持仓改为直接解析账户持仓接口，覆盖 SWAP / FUTURES / OPTION / MARGIN 以及单向（net）模式；持仓同步任务启动即执行，间隔由 2 分钟缩短为 30 秒
- **模拟盘涨幅榜**：OKX 涨幅榜候选按当前账户实际可用合约白名单过滤后再取 `top_n`，避免模拟盘选到不存在的合约
- **日亏损熔断**：触发后仅阻止新开仓，平仓仍可执行；参考权益优先取当日首个快照，当日无快照时回退最早快照（风控页面同步）
- **默认跳转**：访问 `/` 或登录后按系统配置的 `default_account` 跳转到 `/demo` 或 `/overview`
- **无策略成交**：手动平仓和交易所同步成交可正常写入交易记录（`trades.strategy_id` 可为空），业绩排行 / 成交记录显示为「交易所同步」；老数据库启动时自动迁移
- **价格显示**：新增 `fmt_price` 智能精度格式化，成交表、报告、持仓与风控页不再显示过长小数
- **缓存更新**：`app.css`、`app.js`（以及图表脚本）加上 `?v=3` 版本号，避免浏览器继续使用旧缓存

### 2026-12-15

- **商业化功能落地**
  - 策略业绩报告：`/report`、`/demo/report`，按时间区间与策略统计盈亏、胜率、盈亏比、盈利因子、最大回撤、夏普、月度收益，支持单策略下钻与 CSV 导出
  - AI 决策回放：日志保存决策时刻行情快照（K 线 / 指标 / 持仓 / AI 模型），运行日志可回放 K 线、TP/SL、Prompt 与 AI 响应
  - 风险控制：`/risk`、`/demo/risk` 展示保证金占用率、名义敞口、强平距离、无止损持仓与策略日亏损状态，支持一键全平与紧急停止
  - 策略回测：`/backtest` 回放历史 K 线（规则引擎 / AI 模式），模拟手续费、滑点、止盈止损、冷却与风控门槛，输出权益曲线、成交明细与拒绝原因；K 线缓存到 `kline_cache`
  - 多交易所：支持 OKX、Binance USDT-M、Bybit 永续；策略文档新增 `exchange` 字段，凭证按「交易所 + 账户」保存，持仓 / 成交 / 日志 / 回测缓存按交易所隔离
- **系统配置页改版**：顶部状态总览、分组锚点导航、并排凭证面板、卡片式其他交易所凭证列表、统一的保存栏
- **页面性能优化**：移除卡片 / 弹窗 / 顶栏 / 侧边栏的 `backdrop-filter` 模糊和全局过渡动画，背景渐变改为固定层，降低阴影开销；持仓页自动刷新改为读取本地快照（10 秒一次，标签页隐藏时暂停），避免反复触发交易所同步
- **品牌文案**：登录页与默认页面标题统一为「合约AI量化系统」；总览账户徽章、模拟盘策略提示中不再限定 OKX

### 2026-12-13

- 新增「实盘总览」（`/overview`），与模拟盘总览共用页面模板
- 主题切换按钮移到右上角顶栏，兼容折叠侧边栏与窄屏

### 更早的重构

- **导航与界面**：左侧导航布局；实盘 / 模拟盘页面拆分；黑绿配色主题；前端资源（Bootstrap、图标、图表、字体）全部本地化，断网可用
- **策略文档化**：每个策略是一个 `strategies/<slug>.md`（YAML 参数 + Markdown 提示词）；GitHub 策略仓库同步、逐条确认拉取；提示词与策略文档合并，移除独立模板层，新建策略可从任意策略文档复制，并支持「载入默认提示词」；三个旧模板迁移为正式策略文档
- **登录与图标**：补充 favicon 引用

## 安全说明

- 所有 API 密钥在数据库中使用 **Fernet 对称加密**存储，密钥不会在前端明文显示
- Web 界面受会话认证保护，未登录访问自动重定向到登录页
- 实盘与模拟盘使用各自独立的 API 密钥，页面顶部与卡片上会标明当前账户
- 从 GitHub 拉取的策略文档一律以"停用"状态落盘，不会自动开始下单
- 策略文档中禁止写入 API Key（校验会直接拒绝该文档）
- 建议在生产环境中设置强随机 `APP_SESSION_SECRET` 与 `APP_PASSWORD`
- 建议在反向代理后启用 HTTPS，并将 `https_only` 打开（`app/main.py`）

## 注意事项

- 本系统仅供学习和研究使用
- 加密货币交易存在高风险，请谨慎使用实盘模式
- AI 模型的交易建议不构成投资建议
- 交易所 API 密钥需开启**合约交易权限**；建议同时绑定 IP 白名单
- OKX 模拟盘需在官网申请模拟盘账户并生成专用 API 密钥；Binance / Bybit 模拟盘使用对应测试网（沙盒）环境

## 🙏 致谢

特别感谢以下朋友在测试与反馈中的帮助。

<table>
  <tr>
    <td align="center">
      <a href="https://github.com/DmTomHL">
        <img src="https://avatars.githubusercontent.com/u/119683924?v=4" width="80px" alt="DmTomHL"/><br />
        <sub><b>@DmTomHL</b></sub>
      </a>
    </td>
  </tr>
</table>
<table>
  <tr>
    <td align="center">
      <a href="https://github.com/J1angLl">
        <img src="https://avatars.githubusercontent.com/u/82878038?v=4" width="80px" alt="J1angLl"/><br />
        <sub><b>@J1angLl</b></sub>
      </a>
    </td>
  </tr>
</table>

## 联系

wx：Langbro
