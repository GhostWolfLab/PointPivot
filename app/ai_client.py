"""AI decision module - calls LLM via OpenAI-compatible API"""

import json
import logging
import re
import warnings
warnings.filterwarnings("ignore", message="Unverified HTTPS request")
import httpx
from app.config import decrypt_value
from app.models import SessionLocal, SystemConfig

logger = logging.getLogger(__name__)

VALID_ACTIONS = {"long", "short", "close_long", "close_short", "hold"}


def _get_ai_config(strategy, doc=None) -> dict:
    """Resolve AI config: doc > strategy override > global defaults."""
    db = SessionLocal()
    try:
        sys_cfg = db.query(SystemConfig).first()

        doc_provider = getattr(getattr(doc, "ai", None), "provider", "") or ""
        doc_model = getattr(getattr(doc, "ai", None), "model", "") or ""
        doc_base_url = getattr(getattr(doc, "ai", None), "base_url", "") or ""

        provider = doc_provider or strategy.ai_provider or (
            sys_cfg.ai_default_provider if sys_cfg else "deepseek"
        )
        api_key = decrypt_value(strategy.ai_api_key_enc) if strategy.ai_api_key_enc else (
            decrypt_value(sys_cfg.ai_default_api_key_enc) if sys_cfg else ""
        )
        base_url = doc_base_url or strategy.ai_base_url or (
            sys_cfg.ai_default_base_url if sys_cfg else ""
        )
        model = doc_model or strategy.ai_model or (
            sys_cfg.ai_default_model if sys_cfg else "deepseek-chat"
        )

        return {
            "provider": provider,
            "api_key": api_key,
            "base_url": (base_url or "").rstrip("/"),
            "model": model,
        }
    finally:
        db.close()


def get_ai_info(strategy, doc=None) -> dict:
    """Resolved AI settings for logs/exports — never includes the API key."""
    cfg = _get_ai_config(strategy, doc)
    return {
        "provider": cfg["provider"],
        "model": cfg["model"],
        "base_url": cfg["base_url"],
    }


def call_ai(strategy, prompt: str, *, doc=None, account: str = "live") -> dict | None:
    """
    Call the AI model and parse the JSON response.
    Returns a dict with action/symbol/confidence/reasoning, or None on failure.
    """
    ai_cfg = _get_ai_config(strategy, doc)
    label = getattr(strategy, "slug", None) or strategy.id

    if not ai_cfg["base_url"]:
        logger.error("Strategy %s: AI base URL not configured", label)
        return None
    # Local models (Ollama/vLLM/LocalAI) legitimately have no API key.
    if ai_cfg["provider"] != "local" and not ai_cfg["api_key"]:
        logger.error("Strategy %s: AI API key not configured for provider '%s'",
                     label, ai_cfg["provider"])
        return None


    url = f"{ai_cfg['base_url']}/chat/completions"
    headers = {
        "Content-Type": "application/json",
    }
    if ai_cfg["api_key"]:
        headers["Authorization"] = f"Bearer {ai_cfg['api_key']}"
    payload = {
        "model": ai_cfg["model"],
        "messages": [
            {
                "role": "system",
                "content": "你是一个专业的加密货币交易分析师。你必须严格按照JSON格式返回分析结果，不要包含任何其他文字。"
            },
            {
                "role": "user",
                "content": prompt,
            }
        ],
        "temperature": 0.3,
        "max_tokens": 500,
    }

    try:
        transport = httpx.HTTPTransport(retries=2)
        # trust_env=False keeps a system-wide proxy from hijacking API calls.
        with httpx.Client(timeout=60.0, verify=False, transport=transport, trust_env=False) as client:
            resp = client.post(url, headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()

        content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
        logger.info("AI raw response for strategy %s (%s): %s", label, account, content[:300])

        return _parse_ai_response(content)

    except httpx.TimeoutException:
        logger.error("AI call timeout for strategy %s", label)
        return None
    except httpx.HTTPStatusError as e:
        logger.error("AI HTTP error for strategy %s: %s %s",
                     label, e.response.status_code, e.response.text[:200])
        return None
    except Exception as e:
        logger.error("AI call failed for strategy %s: %s", label, e)
        return None


def _parse_ai_response(content: str) -> dict | None:
    """Parse AI response to extract JSON decision."""
    # Try to extract JSON from the response
    # The AI might wrap it in ```json ... ``` or return plain JSON
    content = content.strip()

    # Remove markdown code blocks
    json_match = re.search(r'```(?:json)?\s*(\{.*?\})\s*```', content, re.DOTALL)
    if json_match:
        content = json_match.group(1)
    else:
        # Try to find a JSON object directly
        json_match = re.search(r'\{[^{}]*"action"[^{}]*\}', content, re.DOTALL)
        if json_match:
            content = json_match.group(0)

    try:
        result = json.loads(content)
    except json.JSONDecodeError:
        logger.error(f"Failed to parse AI JSON: {content[:200]}")
        return None

    # Validate required fields
    action = str(result.get("action", "")).lower().strip()
    if action not in VALID_ACTIONS:
        logger.error("Invalid action '%s' from AI", action)
        return None

    try:
        confidence = int(float(result.get("confidence", 0) or 0))
    except (TypeError, ValueError):
        confidence = 0
    confidence = max(0, min(100, confidence))

    return {
        "action": action,
        "symbol": result.get("symbol", ""),
        "confidence": confidence,
        "reasoning": str(result.get("reasoning", "")),
        "tp_price": result.get("tp_price"),   # None when hold/close
        "sl_price": result.get("sl_price"),   # None when hold/close
    }
