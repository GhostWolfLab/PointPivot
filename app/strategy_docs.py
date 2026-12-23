"""Strategy documents: Markdown + YAML front matter as the source of truth.

Each strategy is a single ``strategies/<slug>.md`` file. The YAML front matter
holds every tunable parameter; the Markdown body is the AI prompt template.
The ``strategies`` database table is demoted to an index of these files so that
``strategy_logs`` / ``trades`` / ``positions`` keep their foreign keys.

Design rules
------------
* A document is never partially applied: if validation fails the whole file is
  rejected and the previous index row keeps running on its old parameters.
* Files starting with ``_`` are reserved (``_archive/``) and never appear as
  runnable strategies.
* Nothing here writes to the database on import; ``sync_index`` is explicit.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import yaml

from app.config import SUPPORTED_EXCHANGES

logger = logging.getLogger(__name__)

ARCHIVE_DIR = "_archive"

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,98}$")

VALID_TIMEFRAMES = {
    "1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "12h", "1d",
}


class DocError(Exception):
    """Base error for strategy document handling."""


class DocParseError(DocError):
    """Front matter could not be parsed."""


class DocValidationError(DocError):
    """Front matter parsed but the values are not usable."""

    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("; ".join(errors))


# ─────────────────────────── data classes ───────────────────────────

@dataclass
class Schedule:
    interval_minutes: int = 15
    timeframe: str = "15m"


@dataclass
class Scan:
    enabled: bool = False
    top_n: int = 5
    min_change_pct: float = 3.0
    min_volume_usdt: float = 500000.0
    exclude: list[str] = field(default_factory=list)


@dataclass
class Ai:
    provider: str = ""
    model: str = ""
    base_url: str = ""


@dataclass
class Risk:
    position_usdt: float = 100.0
    leverage: int = 3
    min_confidence: int = 0
    max_open_positions: int = 0
    cooldown_minutes: int = 0
    daily_loss_limit_pct: float = 0.0
    min_rr_ratio: float = 0.0


@dataclass
class Rules:
    bb_high: float = 80.0
    bb_low: float = 20.0
    rsi_high: float = 60.0
    rsi_low: float = 40.0
    close_bb_pos_long: float = 65.0
    close_bb_pos_short: float = 35.0


@dataclass
class StrategyDoc:
    slug: str
    name: str
    body: str
    path: str                                   # absolute path on disk
    rel_path: str = ""                          # relative to strategies/
    api_version: int = 1
    enabled: bool = False
    version: int = 1
    description: str = ""
    symbols: list[str] = field(default_factory=list)
    schedule: Schedule = field(default_factory=Schedule)
    engine_mode: str = "ai"                     # ai | rules
    exchange: str = "okx"                       # okx | binance | bybit
    rules: Rules = field(default_factory=Rules)
    scan: Scan = field(default_factory=Scan)
    ai: Ai = field(default_factory=Ai)
    risk: Risk = field(default_factory=Risk)
    sha: str = ""                               # sha256 of the raw file bytes
    mtime: float = 0.0

    # ── convenience accessors used by the engine ──
    @property
    def use_ai(self) -> bool:
        return self.engine_mode != "rules"

    @property
    def interval_minutes(self) -> int:
        return self.schedule.interval_minutes

    @property
    def timeframe(self) -> str:
        return self.schedule.timeframe

    def is_stale(self) -> bool:
        """True when the file changed since it was parsed."""
        try:
            return os.path.getmtime(self.path) != self.mtime
        except OSError:
            return True


# ─────────────────────────── parsing ───────────────────────────

def compute_sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def slugify(name: str, fallback: str = "") -> str:
    """Best-effort ASCII slug. Non-latin names fall back to a hash suffix."""
    raw = (name or "").strip().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", raw).strip("-")
    if slug and len(slug) <= 90:
        return slug
    digest = hashlib.sha1((name or fallback or "strategy").encode("utf-8")).hexdigest()[:8]
    base = (slug or "strategy")[:80]
    return f"{base}-{digest}" if base else f"strategy-{digest}"


def split_front_matter(text: str) -> tuple[dict, str]:
    """Split a ``---`` delimited YAML front matter block from the body."""
    if not text.startswith("\ufeff"):
        pass
    else:
        text = text.lstrip("\ufeff")

    stripped = text.lstrip()
    if not stripped.startswith("---"):
        raise DocParseError("文档缺少 YAML front matter（文件必须以 --- 开头）")

    lines = stripped.splitlines()
    end_index = None
    for i in range(1, len(lines)):
        if lines[i].strip() in ("---", "..."):
            end_index = i
            break

    if end_index is None:
        raise DocParseError("front matter 未闭合（缺少结尾的 ---）")

    header = "\n".join(lines[1:end_index])
    body = "\n".join(lines[end_index + 1:]).strip()

    try:
        meta = yaml.safe_load(header) or {}
    except yaml.YAMLError as e:
        raise DocParseError(f"YAML 解析失败: {e}") from e

    if not isinstance(meta, dict):
        raise DocParseError("front matter 必须是一个 YAML 映射（key: value）")

    return meta, body


def _as_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    return str(value).strip()


def _as_int(value: Any, default: int) -> int:
    try:
        if value is None:
            return default
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on", "是")
    return bool(value)


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [v.strip() for v in value.replace(",", " ").split() if v.strip()]
    if isinstance(value, (list, tuple, set)):
        return [str(v).strip() for v in value if str(v).strip()]
    return []


def _contains_api_key(meta: dict) -> bool:
    """True when the front matter carries an api key, at any nesting depth.

    Documents never hold secrets - keys stay in the encrypted DB columns - so
    this is a hard validation error rather than a warning.
    """
    key_re = re.compile(r"api[_-]?key", re.I)
    stack: list[Any] = [meta]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for k, v in node.items():
                if key_re.search(str(k)):
                    return True
                stack.append(v)
        elif isinstance(node, (list, tuple)):
            stack.extend(node)
    return False


def build_doc(meta: dict, body: str, path: str, rel_path: str = "") -> StrategyDoc:
    """Validate front matter and build a StrategyDoc. Raises DocValidationError."""
    errors: list[str] = []

    name = _as_str(meta.get("name"))
    slug = _as_str(meta.get("slug"))

    if not name:
        errors.append("缺少 name")
    if not slug:
        errors.append("缺少 slug")
    elif not SLUG_RE.match(slug):
        errors.append(f"slug 非法（只允许小写字母/数字/连字符）: {slug}")
    if not (body or "").strip():
        errors.append("正文（提示词）为空")
    if _contains_api_key(meta):
        errors.append("禁止在文档中存放 api_key，请使用系统配置中的默认 Key")

    raw_symbols = _as_list(meta.get("symbols"))
    symbols = []
    for s in raw_symbols:
        norm = s.upper().strip()
        if norm:
            symbols.append(norm)

    sched_raw = meta.get("schedule") or {}
    if not isinstance(sched_raw, dict):
        errors.append("schedule 必须是映射")
        sched_raw = {}
    interval = _as_int(sched_raw.get("interval_minutes", meta.get("interval_minutes")), 15)
    timeframe = _as_str(sched_raw.get("timeframe", meta.get("timeframe")), "15m") or "15m"
    # ccxt expects lowercase units ("4h"), but humans write "4H"; accept both and
    # store the canonical lowercase form so the file and DB never disagree.
    timeframe = timeframe.strip().lower()
    if interval < 1 or interval > 1440:
        errors.append(f"schedule.interval_minutes 必须在 1-1440 之间（当前 {interval}）")
    if timeframe not in VALID_TIMEFRAMES:
        errors.append(f"schedule.timeframe 不支持: {timeframe}")

    exchange = _as_str(meta.get("exchange"), "okx").lower() or "okx"
    if exchange not in SUPPORTED_EXCHANGES:
        errors.append(
            f"exchange 不支持: {exchange}（可用: {', '.join(SUPPORTED_EXCHANGES)}）"
        )

    scan_raw = meta.get("scan") or {}
    if not isinstance(scan_raw, dict):
        errors.append("scan 必须是映射")
        scan_raw = {}
    scan_enabled = _as_bool(scan_raw.get("enabled"), False)
    scan_top_n = _as_int(scan_raw.get("top_n"), 5)
    scan_min_change = _as_float(scan_raw.get("min_change_pct"), 3.0)
    scan_min_volume = _as_float(scan_raw.get("min_volume_usdt"), 500000.0)
    if not (1 <= scan_top_n <= 50):
        errors.append(f"scan.top_n 必须在 1-50 之间（当前 {scan_top_n}）")
    if scan_min_change < 0:
        errors.append("scan.min_change_pct 不能为负")

    if scan_enabled and not symbols:
        pass  # scanning mode does not need fixed symbols
    elif not symbols:
        errors.append("symbols 不能为空（除非启用 scan.enabled）")

    engine_raw = meta.get("engine") or {}
    if isinstance(engine_raw, str):
        engine_mode = engine_raw.strip().lower()
        rules_raw: dict = {}
    elif isinstance(engine_raw, dict):
        engine_mode = _as_str(engine_raw.get("mode"), "ai").lower() or "ai"
        rules_raw = engine_raw.get("rules") or {}
        if not isinstance(rules_raw, dict):
            errors.append("engine.rules 必须是映射")
            rules_raw = {}
    else:
        engine_mode = "ai"
        rules_raw = {}

    if engine_mode not in ("ai", "rules"):
        errors.append(f"engine.mode 只能是 ai 或 rules（当前 {engine_mode}）")

    ai_raw = meta.get("ai") or {}
    if not isinstance(ai_raw, dict):
        ai_raw = {}

    risk_raw = meta.get("risk") or {}
    if not isinstance(risk_raw, dict):
        errors.append("risk 必须是映射")
        risk_raw = {}

    position_usdt = _as_float(risk_raw.get("position_usdt"), 100.0)
    leverage = _as_int(risk_raw.get("leverage"), 3)
    if position_usdt < 1:
        errors.append(f"risk.position_usdt 必须 ≥ 1（当前 {position_usdt}）")
    if not (1 <= leverage <= 125):
        errors.append(f"risk.leverage 必须在 1-125 之间（当前 {leverage}）")

    min_confidence = _as_int(risk_raw.get("min_confidence"), 0)
    if not (0 <= min_confidence <= 100):
        errors.append(f"risk.min_confidence 必须在 0-100 之间（当前 {min_confidence}）")

    max_open = _as_int(risk_raw.get("max_open_positions"), 0)
    cooldown = _as_int(risk_raw.get("cooldown_minutes"), 0)
    daily_loss = _as_float(risk_raw.get("daily_loss_limit_pct"), 0.0)
    min_rr = _as_float(risk_raw.get("min_rr_ratio"), 0.0)
    if max_open < 0:
        errors.append("risk.max_open_positions 不能为负")
    if cooldown < 0:
        errors.append("risk.cooldown_minutes 不能为负")
    if daily_loss < 0 or daily_loss > 100:
        errors.append("risk.daily_loss_limit_pct 必须在 0-100 之间")
    if min_rr < 0:
        errors.append("risk.min_rr_ratio 不能为负")

    if errors:
        raise DocValidationError(errors)

    sha = ""
    mtime = 0.0
    try:
        with open(path, "rb") as f:
            sha = compute_sha(f.read())
        mtime = os.path.getmtime(path)
    except OSError:
        pass

    return StrategyDoc(
        slug=slug,
        name=name,
        body=body.strip(),
        path=path,
        rel_path=rel_path,
        api_version=_as_int(meta.get("apiVersion", meta.get("api_version")), 1),
        enabled=_as_bool(meta.get("enabled"), False),
        version=_as_int(meta.get("version"), 1),
        description=_as_str(meta.get("description")),
        symbols=symbols,
        schedule=Schedule(interval_minutes=interval, timeframe=timeframe),
        engine_mode=engine_mode,
        exchange=exchange,
        rules=Rules(
            bb_high=_as_float(rules_raw.get("bb_high"), 80.0),
            bb_low=_as_float(rules_raw.get("bb_low"), 20.0),
            rsi_high=_as_float(rules_raw.get("rsi_high"), 60.0),
            rsi_low=_as_float(rules_raw.get("rsi_low"), 40.0),
            close_bb_pos_long=_as_float(rules_raw.get("close_bb_pos_long"), 65.0),
            close_bb_pos_short=_as_float(rules_raw.get("close_bb_pos_short"), 35.0),
        ),
        scan=Scan(
            enabled=scan_enabled,
            top_n=scan_top_n,
            min_change_pct=scan_min_change,
            min_volume_usdt=scan_min_volume,
            exclude=_as_list(scan_raw.get("exclude")),
        ),
        ai=Ai(
            provider=_as_str(ai_raw.get("provider")),
            model=_as_str(ai_raw.get("model")),
            base_url=_as_str(ai_raw.get("base_url")),
        ),
        risk=Risk(
            position_usdt=position_usdt,
            leverage=leverage,
            min_confidence=min_confidence,
            max_open_positions=max_open,
            cooldown_minutes=cooldown,
            daily_loss_limit_pct=daily_loss,
            min_rr_ratio=min_rr,
        ),
        sha=sha,
        mtime=mtime,
    )


def parse_doc_text(text: str, path: str = "", rel_path: str = "") -> StrategyDoc:
    meta, body = split_front_matter(text)
    return build_doc(meta, body, path, rel_path)


def load_doc(path: str, base_dir: str | None = None) -> StrategyDoc:
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
    except OSError as e:
        raise DocError(f"无法读取 {path}: {e}") from e

    rel = ""
    if base_dir:
        try:
            rel = os.path.relpath(path, base_dir).replace(os.sep, "/")
        except ValueError:
            rel = os.path.basename(path)
    else:
        rel = os.path.basename(path)

    return parse_doc_text(text, path=path, rel_path=rel)


# ─────────────────────────── serialisation ───────────────────────────

def render_doc(doc: StrategyDoc) -> str:
    """Render a StrategyDoc back to Markdown with YAML front matter."""
    meta: dict[str, Any] = {
        "apiVersion": doc.api_version,
        "slug": doc.slug,
        "name": doc.name,
        "version": doc.version,
        "enabled": doc.enabled,
        "exchange": doc.exchange or "okx",
    }
    if doc.description:
        meta["description"] = doc.description
    meta["symbols"] = list(doc.symbols)
    meta["schedule"] = {
        "interval_minutes": doc.schedule.interval_minutes,
        # Canonical lowercase: the UI may send "4H" but files must not differ.
        "timeframe": (doc.schedule.timeframe or "15m").strip().lower(),
    }
    meta["engine"] = {"mode": doc.engine_mode}
    if doc.engine_mode == "rules":
        meta["engine"]["rules"] = {
            "bb_high": doc.rules.bb_high,
            "bb_low": doc.rules.bb_low,
            "rsi_high": doc.rules.rsi_high,
            "rsi_low": doc.rules.rsi_low,
            "close_bb_pos_long": doc.rules.close_bb_pos_long,
            "close_bb_pos_short": doc.rules.close_bb_pos_short,
        }
    meta["scan"] = {
        "enabled": doc.scan.enabled,
        "top_n": doc.scan.top_n,
        "min_change_pct": doc.scan.min_change_pct,
        "min_volume_usdt": doc.scan.min_volume_usdt,
        "exclude": list(doc.scan.exclude),
    }
    meta["ai"] = {
        "provider": doc.ai.provider,
        "model": doc.ai.model,
        "base_url": doc.ai.base_url,
    }
    meta["risk"] = {
        "position_usdt": doc.risk.position_usdt,
        "leverage": doc.risk.leverage,
        "min_confidence": doc.risk.min_confidence,
        "max_open_positions": doc.risk.max_open_positions,
        "cooldown_minutes": doc.risk.cooldown_minutes,
        "daily_loss_limit_pct": doc.risk.daily_loss_limit_pct,
        "min_rr_ratio": doc.risk.min_rr_ratio,
    }

    header = yaml.safe_dump(
        meta,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
        width=1000,
    )
    return f"---\n{header}---\n\n{doc.body.strip()}\n"


def write_doc_atomic(path: str, text: str) -> None:
    """Write via a temp file + os.replace so a crash cannot truncate a doc."""
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    tmp = f"{path}.tmp-{os.getpid()}"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def archive_doc(path: str, base_dir: str) -> str | None:
    """Copy the current file into ``_archive/<slug>/<timestamp>.md``."""
    if not os.path.exists(path):
        return None
    slug, _ = os.path.splitext(os.path.basename(path))
    target_dir = os.path.join(base_dir, ARCHIVE_DIR, slug)
    os.makedirs(target_dir, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = os.path.join(target_dir, f"{stamp}.md")
    shutil.copy2(path, target)
    return target


# ─────────────────────────── directory scanning ───────────────────────────

def _iter_doc_paths(base_dir: str):
    """Yield ``.md`` files, skipping ``_``-prefixed files/directories."""
    if not os.path.isdir(base_dir):
        return
    for root, dirs, files in os.walk(base_dir):
        dirs[:] = sorted(d for d in dirs if not d.startswith("_") and not d.startswith("."))
        for name in sorted(files):
            if not name.lower().endswith(".md"):
                continue
            if name.startswith("_") or name.startswith("."):
                continue
            yield os.path.join(root, name)


@dataclass
class ScanReport:
    docs: list[StrategyDoc] = field(default_factory=list)
    errors: list[dict] = field(default_factory=list)
    duplicate_slugs: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def scan_dir(base_dir: str) -> ScanReport:
    """Load every strategy document. Invalid files are reported, not raised."""
    report = ScanReport()
    seen: dict[str, str] = {}

    for path in _iter_doc_paths(base_dir):
        try:
            doc = load_doc(path, base_dir)
        except DocParseError as e:
            report.errors.append({"path": path, "error": str(e)})
            logger.warning("Strategy doc parse error in %s: %s", path, e)
            continue
        except DocValidationError as e:
            report.errors.append({"path": path, "error": "; ".join(e.errors)})
            logger.warning("Strategy doc invalid %s: %s", path, e.errors)
            continue
        except DocError as e:
            report.errors.append({"path": path, "error": str(e)})
            continue

        if doc.slug in seen:
            report.duplicate_slugs.append(doc.slug)
            report.errors.append({
                "path": path,
                "error": f"slug 重复: {doc.slug}（另一份在 {seen[doc.slug]}）",
            })
            continue

        seen[doc.slug] = path
        report.docs.append(doc)

    return report


# ─────────────────────────── cache ───────────────────────────

_CACHE: dict[int, StrategyDoc] = {}


def get_doc_for_strategy(strategy) -> StrategyDoc | None:
    """Load (with mtime caching) the document backing a Strategy row.

    Returns ``None`` when the strategy has no document (pre-migration rows),
    so the caller can fall back to legacy DB columns.
    """
    path = None
    if getattr(strategy, "doc_path", ""):
        from app.config import get_strategies_dir
        path = os.path.join(get_strategies_dir(), strategy.doc_path)
        if not os.path.isfile(path):
            path = None

    if path is None and getattr(strategy, "slug", ""):
        from app.config import get_strategies_dir
        candidate = os.path.join(get_strategies_dir(), f"{strategy.slug}.md")
        if os.path.isfile(candidate):
            path = candidate

    if path is None:
        _CACHE.pop(strategy.id, None)
        return None

    cached = _CACHE.get(strategy.id)
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        _CACHE.pop(strategy.id, None)
        return None

    if cached is not None and cached.path == path and cached.mtime == mtime:
        return cached

    from app.config import get_strategies_dir
    doc = load_doc(path, get_strategies_dir())
    _CACHE[strategy.id] = doc
    return doc


def invalidate_cache(strategy_id: int | None = None) -> None:
    if strategy_id is None:
        _CACHE.clear()
    else:
        _CACHE.pop(strategy_id, None)


# ─────────────────────────── index sync ───────────────────────────

@dataclass
class SyncResult:
    created: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    orphaned: list[str] = field(default_factory=list)
    errors: list[dict] = field(default_factory=list)


def sync_index(db, base_dir: str, *, default_account: str = "demo",
               create_missing: bool = False,
               create_slugs: set[str] | None = None) -> SyncResult:
    """Reconcile existing trading-strategy rows with the documents on disk.

    The strategy document library (``strategies/*.md``) and the trading
    strategies (``strategies`` table) are separate concepts:

    * A document on disk is a library/template item; it does NOT automatically
      become a trading strategy. New library documents are only indexed when
      the operator explicitly creates a strategy (``create_slugs={slug}``, or
      ``create_missing=True`` for explicit bulk indexing).
    * Existing strategy rows whose document still exists are refreshed.
    * Missing document -> mark ``orphan`` (never delete; history must survive).
    """
    from app.models import Strategy

    result = SyncResult()
    report = scan_dir(base_dir)
    result.errors.extend(report.errors)

    existing = {s.slug: s for s in db.query(Strategy).filter(Strategy.slug.isnot(None)).all()}
    seen_slugs: set[str] = set()

    for doc in report.docs:
        row = existing.get(doc.slug)
        allow_create = bool(create_missing) or (
            create_slugs is not None and doc.slug in create_slugs
        )
        if row is None and not allow_create:
            # Library-only document: editable/deletable in 策略文档库, but not
            # a trading strategy until the user creates one from it.
            continue
        seen_slugs.add(doc.slug)
        is_new = row is None

        try:
            if is_new:
                row = Strategy(
                    slug=doc.slug,
                    name=doc.name,
                    account=default_account,
                    enabled=False,       # new docs always start stopped
                    source="local",
                )
                db.add(row)
            _apply_doc_to_row(row, doc)
            row.orphan = False
            if is_new:
                result.created.append(doc.slug)
            else:
                result.updated.append(doc.slug)
        except Exception as e:  # pragma: no cover - defensive
            result.errors.append({"path": doc.path, "error": str(e)})
            logger.error("Failed to index %s: %s", doc.path, e)

    # Rows whose document vanished: keep them, but flag them.
    for slug, row in existing.items():
        if slug not in seen_slugs:
            if not row.orphan:
                row.orphan = True
                result.orphaned.append(slug)

    db.commit()
    invalidate_cache()
    logger.info(
        "Strategy index synced: %d created, %d updated, %d orphaned, %d errors",
        len(result.created), len(result.updated), len(result.orphaned), len(result.errors),
    )
    return result


def _apply_doc_to_row(row, doc: StrategyDoc) -> None:
    """Mirror document fields onto the index row (runtime fields stay put)."""
    row.name = doc.name
    row.doc_path = doc.rel_path
    row.doc_sha = doc.sha
    row.doc_version = doc.version
    row.prompt_template = doc.body
    row.symbols_json = json.dumps(doc.symbols)
    row.interval_minutes = doc.schedule.interval_minutes
    row.timeframe = doc.schedule.timeframe
    row.exchange = doc.exchange or "okx"
    row.position_usdt = doc.risk.position_usdt
    row.leverage = doc.risk.leverage
    row.min_confidence = doc.risk.min_confidence
    row.max_open_positions = doc.risk.max_open_positions
    row.cooldown_minutes = doc.risk.cooldown_minutes
    row.daily_loss_limit_pct = doc.risk.daily_loss_limit_pct
    row.min_rr_ratio = doc.risk.min_rr_ratio
    row.scan_enabled = doc.scan.enabled
    row.scan_top_n = doc.scan.top_n
    row.scan_min_change_pct = doc.scan.min_change_pct
    row.scan_min_volume_usdt = doc.scan.min_volume_usdt
    row.scan_exclude_symbols = json.dumps(doc.scan.exclude)
    row.use_ai = doc.use_ai
    row.ai_provider = doc.ai.provider
    row.ai_model = doc.ai.model
    row.ai_base_url = doc.ai.base_url


def _json_list(raw: str | None) -> list[str]:
    """Decode a JSON list column, tolerating legacy or corrupted values."""
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return []
    return _as_list(value)


def doc_from_row(row) -> StrategyDoc | None:
    """Reconstruct a doc view from the index row (for orphan / legacy rows)."""
    if not row.prompt_template:
        return None
    return StrategyDoc(
        slug=row.slug or "",
        name=row.name or "",
        body=row.prompt_template or "",
        path="",
        rel_path=row.doc_path or "",
        enabled=bool(row.enabled),
        version=row.doc_version or 1,
        symbols=list(row.symbols or []),
        schedule=Schedule(
            interval_minutes=row.interval_minutes or 15,
            timeframe=row.timeframe or "15m",
        ),
        engine_mode="ai" if (row.use_ai is None or row.use_ai) else "rules",
        exchange=row.exchange or "okx",
        scan=Scan(
            enabled=bool(row.scan_enabled),
            top_n=row.scan_top_n or 5,
            min_change_pct=row.scan_min_change_pct or 3.0,
            min_volume_usdt=row.scan_min_volume_usdt or 500000.0,
            exclude=_json_list(row.scan_exclude_symbols),
        ),
        ai=Ai(
            provider=row.ai_provider or "",
            model=row.ai_model or "",
            base_url=row.ai_base_url or "",
        ),
        risk=Risk(
            position_usdt=row.position_usdt or 100.0,
            leverage=row.leverage or 3,
            min_confidence=row.min_confidence or 0,
            max_open_positions=row.max_open_positions or 0,
            cooldown_minutes=row.cooldown_minutes or 0,
            daily_loss_limit_pct=row.daily_loss_limit_pct or 0.0,
            min_rr_ratio=row.min_rr_ratio or 0.0,
        ),
        sha=row.doc_sha or "",
    )
