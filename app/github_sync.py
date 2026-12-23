"""Pull new strategy documents from a GitHub repository.

Only documents are fetched; no code is executed. The workflow is deliberately
two-step so that nothing lands on disk unreviewed:

1. ``check_remote`` lists remote documents that do not exist locally yet.
   Any remote file whose filename already exists in the local ``strategies/``
   folder is skipped entirely (hidden from the sync panel and never offered
   for overwrite), so locally customised strategies stay untouched.
2. ``apply_selected`` downloads only the new paths the operator confirmed.
   It refuses to overwrite an existing local file.

Downloads try ``raw.githubusercontent.com`` first and fall back to the GitHub
Contents API (base64 content on api.github.com) when raw is blocked.
Pulled documents are forced to ``enabled = false`` and ``account = demo``: a
strategy from the internet must never start trading on its own.
"""

from __future__ import annotations

import logging
import os
import base64
import binascii
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import quote

import httpx

from app.models import SessionLocal, SystemConfig
from app.strategy_docs import (
    DocError, invalidate_cache, parse_doc_text,
    render_doc, sync_index, write_doc_atomic, SLUG_RE,
)

logger = logging.getLogger(__name__)

GITHUB_API = "https://api.github.com"
RAW_BASE = "https://raw.githubusercontent.com"
TIMEOUT = 20.0

NEW = "new"


class GithubError(Exception):
    """Raised for configuration or transport failures."""


def _config() -> dict:
    db = SessionLocal()
    try:
        cfg = db.query(SystemConfig).first()
        if not cfg or not (cfg.strategy_repo or "").strip():
            raise GithubError("未配置策略仓库（格式：owner/repo）")
        repo = cfg.strategy_repo.strip().strip("/")
        if repo.count("/") != 1:
            raise GithubError(f"仓库格式错误，应为 owner/repo，当前: {repo}")
        return {
            "repo": repo,
            "path": (cfg.strategy_repo_path or "strategies").strip().strip("/"),
            "ref": (cfg.strategy_repo_ref or "main").strip() or "main",
        }
    finally:
        db.close()


def _headers() -> dict:
    return {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "PointPivot",
    }


def _get(url: str, params: dict | None = None) -> httpx.Response:
    # trust_env=False: a corporate/system proxy must not silently rewrite this.
    with httpx.Client(timeout=TIMEOUT, headers=_headers(), follow_redirects=True,
                      trust_env=False) as client:
        return client.get(url, params=params)


@dataclass
class RemoteFile:
    path: str          # relative to the repo root, e.g. strategies/foo.md
    name: str
    sha: str           # git blob sha
    size: int


def list_remote(cfg: dict | None = None) -> list[RemoteFile]:
    """List ``*.md`` files under the configured repo path (single request)."""
    cfg = cfg or _config()
    url = f"{GITHUB_API}/repos/{cfg['repo']}/contents/{cfg['path']}"
    try:
        resp = _get(url, params={"ref": cfg["ref"]})
    except httpx.HTTPError as e:
        raise GithubError(f"无法连接 GitHub: {e}") from e

    if resp.status_code == 404:
        raise GithubError(f"仓库或路径不存在: {cfg['repo']}/{cfg['path']} @ {cfg['ref']}")
    if resp.status_code == 403:
        raise GithubError("GitHub 拒绝访问（可能触发了未认证速率限制，请稍后再试）")
    if resp.status_code != 200:
        raise GithubError(f"GitHub 返回 {resp.status_code}: {resp.text[:200]}")

    payload = resp.json()
    if isinstance(payload, dict):
        # The path resolves to a file, not a directory.
        payload = [payload]

    files: list[RemoteFile] = []
    for item in payload:
        if item.get("type") != "file":
            continue
        name = item.get("name", "")
        if not name.lower().endswith(".md") or name.startswith("_") or name.startswith("."):
            continue
        files.append(RemoteFile(
            path=item.get("path", ""),
            name=name,
            sha=item.get("sha", ""),
            size=int(item.get("size") or 0),
        ))
    return files


