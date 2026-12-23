"""Database models and initialization"""

import json
import os
from datetime import datetime
from sqlalchemy import (
    Column, Integer, String, Float, Boolean, Text, DateTime, Index,
    ForeignKey, create_engine, event
)
from sqlalchemy.orm import declarative_base, relationship, sessionmaker

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.environ.get("PP_DB_PATH") or os.path.join(BASE_DIR, "trading.db")
DATABASE_URL = f"sqlite:///{DB_PATH.replace(os.sep, '/')}"

engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False, "timeout": 30},
)

# Enable WAL mode for better concurrent access
@event.listens_for(engine, "connect")
def set_sqlite_pragma(dbapi_connection, connection_record):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA foreign_keys=ON")
    # Wait instead of failing immediately when the scheduler and the web
    # request thread write at the same time.
    cursor.execute("PRAGMA busy_timeout=30000")
    cursor.close()

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# ──────────────────── Models ────────────────────

class SystemConfig(Base):
    """Global system configuration (single row)"""
    __tablename__ = "system_config"

    id = Column(Integer, primary_key=True, default=1)
    # 实盘凭证
    okx_api_key_enc = Column(Text, default="")
    okx_secret_key_enc = Column(Text, default="")
    okx_passphrase_enc = Column(Text, default="")
    # 模拟盘凭证
    okx_sim_api_key_enc = Column(Text, default="")
    okx_sim_secret_key_enc = Column(Text, default="")
    okx_sim_passphrase_enc = Column(Text, default="")
    okx_simulated = Column(Boolean, default=True)
    okx_proxy = Column(String(500), default="")

    ai_default_provider = Column(String(50), default="deepseek")
    ai_default_api_key_enc = Column(Text, default="")
    ai_default_base_url = Column(String(500), default="https://api.deepseek.com/v1")
    ai_default_model = Column(String(100), default="deepseek-chat")

    # Telegram notification (open position only)
    tg_bot_token_enc = Column(Text, default="")
    tg_chat_id = Column(String(200), default="")
    tg_proxy = Column(String(500), default="")

    # Account routing: which account the UI opens by default
    default_account = Column(String(10), default="demo")

    # Strategy document repository (GitHub sync)
    strategy_repo = Column(String(200), default="")        # owner/repo
    strategy_repo_path = Column(String(200), default="strategies")
    strategy_repo_ref = Column(String(100), default="main")
    strategy_repo_token_enc = Column(Text, default="")     # reserved (public repos)
    strategy_sync_on_start = Column(Boolean, default=False)

    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class ExchangeCredential(Base):
    """API credentials for non-OKX exchanges (OKX keeps its SystemConfig fields)."""
    __tablename__ = "exchange_credentials"

    id = Column(Integer, primary_key=True, autoincrement=True)
    exchange = Column(String(20), nullable=False)   # binance | bybit
    account = Column(String(10), nullable=False)    # live | demo
    api_key_enc = Column(Text, default="")
    secret_key_enc = Column(Text, default="")
    passphrase_enc = Column(Text, default="")
    proxy = Column(String(500), default="")
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        Index("ux_exchange_credentials", "exchange", "account", unique=True),
    )


