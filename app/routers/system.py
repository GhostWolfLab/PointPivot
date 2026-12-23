"""System configuration API routes."""

import logging
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.config import EXCHANGE_LABELS, SUPPORTED_EXCHANGES, encrypt_value
from app import venues
from app.engine import _extract_usdt_balance
from app.exchange import (
    ACCOUNTS, DEMO, LIVE, ExchangeError, get_exchange,
)
from app.models import ExchangeCredential, Position, Strategy, SystemConfig, get_db
from app.schemas import AccountStatus, SystemConfigOut, SystemConfigUpdate

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/system", tags=["system"])


class PositionModeUpdate(BaseModel):
    mode: Literal["net_mode", "long_short_mode"]
    account: str = "live"
    exchange: str = "okx"


def _position_mode_label(mode: str) -> str:
    return "双向持仓" if mode == "long_short_mode" else "单向持仓"


def _is_okx_mode_switch_blocked(error_text: str) -> bool:
    return '"code":"59000"' in error_text or "Setting failed. Cancel any open orders" in error_text


def _ensure_config(db: Session) -> SystemConfig:
    cfg = db.query(SystemConfig).first()
    if not cfg:
        cfg = SystemConfig(id=1)
        db.add(cfg)
        db.commit()
        db.refresh(cfg)
    return cfg


def _build_config_out(cfg) -> SystemConfigOut:
    return SystemConfigOut(
        okx_live_api_key_set=bool(cfg.okx_api_key_enc),
        okx_live_secret_key_set=bool(cfg.okx_secret_key_enc),
        okx_live_passphrase_set=bool(cfg.okx_passphrase_enc),
        okx_sim_api_key_set=bool(cfg.okx_sim_api_key_enc),
        okx_sim_secret_key_set=bool(cfg.okx_sim_secret_key_enc),
        okx_sim_passphrase_set=bool(cfg.okx_sim_passphrase_enc),
        okx_simulated=bool(cfg.okx_simulated),
        okx_proxy=cfg.okx_proxy or "",
        ai_default_provider=cfg.ai_default_provider or "deepseek",
        ai_default_api_key_set=bool(cfg.ai_default_api_key_enc),
        ai_default_base_url=cfg.ai_default_base_url or "",
        ai_default_model=cfg.ai_default_model or "deepseek-chat",
        tg_bot_token_set=bool(cfg.tg_bot_token_enc),
        tg_chat_id=cfg.tg_chat_id or "",
        tg_proxy=cfg.tg_proxy or "",
        default_account=cfg.default_account or DEMO,
        strategy_repo=cfg.strategy_repo or "",
        strategy_repo_path=cfg.strategy_repo_path or "strategies",
        strategy_repo_ref=cfg.strategy_repo_ref or "main",
        strategy_sync_on_start=bool(cfg.strategy_sync_on_start),
        updated_at=cfg.updated_at,
    )


@router.get("/config", response_model=SystemConfigOut)
def get_config(db: Session = Depends(get_db)):
    return _build_config_out(_ensure_config(db))