def fetch_file_text(remote_path: str, ref: str | None = None) -> str:
    """Download one document: raw.githubusercontent.com first, GitHub API fallback.

    Some networks reset connections to raw.githubusercontent.com even though
    api.github.com works (the repo listing already proved that). In that case
    read the same file through the Contents API, which returns base64 content.
    """
    safe = _validate_remote_path(remote_path)
    cfg = _config()
    use_ref = (ref or cfg["ref"]).strip() or cfg["ref"]
    errors: list[str] = []

    raw_url = f"{RAW_BASE}/{cfg['repo']}/{use_ref}/{safe}"
    try:
        resp = _get(raw_url)
        if resp.status_code == 200:
            return resp.text
        errors.append(f"raw.githubusercontent.com HTTP {resp.status_code}")
    except httpx.HTTPError as e:
        errors.append(f"raw.githubusercontent.com 连接失败: {e}")

    api_url = f"{GITHUB_API}/repos/{cfg['repo']}/contents/{quote(safe)}"
    try:
        resp = _get(api_url, params={"ref": use_ref})
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, dict) and data.get("encoding") == "base64" and data.get("content"):
                raw = base64.b64decode(data["content"])
                return raw.decode("utf-8")
            errors.append("GitHub Contents API 未返回可解码的文件内容")
        elif resp.status_code == 403:
            errors.append("GitHub Contents API 拒绝访问（可能触发了未认证速率限制）")
        else:
            errors.append(f"GitHub Contents API HTTP {resp.status_code}")
    except (httpx.HTTPError, ValueError, UnicodeDecodeError, binascii.Error) as e:
        errors.append(f"GitHub Contents API 失败: {e}")

    raise GithubError(f"下载 {safe} 失败（{'；'.join(errors)}）")


def _validate_remote_path(path: str) -> str:
    """Reject traversal and absolute paths; only .md below the repo root."""
    raw = (path or "").replace("\\", "/").strip()
    if not raw.lower().endswith(".md"):
        raise GithubError(f"只允许同步 .md 文件: {path}")
    if raw.startswith("/") or ".." in raw.split("/"):
        raise GithubError(f"非法路径: {path}")
    return raw


def check_remote() -> dict:
    """List only NEW remote documents (same-name local files are skipped)."""
    from app.config import get_strategies_dir
    from app.strategy_docs import scan_dir

    cfg = _config()
    base_dir = get_strategies_dir()

    remote_files = list_remote(cfg)
    local_report = scan_dir(base_dir)
    local_by_rel = {doc.rel_path: doc for doc in local_report.docs}

    files = []

    for rf in remote_files:
        rel = rf.path
        if cfg["path"] and rel.startswith(f"{cfg['path']}/"):
            rel = rel[len(cfg["path"]) + 1:]

        local_doc = local_by_rel.get(rel)
        target = os.path.join(base_dir, rel)

        # Never offer a remote file whose name already exists locally, and
        # never show it as a conflict. Locally adjusted strategies are owned
        # by the user and GitHub sync is strictly additive (new files only).
        if local_doc is not None or os.path.exists(target):
            continue

        stem = os.path.splitext(os.path.basename(rel))[0]
        files.append({
            "path": rf.path,
            "slug": stem,
            "name": stem,
            "state": NEW,
            "local_sha": "",
            "remote_sha": rf.sha,
            "size": rf.size,
            "error": "",
        })

    files.sort(key=lambda f: f["slug"])

    return {
        "ok": True,
        "repo": cfg["repo"],
        "ref": cfg["ref"],
        "path": cfg["path"],
        "files": files,
        "error": "",
        "checked_at": datetime.now(timezone.utc).astimezone().isoformat(),
    }


