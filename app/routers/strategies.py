"""Strategy CRUD API.

The `strategies` table is an index; the `.md` document is the source of truth.
Writes therefore go: mutate the document -> reindex -> refresh the scheduler,
so a strategy edited in the UI keeps exactly the same parameters the file has.
"""

import json
import logging
import os

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.config import encrypt_value, get_strategies_dir
from app.engine import update_strategy_job
from app.models import Strategy, get_db
from app.schemas import StrategyCreate, StrategyOut, StrategyUpdate
from app.strategy_docs import (
    DocError, Scan, Schedule, StrategyDoc, doc_from_row, get_doc_for_strategy,
    invalidate_cache, render_doc, slugify, sync_index, write_doc_atomic,
)
from app import venues

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/strategies", tags=["strategies"])

ACCOUNTS = ("live", "demo")


def _strategy_to_out(s: Strategy) -> StrategyOut:
    """Build StrategyOut from the index row (doc values are mirrored into it)."""
    try:
        exclude_syms = json.loads(s.scan_exclude_symbols or "[]")
    except (json.JSONDecodeError, TypeError):
        exclude_syms = []
    return StrategyOut(
        id=s.id,
        slug=s.slug,
        name=s.name,
        enabled=bool(s.enabled),
        account=s.account or "live",
        exchange=s.exchange or "okx",
        ai_provider=s.ai_provider or "",
        ai_base_url=s.ai_base_url or "",
        ai_model=s.ai_model or "",
        prompt_template=s.prompt_template or "",
        symbols=s.symbols,
        interval_minutes=s.interval_minutes or 15,
        timeframe=s.timeframe or "15m",
        position_usdt=s.position_usdt or 100.0,
        max_position_pct=s.max_position_pct or 10.0,
        leverage=s.leverage or 3,
        take_profit_pct=s.take_profit_pct or 3.0,
        stop_loss_pct=s.stop_loss_pct or 2.0,
        min_confidence=s.min_confidence or 0,
        max_open_positions=s.max_open_positions or 0,
        cooldown_minutes=s.cooldown_minutes or 0,
        daily_loss_limit_pct=s.daily_loss_limit_pct or 0.0,
        min_rr_ratio=s.min_rr_ratio or 0.0,
        scan_enabled=bool(s.scan_enabled),
        scan_top_n=s.scan_top_n or 5,
        scan_min_change_pct=s.scan_min_change_pct or 3.0,
        scan_min_volume_usdt=s.scan_min_volume_usdt or 500000,
        scan_exclude_symbols=exclude_syms,
        use_ai=s.use_ai if s.use_ai is not None else True,
        doc_path=s.doc_path or "",
        doc_version=s.doc_version or 1,
        source=s.source or "local",
        orphan=bool(s.orphan),
        created_at=s.created_at,
        updated_at=s.updated_at,
    )


def _write_index_row(s: Strategy, doc: StrategyDoc) -> None:
    """Mirror doc fields onto the row after a UI save."""
    s.name = doc.name
    s.doc_path = doc.rel_path
    s.doc_sha = doc.sha
    s.doc_version = doc.version
    s.prompt_template = doc.body
    s.symbols_json = json.dumps(doc.symbols)
    s.interval_minutes = doc.schedule.interval_minutes
    s.timeframe = doc.schedule.timeframe
    s.exchange = doc.exchange or "okx"
    s.position_usdt = doc.risk.position_usdt
    s.leverage = doc.risk.leverage
    s.min_confidence = doc.risk.min_confidence
    s.max_open_positions = doc.risk.max_open_positions
    s.cooldown_minutes = doc.risk.cooldown_minutes
    s.daily_loss_limit_pct = doc.risk.daily_loss_limit_pct
    s.min_rr_ratio = doc.risk.min_rr_ratio
    s.scan_enabled = doc.scan.enabled
    s.scan_top_n = doc.scan.top_n
    s.scan_min_change_pct = doc.scan.min_change_pct
    s.scan_min_volume_usdt = doc.scan.min_volume_usdt
    s.scan_exclude_symbols = json.dumps(doc.scan.exclude)
    s.use_ai = doc.use_ai
    s.ai_provider = doc.ai.provider
    s.ai_model = doc.ai.model
    s.ai_base_url = doc.ai.base_url
    # A UI edit makes this a local document: a later pull must not clobber it.
    s.source = "local"
    s.orphan = False