@router.put("/config", response_model=SystemConfigOut)
def update_config(data: SystemConfigUpdate, db: Session = Depends(get_db)):
    cfg = _ensure_config(db)
    creds_changed = False

    live_fields = (
        ("okx_live_api_key", "okx_api_key_enc"),
        ("okx_live_secret_key", "okx_secret_key_enc"),
        ("okx_live_passphrase", "okx_passphrase_enc"),
    )
    for field, column in live_fields:
        value = getattr(data, field)
        if value is not None and value:
            setattr(cfg, column, encrypt_value(value))
            creds_changed = True

    sim_fields = (
        ("okx_sim_api_key", "okx_sim_api_key_enc"),
        ("okx_sim_secret_key", "okx_sim_secret_key_enc"),
        ("okx_sim_passphrase", "okx_sim_passphrase_enc"),
    )
    for field, column in sim_fields:
        value = getattr(data, field)
        if value is not None and value:
            setattr(cfg, column, encrypt_value(value))
            creds_changed = True

    if data.okx_simulated is not None:
        cfg.okx_simulated = data.okx_simulated
    if data.okx_proxy is not None:
        cfg.okx_proxy = data.okx_proxy
        creds_changed = True

    if data.ai_default_provider is not None:
        cfg.ai_default_provider = data.ai_default_provider
    if data.ai_default_api_key is not None and data.ai_default_api_key:
        cfg.ai_default_api_key_enc = encrypt_value(data.ai_default_api_key)
    if data.ai_default_base_url is not None:
        cfg.ai_default_base_url = data.ai_default_base_url
    if data.ai_default_model is not None:
        cfg.ai_default_model = data.ai_default_model

    if data.tg_bot_token is not None and data.tg_bot_token:
        cfg.tg_bot_token_enc = encrypt_value(data.tg_bot_token)
    if data.tg_chat_id is not None:
        cfg.tg_chat_id = data.tg_chat_id
    if data.tg_proxy is not None:
        cfg.tg_proxy = data.tg_proxy

    if data.default_account is not None:
        cfg.default_account = data.default_account if data.default_account in ACCOUNTS else DEMO
    if data.strategy_repo is not None:
        cfg.strategy_repo = _clean_repo(data.strategy_repo)
    if data.strategy_repo_path is not None:
        cfg.strategy_repo_path = (data.strategy_repo_path or "strategies").strip().strip("/")
    if data.strategy_repo_ref is not None:
        cfg.strategy_repo_ref = (data.strategy_repo_ref or "main").strip()
    if data.strategy_sync_on_start is not None:
        cfg.strategy_sync_on_start = data.strategy_sync_on_start

    db.commit()
    db.refresh(cfg)

    if creds_changed:
        # Rebuild both clients so the new credentials take effect immediately.
        venues.invalidate_cache()

    return _build_config_out(cfg)


def _clean_repo(raw: str) -> str:
    """Accept a URL or owner/repo and keep only owner/repo."""
    value = (raw or "").strip()
    if not value:
        return ""
    value = value.rstrip("/")
    if value.endswith(".git"):
        value = value[:-4]
    if "github.com" in value:
        value = value.split("github.com", 1)[1].lstrip("/:")
    parts = [p for p in value.split("/") if p]
    if len(parts) >= 2:
        return f"{parts[0]}/{parts[1]}"
    return value


@router.get("/accounts", response_model=list[AccountStatus])
def list_accounts(db: Session = Depends(get_db)):
    """Credential + activity summary for each account."""
    result = []
    for account in ACCOUNTS:
        strategies = db.query(Strategy).filter(Strategy.account == account).count()
        positions = db.query(Position).filter(Position.account == account).count()
        result.append(AccountStatus(
            account=account,
            configured=bool(venues.configured_exchanges(account)),
            enabled=True,
            strategies=strategies,
            open_positions=positions,
        ))
    return result