def apply_selected(paths: list[str], ref: str | None = None) -> dict:
    """Download and install selected documents. Errors are isolated per file."""
    from app.config import get_strategies_dir

    cfg = _config()
    ref = (ref or cfg["ref"]).strip() or cfg["ref"]
    base_dir = get_strategies_dir()
    applied: list[str] = []
    skipped: list[str] = []
    errors: list[str] = []

    if not paths:
        return {"ok": False, "applied": [], "skipped": [], "errors": [],
                "error": "未选择任何文件"}

    for remote_path in paths:
        try:
            safe = _validate_remote_path(remote_path)
        except GithubError as e:
            errors.append(str(e))
            continue

        # Reject anything outside the configured directory.
        prefix = f"{cfg['path']}/" if cfg["path"] else ""
        if prefix and not safe.startswith(prefix):
            errors.append(f"路径不在策略目录内，已忽略: {safe}")
            continue

        rel = safe[len(prefix):] if prefix else safe
        stem = os.path.splitext(os.path.basename(rel))[0]
        if not SLUG_RE.match(stem):
            errors.append(f"文件名不是合法 slug，已忽略: {rel}")
            continue

        target = os.path.join(base_dir, rel)
        if os.path.exists(target):
            # Same-name local strategy: keep the user's copy untouched and
            # report it as skipped instead of overwriting or erroring.
            skipped.append(rel)
            continue

        try:
            text = fetch_file_text(safe, ref)
        except GithubError as e:
            errors.append(str(e))
            continue

        # Validate before touching the filesystem.
        try:
            doc = parse_doc_text(text, path=target, rel_path=rel)
        except DocError as e:
            errors.append(f"{rel}: 文档校验失败 - {e}")
            continue

        # Strategy convention is <slug>.md. Contributors sometimes rename a
        # file on GitHub without updating the slug inside its front matter
        # (e.g. wuyu.md still declaring slug: md). Using the validated filename
        # as the slug lets the file be added without colliding with the
        # existing strategy that owns the old slug.
        if doc.slug != stem:
            logger.info("GitHub sync: normalize %s front-matter slug %r -> %r",
                        rel, doc.slug, stem)
            doc.slug = stem

        try:
            if os.path.exists(target):
                # A file appeared while we were downloading: never overwrite it.
                skipped.append(rel)
                continue
            # A pulled strategy must never auto-trade.
            doc.enabled = False
            write_doc_atomic(target, render_doc(doc))
            applied.append(rel)
        except OSError as e:
            errors.append(f"{rel}: 写入失败 - {e}")

    if applied:
        db = SessionLocal()
        try:
            result = sync_index(db, base_dir, default_account="demo")
            errors.extend(f"{e.get('path')}: {e.get('error')}" for e in result.errors)
        finally:
            db.close()
        invalidate_cache()

    return {
        "ok": not errors,
        "applied": applied,
        "skipped": skipped,
        "errors": errors,
        "error": "" if not errors else f"{len(errors)} 个文件处理失败",
    }


def sync_on_start_if_enabled() -> None:
    """Auto-pull new documents when enabled in settings (new files only)."""
    db = SessionLocal()
    try:
        cfg_row = db.query(SystemConfig).first()
        enabled = bool(cfg_row and cfg_row.strategy_sync_on_start)
        repo = (cfg_row.strategy_repo or "") if cfg_row else ""
    finally:
        db.close()

    if not enabled or not repo:
        return

    try:
        result = check_remote()
    except GithubError as e:
        logger.warning("Startup strategy sync skipped: %s", e)
        return

    to_pull = [f["path"] for f in result["files"] if f["state"] == NEW]
    if not to_pull:
        logger.info("Startup strategy sync: no new documents")
        return

    logger.info("Startup strategy sync: pulling %d new document(s)", len(to_pull))
    try:
        applied = apply_selected(to_pull)
        logger.info("Startup strategy sync applied: %s", applied.get("applied"))
    except GithubError as e:
        logger.warning("Startup strategy sync failed: %s", e)