def _save_doc(doc: StrategyDoc, *, rel_path: str | None = None) -> StrategyDoc:
    """Persist a document to disk, returning the re-parsed result."""
    base_dir = get_strategies_dir()
    if rel_path is None:
        rel_path = doc.rel_path or f"{doc.slug}.md"
    target = os.path.join(base_dir, rel_path)
    text = render_doc(doc)

    # Validate the rendered text before touching the filesystem: writing first
    # would leave an unusable file behind when validation rejects it.
    from app.strategy_docs import load_doc, parse_doc_text
    try:
        parse_doc_text(text, path=target, rel_path=rel_path)
    except DocError as e:
        raise HTTPException(400, f"策略文档校验失败: {e}") from e

    try:
        write_doc_atomic(target, text)
    except OSError as e:
        raise HTTPException(500, f"写入策略文档失败: {e}") from e

    # Re-read so `sha`/`mtime` match the bytes actually on disk.
    try:
        saved = load_doc(target, base_dir)
    except DocError as e:
        raise HTTPException(400, f"策略文档校验失败: {e}") from e
    invalidate_cache()
    return saved


def _doc_to_upsert(doc: StrategyDoc) -> None:
    """Index a newly created trading strategy document.

    This is the explicit "create a strategy" action, so it is the only path
    allowed to create a trading Strategy row for a document. Library-only
    document saves/syncs use sync_index() without create_missing.
    """
    from app.models import SessionLocal
    db = SessionLocal()
    try:
        # Only this explicitly created strategy may get a new trading row;
        # other library-only documents must stay out of the strategy list.
        result = sync_index(db, get_strategies_dir(), create_slugs={doc.slug})
        if result.errors:
            logger.warning("Index sync reported errors: %s", result.errors)
    finally:
        db.close()


DEFAULT_PROMPT_TEMPLATE = """你是一位经验丰富的加密货币短线交易员，擅长捕捉超买/超卖后的反转机会。

【当前时间】：{current_time}
【交易对】：{symbol}
【当前价格】：{current_price}
【本策略开仓名义金额（USDT）】：{position_notional_usdt}
【账户总权益（USDT）】：{equity}
【当前该币种持仓】：{position_info}（如果无持仓则显示"无"）

【最近K线（时间,开,高,低,收,成交量）】：
{klines}

【技术指标（基于上述K线计算）】：
- RSI(14): {rsi}
- 布林带(20,2): 上轨={bb_upper}, 中轨={bb_middle}, 下轨={bb_lower}
- 当前价格位于布林带的位置：{bb_position}%（0=下轨, 100=上轨）
- MACD: {macd} / 信号线: {macd_signal} / 柱状: {macd_histogram}
- 最近3根K线成交量趋势：{volume_trend}（放量/缩量/持平）
- 最近一根K线上下影线占比：上={upper_shadow_ratio} / 量比={volume_ratio}

【你的任务】：
根据以上数据，判断是否应该开仓或平仓。优先考虑做空机会（震荡市中超买回落更常见），
只有在明显超卖且出现底部形态时才做多。

【决策规则参考】：
1. **做空条件**（满足任意2条即可）：
   - RSI > 70 且当前价格高于布林带上轨的95%位置
   - 最近一根K线出现长上影线（上影线/实体 > 2）且成交量萎缩
   - 连续三根K线高点逐步降低，且RSI从超买区拐头向下
2. **做多条件**（需同时满足）：
   - RSI < 30 且价格低于布林带下轨
   - 最近一根K线为阳线且收盘价接近最高价
3. **平仓条件**：
   - 持有多单时，RSI > 65 或价格触及布林带上轨 → 平多
   - 持有空单时，RSI < 35 或价格触及布林带下轨 → 平空
4. **无操作**：其它情况输出 hold。

【风险控制】：
- 如果已有反向持仓，优先平掉反向仓位，不开新仓。

【止盈止损设置】：
- action 为 "long" 或 "short" 时必须给出 tp_price 和 sl_price（具体价格，不是百分比）。
- long：TP 必须严格大于现价，SL 必须严格小于现价。
- short：TP 必须严格小于现价，SL 必须严格大于现价。
- action 为平仓或 hold 时，tp_price 和 sl_price 填 null。

【输出格式要求】：
只输出一个合法 JSON 对象，不要包含其他文字：
{{
  "action": "short" 或 "long" 或 "close_short" 或 "close_long" 或 "hold",
  "symbol": "{symbol}",
  "confidence": 0-100的整数,
  "reasoning": "简短的中文理由（不超过30字）",
  "tp_price": 止盈价格或 null,
  "sl_price": 止损价格或 null
}}

现在请基于以上数据做出决策。"""