@router.post("/test-connection")
def test_connection(account: str = "live", exchange: str = "okx",
                    db: Session = Depends(get_db)):
    """Test the credentials of one account."""
    if account not in ACCOUNTS:
        raise HTTPException(400, f"未知账户类型: {account}")
    exchange = (exchange or "okx").lower()
    if exchange not in SUPPORTED_EXCHANGES:
        raise HTTPException(400, f"不支持的交易所: {exchange}")

    cfg = _ensure_config(db)
    mode = "模拟盘" if account == DEMO else "实盘"
    label = EXCHANGE_LABELS.get(exchange, exchange)

    if not venues.credentials_configured(account, exchange):
        return {
            "ok": False,
            "account": account,
            "exchange": exchange,
            "mode": mode,
            "equity": 0.0,
            "available": 0.0,
            "message": f"{label} {mode}账户未配置完整的 API 凭证",
        }

    try:
        balance = venues.fetch_balance(account=account, exchange=exchange)
    except ExchangeError as e:
        return {
            "ok": False,
            "account": account,
            "exchange": exchange,
            "mode": mode,
            "equity": 0.0,
            "available": 0.0,
            "message": f"{label} {mode} API 连接失败：{e}",
        }

    equity, available = _extract_usdt_balance(balance)

    if equity == 0.0:
        info = balance.get("info", {})
        data = info.get("data", []) if isinstance(info, dict) else []
        if data and isinstance(data[0], dict):
            from app.engine import _to_float
            equity = _to_float(data[0].get("totalEq")) or 0.0
            available = _to_float(data[0].get("adjEq")) or equity

    debug = {}
    info = balance.get("info", {})
    data = info.get("data", []) if isinstance(info, dict) else []
    if data and isinstance(data[0], dict):
        d0 = data[0]
        debug["totalEq"] = d0.get("totalEq")
        debug["adjEq"] = d0.get("adjEq")
        details = d0.get("details", [])
        debug["details"] = [
            {k: v for k, v in d.items()
             if k in ("ccy", "eq", "eqUsd", "cashBal", "availEq", "availBal")}
            for d in (details[:5] if isinstance(details, list) else [])
        ]
    debug["total"] = balance.get("total")
    debug["free_usdt"] = (balance.get("free") or {}).get("USDT")

    return {
        "ok": True,
        "account": account,
        "exchange": exchange,
        "mode": mode,
        "equity": equity,
        "available": available,
        "message": f"{label} {mode} API 连接成功，权益 {equity:.2f} USDT，可用 {available:.2f} USDT",
        "debug": debug,
    }


@router.get("/position-mode")
def get_position_mode(account: str = "live", exchange: str = "okx"):
    if account not in ACCOUNTS:
        raise HTTPException(400, f"未知账户类型: {account}")
    if (exchange or "okx").lower() != "okx":
        raise HTTPException(400, "持仓模式接口目前仅支持 OKX")
    try:
        exchange = get_exchange(account, load_markets=False)
        resp = exchange.privateGetAccountConfig()
        data = resp.get("data", []) if isinstance(resp, dict) else []
        mode = "net_mode"
        if data and isinstance(data[0], dict):
            mode = data[0].get("posMode") or "net_mode"
        return {
            "ok": True,
            "account": account,
            "mode": mode,
            "mode_label": _position_mode_label(mode),
        }
    except ExchangeError as e:
        raise HTTPException(status_code=400, detail=f"读取持仓模式失败: {e}") from e
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"读取持仓模式失败: {e}") from e


@router.put("/position-mode")
def set_position_mode(data: PositionModeUpdate):
    if data.account not in ACCOUNTS:
        raise HTTPException(400, f"未知账户类型: {data.account}")
    if (data.exchange or "okx").lower() != "okx":
        raise HTTPException(400, "持仓模式接口目前仅支持 OKX")
    try:
        exchange = get_exchange(data.account, load_markets=False)
        resp = exchange.privatePostAccountSetPositionMode({"posMode": data.mode})
        code = str(resp.get("code", "")) if isinstance(resp, dict) else ""
        if code not in ("0", ""):
            raise HTTPException(status_code=400, detail=f"切换持仓模式失败: {resp}")

        latest = exchange.privateGetAccountConfig()
        latest_data = latest.get("data", []) if isinstance(latest, dict) else []
        mode = data.mode
        if latest_data and isinstance(latest_data[0], dict):
            mode = latest_data[0].get("posMode") or data.mode

        return {
            "ok": True,
            "account": data.account,
            "mode": mode,
            "mode_label": _position_mode_label(mode),
            "message": f"已切换为{_position_mode_label(mode)}",
        }
    except HTTPException:
        raise
    except Exception as e:
        error_text = str(e)
        if _is_okx_mode_switch_blocked(error_text):
            raise HTTPException(
                status_code=400,
                detail="OKX 不允许切换持仓模式：请先取消所有挂单、平掉全部持仓，并停止交易机器人后重试。",
            ) from e
        raise HTTPException(status_code=500, detail=f"切换持仓模式失败: {error_text}") from e


class ExchangeCredentialUpdate(BaseModel):
    exchange: str
    account: str = "live"
    api_key: str = ""
    secret_key: str = ""
    passphrase: str = ""
    proxy: str = ""


