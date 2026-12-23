"""Strategy document API: browse, edit, validate, rescan and pull from GitHub."""

import logging
import os

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.config import get_strategies_dir
from app.engine import reload_all_jobs
from app.github_sync import GithubError, apply_selected, check_remote
from app.models import Strategy, get_db
from app.schemas import (
    DocAi, DocEngine, DocRisk, DocRules, DocScan, DocSchedule, DocValidateRequest,
    DocValidateResult, GithubApplyRequest, GithubApplyResult, GithubCheckResult,
    GithubFileState, StrategyDocOut, StrategyDocSave,
)
from app.strategy_docs import (
    DocError, DocParseError, DocValidationError, Scan, Schedule, StrategyDoc, invalidate_cache,
    load_doc, render_doc, scan_dir, slugify, sync_index, write_doc_atomic,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/strategy-docs", tags=["strategy-docs"])


def _doc_to_out(doc: StrategyDoc, row: Strategy | None = None) -> StrategyDocOut:
    return StrategyDocOut(
        slug=doc.slug,
        name=doc.name,
        enabled=doc.enabled,
        description=doc.description,
        version=doc.version,
        api_version=doc.api_version,
        symbols=list(doc.symbols),
        schedule=DocSchedule(
            interval_minutes=doc.schedule.interval_minutes,
            timeframe=doc.schedule.timeframe,
        ),
        engine=DocEngine(
            mode=doc.engine_mode,
            rules=DocRules(
                bb_high=doc.rules.bb_high,
                bb_low=doc.rules.bb_low,
                rsi_high=doc.rules.rsi_high,
                rsi_low=doc.rules.rsi_low,
                close_bb_pos_long=doc.rules.close_bb_pos_long,
                close_bb_pos_short=doc.rules.close_bb_pos_short,
            ),
        ),
        scan=DocScan(
            enabled=doc.scan.enabled,
            top_n=doc.scan.top_n,
            min_change_pct=doc.scan.min_change_pct,
            min_volume_usdt=doc.scan.min_volume_usdt,
            exclude=list(doc.scan.exclude),
        ),
        ai=DocAi(provider=doc.ai.provider, model=doc.ai.model, base_url=doc.ai.base_url),
        risk=DocRisk(
            position_usdt=doc.risk.position_usdt,
            leverage=doc.risk.leverage,
            min_confidence=doc.risk.min_confidence,
            max_open_positions=doc.risk.max_open_positions,
            cooldown_minutes=doc.risk.cooldown_minutes,
            daily_loss_limit_pct=doc.risk.daily_loss_limit_pct,
            min_rr_ratio=doc.risk.min_rr_ratio,
        ),
        body=doc.body,
        rel_path=doc.rel_path,
        sha=doc.sha,
        source=(row.source if row else "local") or "local",
        orphan=bool(row.orphan) if row else False,
        id=row.id if row else None,
        account=(row.account if row else None) or "demo",
    )


def _find_row(db: Session, slug: str) -> Strategy | None:
    return db.query(Strategy).filter(Strategy.slug == slug).first()


def _safe_target(rel_path: str) -> str:
    base_dir = get_strategies_dir()
    rel = (rel_path or "").replace("\\", "/").strip()
    if rel.startswith("/") or ".." in rel.split("/"):
        raise HTTPException(400, f"非法文档路径: {rel_path}")
    return os.path.join(base_dir, rel)


@router.get("", response_model=list[StrategyDocOut])
def list_docs(db: Session = Depends(get_db)):
    """List documents in the library (files on disk only).

    Library docs do not need a Strategy row. Orphaned Strategy rows (their
    markdown file disappeared) belong to the strategy list, not the library,
    and are intentionally not shown here as "文件丢失" cards.
    """
    base_dir = get_strategies_dir()
    report = scan_dir(base_dir)
    rows = {s.slug: s for s in db.query(Strategy).filter(Strategy.slug.isnot(None)).all()}

    out = [_doc_to_out(doc, rows.get(doc.slug)) for doc in report.docs]

    out.sort(key=lambda d: (not d.enabled, d.name))
    return out


@router.get("/errors")
def list_doc_errors():
    """Documents that failed validation, so the UI can surface them."""
    report = scan_dir(get_strategies_dir())
    return {"errors": report.errors, "duplicates": report.duplicate_slugs}


@router.post("/rescan")
def rescan(db: Session = Depends(get_db)):
    """Re-read the directory and reconcile the index."""
    result = sync_index(db, get_strategies_dir())
    reload_all_jobs()
    return {
        "ok": not result.errors,
        "created": result.created,
        "updated": result.updated,
        "orphaned": result.orphaned,
        "errors": result.errors,
    }


@router.post("/validate", response_model=DocValidateResult)
def validate_document(req: DocValidateRequest):
    """Validate raw editor text without writing anything."""
    from app.strategy_docs import parse_doc_text
    try:
        doc = parse_doc_text(req.text)
    except DocParseError as e:
        return DocValidateResult(ok=False, errors=[str(e)])
    except DocValidationError as e:
        return DocValidateResult(ok=False, errors=e.errors)
    except DocError as e:
        return DocValidateResult(ok=False, errors=[str(e)])
    return DocValidateResult(ok=True, slug=doc.slug, name=doc.name)


@router.get("/{slug}", response_model=StrategyDocOut)
def get_doc(slug: str, db: Session = Depends(get_db)):
    base_dir = get_strategies_dir()
    row = _find_row(db, slug)

    path = None
    if row is not None and row.doc_path:
        candidate = os.path.join(base_dir, row.doc_path)
        if os.path.isfile(candidate):
            path = candidate
    if path is None:
        candidate = os.path.join(base_dir, f"{slug}.md")
        if os.path.isfile(candidate):
            path = candidate
    if path is None:
        raise HTTPException(404, f"未找到策略文档: {slug}")

    try:
        doc = load_doc(path, base_dir)
    except DocError as e:
        raise HTTPException(422, f"策略文档校验失败: {e}") from e
    return _doc_to_out(doc, row)


@router.get("/{slug}/raw")
def get_doc_raw(slug: str, db: Session = Depends(get_db)):
    """Exact file bytes, so the UI can show what is really on disk."""
    row = _find_row(db, slug)
    rel = (row.doc_path if row and row.doc_path else f"{slug}.md")
    target = _safe_target(rel)
    if not os.path.isfile(target):
        raise HTTPException(404, f"未找到策略文档: {rel}")
    try:
        with open(target, "r", encoding="utf-8") as f:
            text = f.read()
    except OSError as e:
        raise HTTPException(500, f"读取失败: {e}") from e
    return {"slug": slug, "rel_path": rel, "text": text}


@router.post("", response_model=StrategyDocOut)
def create_doc(data: StrategyDocSave, db: Session = Depends(get_db)):
    """Create a new strategy document from the editor form."""
    slug = slugify(data.name)
    base_dir = get_strategies_dir()
    rel = f"{slug}.md"

    if os.path.exists(os.path.join(base_dir, rel)):
        raise HTTPException(409, f"文档已存在: {rel}")
    if _find_row(db, slug) is not None:
        raise HTTPException(409, f"策略索引中已存在: {slug}")

    doc = _build_doc_from_payload(slug, rel, data)

    text = render_doc(doc)
    from app.strategy_docs import parse_doc_text
    try:
        validated = parse_doc_text(text, path=os.path.join(base_dir, rel), rel_path=rel)
    except DocValidationError as e:
        raise HTTPException(400, {"message": "文档校验失败", "errors": e.errors}) from e
    except DocError as e:
        raise HTTPException(400, f"文档校验失败: {e}") from e

    try:
        write_doc_atomic(os.path.join(base_dir, rel), text)
    except OSError as e:
        raise HTTPException(500, f"写入失败: {e}") from e

    sync_index(db, base_dir)
    row = _find_row(db, slug)
    if row is not None:
        # `sync_index` never touches `enabled` (a pulled doc must not start
        # trading on its own), but an explicit editor save is a human action,
        # so the checkbox has to take effect.
        row.enabled = data.enabled
        db.commit()
    invalidate_cache()
    reload_all_jobs()

    return _doc_to_out(validated, row)


@router.put("/{slug}", response_model=StrategyDocOut)
def update_doc(slug: str, data: StrategyDocSave, db: Session = Depends(get_db)):
    base_dir = get_strategies_dir()
    row = _find_row(db, slug)

    rel = (row.doc_path if row and row.doc_path else f"{slug}.md")
    target = _safe_target(rel)
    if not os.path.isfile(target):
        raise HTTPException(404, f"未找到策略文档: {rel}")

    version = data.version
    if version is None:
        version = (row.doc_version if row else 1)
    doc = _build_doc_from_payload(slug, rel, data)
    doc.version = version
    doc.enabled = data.enabled

    text = render_doc(doc)
    from app.strategy_docs import parse_doc_text
    try:
        validated = parse_doc_text(text, path=target, rel_path=rel)
    except DocValidationError as e:
        raise HTTPException(400, {"message": "文档校验失败", "errors": e.errors}) from e
    except DocError as e:
        raise HTTPException(400, f"文档校验失败: {e}") from e

    try:
        write_doc_atomic(target, text)
    except OSError as e:
        raise HTTPException(500, f"写入失败: {e}") from e

    sync_index(db, base_dir)
    row = _find_row(db, slug)
    if row is not None:
        # See create_doc: mirror the operator's explicit enable/disable.
        row.enabled = data.enabled
        db.commit()
    invalidate_cache(row.id if row else None)
    reload_all_jobs()

    return _doc_to_out(validated, row)


def _build_doc_from_payload(slug: str, rel: str, data: StrategyDocSave) -> StrategyDoc:
    from app.strategy_docs import Ai, Risk, Rules

    return StrategyDoc(
        slug=slug,
        name=data.name.strip(),
        body=data.body,
        path=os.path.join(get_strategies_dir(), rel),
        rel_path=rel,
        enabled=data.enabled,
        description=data.description,
        symbols=[s.upper().strip() for s in data.symbols if s.strip()],
        schedule=Schedule(
            interval_minutes=data.schedule.interval_minutes,
            timeframe=data.schedule.timeframe,
        ),
        engine_mode="rules" if data.engine.mode == "rules" else "ai",
        rules=Rules(
            bb_high=data.engine.rules.bb_high,
            bb_low=data.engine.rules.bb_low,
            rsi_high=data.engine.rules.rsi_high,
            rsi_low=data.engine.rules.rsi_low,
            close_bb_pos_long=data.engine.rules.close_bb_pos_long,
            close_bb_pos_short=data.engine.rules.close_bb_pos_short,
        ),
        scan=Scan(
            enabled=data.scan.enabled,
            top_n=data.scan.top_n,
            min_change_pct=data.scan.min_change_pct,
            min_volume_usdt=data.scan.min_volume_usdt,
            exclude=list(data.scan.exclude),
        ),
        ai=Ai(provider=data.ai.provider, model=data.ai.model, base_url=data.ai.base_url),
        risk=Risk(
            position_usdt=data.risk.position_usdt,
            leverage=data.risk.leverage,
            min_confidence=data.risk.min_confidence,
            max_open_positions=data.risk.max_open_positions,
            cooldown_minutes=data.risk.cooldown_minutes,
            daily_loss_limit_pct=data.risk.daily_loss_limit_pct,
            min_rr_ratio=data.risk.min_rr_ratio,
        ),
    )


@router.delete("/{slug}")
def delete_doc(slug: str, db: Session = Depends(get_db)):
    """Archive a library document and remove any trading strategy bound to it.

    Deleting from 策略文档库 is the single cleanup action: no orphan row is
    left behind in 模拟盘策略 / 策略管理 for the user to delete separately.
    """
    base_dir = get_strategies_dir()
    row = _find_row(db, slug)
    rel = (row.doc_path if row and row.doc_path else f"{slug}.md")
    target = _safe_target(rel)

    if not os.path.isfile(target):
        raise HTTPException(404, f"未找到策略文档: {rel}")

    from app.strategy_docs import archive_doc
    try:
        archived = archive_doc(target, base_dir)
        os.remove(target)
    except OSError as e:
        raise HTTPException(500, f"删除失败: {e}") from e

    # Remove any strategy rows that were bound to this document (including
    # legacy orphan duplications) so nothing remains in the strategy lists.
    bound = db.query(Strategy).filter(
        (Strategy.slug == slug) | (Strategy.doc_path == rel)
    ).all()
    bound_ids = [bound_row.id for bound_row in bound]
    for bound_row in bound:
        db.delete(bound_row)
    if bound_ids:
        db.commit()
        from app.engine import update_strategy_job
        for strategy_id in bound_ids:
            update_strategy_job(strategy_id)
    invalidate_cache()
    return {"message": "已删除并归档", "archived": archived or ""}


# ─────────────────────────── GitHub sync ───────────────────────────

@router.post("/github/check", response_model=GithubCheckResult)
def github_check():
    """Compare the configured repository with the local strategy folder."""
    try:
        result = check_remote()
    except GithubError as e:
        return GithubCheckResult(ok=False, error=str(e))
    except Exception as e:  # network surprises must not 500 the page
        logger.error("GitHub check failed: %s", e, exc_info=True)
        return GithubCheckResult(ok=False, error=f"检查失败: {e}")

    return GithubCheckResult(
        ok=result["ok"],
        repo=result["repo"],
        ref=result["ref"],
        path=result["path"],
        files=[GithubFileState(**f) for f in result["files"]],
        error=result.get("error", ""),
    )


@router.post("/github/apply", response_model=GithubApplyResult)
def github_apply(req: GithubApplyRequest):
    """Download the documents the operator confirmed."""
    try:
        result = apply_selected(req.paths, req.ref)
    except GithubError as e:
        return GithubApplyResult(ok=False, error=str(e))
    except Exception as e:
        logger.error("GitHub apply failed: %s", e, exc_info=True)
        return GithubApplyResult(ok=False, error=f"同步失败: {e}")

    reload_all_jobs()
    return GithubApplyResult(
        ok=result["ok"],
        applied=result["applied"],
        skipped=result["skipped"],
        errors=result["errors"],
        error=result.get("error", ""),
    )
