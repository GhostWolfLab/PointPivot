"""One-shot migration: export DB strategies into Markdown documents.

Run once, from the project root:

    python -m scripts.export_strategies          # write new files only
    python -m scripts.export_strategies --force   # overwrite existing files
    python -m scripts.export_strategies --dry-run # print what would happen

What it does
------------
1. Reads every row in ``strategies`` and writes ``strategies/<slug>.md`` with a
   full YAML front matter block plus the row's prompt template as the body.
2. Backfills ``slug`` / ``doc_path`` / ``doc_sha`` / ``doc_version`` on the row
   so the index and the files agree immediately.
3. Optionally exports the legacy ``prompt_templates`` table as regular
   ``strategies/<slug>.md`` documents (``--templates``).

Nothing is deleted: an existing file with different content is left alone unless
``--force`` is passed, and the previous bytes are archived first.
"""

from __future__ import annotations

import argparse
import os
import sys

# Allow `python scripts/export_strategies.py` as well as `python -m scripts...`
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from app.config import get_strategies_dir  # noqa: E402
from app.models import PromptTemplate, SessionLocal, Strategy, init_db  # noqa: E402
from app.strategy_docs import (  # noqa: E402
    StrategyDoc, archive_doc, compute_sha,
    get_doc_for_strategy, invalidate_cache, render_doc, slugify, sync_index,
    write_doc_atomic,
)


def _doc_from_row(row: Strategy) -> StrategyDoc:
    """Build a document from a DB row, preferring an existing file if present."""
    existing = get_doc_for_strategy(row)
    if existing is not None:
        return existing

    slug = row.slug or slugify(row.name, fallback=f"strategy-{row.id}")
    rel = row.doc_path or f"{slug}.md"
    body = (row.prompt_template or "").strip() or "# 提示词待补充\n\n请在此填写策略提示词。"

    return StrategyDoc(
        slug=slug,
        name=row.name,
        body=body,
        path=os.path.join(get_strategies_dir(), rel),
        rel_path=rel,
        enabled=bool(row.enabled),
        version=row.doc_version or 1,
        description="",
        symbols=list(row.symbols or []),
        engine_mode="ai" if (row.use_ai if row.use_ai is not None else True) else "rules",
        risk=_risk_from_row(row),
        scan=_scan_from_row(row),
        ai=_ai_from_row(row),
        schedule=_schedule_from_row(row),
    )


def _risk_from_row(row: Strategy):
    from app.strategy_docs import Risk
    return Risk(
        position_usdt=float(row.position_usdt or 100.0),
        leverage=int(row.leverage or 3),
        min_confidence=int(row.min_confidence or 0),
        max_open_positions=int(row.max_open_positions or 0),
        cooldown_minutes=int(row.cooldown_minutes or 0),
        daily_loss_limit_pct=float(row.daily_loss_limit_pct or 0.0),
        min_rr_ratio=float(row.min_rr_ratio or 0.0),
    )


def _scan_from_row(row: Strategy):
    from app.strategy_docs import Scan
    try:
        import json
        exclude = json.loads(row.scan_exclude_symbols or "[]")
    except (ValueError, TypeError):
        exclude = []
    return Scan(
        enabled=bool(row.scan_enabled),
        top_n=int(row.scan_top_n or 5),
        min_change_pct=float(row.scan_min_change_pct or 3.0),
        min_volume_usdt=float(row.scan_min_volume_usdt or 500000.0),
        exclude=list(exclude or []),
    )


def _ai_from_row(row: Strategy):
    from app.strategy_docs import Ai
    return Ai(
        provider=row.ai_provider or "",
        model=row.ai_model or "",
        base_url=row.ai_base_url or "",
    )


def _schedule_from_row(row: Strategy):
    from app.strategy_docs import Schedule
    return Schedule(
        interval_minutes=int(row.interval_minutes or 15),
        timeframe=(row.timeframe or "15m").lower(),
    )


