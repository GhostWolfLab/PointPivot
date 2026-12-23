"""Pydantic schemas for API request/response."""

from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field


# ──────────── Strategy ────────────

class StrategyCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    slug: str = ""
    enabled: bool = False
    account: str = "demo"
    exchange: str = "okx"
    ai_provider: str = ""
    ai_api_key: str = ""
    ai_base_url: str = ""
    ai_model: str = ""
    prompt_template: str = ""
    symbols: list[str] = []
    interval_minutes: int = Field(15, ge=1, le=1440)
    timeframe: str = "15m"
    position_usdt: float = Field(100.0, ge=1)
    max_position_pct: float = Field(10.0, ge=0.1, le=100)   # legacy
    leverage: int = Field(3, ge=1, le=125)
    take_profit_pct: float = Field(3.0, ge=0.1, le=100)     # legacy
    stop_loss_pct: float = Field(2.0, ge=0.1, le=100)       # legacy
    min_confidence: int = Field(0, ge=0, le=100)
    max_open_positions: int = Field(0, ge=0)
    cooldown_minutes: int = Field(0, ge=0)
    daily_loss_limit_pct: float = Field(0.0, ge=0, le=100)
    min_rr_ratio: float = Field(0.0, ge=0)
    scan_enabled: bool = False
    scan_top_n: int = Field(5, ge=1, le=50)
    scan_min_change_pct: float = Field(3.0, ge=0, le=100)
    scan_min_volume_usdt: float = Field(500000, ge=0)
    scan_exclude_symbols: list[str] = []
    use_ai: bool = True


class StrategyUpdate(BaseModel):
    name: Optional[str] = None
    slug: Optional[str] = None
    enabled: Optional[bool] = None
    account: Optional[str] = None
    exchange: Optional[str] = None
    ai_provider: Optional[str] = None
    ai_api_key: Optional[str] = None
    ai_base_url: Optional[str] = None
    ai_model: Optional[str] = None
    prompt_template: Optional[str] = None
    symbols: Optional[list[str]] = None
    interval_minutes: Optional[int] = None
    timeframe: Optional[str] = None
    position_usdt: Optional[float] = None
    max_position_pct: Optional[float] = None
    leverage: Optional[int] = None
    take_profit_pct: Optional[float] = None
    stop_loss_pct: Optional[float] = None
    min_confidence: Optional[int] = None
    max_open_positions: Optional[int] = None
    cooldown_minutes: Optional[int] = None
    daily_loss_limit_pct: Optional[float] = None
    min_rr_ratio: Optional[float] = None
    scan_enabled: Optional[bool] = None
    scan_top_n: Optional[int] = None
    scan_min_change_pct: Optional[float] = None
    scan_min_volume_usdt: Optional[float] = None
    scan_exclude_symbols: Optional[list[str]] = None
    use_ai: Optional[bool] = None


class StrategyOut(BaseModel):
    id: int
    slug: Optional[str] = None
    name: str
    enabled: bool
    account: str
    exchange: str = "okx"
    ai_provider: str
    ai_base_url: str
    ai_model: str
    prompt_template: str
    symbols: list[str]
    interval_minutes: int
    timeframe: str
    position_usdt: float
    max_position_pct: float
    leverage: int
    take_profit_pct: float
    stop_loss_pct: float
    min_confidence: int
    max_open_positions: int
    cooldown_minutes: int
    daily_loss_limit_pct: float
    min_rr_ratio: float
    scan_enabled: bool
    scan_top_n: int
    scan_min_change_pct: float
    scan_min_volume_usdt: float
    scan_exclude_symbols: list[str]
    use_ai: bool
    doc_path: str
    doc_version: int
    source: str
    orphan: bool
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


# ──────────── Strategy documents ────────────

class DocSchedule(BaseModel):
    interval_minutes: int = Field(15, ge=1, le=1440)
    timeframe: str = "15m"