@router.get("/exchange-credentials")
def list_exchange_credentials(db: Session = Depends(get_db)):
    rows = (
        db.query(ExchangeCredential)
        .order_by(ExchangeCredential.exchange, ExchangeCredential.account)
        .all()
    )
    return [
        {
            "id": r.id,
            "exchange": r.exchange,
            "exchange_label": EXCHANGE_LABELS.get(r.exchange, r.exchange),
            "account": r.account,
            "api_key_set": bool(r.api_key_enc),
            "secret_key_set": bool(r.secret_key_enc),
            "passphrase_set": bool(r.passphrase_enc),
            "proxy": r.proxy or "",
        }
        for r in rows
    ]


@router.put("/exchange-credentials")
def save_exchange_credential(data: ExchangeCredentialUpdate,
                             db: Session = Depends(get_db)):
    exchange = (data.exchange or "").lower()
    if exchange == "okx":
        raise HTTPException(400, "OKX 凭证请在 OKX API 配置区填写")
    if exchange not in SUPPORTED_EXCHANGES:
        raise HTTPException(400, f"不支持的交易所: {data.exchange}")
    if data.account not in ACCOUNTS:
        raise HTTPException(400, f"未知账户类型: {data.account}")

    row = (
        db.query(ExchangeCredential)
        .filter(ExchangeCredential.exchange == exchange,
                ExchangeCredential.account == data.account)
        .first()
    )
    if not row:
        row = ExchangeCredential(exchange=exchange, account=data.account)
        db.add(row)
    if data.api_key and data.api_key.strip():
        row.api_key_enc = encrypt_value(data.api_key.strip())
    if data.secret_key and data.secret_key.strip():
        row.secret_key_enc = encrypt_value(data.secret_key.strip())
    if data.passphrase and data.passphrase.strip():
        row.passphrase_enc = encrypt_value(data.passphrase.strip())
    row.proxy = (data.proxy or "").strip()
    if not row.api_key_enc or not row.secret_key_enc:
        db.rollback()
        raise HTTPException(400, "请填写 API Key 和 Secret")
    db.commit()
    venues.invalidate_cache(exchange)
    label = EXCHANGE_LABELS.get(exchange, exchange)
    account_label = "模拟盘" if data.account == DEMO else "实盘"
    return {"message": f"已保存 {label} {account_label} 凭证"}


@router.delete("/exchange-credentials/{exchange}/{account}")
def delete_exchange_credential(exchange: str, account: str,
                               db: Session = Depends(get_db)):
    exchange = (exchange or "").lower()
    if exchange not in SUPPORTED_EXCHANGES or exchange == "okx":
        raise HTTPException(400, f"不支持的交易所: {exchange}")
    row = (
        db.query(ExchangeCredential)
        .filter(ExchangeCredential.exchange == exchange,
                ExchangeCredential.account == account)
        .first()
    )
    if not row:
        raise HTTPException(404, "凭证不存在")
    db.delete(row)
    db.commit()
    venues.invalidate_cache(exchange)
    return {"message": "已删除"}


class TelegramTestRequest(BaseModel):
    tg_bot_token: str = ""
    tg_chat_id: str = ""
    tg_proxy: str = ""


@router.post("/test-telegram")
def test_telegram(data: TelegramTestRequest, db: Session = Depends(get_db)):
    """Send a Telegram test message using provided (or saved) credentials."""
    from app.config import decrypt_value
    from app.telegram_notify import test_notification

    token = data.tg_bot_token.strip()
    chat_id = data.tg_chat_id.strip()
    proxy = data.tg_proxy.strip()

    if not token or not chat_id:
        cfg = db.query(SystemConfig).first()
        if cfg:
            if not token:
                token = decrypt_value(cfg.tg_bot_token_enc or "")
            if not chat_id:
                chat_id = cfg.tg_chat_id or ""
            if not proxy:
                proxy = cfg.tg_proxy or ""

    ok, message = test_notification(token, chat_id, proxy)
    return {"ok": ok, "message": message}