@router.get("", response_model=list[StrategyOut])
def list_strategies(account: str | None = None, db: Session = Depends(get_db)):
    query = db.query(Strategy)
    if account in ACCOUNTS:
        query = query.filter(Strategy.account == account)
    strategies = query.order_by(Strategy.id.desc()).all()
    return [_strategy_to_out(s) for s in strategies]


@router.get("/default-prompt")
def get_default_prompt():
    """Built-in prompt body a brand-new strategy starts with.

    Prompt templates no longer live in separate files: every strategy document
    under ``strategies/`` doubles as a template, and the editor's
    "从策略文档选择" copies one of them. This endpoint stays for the
    "载入默认提示词" button, which only restores the built-in starting text.
    """
    return {"prompt_template": DEFAULT_PROMPT_TEMPLATE, "source": "builtin"}


class ScanGainersRequest(BaseModel):
    top_n: int = Field(5, ge=1, le=50)
    min_change_pct: float = Field(3.0, ge=0)
    min_volume_usdt: float = Field(500000, ge=0)
    exclude_symbols: list[str] = []
    exchange: str = "okx"


@router.post("/scan-gainers")
def scan_gainers(req: ScanGainersRequest):
    """Test the gainers scan with the given parameters."""
    default_exclude = ["BTC-USDT-SWAP", "ETH-USDT-SWAP"]
    all_exclude = list(set(req.exclude_symbols + default_exclude))
    results = venues.fetch_top_gainers(
        top_n=req.top_n,
        min_volume_usdt=req.min_volume_usdt,
        exclude_symbols=all_exclude,
        exchange=req.exchange,
    )
    if results is None:
        raise HTTPException(502, f"扫描失败: 无法从 {req.exchange} 获取涨幅榜数据")
    return [r for r in results if r["change_pct"] >= req.min_change_pct]


@router.get("/{strategy_id}", response_model=StrategyOut)
def get_strategy(strategy_id: int, db: Session = Depends(get_db)):
    s = db.query(Strategy).filter(Strategy.id == strategy_id).first()
    if not s:
        raise HTTPException(404, "策略不存在")
    return _strategy_to_out(s)


def _doc_from_create(data: StrategyCreate) -> StrategyDoc:
    from app.strategy_docs import Ai

    slug = (data.slug or "").strip() or slugify(data.name)
    rel = f"{slug}.md"
    # Strategies created through the API start from the same built-in text the
    # editor shows for a blank strategy; callers that pass a prompt keep theirs.
    body = (data.prompt_template or "").strip() or DEFAULT_PROMPT_TEMPLATE
    return StrategyDoc(
        slug=slug,
        name=data.name,
        body=body,
        path=os.path.join(get_strategies_dir(), rel),
        rel_path=rel,
        enabled=data.enabled,
        description="",
        exchange=data.exchange or "okx",
        symbols=[s.upper().strip() for s in data.symbols if s.strip()],
        schedule=Schedule(interval_minutes=data.interval_minutes, timeframe=data.timeframe),
        engine_mode="ai" if data.use_ai else "rules",
        scan=Scan(
            enabled=data.scan_enabled,
            top_n=data.scan_top_n,
            min_change_pct=data.scan_min_change_pct,
            min_volume_usdt=data.scan_min_volume_usdt,
            exclude=[s.upper().strip() for s in data.scan_exclude_symbols if s.strip()],
        ),
        # Without these the document would carry empty AI settings, and the
        # reindex would then overwrite the row with the same empty values.
        ai=Ai(
            provider=data.ai_provider or "",
            model=data.ai_model or "",
            base_url=data.ai_base_url or "",
        ),
        risk=_risk_from(data),
    )