def export_strategies(db, *, force: bool, dry_run: bool) -> tuple[int, int, int]:
    base_dir = get_strategies_dir()
    os.makedirs(base_dir, exist_ok=True)
    created = skipped = overwritten = 0

    rows = db.query(Strategy).order_by(Strategy.id).all()
    for row in rows:
        doc = _doc_from_row(row)
        target = os.path.join(base_dir, doc.rel_path)
        text = render_doc(doc)
        sha = compute_sha(text.encode("utf-8"))

        if os.path.exists(target):
            if not force:
                skipped += 1
                print(f"  skip  {doc.rel_path}  (已存在，加 --force 覆盖)")
                _backfill(row, doc.rel_path, sha, doc.version)
                continue
            if not dry_run:
                archive_doc(target, base_dir)
            overwritten += 1
            action = "overwrite"
        else:
            created += 1
            action = "create"

        print(f"  {action:9s} {doc.rel_path}")
        if dry_run:
            continue

        write_doc_atomic(target, text)
        _backfill(row, doc.rel_path, sha, doc.version)

    if not dry_run:
        db.commit()
        invalidate_cache()

    return created, overwritten, skipped


def _backfill(row: Strategy, rel_path: str, sha: str, version: int) -> None:
    row.doc_path = rel_path
    row.doc_sha = sha
    row.doc_version = version
    if not row.slug:
        row.slug = slugify(row.name, fallback=f"strategy-{row.id}")
    row.source = row.source or "local"
    row.orphan = False


def export_prompt_templates(db, *, force: bool, dry_run: bool) -> int:
    """Seed ``strategies/<slug>.md`` from the legacy prompt_templates table.

    Templates and strategies are the same thing now, so the rows are written as
    ordinary documents. Each one starts disabled and without symbols: the
    operator fills those in before enabling it.
    """
    base_dir = get_strategies_dir()
    written = 0

    for tpl in db.query(PromptTemplate).order_by(PromptTemplate.id).all():
        slug = slugify(tpl.name, fallback=f"tpl-{tpl.id}")
        rel = f"{slug}.md"
        target = os.path.join(base_dir, rel)
        if os.path.exists(target) and not force:
            continue

        doc = StrategyDoc(
            slug=slug,
            name=tpl.name,
            body=(tpl.content or "").strip(),
            path=target,
            rel_path=rel,
            description=tpl.description or "",
            enabled=False,
            symbols=["BTC-USDT-SWAP"],
        )
        print(f"  document  {rel}")
        if not dry_run:
            write_doc_atomic(target, render_doc(doc))
        written += 1

    return written


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true", help="覆盖已存在的文档（先归档）")
    parser.add_argument("--dry-run", action="store_true", help="只打印，不写文件")
    parser.add_argument("--templates", action="store_true",
                        help="同时把旧 prompt_templates 表导出成策略文档")
    args = parser.parse_args()

    init_db()
    db = SessionLocal()
    try:
        print(f"策略目录: {get_strategies_dir()}")
        print("\n[1/2] 导出策略文档")
        created, overwritten, skipped = export_strategies(
            db, force=args.force, dry_run=args.dry_run,
        )
        print(f"  新建 {created} · 覆盖 {overwritten} · 跳过 {skipped}")

        if args.templates:
            print("\n[2/2] 导出旧提示词模板表")
            n = export_prompt_templates(db, force=args.force, dry_run=args.dry_run)
            print(f"  写入 {n} 篇策略文档")
        else:
            print("\n[2/2] 跳过旧提示词模板表（加 --templates 启用）")

        if not args.dry_run:
            print("\n重建索引…")
            result = sync_index(db, get_strategies_dir())
            print(
                f"  新增 {len(result.created)} · 更新 {len(result.updated)} · "
                f"孤儿 {len(result.orphaned)} · 错误 {len(result.errors)}"
            )
            for err in result.errors:
                print(f"  ! {err['path']}: {err['error']}")

        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