class Strategy(Base):
    """AI trading strategy (index row for a strategy document)"""
    __tablename__ = "strategies"

    id = Column(Integer, primary_key=True, autoincrement=True)

    # ── Document identity ──────────────────────────────────────────
    slug = Column(String(100), unique=True, index=True, nullable=True)
    doc_path = Column(String(500), default="")     # relative to strategies dir
    doc_sha = Column(String(64), default="")       # sha256 of local file bytes
    remote_sha = Column(String(64), default="")    # last applied git blob sha
    source = Column(String(20), default="local")   # local | github
    doc_version = Column(Integer, default=1)
    orphan = Column(Boolean, default=False)        # document file is missing
    last_synced_at = Column(DateTime, nullable=True)

    # ── Runtime account binding ────────────────────────────────────
    account = Column(String(10), default="demo")   # live | demo
    exchange = Column(String(20), default="okx")   # okx | binance | bybit

    name = Column(String(200), nullable=False)
    enabled = Column(Boolean, default=False)

    # AI config (override global)
    ai_provider = Column(String(50), default="")  # empty = use global
    ai_api_key_enc = Column(Text, default="")
    ai_base_url = Column(String(500), default="")
    ai_model = Column(String(100), default="")

    # Prompt template (legacy mirror; document body is the source of truth)
    prompt_template = Column(Text, nullable=True, default="")

    # Trading pairs JSON array, e.g. ["BTC-USDT-SWAP","ETH-USDT-SWAP"]
    symbols_json = Column(Text, nullable=False, default="[]")

    # Schedule
    interval_minutes = Column(Integer, default=15)
    timeframe = Column(String(10), default="15m")

    # Risk parameters
    max_position_pct = Column(Float, default=10.0)  # % of equity per trade (legacy)
    position_usdt = Column(Float, default=100.0)    # Fixed USDT notional amount per trade
    leverage = Column(Integer, default=3)
    take_profit_pct = Column(Float, default=3.0)    # legacy, TP/SL now AI-determined
    stop_loss_pct = Column(Float, default=2.0)      # legacy
    min_confidence = Column(Integer, default=0)     # 0 = accept any confidence
    max_open_positions = Column(Integer, default=0)  # 0 = unlimited
    cooldown_minutes = Column(Integer, default=0)   # 0 = no cooldown
    daily_loss_limit_pct = Column(Float, default=0.0)  # 0 = disabled
    min_rr_ratio = Column(Float, default=0.0)       # 0 = disabled

    # 涨幅榜自动扫描
    scan_enabled = Column(Boolean, default=False)         # 是否启用涨幅榜扫描
    scan_top_n = Column(Integer, default=5)               # 扫描前N个涨幅币
    scan_min_change_pct = Column(Float, default=3.0)      # 最低涨幅%才纳入
    scan_min_volume_usdt = Column(Float, default=500000)  # 最低24h成交额
    scan_exclude_symbols = Column(Text, default="[]")     # 排除的币种JSON
    use_ai = Column(Boolean, default=True)                # False = 纯规则网格模式

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # Relationships
    logs = relationship("StrategyLog", back_populates="strategy", cascade="all, delete-orphan")
    # Trades may outlive a deleted strategy (and manual/exchange-synced trades
    # have no strategy at all), so do not cascade-delete the trade history.
    trades = relationship("Trade", back_populates="strategy")

    @property
    def symbols(self) -> list:
        try:
            return json.loads(self.symbols_json)
        except (json.JSONDecodeError, TypeError):
            return []

    @symbols.setter
    def symbols(self, value: list):
        self.symbols_json = json.dumps(value)


class StrategyLog(Base):
    """Execution log for each strategy run"""
    __tablename__ = "strategy_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    strategy_id = Column(Integer, ForeignKey("strategies.id"), nullable=False)
    symbol = Column(String(50), nullable=False)
    account = Column(String(10), default="live")
    exchange = Column(String(20), default="okx")
    doc_sha = Column(String(64), default="")

    prompt_sent = Column(Text, default="")
    ai_raw_response = Column(Text, default="")
    parsed_action = Column(String(20), default="")  # long/short/hold/close_long/close_short
    parsed_confidence = Column(Integer, default=0)
    parsed_reasoning = Column(Text, default="")
    # JSON snapshot of the market at decision time (candles + indicators +
    # resolved AI provider/model) so a decision can be replayed later.
    market_snapshot = Column(Text, default="")

    order_placed = Column(Boolean, default=False)
    order_id = Column(String(100), default="")
    error_message = Column(Text, default="")

    created_at = Column(DateTime, default=datetime.utcnow)

    strategy = relationship("Strategy", back_populates="logs")

    __table_args__ = (
        Index("ix_logs_strategy_time", "strategy_id", "created_at"),
    )