class DocRules(BaseModel):
    bb_high: float = 80.0
    bb_low: float = 20.0
    rsi_high: float = 60.0
    rsi_low: float = 40.0
    close_bb_pos_long: float = 65.0
    close_bb_pos_short: float = 35.0


class DocEngine(BaseModel):
    mode: str = "ai"
    rules: DocRules = Field(default_factory=DocRules)


class DocScan(BaseModel):
    enabled: bool = False
    top_n: int = Field(5, ge=1, le=50)
    min_change_pct: float = Field(3.0, ge=0)
    min_volume_usdt: float = Field(500000, ge=0)
    exclude: list[str] = []


class DocAi(BaseModel):
    provider: str = ""
    model: str = ""
    base_url: str = ""


class DocRisk(BaseModel):
    position_usdt: float = Field(100.0, ge=1)
    leverage: int = Field(3, ge=1, le=125)
    min_confidence: int = Field(0, ge=0, le=100)
    max_open_positions: int = Field(0, ge=0)
    cooldown_minutes: int = Field(0, ge=0)
    daily_loss_limit_pct: float = Field(0.0, ge=0, le=100)
    min_rr_ratio: float = Field(0.0, ge=0)


class StrategyDocOut(BaseModel):
    """A strategy document as seen by the UI."""
    slug: str
    name: str
    enabled: bool
    description: str = ""
    version: int = 1
    api_version: int = 1
    symbols: list[str] = []
    schedule: DocSchedule
    engine: DocEngine
    scan: DocScan
    ai: DocAi
    risk: DocRisk
    body: str
    rel_path: str = ""
    sha: str = ""
    source: str = "local"
    orphan: bool = False
    # Runtime state mirrored in the index (not stored in the file).
    id: Optional[int] = None
    account: str = "demo"


class StrategyDocSave(BaseModel):
    """Full document payload coming from the editor."""
    name: str = Field(..., min_length=1, max_length=200)
    description: str = ""
    enabled: bool = False
    symbols: list[str] = []
    schedule: DocSchedule = Field(default_factory=DocSchedule)
    engine: DocEngine = Field(default_factory=DocEngine)
    scan: DocScan = Field(default_factory=DocScan)
    ai: DocAi = Field(default_factory=DocAi)
    risk: DocRisk = Field(default_factory=DocRisk)
    body: str = Field(..., min_length=1)
    version: Optional[int] = None


class DocValidateRequest(BaseModel):
    text: str


class DocValidateResult(BaseModel):
    ok: bool
    errors: list[str] = []
    slug: str = ""
    name: str = ""


# ──────────── GitHub sync ────────────

class GithubFileState(BaseModel):
    path: str
    slug: str
    name: str = ""
    state: str = "new"          # GitHub sync is additive: only new files are listed
    local_sha: str = ""
    remote_sha: str = ""
    size: int = 0
    error: str = ""


class GithubCheckResult(BaseModel):
    ok: bool
    repo: str = ""
    ref: str = ""
    path: str = ""
    files: list[GithubFileState] = []
    error: str = ""
    checked_at: Optional[datetime] = None


class GithubApplyRequest(BaseModel):
    paths: list[str] = []
    ref: Optional[str] = None


class GithubApplyResult(BaseModel):
    ok: bool
    applied: list[str] = []
    skipped: list[str] = []
    errors: list[str] = []
    error: str = ""


# ──────────── Strategy Log ────────────

class StrategyLogOut(BaseModel):
    id: int
    strategy_id: int
    symbol: str
    account: str = "live"
    exchange: str = "okx"
    prompt_sent: str
    ai_raw_response: str
    parsed_action: str
    parsed_confidence: int
    parsed_reasoning: str
    order_placed: bool
    order_id: str
    error_message: str
    created_at: datetime

    class Config:
        from_attributes = True


# ──────────── Trade ────────────

