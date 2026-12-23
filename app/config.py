"""PointPivot 合约AI量化系统 - Configuration"""

import os
import re
import secrets

from cryptography.fernet import Fernet
from pydantic_settings import BaseSettings

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENV_PATH = os.path.join(BASE_DIR, ".env")

SUPPORTED_EXCHANGES = ("okx", "binance", "bybit")
EXCHANGE_LABELS = {
    "okx": "OKX",
    "binance": "Binance 合约",
    "bybit": "Bybit 合约",
}


class Settings(BaseSettings):
    # OKX
    okx_api_key: str = ""
    okx_secret_key: str = ""
    okx_passphrase: str = ""
    okx_simulated: bool = True

    # AI defaults
    ai_default_provider: str = "deepseek"
    ai_default_api_key: str = ""
    ai_default_base_url: str = "https://api.deepseek.com/v1"

    # Encryption
    encryption_key: str = ""

    # Session / login
    app_session_secret: str = ""
    app_username: str = "admin"
    app_password: str = ""

    # Strategy documents
    strategies_dir: str = "strategies"

    # Server
    host: str = "0.0.0.0"
    port: int = 8000

    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"
        extra = "ignore"


settings = Settings()


def get_settings() -> Settings:
    """Accessor used by the routers (keeps a single settings instance)."""
    return settings


def get_session_secret() -> str:
    """Session cookie secret; generated and persisted on first run."""
    key = (settings.app_session_secret or "").strip()
    if key:
        return key

    key = secrets.token_urlsafe(48)
    settings.app_session_secret = key
    if _persist_env_value("APP_SESSION_SECRET", key):
        print("[INFO] Generated and saved APP_SESSION_SECRET to .env")
    else:
        print(
            "[WARN] APP_SESSION_SECRET could not be persisted; sessions will be "
            "invalidated on every restart. Set it manually in .env."
        )
    return key


def get_login_password() -> str:
    """Login password, falling back to a generated one printed once."""
    password = (settings.app_password or "").strip()
    if password:
        return password

    password = secrets.token_urlsafe(12)
    settings.app_password = password
    if _persist_env_value("APP_PASSWORD", password):
        print(f"[INFO] Generated initial APP_PASSWORD: {password} (saved to .env)")
    else:
        print(f"[WARN] Generated APP_PASSWORD: {password} (could not persist; changes each restart)")
    return password

_ENV_KEY_RE = re.compile(r"^\s*ENCRYPTION_KEY\s*=.*$", re.MULTILINE)


def _persist_env_value(key: str, value: str) -> bool:
    """Write or replace `KEY=value` in .env. Returns True on success."""
    try:
        content = ""
        if os.path.exists(ENV_PATH):
            with open(ENV_PATH, "r", encoding="utf-8") as f:
                content = f.read()

        line = f"{key}={value}"
        pattern = re.compile(rf"^\s*{re.escape(key)}\s*=.*$", re.MULTILINE)

        if pattern.search(content):
            # Key present but empty (or with an old value) -> replace in place.
            content = pattern.sub(line, content, count=1)
        elif content and not content.endswith("\n"):
            content = f"{content}\n{line}\n"
        else:
            content = f"{content}{line}\n"

        with open(ENV_PATH, "w", encoding="utf-8") as f:
            f.write(content)
        return True
    except Exception as e:  # pragma: no cover - filesystem dependent
        print(f"[WARN] Could not persist {key} to .env: {e}")
        return False


def get_fernet() -> Fernet:
    """Return a Fernet built from a key that is persisted across restarts.

    The old implementation only appended the key when the literal string
    ``ENCRYPTION_KEY`` was absent from .env. Because .env.example ships an
    empty ``ENCRYPTION_KEY=`` line, the generated key was never written and a
    fresh key was produced on every restart -- making every stored credential
    undecryptable.
    """
    key = (settings.encryption_key or "").strip()

    if not key:
        key = Fernet.generate_key().decode()
        settings.encryption_key = key
        if _persist_env_value("ENCRYPTION_KEY", key):
            print("[INFO] Generated and saved ENCRYPTION_KEY to .env")
        else:
            print(
                "[ERROR] ENCRYPTION_KEY could not be persisted. All saved "
                f"credentials will be unreadable after restart. Set ENCRYPTION_KEY={key} manually."
            )
    else:
        # Repair a legacy empty placeholder left behind by older versions.
        try:
            if os.path.exists(ENV_PATH):
                with open(ENV_PATH, "r", encoding="utf-8") as f:
                    content = f.read()
                if re.search(r"^\s*ENCRYPTION_KEY\s*=\s*$", content, re.MULTILINE):
                    _persist_env_value("ENCRYPTION_KEY", key)
        except Exception:
            pass

    return Fernet(key.encode() if isinstance(key, str) else key)


def encrypt_value(plain: str) -> str:
    if not plain:
        return ""
    return get_fernet().encrypt(plain.encode()).decode()


def decrypt_value(encrypted: str) -> str:
    """Decrypt a stored value. Returns "" when empty or undecryptable."""
    if not encrypted:
        return ""
    try:
        return get_fernet().decrypt(encrypted.encode()).decode()
    except Exception:
        return ""


def get_strategies_dir() -> str:
    """Absolute path of the strategy document directory."""
    raw = (settings.strategies_dir or "strategies").strip()
    if os.path.isabs(raw):
        return raw
    return os.path.join(BASE_DIR, raw)
