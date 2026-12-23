"""Backtest API: start a run, poll its status and fetch its result."""

from __future__ import annotations

import json
import logging
from datetime import timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app import backtest as backtest_service
from app import venues
from app.models import BacktestRun, Strategy, get_db
from app.strategy_docs import get_doc_for_strategy

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/backtest", tags=["backtest"])


class BacktestRequest(BaseModel):
    strategy_id: int
    symbol: str
    start_date: str | None = None
    end_date: str | None = None
    mode: str = "auto"                     # auto / rules / ai
    initial_equity: float = Field(default=1000.0, gt=0, le=10_000_000)
    fee_rate_pct: float = Field(default=0.05, ge=0, le=5)
    slippage_pct: float = Field(default=0.02, ge=0, le=5)


def _iso(value) -> str:
    if not value:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def _parse_result(run: BacktestRun) -> dict | None:
    if not run.result_json:
        return None
    try:
        return json.loads(run.result_json)
    except (TypeError, ValueError):
        return None


def _run_meta(run: BacktestRun, strategy_name: str = "") -> dict:
    result = _parse_result(run)
    return {
        "id": run.id,
        "strategy_id": run.strategy_id,
        "strategy_name": strategy_name,
        "exchange": run.exchange or "okx",
        "symbol": run.symbol,
        "timeframe": run.timeframe,
        "mode": run.mode,
        "status": run.status,
        "start_ms": run.start_ms,
        "end_ms": run.end_ms,
        "initial_equity": run.initial_equity,
        "bars": run.bars,
        "error": run.error,
        "created_at": _iso(run.created_at),
        "finished_at": _iso(run.finished_at),
        "summary": (result or {}).get("summary"),
    }


@router.post("/run")
def create_run(data: BacktestRequest, db: Session = Depends(get_db)):
    strategy = db.query(Strategy).filter(Strategy.id == data.strategy_id).first()
    if not strategy:
        raise HTTPException(404, "策略不存在")

    try:
        doc = get_doc_for_strategy(strategy)
    except Exception as e:
        raise HTTPException(400, f"读取策略文档失败: {e}") from e
    if doc is None:
        raise HTTPException(400, "策略文档不可用（可能是文档已丢失的孤立记录）")

    exchange = (strategy.exchange or "okx").lower()
    symbol = venues.normalize_symbol(data.symbol, exchange)
    if not symbol:
        raise HTTPException(400, "请选择交易对")

    mode = (data.mode or "auto").lower()
    if mode not in ("auto", "rules", "ai"):
        raise HTTPException(400, f"未知回测模式: {data.mode}")

    timeframe = doc.timeframe or strategy.timeframe or "15m"
    try:
        start_ms, end_ms = backtest_service.parse_date_range(data.start_date, data.end_date)
        tf_ms = backtest_service.timeframe_to_ms(timeframe)
    except backtest_service.BacktestError as e:
        raise HTTPException(400, str(e)) from e

    bars = (end_ms - start_ms) // tf_ms
    if bars <= 0:
        raise HTTPException(400, "所选时间范围内的K线数量不足")
    if bars > backtest_service.MAX_RANGE_BARS:
        raise HTTPException(
            400,
            f"时间范围过长（约 {bars} 根K线，最多 {backtest_service.MAX_RANGE_BARS} 根），"
            "请缩短日期范围",
        )

    run = BacktestRun(
        strategy_id=strategy.id,
        exchange=exchange,
        symbol=symbol,
        timeframe=timeframe,
        mode=mode,
        status="pending",
        start_ms=start_ms,
        end_ms=end_ms,
        initial_equity=data.initial_equity,
        fee_rate=data.fee_rate_pct / 100.0,
        slippage_pct=data.slippage_pct,
    )
    db.add(run)
    db.commit()
    db.refresh(run)

    backtest_service.start_backtest(run.id)
    return {
        "id": run.id,
        "status": run.status,
        "message": "回测已开始",
        "strategy_name": strategy.name,
        "exchange": exchange,
        "symbol": symbol,
        "timeframe": timeframe,
    }


@router.get("/runs")
def list_runs(
    strategy_id: int | None = None,
    limit: int = 20,
    db: Session = Depends(get_db),
):
    limit = max(1, min(int(limit or 20), 100))
    q = db.query(BacktestRun)
    if strategy_id:
        q = q.filter(BacktestRun.strategy_id == strategy_id)
    runs = q.order_by(BacktestRun.id.desc()).limit(limit).all()
    names = {s.id: s.name for s in db.query(Strategy).all()}
    return [_run_meta(r, names.get(r.strategy_id, f"#{r.strategy_id}")) for r in runs]


@router.get("/runs/{run_id}")
def get_run(run_id: int, db: Session = Depends(get_db)):
    run = db.query(BacktestRun).filter(BacktestRun.id == run_id).first()
    if not run:
        raise HTTPException(404, "回测记录不存在")
    strategy = db.query(Strategy).filter(Strategy.id == run.strategy_id).first()
    payload = _run_meta(run, strategy.name if strategy else f"#{run.strategy_id}")
    payload["result"] = _parse_result(run)
    return payload


@router.delete("/runs/{run_id}")
def delete_run(run_id: int, db: Session = Depends(get_db)):
    run = db.query(BacktestRun).filter(BacktestRun.id == run_id).first()
    if not run:
        raise HTTPException(404, "回测记录不存在")
    if run.status in ("pending", "running"):
        raise HTTPException(400, "回测进行中，暂不能删除")
    db.delete(run)
    db.commit()
    return {"message": "已删除"}