def _risk_from(data):
    from app.strategy_docs import Risk
    return Risk(
        position_usdt=data.position_usdt,
        leverage=data.leverage,
        min_confidence=data.min_confidence,
        max_open_positions=data.max_open_positions,
        cooldown_minutes=data.cooldown_minutes,
        daily_loss_limit_pct=data.daily_loss_limit_pct,
        min_rr_ratio=data.min_rr_ratio,
    )


@router.post("", response_model=StrategyOut)
def create_strategy(data: StrategyCreate, db: Session = Depends(get_db)):
    doc = _doc_from_create(data)
    if db.query(Strategy).filter(Strategy.slug == doc.slug).first():
        raise HTTPException(409, f"已存在同名策略文档: {doc.slug}.md")
    if os.path.exists(doc.path):
        # An unindexed file would otherwise be silently overwritten.
        raise HTTPException(409, f"strategies/{doc.rel_path} 已存在，请换一个名称")

    saved = _save_doc(doc)
    _doc_to_upsert(saved)

    db.expire_all()
    row = db.query(Strategy).filter(Strategy.slug == saved.slug).first()
    if row is None:
        raise HTTPException(500, "策略已写入文档但索引失败，请点击“重新扫描”")

    row.account = data.account if data.account in ACCOUNTS else "demo"
    row.enabled = data.enabled
    if data.ai_api_key:
        row.ai_api_key_enc = encrypt_value(data.ai_api_key)
    db.commit()
    db.refresh(row)

    if row.enabled:
        update_strategy_job(row.id)
    return _strategy_to_out(row)


@router.put("/{strategy_id}", response_model=StrategyOut)
def update_strategy(strategy_id: int, data: StrategyUpdate, db: Session = Depends(get_db)):
    s = db.query(Strategy).filter(Strategy.id == strategy_id).first()
    if not s:
        raise HTTPException(404, "策略不存在")

    doc = get_doc_for_strategy(s)
    if doc is None:
        doc = doc_from_row(s)
    if doc is None:
        raise HTTPException(400, "该策略没有可用的策略文档，请先重新扫描策略库")

    # Apply the partial update onto the document.
    if data.name is not None:
        doc.name = data.name
    if data.prompt_template is not None:
        doc.body = data.prompt_template
    if data.symbols is not None:
        doc.symbols = [x.upper().strip() for x in data.symbols if x.strip()]
    if data.exchange is not None:
        doc.exchange = (data.exchange or "okx").lower()
    if data.interval_minutes is not None:
        doc.schedule.interval_minutes = data.interval_minutes
    if data.timeframe is not None:
        doc.schedule.timeframe = data.timeframe
    if data.position_usdt is not None:
        doc.risk.position_usdt = data.position_usdt
    if data.leverage is not None:
        doc.risk.leverage = data.leverage
    if data.min_confidence is not None:
        doc.risk.min_confidence = data.min_confidence
    if data.max_open_positions is not None:
        doc.risk.max_open_positions = data.max_open_positions
    if data.cooldown_minutes is not None:
        doc.risk.cooldown_minutes = data.cooldown_minutes
    if data.daily_loss_limit_pct is not None:
        doc.risk.daily_loss_limit_pct = data.daily_loss_limit_pct
    if data.min_rr_ratio is not None:
        doc.risk.min_rr_ratio = data.min_rr_ratio
    if data.scan_enabled is not None:
        doc.scan.enabled = data.scan_enabled
    if data.scan_top_n is not None:
        doc.scan.top_n = data.scan_top_n
    if data.scan_min_change_pct is not None:
        doc.scan.min_change_pct = data.scan_min_change_pct
    if data.scan_min_volume_usdt is not None:
        doc.scan.min_volume_usdt = data.scan_min_volume_usdt
    if data.scan_exclude_symbols is not None:
        doc.scan.exclude = [x.upper().strip() for x in data.scan_exclude_symbols if x.strip()]
    if data.use_ai is not None:
        doc.engine_mode = "ai" if data.use_ai else "rules"
    if data.ai_provider is not None:
        doc.ai.provider = data.ai_provider
    if data.ai_model is not None:
        doc.ai.model = data.ai_model
    if data.ai_base_url is not None:
        doc.ai.base_url = data.ai_base_url
    if data.enabled is not None:
        doc.enabled = data.enabled

    saved = _save_doc(doc)

    # Mirror everything the file now says onto the index row.
    _write_index_row(s, saved)

    if data.enabled is not None:
        s.enabled = data.enabled
    if data.account is not None and data.account in ACCOUNTS:
        s.account = data.account
    if data.ai_api_key:
        s.ai_api_key_enc = encrypt_value(data.ai_api_key)

    db.commit()
    db.refresh(s)
    invalidate_cache(s.id)
    update_strategy_job(s.id)
    return _strategy_to_out(s)