class TradeOut(BaseModel):
    id: int
    strategy_id: Optional[int] = None
    symbol: str
    side: str
    action: str
    account: str = "live"
    exchange: str = "okx"
    price: float
    quantity: float
    order_id: str
    tp_price: Optional[float]
    sl_price: Optional[float]
    pnl: Optional[float]
    fee: float
    status: str
    created_at: datetime

    class Config:
        from_attributes = True


# ──────────── Position ────────────

class PositionOut(BaseModel):
    id: int
    strategy_id: Optional[int]
    symbol: str
    side: str
    account: str = "live"
    exchange: str = "okx"
    size: float
    avg_price: float
    contract_size: float = 1.0
    unrealized_pnl: float
    leverage: int
    margin: float
    liquidation_price: float = 0.0
    tp_price: Optional[float]
    sl_price: Optional[float]
    updated_at: datetime

    class Config:
        from_attributes = True


# ──────────── Prompt Templates (legacy, read-only) ────────────

class PromptTemplateCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    description: str = ""
    content: str = Field(..., min_length=1)
    is_default: bool = False


class PromptTemplateUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    content: Optional[str] = None
    is_default: Optional[bool] = None


class PromptTemplateOut(BaseModel):
    id: int
    name: str
    description: str
    content: str
    is_default: bool
    created_at: Optional[datetime]
    updated_at: Optional[datetime]

    class Config:
        from_attributes = True


# ──────────── System Config ────────────

class SystemConfigUpdate(BaseModel):
    okx_live_api_key: Optional[str] = None
    okx_live_secret_key: Optional[str] = None
    okx_live_passphrase: Optional[str] = None
    okx_sim_api_key: Optional[str] = None
    okx_sim_secret_key: Optional[str] = None
    okx_sim_passphrase: Optional[str] = None
    okx_simulated: Optional[bool] = None
    okx_proxy: Optional[str] = None
    ai_default_provider: Optional[str] = None
    ai_default_api_key: Optional[str] = None
    ai_default_base_url: Optional[str] = None
    ai_default_model: Optional[str] = None
    tg_bot_token: Optional[str] = None
    tg_chat_id: Optional[str] = None
    tg_proxy: Optional[str] = None
    default_account: Optional[str] = None
    strategy_repo: Optional[str] = None
    strategy_repo_path: Optional[str] = None
    strategy_repo_ref: Optional[str] = None
    strategy_sync_on_start: Optional[bool] = None


class SystemConfigOut(BaseModel):
    okx_live_api_key_set: bool
    okx_live_secret_key_set: bool
    okx_live_passphrase_set: bool
    okx_sim_api_key_set: bool
    okx_sim_secret_key_set: bool
    okx_sim_passphrase_set: bool
    okx_simulated: bool
    okx_proxy: str
    ai_default_provider: str
    ai_default_api_key_set: bool
    ai_default_base_url: str
    ai_default_model: str
    tg_bot_token_set: bool
    tg_chat_id: str
    tg_proxy: str
    default_account: str
    strategy_repo: str
    strategy_repo_path: str
    strategy_repo_ref: str
    strategy_sync_on_start: bool
    updated_at: Optional[datetime]


class AccountStatus(BaseModel):
    account: str
    configured: bool
    enabled: bool
    strategies: int = 0
    open_positions: int = 0
    equity: float = 0.0


# ──────────── Equity ────────────

class EquitySnapshotOut(BaseModel):
    account: str = "live"
    total_equity: float
    available_balance: float
    timestamp: datetime

    class Config:
        from_attributes = True


# ──────────── Manual Actions ────────────

class ManualCloseRequest(BaseModel):
    symbol: str
    side: str          # long / short
    account: str = "live"
    exchange: str = "okx"


class RunStrategyRequest(BaseModel):
    strategy_id: int


class SystemEventOut(BaseModel):
    id: int
    level: str
    category: str
    message: str
    detail: str
    created_at: datetime

    class Config:
        from_attributes = True
