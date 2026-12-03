# -*- coding: utf-8 -*-
"""Vercel entrypoint: Telegram holdings ingest + GitHub Actions dispatch.

Running the full analysis pipeline inside a serverless invocation does not fit
the platform limits. Measured on 2026-12-02: the run reached the 300s ceiling
while still working on the market review plus the first stock, so no report was
produced.

This entrypoint therefore:

* receives position screenshots from Telegram, reads them with the configured
  vision model and keeps the parsed holdings in Upstash Redis (serverless has
  no persistent disk), and
* dispatches ``.github/workflows/00-daily-analysis.yml`` through the GitHub REST
  API, passing the stored holdings so the analysis can attach them.

The analysis itself runs on GitHub Actions, which has no comparable duration
limit and keeps its own run history and artifacts.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import httpx
from fastapi import FastAPI, HTTPException, Query, Request

logger = logging.getLogger(__name__)

_GITHUB_API = "https://api.github.com"
_TELEGRAM_API = "https://api.telegram.org"
_DEFAULT_WORKFLOW_FILE = "00-daily-analysis.yml"
_DEFAULT_REF = "main"

_HOLDINGS_KV_KEY = "portfolio:holdings:latest"
_UPDATE_KV_TTL_SECONDS = 86400
_INFLIGHT_KV_TTL_SECONDS = 180
_MAX_IMAGE_BYTES = 5 * 1024 * 1024
_MAX_DISPATCH_PAYLOAD_CHARS = 60000
_MAX_REPLY_HOLDINGS = 8


# ---------------------------------------------------------------- settings
def _env(name: str) -> str:
    return (os.getenv(name) or "").strip()


def _setting(name: str) -> str:
    """Return a required setting, failing loudly instead of dispatching nowhere."""
    value = _env(name)
    if not value:
        raise HTTPException(status_code=500, detail=f"Missing required setting: {name}")
    return value


def _verify_cron_auth(request: Request) -> None:
    """Validate Authorization: Bearer <CRON_SECRET> on the scheduled trigger.

    ``?token=<CRON_SECRET>`` is accepted as well so the dispatch can be started
    from a browser or phone that cannot set headers; it is the same long random
    secret.
    """
    cron_secret = _env("CRON_SECRET")
    if not cron_secret:
        raise HTTPException(status_code=401, detail="Unauthorized")
    if hmac.compare_digest(request.headers.get("authorization", ""), f"Bearer {cron_secret}"):
        return
    if hmac.compare_digest(request.query_params.get("token", ""), cron_secret):
        return
    raise HTTPException(status_code=401, detail="Unauthorized")


# ---------------------------------------------------------------- KV store
def _kv_endpoint() -> Tuple[str, str]:
    """Resolve the Redis REST endpoint.

    Accepts either direct Upstash variables (``UPSTASH_REDIS_REST_*``) or the
    names injected by the Vercel Upstash/KV integration (``KV_REST_API_URL`` /
    ``KV_REST_API_TOKEN``); both point at the same Upstash REST API.
    """
    url = _env("UPSTASH_REDIS_REST_URL") or _env("KV_REST_API_URL")
    token = _env("UPSTASH_REDIS_REST_TOKEN") or _env("KV_REST_API_TOKEN")
    return url.rstrip("/"), token


def kv_configured() -> bool:
    url, token = _kv_endpoint()
    return bool(url and token)


def _kv_command(parts: List[str]) -> Any:
    """Run one Redis command through the Upstash REST pipeline API."""
    url, token = _kv_endpoint()
    if not url or not token:
        raise RuntimeError("KV is not configured (UPSTASH_REDIS_REST_URL/TOKEN)")
    try:
        response = httpx.post(
            f"{url}/pipeline",
            json=[parts],
            headers={"Authorization": f"Bearer {token}"},
            timeout=10.0,
        )
        response.raise_for_status()
        payload = response.json()
    except httpx.HTTPError as exc:
        logger.error("KV request failed: %s", type(exc).__name__)
        raise RuntimeError(f"KV request failed: {type(exc).__name__}") from None

    item = payload[0] if isinstance(payload, list) and payload else payload
    if isinstance(item, dict) and item.get("error"):
        raise RuntimeError(str(item["error"]))
    return item.get("result") if isinstance(item, dict) else item


def _kv_set(key: str, value: str) -> None:
    _kv_command(["SET", key, value])


def _kv_set_ex(key: str, value: str, ttl_seconds: int) -> None:
    _kv_command(["SET", key, value, "EX", str(ttl_seconds)])


def _kv_set_if_absent(key: str, value: str, ttl_seconds: int) -> bool:
    result = _kv_command(["SET", key, value, "EX", str(ttl_seconds), "NX"])
    return bool(result)


def _kv_get(key: str) -> Optional[str]:
    result = _kv_command(["GET", key])
    return result if isinstance(result, str) else None


def _kv_delete(key: str) -> None:
    _kv_command(["DEL", key])


def save_holdings(payload: Dict[str, Any]) -> None:
    _kv_set(_HOLDINGS_KV_KEY, json.dumps(payload, ensure_ascii=False))


def load_holdings() -> Optional[Dict[str, Any]]:
    if not kv_configured():
        return None
    raw = _kv_get(_HOLDINGS_KV_KEY)
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        logger.warning("Stored holdings payload is not valid JSON; ignoring")
        return None
    return payload if isinstance(payload, dict) else None


# ---------------------------------------------------------------- ingest
def _detect_mime(data: bytes) -> Optional[str]:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    return None


def _extract_holdings(image_bytes: bytes, mime_type: str) -> List[Dict[str, Any]]:
    """Parse a holdings screenshot (indirection keeps the cold path import small)."""
    from src.services.portfolio_position_import import extract_positions_from_image

    return extract_positions_from_image(image_bytes, mime_type)


def _build_payload(rows: List[Dict[str, Any]], source: str = "telegram") -> Dict[str, Any]:
    from src.services.portfolio_position_import import build_holdings_payload

    return build_holdings_payload(rows, source=source)


def _telegram_token() -> str:
    token = _env("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not configured")
    return token


def _telegram_call(method: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    token = _telegram_token()
    try:
        response = httpx.post(
            f"{_TELEGRAM_API}/bot{token}/{method}",
            json=payload,
            timeout=20.0,
        )
        response.raise_for_status()
        data = response.json()
    except httpx.HTTPError as exc:
        logger.error("Telegram %s failed: %s", method, type(exc).__name__)
        raise RuntimeError(f"Telegram {method} failed: {type(exc).__name__}") from None
    if not isinstance(data, dict) or not data.get("ok"):
        raise RuntimeError(f"Telegram {method} returned an error")
    return data


def _send_message(chat_id: Any, text: str) -> None:
    _telegram_call(
        "sendMessage",
        {"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
    )


def _download_photo(file_id: str) -> bytes:
    data = _telegram_call("getFile", {"file_id": file_id})
    file_path = ((data.get("result") or {}) or {}).get("file_path")
    if not file_path:
        raise RuntimeError("Telegram getFile returned no file_path")

    token = _telegram_token()
    try:
        response = httpx.get(
            f"{_TELEGRAM_API}/file/bot{token}/{file_path}",
            timeout=30.0,
        )
        response.raise_for_status()
    except httpx.HTTPError as exc:
        logger.error("Telegram file download failed: %s", type(exc).__name__)
        raise RuntimeError("Telegram file download failed") from None

    content = response.content
    if not content:
        raise RuntimeError("Downloaded image is empty")
    if len(content) > _MAX_IMAGE_BYTES:
        raise RuntimeError("图片超过 5MB，请压缩后重试")
    return content


def _allowed_chat(chat_id: Any) -> bool:
    allowed = _env("TELEGRAM_INGEST_CHAT_IDS")
    if not allowed:
        return True
    return str(chat_id) in {item.strip() for item in allowed.split(",") if item.strip()}


def _summarize(payload: Dict[str, Any]) -> str:
    holdings = payload.get("holdings") or []
    lines = [f"已更新 {len(holdings)} 条持仓（{payload.get('as_of')}）："]
    for item in holdings[:_MAX_REPLY_HOLDINGS]:
        name = f" {item['name']}" if item.get("name") else ""
        cost = item.get("avg_cost", item.get("cost_price"))
        lines.append(
            f"· {item['symbol']}{name} {item['quantity']:g} 股 @ {cost:g}"
        )
    if len(holdings) > _MAX_REPLY_HOLDINGS:
        lines.append(f"… 其余 {len(holdings) - _MAX_REPLY_HOLDINGS} 条已保存")
    lines.append("每日分析会自动带上这些持仓。发送 /holdings 可查看当前快照。")
    return "\n".join(lines)


def _handle_holdings_command(chat_id: Any) -> None:
    payload = load_holdings()
    if not payload:
        _send_message(chat_id, "当前还没有持仓快照。直接把东方财富持仓截图发给我即可。")
        return
    _send_message(chat_id, _summarize(payload))


def _friendly_ingest_error(exc: Exception) -> str:
    """Translate the common upstream failures into an actionable chat reply."""
    name = type(exc).__name__.lower()
    text = str(exc)
    lowered = text.lower()
    if "serviceunavailable" in name or "503" in text or "overloaded" in lowered:
        return "模型服务繁忙（上游 503），请 10 秒后重发这张截图"
    if "timeout" in name or "timed out" in lowered or "timeout" in lowered:
        return "模型响应超时，请重发一次；仍失败就把截图裁小"
    if "quota" in lowered or "429" in text:
        return "模型额度或频率受限，请稍后再试"
    return text[:300]


def _handle_photo(message: Dict[str, Any]) -> None:
    chat_id = (message.get("chat") or {}).get("id")
    if not _allowed_chat(chat_id):
        logger.warning("Rejected Telegram ingest from unauthorized chat")
        _send_message(chat_id, "未授权：该会话不在 TELEGRAM_INGEST_CHAT_IDS 白名单内。")
        return

    photos = message.get("photo") or []
    if not photos:
        _send_message(chat_id, "没有收到图片，请直接发送持仓截图（不要用文件形式）。")
        return

    update_id = message.get("message_id")
    done_key = f"portfolio:telegram:done:{update_id}"
    if _kv_get(done_key):
        logger.info("Telegram update %s was already processed", update_id)
        return

    inflight_key = f"portfolio:telegram:inflight:{update_id}"
    if not _kv_set_if_absent(inflight_key, "1", _INFLIGHT_KV_TTL_SECONDS):
        logger.info("Telegram update %s is already being processed", update_id)
        return

    try:
        image_bytes = _download_photo(photos[-1]["file_id"])
        mime_type = _detect_mime(image_bytes)
        if not mime_type:
            _send_message(chat_id, "无法识别图片格式，请发送 PNG/JPEG/WEBP 截图。")
            return

        rows = _extract_holdings(image_bytes, mime_type)
        if not rows:
            _send_message(chat_id, "没有识别到持仓。请确认截图是持仓列表页，包含数量与成本价。")
            return

        payload = _build_payload(rows)
        save_holdings(payload)
        _kv_set_ex(done_key, "1", _UPDATE_KV_TTL_SECONDS)
        _send_message(chat_id, _summarize(payload))
    except Exception as exc:
        logger.error("Telegram ingest failed: %s", type(exc).__name__)
        _send_message(chat_id, f"识别失败：{_friendly_ingest_error(exc)}")
    finally:
        _kv_delete(inflight_key)


# ---------------------------------------------------------------- dispatch
def _dispatch_daily_analysis(force_run: bool) -> Dict[str, Any]:
    """Trigger the analysis workflow on GitHub Actions."""
    token = _setting("GITHUB_DISPATCH_TOKEN")
    repository = _setting("GITHUB_REPOSITORY")
    workflow_file = _env("GITHUB_WORKFLOW_FILE") or _DEFAULT_WORKFLOW_FILE
    ref = _env("GITHUB_DISPATCH_REF") or _DEFAULT_REF

    inputs: Dict[str, Any] = {"mode": "full", "force_run": force_run}
    holdings = load_holdings() if kv_configured() else None
    holdings_json = json.dumps(holdings, ensure_ascii=False) if holdings else ""
    if holdings_json and len(holdings_json) <= _MAX_DISPATCH_PAYLOAD_CHARS:
        inputs["holdings_json"] = holdings_json
    elif holdings_json:
        logger.warning("Stored holdings exceed the dispatch input limit; dispatching without them")

    url = f"{_GITHUB_API}/repos/{repository}/actions/workflows/{workflow_file}/dispatches"
    payload = {"ref": ref, "inputs": inputs}
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    try:
        response = httpx.post(url, json=payload, headers=headers, timeout=15.0)
    except httpx.HTTPError as exc:
        logger.error("GitHub dispatch request failed: %s", type(exc).__name__)
        raise HTTPException(
            status_code=502,
            detail=f"GitHub dispatch request failed: {type(exc).__name__}",
        ) from None

    # The GitHub dispatches endpoint answers 204 No Content on success.
    if response.status_code != 204:
        logger.error("GitHub dispatch rejected with HTTP %s", response.status_code)
        raise HTTPException(
            status_code=502,
            detail=f"GitHub dispatch rejected with HTTP {response.status_code}",
        )

    dispatched_at = datetime.now(timezone.utc).isoformat()
    logger.info(
        "Dispatched %s on %s@%s at %s", workflow_file, repository, ref, dispatched_at
    )
    return {
        "status": "dispatched",
        "repository": repository,
        "workflow": workflow_file,
        "ref": ref,
        "force_run": force_run,
        "holdings_attached": bool(inputs.get("holdings_json")),
        "dispatched_at": dispatched_at,
        "runs_url": f"https://github.com/{repository}/actions/workflows/{workflow_file}",
    }


app = FastAPI(
    title="Daily Stock Analysis (Vercel trigger)",
    version="2.1.0",
)


@app.get("/")
def root() -> Dict[str, Any]:
    """Return service metadata without exposing secrets."""
    holdings = load_holdings() if kv_configured() else None
    return {
        "service": "daily_stock_analysis",
        "status": "ok",
        "role": "Telegram holdings ingest + dispatches the analysis workflow on GitHub Actions",
        "repository": _env("GITHUB_REPOSITORY") or None,
        "workflow": _env("GITHUB_WORKFLOW_FILE") or _DEFAULT_WORKFLOW_FILE,
        "vercel_env": os.getenv("VERCEL_ENV", "local"),
        "kv_configured": kv_configured(),
        "holdings_count": len(holdings.get("holdings") or []) if holdings else 0,
        "holdings_as_of": holdings.get("as_of") if holdings else None,
    }


@app.get("/health")
@app.get("/api/health")
def health() -> Dict[str, str]:
    """Health check endpoint."""
    return {
        "status": "ok",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.api_route("/api/cron/daily-analysis", methods=["POST", "GET"])
def run_daily_analysis_cron(
    request: Request,
    force_run: bool = Query(default=False, description="Skip the trading-day check"),
) -> Dict[str, Any]:
    """Dispatch one full analysis run on GitHub Actions."""
    _verify_cron_auth(request)
    return _dispatch_daily_analysis(force_run)


@app.post("/api/telegram/webhook")
async def telegram_webhook(request: Request) -> Dict[str, Any]:
    """Receive a Telegram update; a photo updates the stored holdings."""
    secret = _env("TELEGRAM_WEBHOOK_SECRET")
    if not secret:
        raise HTTPException(status_code=503, detail="Telegram ingest is not configured")
    provided = request.headers.get("x-telegram-bot-api-secret-token", "")
    if not hmac.compare_digest(provided, secret):
        raise HTTPException(status_code=401, detail="Unauthorized")
    if not kv_configured():
        raise HTTPException(status_code=503, detail="KV is not configured")

    try:
        update = await request.json()
    except Exception:
        return {"ok": True}

    message = update.get("message") if isinstance(update, dict) else None
    if not isinstance(message, dict):
        return {"ok": True}

    chat_id = (message.get("chat") or {}).get("id")
    text = (message.get("text") or "").strip().lower()
    try:
        if message.get("photo"):
            _handle_photo(message)
        elif text in {"/holdings", "/positions", "/持仓"}:
            if _allowed_chat(chat_id):
                _handle_holdings_command(chat_id)
        elif text in {"/start", "/help"}:
            if _allowed_chat(chat_id):
                _send_message(
                    chat_id,
                    "把东方财富持仓截图直接发给我，我会识别并保存；发送 /holdings 查看当前快照。",
                )
    except Exception as exc:
        logger.error("Telegram webhook processing failed: %s", type(exc).__name__)
        try:
            _send_message(chat_id, f"处理失败：{exc}"[:600])
        except Exception:
            pass

    # Always acknowledge quickly so Telegram does not retry the update.
    return {"ok": True}