class Trade(Base):
    """Trade records"""
    __tablename__ = "trades"

    id = Column(Integer, primary_key=True, autoincrement=True)
    # Nullable: manual closes / exchange-synced trades may have no strategy.
    strategy_id = Column(Integer, ForeignKey("strategies.id"), nullable=True)
    symbol = Column(String(50), nullable=False)
    account = Column(String(10), default="live")
    exchange = Column(String(20), default="okx")

    side = Column(String(20), nullable=False)  # long / short
    action = Column(String(20), nullable=False)  # open / close
    price = Column(Float, nullable=False)
    quantity = Column(Float, nullable=False)
    order_id = Column(String(100), default="")

    # TP/SL
    tp_price = Column(Float, nullable=True)
    sl_price = Column(Float, nullable=True)
    tp_order_id = Column(String(100), default="")
    sl_order_id = Column(String(100), default="")

    pnl = Column(Float, nullable=True)  # realized P&L for close trades
    fee = Column(Float, default=0.0)
    status = Column(String(20), default="filled")  # filled / cancelled / failed

    created_at = Column(DateTime, default=datetime.utcnow)

    strategy = relationship("Strategy", back_populates="trades")

    __table_args__ = (
        Index("ix_trades_strategy_time", "strategy_id", "created_at"),
    )


class Position(Base):
    """Current positions (synced from OKX)"""
    __tablename__ = "positions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    strategy_id = Column(Integer, ForeignKey("strategies.id"), nullable=True)
    symbol = Column(String(50), nullable=False)
    side = Column(String(20), nullable=False)  # long / short
    account = Column(String(10), default="live")
    exchange = Column(String(20), default="okx")
    size = Column(Float, default=0.0)
    avg_price = Column(Float, default=0.0)
    contract_size = Column(Float, default=1.0)
    unrealized_pnl = Column(Float, default=0.0)
    leverage = Column(Integer, default=1)
    margin = Column(Float, default=0.0)
    liquidation_price = Column(Float, default=0.0)

    tp_price = Column(Float, nullable=True)
    sl_price = Column(Float, nullable=True)

    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        Index("ux_positions_account_exchange_symbol_side",
              "account", "exchange", "symbol", "side", unique=True),
    )


class EquitySnapshot(Base):
    """Periodic equity snapshots for chart"""
    __tablename__ = "equity_snapshots"

    id = Column(Integer, primary_key=True, autoincrement=True)
    account = Column(String(10), default="live")
    total_equity = Column(Float, nullable=False)
    available_balance = Column(Float, default=0.0)
    timestamp = Column(DateTime, default=datetime.utcnow)

    __table_args__ = (
        Index("ix_equity_account_time", "account", "timestamp"),
    )


class SystemEvent(Base):
    """Operational events (strategy doc sync, validation errors, ...)"""
    __tablename__ = "system_events"

    id = Column(Integer, primary_key=True, autoincrement=True)
    level = Column(String(20), default="info")   # info | warning | error
    category = Column(String(40), default="general")  # docs | github | trading | auth
    message = Column(Text, default="")
    detail = Column(Text, default="")
    created_at = Column(DateTime, default=datetime.utcnow)

    __table_args__ = (
        Index("ix_system_events_time", "created_at"),
    )