@router.delete("/{strategy_id}")
def delete_strategy(strategy_id: int, db: Session = Depends(get_db)):
    """Delete a strategy. Its document is archived, not destroyed."""
    s = db.query(Strategy).filter(Strategy.id == strategy_id).first()
    if not s:
        raise HTTPException(404, "策略不存在")

    base_dir = get_strategies_dir()
    doc_path = s.doc_path or (f"{s.slug}.md" if s.slug else "")
    if doc_path:
        source = os.path.join(base_dir, doc_path)
        try:
            from app.strategy_docs import archive_doc
            archive_doc(source, base_dir)
            # Remove the file too: leaving it behind would make the next
            # sync_index resurrect the strategy that was just deleted.
            if os.path.isfile(source):
                os.remove(source)
        except OSError as e:
            logger.warning("Failed to archive/remove %s: %s", source, e)

    db.delete(s)
    db.commit()
    invalidate_cache()
    update_strategy_job(strategy_id)
    return {"message": "已删除，策略文档已归档"}


@router.post("/{strategy_id}/run")
def run_strategy_now(strategy_id: int, db: Session = Depends(get_db)):
    """Run a strategy immediately (blocking)."""
    s = db.query(Strategy).filter(Strategy.id == strategy_id).first()
    if not s:
        raise HTTPException(404, "策略不存在")

    from app.engine import run_strategy
    run_strategy(strategy_id)
    return {"message": f"策略 '{s.name}' 已执行完成"}


@router.post("/{strategy_id}/toggle")
def toggle_strategy(strategy_id: int, db: Session = Depends(get_db)):
    """Start or stop a strategy. The document records its enabled state."""
    s = db.query(Strategy).filter(Strategy.id == strategy_id).first()
    if not s:
        raise HTTPException(404, "策略不存在")

    new_state = not s.enabled

    if new_state and not s.account:
        s.account = "demo"

    if new_state:
        if not venues.credentials_configured(s.account or "live", s.exchange or "okx"):
            raise HTTPException(
                400,
                f"{venues.exchange_label(s.exchange or 'okx')} "
                f"{'模拟' if s.account == 'demo' else '实盘'}账户未配置 API 凭证，"
                f"请先到系统配置中填写",
            )

    s.enabled = new_state

    doc = get_doc_for_strategy(s)
    if doc is not None:
        doc.enabled = new_state
        try:
            saved = _save_doc(doc)
            s.doc_sha = saved.sha
        except (HTTPException, DocError) as e:
            logger.warning("Failed to persist enabled state to %s: %s", s.slug, e)

    db.commit()
    update_strategy_job(s.id)
    return {"enabled": s.enabled}