class PromptTemplate(Base):
    """Reusable prompt templates"""
    __tablename__ = "prompt_templates"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(200), nullable=False)
    description = Column(String(500), default="")
    content = Column(Text, nullable=False)
    is_default = Column(Boolean, default=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class KlineCache(Base):
    """OHLCV candles cached for backtests (shared between runs)."""
    __tablename__ = "kline_cache"

    id = Column(Integer, primary_key=True, autoincrement=True)
    exchange = Column(String(20), default="okx")
    symbol = Column(String(50), nullable=False)
    timeframe = Column(String(10), nullable=False)
    timestamp = Column(Integer, nullable=False)   # epoch milliseconds (UTC)
    open = Column(Float, nullable=False)
    high = Column(Float, nullable=False)
    low = Column(Float, nullable=False)
    close = Column(Float, nullable=False)
    volume = Column(Float, default=0.0)

    __table_args__ = (
        Index("ux_kline_exchange_symbol_tf_ts",
              "exchange", "symbol", "timeframe", "timestamp", unique=True),
    )


class BacktestRun(Base):
    """One historical backtest job and its JSON result."""
    __tablename__ = "backtest_runs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    strategy_id = Column(Integer, ForeignKey("strategies.id"), nullable=False)
    symbol = Column(String(50), nullable=False)
    exchange = Column(String(20), default="okx")
    timeframe = Column(String(10), default="15m")
    mode = Column(String(20), default="auto")          # auto / rules / ai
    status = Column(String(20), default="pending")     # pending/running/done/failed
    start_ms = Column(Integer, default=0)
    end_ms = Column(Integer, default=0)
    initial_equity = Column(Float, default=1000.0)
    fee_rate = Column(Float, default=0.0005)
    slippage_pct = Column(Float, default=0.02)
    bars = Column(Integer, default=0)
    error = Column(Text, default="")
    result_json = Column(Text, default="")
    created_at = Column(DateTime, default=datetime.utcnow)
    finished_at = Column(DateTime, nullable=True)

    __table_args__ = (
        Index("ix_backtest_runs_strategy", "strategy_id", "created_at"),
    )


def init_db():
    Base.metadata.create_all(bind=engine)
    # 简单迁移：为已有表添加新列
    _migrate_add_columns()
    db = SessionLocal()
    try:
        cfg = db.query(SystemConfig).first()
        if not cfg:
            db.add(SystemConfig(id=1))
            db.commit()
        # 种子：内置模板
        _seed_prompt_templates(db)
    finally:
        db.close()


def _seed_prompt_templates(db):
    """Seed built-in prompt templates; add any missing ones by name."""
    from app.routers.strategies import DEFAULT_PROMPT_TEMPLATE

    _SIMPLE_TEMPLATE = (
        "你是一位加密货币交易分析师。\n\n"
        "交易对: {symbol}\n当前价格: {current_price}\n\n"
        "最近K线数据:\n{klines}\n\n"
        "技术指标:\n- RSI(14): {rsi}\n"
        "- 布林带: 上轨={bb_upper}, 中轨={bb_middle}, 下轨={bb_lower}\n"
        "- MACD: {macd}, Signal: {macd_signal}, Histogram: {macd_histogram}\n"
        "- 成交量均值: {avg_volume}, 最新: {last_volume}\n\n"
        "持仓信息: {position_info}\n账户权益: {equity}\n\n"
        '请根据以上信息给出交易建议，只输出JSON：\n'
        '{{"action":"long/short/close_long/close_short/hold",'
        '"symbol":"{symbol}","confidence":0-100,"reasoning":"理由"}}'
    )

    _SCALPING_TEMPLATE = (
        "你是一位专注于高频合约网格剥头皮的交易机器人。\n\n"
        "交易对: {symbol}  当前价格: {current_price}\n\n"
        "=== 技术指标 ===\n"
        "RSI(14): {rsi}\n"
        "布林带: 上轨={bb_upper}  中轨={bb_middle}  下轨={bb_lower}\n"
        "布林带位置(0-100): {bb_position}  带宽(占价格%): {bb_width_pct:.2f}%\n"
        "MACD: {macd}  Signal: {macd_signal}  柱: {macd_histogram}\n"
        "成交量: 均值={avg_volume}  最新={last_volume}（放量比={volume_ratio:.2f}x）\n\n"
        "=== 最近5根K线(高,低,收,量) ===\n"
        "{klines}\n\n"
        "=== 持仓 ===\n"
        "{position_info}\n账户权益: {equity}\n\n"
        "=== 剥头皮决策规则（严格执行） ===\n"
        "1. 优先看布林带位置(bb_position)和带宽：\n"
        "   - bb_position ≥ 80 且 RSI ≥ 60：强超买，开空(short)，TP=中轨，SL=上轨+带宽*0.25\n"
        "   - bb_position ≤ 20 且 RSI ≤ 40：强超卖，开多(long)，TP=中轨，SL=下轨-带宽*0.25\n"
        "   - bb_position ≥ 70 且 RSI ≥ 55 且带宽<1%：中超买但带宽窄，谨慎开空，confidence≤55\n"
        "   - bb_position ≤ 30 且 RSI ≤ 45 且带宽<1%：中超卖但带宽窄，谨慎开多，confidence≤55\n"
        "2. 持仓管理：\n"
        "   - 持多仓：bb_position ≥ 60 → close_long（已到中轨上方止盈）\n"
        "   - 持空仓：bb_position ≤ 40 → close_short（已到中轨下方止盈）\n"
        "3. 带宽 < 0.5% 时市场极度盘整，所有方向输出 hold，confidence=0\n"
        "4. 成交量放量(volume_ratio ≥ 1.5)可适当提高confidence(+10)\n"
        "5. TP/SL 必须合理：多仓 tp > current_price > sl；空仓 tp < current_price < sl\n\n"
        "只输出纯JSON，不要markdown代码块，格式严格如下：\n"
        '{{"action":"long/short/close_long/close_short/hold",'
        '"symbol":"{symbol}",'
        '"confidence":0-100,'
        '"tp_price":数字或null,'
        '"sl_price":数字或null,'
        '"reasoning":"一句话理由"}}'
    )

    templates_data = [
        {
            "name": "增强版短线反转策略",
            "description": "包含布林带位置、成交量趋势、上影线分析的完整策略模板（推荐）",
            "content": DEFAULT_PROMPT_TEMPLATE,
            "is_default": True,
        },
        {
            "name": "基础分析模板",
            "description": "简洁的基础技术分析模板，适合快速测试",
            "content": _SIMPLE_TEMPLATE,
            "is_default": False,
        },
        {
            "name": "高频剥头皮·合约网格",
            "description": "短频快进快出，依据布林带位置自动剥头皮，TP=中轨，适合震荡行情",
            "content": _SCALPING_TEMPLATE,
            "is_default": False,
        },
    ]

    existing_names = {r.name for r in db.query(PromptTemplate.name).all()}
    added = False
    for td in templates_data:
        if td["name"] not in existing_names:
            # 新模板不抢占 is_default 标志
            if db.query(PromptTemplate).count() > 0:
                td = dict(td, is_default=False)
            db.add(PromptTemplate(**td))
            added = True
    if added:
        db.commit()


def _migrate_add_columns():
    """Add missing columns to existing tables (SQLite has no ADD COLUMN IF NOT EXISTS)."""
    import sqlite3
    conn = sqlite3.connect(DB_PATH, timeout=30)
    cursor = conn.cursor()

    def add_columns(table: str, columns: list[tuple[str, str]]) -> set[str]:
        cursor.execute(f"PRAGMA table_info({table})")
        existing = {row[1] for row in cursor.fetchall()}
        for col_name, col_type in columns:
            if col_name not in existing:
                cursor.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_type}")
                existing.add(col_name)
        return existing

    # ── system_config ──────────────────────────────────────────────
    add_columns("system_config", [
        ("okx_proxy", "TEXT DEFAULT ''"),
        ("okx_sim_api_key_enc", "TEXT DEFAULT ''"),
        ("okx_sim_secret_key_enc", "TEXT DEFAULT ''"),
        ("okx_sim_passphrase_enc", "TEXT DEFAULT ''"),
        ("tg_bot_token_enc", "TEXT DEFAULT ''"),
        ("tg_chat_id", "VARCHAR(200) DEFAULT ''"),
        ("tg_proxy", "VARCHAR(500) DEFAULT ''"),
        ("default_account", "VARCHAR(10) DEFAULT 'demo'"),
        ("strategy_repo", "VARCHAR(200) DEFAULT ''"),
        ("strategy_repo_path", "VARCHAR(200) DEFAULT 'strategies'"),
        ("strategy_repo_ref", "VARCHAR(100) DEFAULT 'main'"),
        ("strategy_repo_token_enc", "TEXT DEFAULT ''"),
        ("strategy_sync_on_start", "INTEGER DEFAULT 0"),
    ])

    # ── strategies ─────────────────────────────────────────────────
    strat_cols = add_columns("strategies", [
        ("scan_enabled", "INTEGER DEFAULT 0"),
        ("scan_top_n", "INTEGER DEFAULT 5"),
        ("scan_min_change_pct", "REAL DEFAULT 3.0"),
        ("scan_min_volume_usdt", "REAL DEFAULT 500000"),
        ("scan_exclude_symbols", "TEXT DEFAULT '[]'"),
        ("position_usdt", "REAL DEFAULT 100.0"),
        ("use_ai", "INTEGER DEFAULT 1"),
        ("slug", "VARCHAR(100)"),
        ("doc_path", "VARCHAR(500) DEFAULT ''"),
        ("doc_sha", "VARCHAR(64) DEFAULT ''"),
        ("remote_sha", "VARCHAR(64) DEFAULT ''"),
        ("source", "VARCHAR(20) DEFAULT 'local'"),
        ("doc_version", "INTEGER DEFAULT 1"),
        ("orphan", "INTEGER DEFAULT 0"),
        ("last_synced_at", "DATETIME"),
        # Pre-split rows ran on the single legacy credential set, which is also
        # how strategy_logs/trades/positions are backfilled below. New rows get
        # their account from sync_index(default_account=...) instead.
        ("account", "VARCHAR(10) DEFAULT 'live'"),
        ("exchange", "VARCHAR(20) DEFAULT 'okx'"),
        ("timeframe", "VARCHAR(10) DEFAULT '15m'"),
        ("min_confidence", "INTEGER DEFAULT 0"),
        ("max_open_positions", "INTEGER DEFAULT 0"),
        ("cooldown_minutes", "INTEGER DEFAULT 0"),
        ("daily_loss_limit_pct", "REAL DEFAULT 0.0"),
        ("min_rr_ratio", "REAL DEFAULT 0.0"),
    ])

    # ── account dimension on ledger tables ─────────────────────────
    add_columns("strategy_logs", [
        ("account", "VARCHAR(10) DEFAULT 'live'"),
        ("exchange", "VARCHAR(20) DEFAULT 'okx'"),
        ("doc_sha", "VARCHAR(64) DEFAULT ''"),
        ("market_snapshot", "TEXT DEFAULT ''"),
    ])
    add_columns("trades", [
        ("account", "VARCHAR(10) DEFAULT 'live'"),
        ("exchange", "VARCHAR(20) DEFAULT 'okx'"),
    ])
    pos_cols = add_columns("positions", [
        ("account", "VARCHAR(10) DEFAULT 'live'"),
        ("exchange", "VARCHAR(20) DEFAULT 'okx'"),
        ("contract_size", "REAL DEFAULT 1.0"),
        ("liquidation_price", "REAL DEFAULT 0.0"),
    ])
    add_columns("equity_snapshots", [("account", "VARCHAR(10) DEFAULT 'live'")])
    add_columns("kline_cache", [("exchange", "VARCHAR(20) DEFAULT 'okx'")])
    add_columns("backtest_runs", [("exchange", "VARCHAR(20) DEFAULT 'okx'")])

    # ── backfill ───────────────────────────────────────────────────
    # Everything that existed before the account split ran on the live
    # account (the old global okx_simulated switch defaulted to True but all
    # historical rows must keep their original attribution).
    cursor.execute("UPDATE strategy_logs SET account='live' WHERE account IS NULL OR account=''")
    cursor.execute("UPDATE trades SET account='live' WHERE account IS NULL OR account=''")
    cursor.execute("UPDATE positions SET account='live' WHERE account IS NULL OR account=''")
    cursor.execute("UPDATE equity_snapshots SET account='live' WHERE account IS NULL OR account=''")
    cursor.execute("UPDATE strategies SET account='live' WHERE account IS NULL OR account=''")
    for table in ("strategies", "strategy_logs", "trades", "positions",
                  "kline_cache", "backtest_runs"):
        cursor.execute(f"UPDATE {table} SET exchange='okx' WHERE exchange IS NULL OR exchange=''")

    # ── trades.strategy_id must allow NULL for manual / exchange-synced
    # trades that have no strategy. SQLite cannot drop NOT NULL in place, so
    # rebuild the table once (existing databases only; fresh DBs are created
    # from the model above with the nullable column already).
    cursor.execute("PRAGMA table_info(trades)")
    trade_info = {row[1]: row for row in cursor.fetchall()}
    if "strategy_id" in trade_info and int(trade_info["strategy_id"][3] or 0) == 1:
        legacy_table = "trades_legacy_nullable"
        cursor.execute(f"DROP TABLE IF EXISTS {legacy_table}")
        cursor.execute(f"ALTER TABLE trades RENAME TO {legacy_table}")
        cursor.execute("""
            CREATE TABLE trades (
                id INTEGER NOT NULL,
                strategy_id INTEGER,
                symbol VARCHAR(50) NOT NULL,
                account VARCHAR(10),
                exchange VARCHAR(20),
                side VARCHAR(20) NOT NULL,
                action VARCHAR(20) NOT NULL,
                price FLOAT NOT NULL,
                quantity FLOAT NOT NULL,
                order_id VARCHAR(100),
                tp_price FLOAT,
                sl_price FLOAT,
                tp_order_id VARCHAR(100),
                sl_order_id VARCHAR(100),
                pnl FLOAT,
                fee FLOAT,
                status VARCHAR(20),
                created_at DATETIME,
                PRIMARY KEY (id),
                FOREIGN KEY(strategy_id) REFERENCES strategies (id)
            )
        """)
        copy_cols = (
            "id", "strategy_id", "symbol", "account", "exchange", "side", "action",
            "price", "quantity", "order_id", "tp_price", "sl_price", "tp_order_id",
            "sl_order_id", "pnl", "fee", "status", "created_at",
        )
        cols_sql = ", ".join(copy_cols)
        cursor.execute(
            f"INSERT INTO trades ({cols_sql}) SELECT {cols_sql} FROM {legacy_table}"
        )
        cursor.execute(f"DROP TABLE {legacy_table}")
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS ix_trades_strategy_time "
            "ON trades(strategy_id, created_at)"
        )

    # ── indexes ────────────────────────────────────────────────────
    cursor.execute("CREATE INDEX IF NOT EXISTS ix_logs_strategy_time ON strategy_logs(strategy_id, created_at)")
    cursor.execute("CREATE INDEX IF NOT EXISTS ix_trades_strategy_time ON trades(strategy_id, created_at)")
    cursor.execute("CREATE INDEX IF NOT EXISTS ix_equity_account_time ON equity_snapshots(account, timestamp)")
    cursor.execute("CREATE INDEX IF NOT EXISTS ix_strategies_slug ON strategies(slug)")

    # Unique position key enables upsert instead of delete+insert. The exchange
    # dimension was added later, so recreate the index with the wider key.
    if "account" in pos_cols:
        cursor.execute("DROP INDEX IF EXISTS ux_positions_account_symbol_side")
        cursor.execute("""
            DELETE FROM positions
            WHERE id NOT IN (
                SELECT MAX(id) FROM positions GROUP BY account, exchange, symbol, side
            )
        """)
        cursor.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS ux_positions_account_exchange_symbol_side
            ON positions(account, exchange, symbol, side)
        """)

    # Backtest candle cache gains an exchange dimension for multi-exchange data.
    cursor.execute("DROP INDEX IF EXISTS ux_kline_symbol_tf_ts")
    cursor.execute("""
        DELETE FROM kline_cache
        WHERE id NOT IN (
            SELECT MAX(id) FROM kline_cache GROUP BY exchange, symbol, timeframe, timestamp
        )
    """)
    cursor.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS ux_kline_exchange_symbol_tf_ts
        ON kline_cache(exchange, symbol, timeframe, timestamp)
    """)

    conn.commit()
    conn.close()
