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

import hashlib
import hmac
import html
import json
import logging
import os
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

logger = logging.getLogger(__name__)

# httpx logs every request URL at INFO, which would print the Telegram bot
# token (part of the API URL) into the runtime logs. Keep only warnings.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

_GITHUB_API = "https://api.github.com"
_TELEGRAM_API = "https://api.telegram.org"
_TELEGRAM_WEBHOOK_PATH = "/api/telegram/webhook"
_DEFAULT_WORKFLOW_FILE = "00-daily-analysis.yml"
_DEFAULT_REF = "main"

_HOLDINGS_KV_KEY = "portfolio:holdings:latest"
_TG_TRADES_KEY = "portfolio:tg:trades"
_TG_CASH_KEY = "portfolio:tg:cash"
_TG_DEFAULT_ACCOUNT_ID = 1
_HISTORY_INDEX_KEY = "history:index"
_HISTORY_RUN_PREFIX = "history:run:"
_HISTORY_RUN_TTL_SECONDS = 180 * 24 * 3600
_HISTORY_MAX_RUNS = 200
_HISTORY_MAX_BODY_BYTES = 512 * 1024
_HISTORY_SCHEMA_VERSION = 2
# v1 payloads (no outlook) stay readable so an older runner keeps working.
_HISTORY_SCHEMA_VERSIONS = (1, 2)
_QUANT_INDEX_KEY = "quant:index"
_QUANT_DAY_PREFIX = "quant:day:"
# Rotation snapshots keep their own day when the board data lags the factor day.
_QUANT_ROTATION_INDEX_KEY = "quant:rotation:index"
_QUANT_ROTATION_PREFIX = "quant:rotation:"
_QUANT_DAY_TTL_SECONDS = 400 * 24 * 3600
_QUANT_MAX_DAYS = 400
_QUANT_MAX_BODY_BYTES = 512 * 1024
_HISTORY_VIEW_COOKIE = "dsa_history_view"
_UPDATE_KV_TTL_SECONDS = 86400
_INFLIGHT_KV_TTL_SECONDS = 180
_MAX_IMAGE_BYTES = 5 * 1024 * 1024
_MAX_DISPATCH_PAYLOAD_CHARS = 60000
_MAX_REPLY_HOLDINGS = 8

# Telegram keeps one consumer per bot: the moment a local long-polling bot starts
# it calls deleteWebhook, so the serverless endpoint has to claim the stream back
# on its next cold start; failures are retried up to _WEBHOOK_MAX_ATTEMPTS.
_WEBHOOK_STATE: Dict[str, Any] = {"attempted": False, "registered": False, "url": None, "failures": 0}
_WEBHOOK_MAX_ATTEMPTS = 3
_WEBHOOK_TIMEOUT_SECONDS = 5.0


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


# ------------------------------------------------- KV ledger (text commands)
def _kv_hgetall(key: str) -> Dict[str, str]:
    raw = _kv_command(["HGETALL", key])
    if not isinstance(raw, list):
        return {}
    return {str(raw[i]): str(raw[i + 1]) for i in range(0, len(raw) - 1, 2)}


def _kv_hset_nx(key: str, field: str, value: str) -> bool:
    return bool(_kv_command(["HSETNX", key, field, value]))


def _kv_hdel(key: str, fields: List[str]) -> int:
    if not fields:
        return 0
    return int(_kv_command(["HDEL", key, *fields]) or 0)


def _load_tg_hash(key: str) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for raw in _kv_hgetall(key).values():
        try:
            row = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("Stored ledger row is not valid JSON; ignoring")
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _tg_trade_fingerprint(row: Dict[str, Any]) -> str:
    """Content identity of one fill (screenshots carry no broker trade id).

    Trade date, symbol, side, quantity and price must all match for two rows
    to be treated as the same fill. Rows missing any of them return an empty
    fingerprint and are never merged.
    """
    symbol = str(row.get("symbol") or "").strip().upper()
    side = str(row.get("side") or "").strip().lower()
    day = str(row.get("trade_date") or "").strip()
    try:
        quantity = round(float(row.get("quantity") or 0), 6)
        price = round(float(row.get("price") or 0), 4)
    except (TypeError, ValueError):
        return ""
    if not (symbol and side and day and quantity > 0 and price > 0):
        return ""
    return f"{day}|{symbol}|{side}|{quantity:g}|{price:.4f}"


def _dedupe_tg_trades(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Drop repeated fills stored under different fields and prune the KV hash.

    Older releases keyed screenshot trades by message id and row index, so an
    overlapping screenshot booked the same fill again under a new field. Keep
    the earliest booking of each fingerprint and delete the extra hash fields.
    Deletion is best-effort: a KV error still returns the deduplicated view.
    """
    ordered = sorted(
        rows,
        key=lambda row: (str(row.get("created_at") or ""), str(row.get("id") or "")),
    )
    kept: List[Dict[str, Any]] = []
    dropped: List[str] = []
    seen: set[str] = set()
    for row in ordered:
        fingerprint = _tg_trade_fingerprint(row)
        if fingerprint and fingerprint in seen:
            uid = str(row.get("id") or "")
            if uid:
                dropped.append(uid)
            continue
        if fingerprint:
            seen.add(fingerprint)
        kept.append(row)
    if dropped and kv_configured():
        try:
            removed = _kv_hdel(_TG_TRADES_KEY, dropped)
            logger.info("Pruned duplicate telegram trade(s) from the kv ledger: %d", removed)
        except RuntimeError as exc:
            logger.warning("Duplicate telegram trade cleanup deferred: %s", type(exc).__name__)
    return kept


def load_tg_trades() -> List[Dict[str, Any]]:
    """Return text-booked trades, newest first, with duplicate fills pruned."""
    rows = _load_tg_hash(_TG_TRADES_KEY)
    rows = _dedupe_tg_trades(rows)
    rows.sort(
        key=lambda row: (str(row.get("trade_date") or ""), str(row.get("id") or "")),
        reverse=True,
    )
    return rows


def load_tg_cash_events() -> List[Dict[str, Any]]:
    rows = _load_tg_hash(_TG_CASH_KEY)
    rows.sort(
        key=lambda row: (str(row.get("event_date") or ""), str(row.get("id") or "")),
        reverse=True,
    )
    return rows


def load_tg_ledger() -> Dict[str, Any]:
    """Derive cash/positions from the KV ledger on top of the photo snapshot.

    The photo snapshot is authoritative for positions as of ``as_of``; text
    trades dated after it are replayed on top, so both input paths compose
    instead of overwriting each other.
    """
    trades = load_tg_trades()
    cash_events = load_tg_cash_events()
    snapshot = load_holdings() or {}
    as_of = str(snapshot.get("as_of") or "")

    positions: Dict[str, Dict[str, Any]] = {}
    for item in snapshot.get("holdings") or []:
        symbol = str(item.get("symbol") or "").strip()
        if not symbol:
            continue
        positions[symbol] = {
            "symbol": symbol,
            "name": item.get("name") or "",
            "quantity": float(item.get("quantity") or 0),
            "avg_cost": float(item.get("avg_cost") or item.get("cost_price") or 0),
            "price": float(item.get("price") or 0),
        }

    for row in reversed(trades):
        symbol = str(row.get("symbol") or "").strip()
        if not symbol:
            continue
        trade_day = str(row.get("trade_date") or "")
        if as_of and trade_day and trade_day <= as_of:
            continue
        position = positions.setdefault(
            symbol,
            {"symbol": symbol, "name": "", "quantity": 0.0, "avg_cost": 0.0, "price": 0.0},
        )
        quantity = float(row.get("quantity") or 0)
        price = float(row.get("price") or 0)
        if str(row.get("side")) == "buy":
            total_cost = position["avg_cost"] * position["quantity"] + price * quantity
            position["quantity"] += quantity
            position["avg_cost"] = total_cost / position["quantity"] if position["quantity"] else 0.0
        else:
            position["quantity"] = max(0.0, position["quantity"] - quantity)

    live_positions = [row for row in positions.values() if row["quantity"] > 0]
    cash_total: Optional[float] = None
    if cash_events:
        cash_total = 0.0
        for row in cash_events:
            amount = float(row.get("amount") or 0)
            cash_total += amount if row.get("direction") == "in" else -amount
    return {
        "trades": trades,
        "cash_events": cash_events,
        "cash_total": cash_total,
        "positions": live_positions,
        "snapshot_as_of": as_of,
    }


class _KvLedger:
    """Duck-typed portfolio service backed by Upstash KV (serverless has no DB)."""

    def list_accounts(self, include_inactive: bool = False) -> List[Dict[str, Any]]:
        return [{"id": _TG_DEFAULT_ACCOUNT_ID, "name": "Telegram 台账"}]

    def get_portfolio_snapshot(
        self,
        account_id: Optional[int] = None,
        as_of: Optional[date] = None,
        read_only: bool = True,
    ) -> Dict[str, Any]:
        ledger = load_tg_ledger()
        positions = ledger["positions"]
        market_value = sum(
            row["quantity"] * (row["price"] or row["avg_cost"]) for row in positions
        )
        cash_total = ledger["cash_total"]
        return {
            "total_equity": None if cash_total is None else cash_total + market_value,
            "total_market_value": market_value,
            "total_cash": cash_total,
            "accounts": [
                {
                    "id": account_id or _TG_DEFAULT_ACCOUNT_ID,
                    "cash": cash_total,
                    "positions": [
                        {
                            "symbol": row["symbol"],
                            "quantity": row["quantity"],
                            "avg_cost": row["avg_cost"],
                        }
                        for row in positions
                    ],
                }
            ],
        }

    def record_trade(
        self,
        *,
        account_id: int,
        symbol: str,
        trade_date: date,
        side: str,
        quantity: float,
        price: float,
        trade_uid: Optional[str] = None,
        note: Optional[str] = None,
    ) -> Dict[str, Any]:
        from src.services.portfolio_service import PortfolioConflictError

        uid = trade_uid or f"tg-{side}-{symbol}-{trade_date}-{quantity}-{price}"
        row = {
            "id": uid,
            "account_id": account_id,
            "symbol": symbol,
            "trade_date": trade_date.isoformat(),
            "side": side,
            "quantity": float(quantity),
            "price": float(price),
            "note": note or "",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        fingerprint = _tg_trade_fingerprint(row)
        if fingerprint and any(
            _tg_trade_fingerprint(existing) == fingerprint for existing in load_tg_trades()
        ):
            raise PortfolioConflictError(f"duplicate trade: {fingerprint}")
        if not _kv_hset_nx(_TG_TRADES_KEY, uid, json.dumps(row, ensure_ascii=False)):
            raise PortfolioConflictError(f"duplicate trade_uid: {uid}")
        return {"id": uid}

    def record_cash_ledger(
        self,
        *,
        account_id: int,
        event_date: date,
        direction: str,
        amount: float,
        note: Optional[str] = None,
        event_uid: Optional[str] = None,
    ) -> Dict[str, Any]:
        from src.services.portfolio_service import PortfolioConflictError

        uid = event_uid or f"tg-cash-{direction}-{event_date}-{amount}"
        row = {
            "id": uid,
            "account_id": account_id,
            "event_date": event_date.isoformat(),
            "direction": direction,
            "amount": float(amount),
            "note": note or "",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        if not _kv_hset_nx(_TG_CASH_KEY, uid, json.dumps(row, ensure_ascii=False)):
            raise PortfolioConflictError(f"duplicate event_uid: {uid}")
        return {"id": uid}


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


def _extract_trades(image_bytes: bytes, mime_type: str) -> List[Dict[str, Any]]:
    """Parse a trade-record screenshot (indirection keeps the cold path import small)."""
    from src.services.portfolio_position_import import extract_trades_from_image

    return extract_trades_from_image(image_bytes, mime_type)


def _book_screenshot_trades(
    rows: List[Dict[str, Any]], chat_id: Any, message_id: Any
) -> str:
    """Book parsed trade rows into KV with a per-message idempotent uid."""
    from src.services.portfolio_service import PortfolioConflictError
    from src.services.portfolio_text_import import LedgerCommand, apply_text_command

    ledger = _KvLedger()
    booked: List[Dict[str, Any]] = []
    duplicates = 0

    for index, row in enumerate(rows):
        note = "Telegram 成交截图入账"
        if row.get("fee"):
            note = f"{note} 手续费{row['fee']:g}"
        command = LedgerCommand(
            kind="trade",
            side=row["side"],
            symbol=row["symbol"],
            quantity=row["quantity"],
            price=row["price"],
        )
        try:
            apply_text_command(
                ledger,
                command,
                account_id=_TG_DEFAULT_ACCOUNT_ID,
                trade_date=row.get("trade_date"),
                trade_uid=f"tg-img-{chat_id}-{message_id}-{index}",
                note=note,
            )
        except PortfolioConflictError:
            duplicates += 1
            continue
        booked.append(row)

    if not booked:
        return "这些成交之前已经入账过，没有新增记录。"

    lines = [f"已按成交记录入账 {len(booked)} 笔"]
    for row in booked:
        label = "买入" if row["side"] == "buy" else "卖出"
        when = row["trade_date"].isoformat() if row.get("trade_date") else "-"
        lines.append(
            f"{label} {row['symbol']} {row['quantity']:g}股 @ {row['price']:g}（{when}）"
        )
    if duplicates:
        lines.append(f"另有 {duplicates} 笔重复，已跳过")
    return "\n".join(lines)


def _build_payload(rows: List[Dict[str, Any]], source: str = "telegram") -> Dict[str, Any]:
    from src.services.portfolio_position_import import build_holdings_payload

    return build_holdings_payload(rows, source=source)


def _telegram_token() -> str:
    token = _env("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not configured")
    return token


def _telegram_call(method: str, payload: Dict[str, Any], timeout: float = 20.0) -> Dict[str, Any]:
    token = _telegram_token()
    try:
        response = httpx.post(
            f"{_TELEGRAM_API}/bot{token}/{method}",
            json=payload,
            timeout=timeout,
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


def _webhook_url() -> Optional[str]:
    """Return the public webhook URL, if this deployment can know its own host.

    ``VERCEL_URL`` is per-deployment and changes on every release, so the stable
    production domain must win when Vercel exposes it; otherwise a redeploy would
    leave Telegram posting to a dead host.
    """
    explicit = _env("TELEGRAM_WEBHOOK_URL")
    if explicit:
        return explicit.strip().rstrip("/")
    for name in ("VERCEL_PROJECT_PRODUCTION_URL", "VERCEL_URL"):
        host = _env(name)
        if host:
            return f"https://{host.rstrip('/')}{_TELEGRAM_WEBHOOK_PATH}"
    return None


def _webhook_payload(url: str) -> Dict[str, Any]:
    """Build the ``setWebhook`` payload without leaking the secret."""
    payload: Dict[str, Any] = {
        "url": url,
        "allowed_updates": ["message"],
        "drop_pending_updates": False,
    }
    secret = _env("TELEGRAM_WEBHOOK_SECRET")
    if secret:
        payload["secret_token"] = secret
    return payload


def _webhook_autoregister_enabled() -> bool:
    value = _env("TELEGRAM_AUTO_WEBHOOK") or "true"
    return value.strip().lower() not in {"0", "false", "no", "off"}


def ensure_telegram_webhook(force: bool = False) -> bool:
    """Claim the Telegram update stream for this deployment.

    A local polling bot calls ``deleteWebhook`` when it starts, which silently
    stops serverless ingest until somebody re-registers the URL by hand. Doing it
    here keeps the single consumer rule automatic. Never raises: a cold start must
    not fail because Telegram is unreachable.
    """
    state = _WEBHOOK_STATE
    if state["registered"] and not force:
        return True
    if not force and state["failures"] >= _WEBHOOK_MAX_ATTEMPTS:
        return False

    state["attempted"] = True
    state["registered"] = False

    if not _webhook_autoregister_enabled():
        return False
    url = _webhook_url()
    state["url"] = url
    if not _env("TELEGRAM_BOT_TOKEN") or not url:
        return False

    try:
        # Registration happens on the request path, so keep the wait short.
        _telegram_call("setWebhook", _webhook_payload(url), timeout=_WEBHOOK_TIMEOUT_SECONDS)
    except Exception as exc:
        state["failures"] += 1
        logger.error("Telegram setWebhook failed: %s", type(exc).__name__)
        return False

    state["failures"] = 0
    state["registered"] = True
    logger.info("Telegram webhook registered")
    return True


def _webhook_status() -> Dict[str, Any]:
    """Expose registration state without exposing the secret."""
    return {
        "attempted": bool(_WEBHOOK_STATE["attempted"]),
        "registered": bool(_WEBHOOK_STATE["registered"]),
        "url": _WEBHOOK_STATE["url"] or _webhook_url(),
        "auto": _webhook_autoregister_enabled(),
        "failures": int(_WEBHOOK_STATE["failures"]),
    }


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

        try:
            rows = _extract_holdings(image_bytes, mime_type)
        except Exception as exc:  # a trade list is not a position list: fall through
            logger.info(
                "Holdings parse skipped (%s); trying trade records",
                type(exc).__name__,
            )
            rows = []
        if not rows:
            trades = _extract_trades(image_bytes, mime_type)
            if trades:
                _kv_set_ex(done_key, "1", _UPDATE_KV_TTL_SECONDS)
                _send_message(chat_id, _book_screenshot_trades(trades, chat_id, update_id))
                return
            _send_message(
                chat_id,
                "没有识别到持仓或成交记录。请确认截图是持仓列表页（含数量与成本价）"
                "或成交记录页（含成交价与数量）。",
            )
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


# ---------------------------------------------------- text command ingest
def _handle_text_command(message: Dict[str, Any]) -> None:
    """Book a text trade/cash command straight into the KV ledger.

    Runs entirely on Vercel: no local database, no proxy, no home machine.
    Idempotency comes from ``HSETNX`` on ``tg-<chat>-<message_id>``, so a
    Telegram retry (or the same message arriving twice) never double-books.
    """
    from src.services.portfolio_service import PortfolioConflictError
    from src.services.portfolio_text_import import (
        HELP_TEXT,
        apply_text_command,
        parse_text_command,
    )

    chat_id = (message.get("chat") or {}).get("id")
    if not _allowed_chat(chat_id):
        logger.warning("Rejected Telegram text from unauthorized chat")
        _send_message(chat_id, "未授权：该会话不在 TELEGRAM_INGEST_CHAT_IDS 白名单内。")
        return

    text = (message.get("text") or "").strip()
    command = parse_text_command(text)
    if command is None:
        _send_message(chat_id, "没看懂这条消息。\n\n" + HELP_TEXT)
        return

    uid = f"tg-{chat_id}-{message.get('message_id')}"
    try:
        result = apply_text_command(
            _KvLedger(),
            command,
            account_id=_TG_DEFAULT_ACCOUNT_ID,
            trade_uid=uid,
            event_uid=uid,
        )
    except PortfolioConflictError:
        _send_message(chat_id, "这条消息已经入账过，未重复写入。")
        return
    except ValueError as exc:
        _send_message(chat_id, f"入账失败：{exc}\n\n{HELP_TEXT}")
        return
    _send_message(chat_id, result.get("reply") or "已入账。")


# ------------------------------------------------------- history archive
def _history_run_key(run_id: str) -> str:
    return f"{_HISTORY_RUN_PREFIX}{run_id}"


def _verify_history_sync(request: Request) -> None:
    token = _env("HISTORY_SYNC_TOKEN")
    if not token:
        raise HTTPException(status_code=503, detail="History archive is not configured")
    provided = request.headers.get("authorization", "")
    if not hmac.compare_digest(provided, f"Bearer {token}"):
        raise HTTPException(status_code=401, detail="Unauthorized")


def _verify_history_view(request: Request) -> None:
    token = _env("HISTORY_VIEW_TOKEN")
    if not token:
        raise HTTPException(status_code=503, detail="History page is not configured")
    provided = request.query_params.get("token", "")
    cookie = request.cookies.get(_HISTORY_VIEW_COOKIE, "")
    if not (hmac.compare_digest(provided, token) or hmac.compare_digest(cookie, token)):
        if provided or cookie:
            logger.warning(
                "History view auth failed (query token %d chars, cookie %d chars)",
                len(provided),
                len(cookie),
            )
        raise HTTPException(status_code=403, detail="Forbidden")


def save_history_run(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Store one run payload and keep the index bounded."""
    run_id = str(payload.get("run_id") or "").strip()[:64]
    records = payload.get("records")
    if not run_id or not isinstance(records, list):
        raise ValueError("run_id and records are required")
    body = json.dumps(payload, ensure_ascii=False)
    _kv_set_ex(_history_run_key(run_id), body, _HISTORY_RUN_TTL_SECONDS)
    score = datetime.now(timezone.utc).timestamp()
    _kv_command(["ZADD", _HISTORY_INDEX_KEY, str(score), run_id])
    _kv_command(
        ["ZREMRANGEBYRANK", _HISTORY_INDEX_KEY, "0", str(-(_HISTORY_MAX_RUNS + 1))]
    )
    return {"run_id": run_id, "records": len(records)}


def save_quant_snapshot(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Store one day of quant factor history exported by the Actions job."""
    trade_date = str(payload.get("trade_date") or "").strip()[:10]
    factors = payload.get("factors")
    forecasts = payload.get("forecasts")
    rotation = payload.get("rotation")
    if not trade_date or not isinstance(factors, list):
        raise ValueError("trade_date and factors are required")
    try:
        datetime.strptime(trade_date, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError("trade_date must be YYYY-MM-DD") from exc
    rotation_rows = [item for item in rotation or [] if isinstance(item, dict)]
    rotation_date = str(payload.get("rotation_date") or "").strip()[:10]
    if not rotation_date:
        rotation_date = trade_date
    else:
        try:
            datetime.strptime(rotation_date, "%Y-%m-%d")
        except ValueError as exc:
            raise ValueError("rotation_date must be YYYY-MM-DD") from exc
    body = json.dumps(
        {
            "trade_date": trade_date,
            "generated_at": payload.get("generated_at"),
            "commit": payload.get("commit"),
            "factors": factors,
            "forecasts": forecasts if isinstance(forecasts, list) else [],
            # Same-day rotation stays embedded so older readers keep working;
            # a lagging board day is stored under its own key instead.
            "rotation": rotation_rows if rotation_date == trade_date else [],
        },
        ensure_ascii=False,
    )
    _kv_set_ex(f"{_QUANT_DAY_PREFIX}{trade_date}", body, _QUANT_DAY_TTL_SECONDS)
    score = datetime.strptime(trade_date, "%Y-%m-%d").toordinal()
    _kv_command(["ZADD", _QUANT_INDEX_KEY, str(score), trade_date])
    _kv_command(["ZREMRANGEBYRANK", _QUANT_INDEX_KEY, "0", str(-(_QUANT_MAX_DAYS + 1))])
    if rotation_rows:
        rotation_body = json.dumps(
            {"trade_date": rotation_date, "rotation": rotation_rows},
            ensure_ascii=False,
        )
        _kv_set_ex(
            f"{_QUANT_ROTATION_PREFIX}{rotation_date}",
            rotation_body,
            _QUANT_DAY_TTL_SECONDS,
        )
        rotation_score = datetime.strptime(rotation_date, "%Y-%m-%d").toordinal()
        _kv_command(["ZADD", _QUANT_ROTATION_INDEX_KEY, str(rotation_score), rotation_date])
        _kv_command(
            [
                "ZREMRANGEBYRANK",
                _QUANT_ROTATION_INDEX_KEY,
                "0",
                str(-(_QUANT_MAX_DAYS + 1)),
            ]
        )
    return {
        "trade_date": trade_date,
        "factors": len(factors),
        "forecasts": len(forecasts or []),
        "rotation": len(rotation_rows),
        "rotation_date": rotation_date if rotation_rows else "",
    }


def load_quant_series(code: str, limit: int = 60) -> List[Dict[str, Any]]:
    """Return one instrument's stored factor rows, oldest first."""
    wanted = (code or "").strip()
    if not wanted:
        return []
    days = _kv_command(["ZREVRANGE", _QUANT_INDEX_KEY, "0", str(max(1, int(limit)) - 1)]) or []
    days = [item for item in days if isinstance(item, str) and item]
    if not days:
        return []
    raws = _kv_command(["MGET", *[f"{_QUANT_DAY_PREFIX}{item}" for item in days]]) or []
    rows: List[Dict[str, Any]] = []
    for raw in raws:
        if not isinstance(raw, str) or not raw:
            continue
        try:
            snapshot = json.loads(raw)
        except json.JSONDecodeError:
            continue
        for factor in snapshot.get("factors") or []:
            if isinstance(factor, dict) and str(factor.get("code")) == wanted:
                rows.append(factor)
    rows.sort(key=lambda item: str(item.get("trade_date") or ""))
    return rows


def load_history_runs(limit: int = 20) -> List[Dict[str, Any]]:
    ids = _kv_command(["ZREVRANGE", _HISTORY_INDEX_KEY, "0", str(max(0, limit - 1))]) or []
    ids = [item for item in ids if isinstance(item, str) and item]
    if not ids:
        return []
    values = _kv_command(["MGET", *[_history_run_key(item) for item in ids]]) or []
    runs: List[Dict[str, Any]] = []
    for run_id, raw in zip(ids, values):
        if not isinstance(raw, str) or not raw:
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            data["_run_id"] = run_id
            runs.append(data)
    return runs


def _fmt(value: Any, suffix: str = "") -> str:
    if value is None or value == "":
        return "-"
    if isinstance(value, float):
        return f"{value:g}{suffix}"
    return f"{html.escape(str(value))}{suffix}"


def _score_of(item: Dict[str, Any]) -> Any:
    """Return the composite factor score from either archive or dashboard payloads."""
    score = item.get("composite_score")
    if score is None:
        score = item.get("quant_composite_score")
    return score


def _outlook_cell(record: Dict[str, Any]) -> str:
    """Render the stored one-month probability as a compact cell."""
    outlook = record.get("outlook")
    if not isinstance(outlook, dict):
        return "-"
    probabilities = outlook.get("probabilities")
    if not isinstance(probabilities, dict):
        return "-"
    up = _fmt_up(probabilities.get("up"))
    if up is None:
        return "-"
    flat = _fmt_up(probabilities.get("flat"))
    down = _fmt_up(probabilities.get("down"))
    parts = [f"多{up:.0f}%"]
    if flat is not None:
        parts.append(f"震{flat:.0f}%")
    if down is not None:
        parts.append(f"空{down:.0f}%")
    return html.escape(" / ".join(parts))


def _fmt_up(value: Any) -> Optional[float]:
    """Return a 0-100 probability percentage, or None when unusable."""
    try:
        if value is None or isinstance(value, bool):
            return None
        number = float(value) * 100.0
    except (TypeError, ValueError):
        return None
    return number if 0.0 <= number <= 100.0 else None


def _history_rows_html(records: List[Dict[str, Any]]) -> str:
    rows: List[str] = []
    for record in records:
        technical = record.get("technical") if isinstance(record.get("technical"), dict) else {}
        trend = technical.get("trend_status") if isinstance(technical.get("trend_status"), dict) else {}
        volume = technical.get("volume_analysis") if isinstance(technical.get("volume_analysis"), dict) else {}
        chip = technical.get("chip_structure") if isinstance(technical.get("chip_structure"), dict) else {}
        quant = record.get("quant") if isinstance(record.get("quant"), dict) else {}
        action = record.get("action_label") or record.get("operation_advice")
        rows.append(
            "<tr>"
            f"<td>{_fmt((record.get('created_at') or '')[5:16])}</td>"
            f"<td>{_fmt(record.get('code'))}</td>"
            f"<td>{_fmt(record.get('name'))}</td>"
            f"<td>{_fmt(record.get('trend_prediction'))}</td>"
            f"<td>{_fmt(record.get('sentiment_score'))}</td>"
            f"<td>{_fmt(action)}</td>"
            f"<td>{_fmt(trend.get('ma_alignment'))}</td>"
            f"<td>{_fmt(volume.get('volume_ratio'))}</td>"
            f"<td>{_fmt(chip.get('chip_health'))}</td>"
            f"<td>{_fmt(quant.get('atr_pct'), '%')}</td>"
            f"<td>{_fmt(quant.get('max_drawdown_60_pct'), '%')}</td>"
            f"<td>{_outlook_cell(record)}</td>"
            f"<td class='pos'>{_fmt(record.get('position_advice'))}</td>"
            "</tr>"
        )
    return "".join(rows)


_BASE_CSS = """body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;margin:0;padding:16px;background:#f6f7f9;color:#1f2328}
h1{font-size:18px;margin:0 0 12px}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:12px}
.chip{display:inline-block;padding:4px 8px;border-radius:6px;background:#fff;border:1px solid #d0d7de;color:#1f2328;text-decoration:none;font-size:12px}
.chip.active{border-color:#1f6feb;background:#ddeaff}
.filter{display:flex;gap:6px;margin-bottom:10px}
.filter input{flex:1;padding:6px;border:1px solid #d0d7de;border-radius:6px;font-size:12px}
.filter button{padding:6px 10px;border-radius:6px;border:1px solid #1f6feb;background:#1f6feb;color:#fff;font-size:12px}
.wrap{overflow-x:auto;background:#fff;border:1px solid #d0d7de;border-radius:8px}
table{border-collapse:collapse;width:100%;font-size:12px;white-space:nowrap}
th,td{padding:6px 8px;border-bottom:1px solid #eaeef2;text-align:left}
th{background:#f6f8fa;font-weight:600}
td.pos{max-width:260px;overflow:hidden;text-overflow:ellipsis}
.empty{color:#57606a;font-size:13px}
.meta{color:#57606a;font-size:12px}
.legend{background:#fff;border:1px solid #d0d7de;border-radius:8px;padding:8px 12px;margin-bottom:10px;font-size:12px}
.legend summary{cursor:pointer;color:#1f6feb;font-weight:600}
.legend dl{margin:6px 0 0}
.legend dt{font-weight:600;margin-top:6px}
.legend dd{margin:0;color:#57606a}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:8px;margin-bottom:12px}
.card{background:#fff;border:1px solid #d0d7de;border-radius:8px;padding:10px 12px}
.card .k{font-size:12px;color:#57606a}
.card .v{font-size:20px;font-weight:600;margin:2px 0}
h2{font-size:15px;margin:18px 0 8px}
.spark{background:#fff;border:1px solid #d0d7de;border-radius:8px;padding:8px;margin-bottom:10px}
.up{color:#d1242f}
.down{color:#1a7f37}
.flat{color:#57606a}
.error{background:#fff1f0;border:1px solid #ffcec7;border-radius:8px;padding:8px 12px;color:#b42318;font-size:12px}
code{background:#eef1f4;border-radius:4px;padding:1px 4px;font-size:12px}
"""


def _analytics_tags() -> str:
    """Vercel Web Analytics + Speed Insights snippets.

    Vercel proxies both scripts only after the feature is switched on for the
    project; off Vercel (local backend, tablet) they would just 404, so they are
    emitted only when the platform sets ``VERCEL``.
    """
    if not os.getenv("VERCEL"):
        return ""
    return (
        '<script defer src="/_vercel/insights/script.js"></script>'
        '<script defer src="/_vercel/speed-insights/script.js"></script>'
    )


_HISTORY_LEGEND = """<details class='legend'>
<summary>指标说明</summary>
<dl>
<dt>趋势</dt><dd>技术面趋势判断（多头 / 震荡 / 空头），由均线排列与动量综合得出。</dd>
<dt>评分</dt><dd>综合情绪评分（0-100），越高越偏多，40 以下偏谨慎。</dd>
<dt>建议</dt><dd>当日操作建议（买入 / 持有 / 观望 / 减仓等），来自决策护栏后的结论。</dd>
<dt>均线</dt><dd>均线排列状态（多头排列 / 空头排列 / 纠缠），反映短中期持仓成本关系。</dd>
<dt>量比</dt><dd>当日成交量 ÷ 过去 5 日平均成交量；大于 1 为放量，小于 1 为缩量。</dd>
<dt>筹码</dt><dd>筹码集中度健康度（集中 / 发散 / 不可用），由筹码分布数据计算；未启用数据源时显示不可用。</dd>
<dt>ATR</dt><dd>平均真实波幅（Average True Range）占价格百分比：近 14 日真实波幅均值 ÷ 现价，衡量波动幅度与风险，数值越大波动越剧烈，常作止损距离参考。</dd>
<dt>60日回撤</dt><dd>现价相对近 60 日最高价的跌幅百分比，衡量阶段回撤深度。</dd>
<dt>展望</dt><dd>未来 20 个交易日的三情景概率（偏多 / 震荡 / 偏空），由量化因子确定性推导，附支撑阻力与触发、失效条件；不等于确定性预测。</dd>
<dt>持仓</dt><dd>该股在持仓台账中的持仓数量 / 成本 / 浮盈，仅持仓股票显示。</dd>
</dl>
<p class='meta'>显示 “-” 表示该指标本次不可用，不会用 0 或估算值代替。</p>
</details>"""


def _history_block(
    runs: List[Dict[str, Any]],
    selected: Optional[Dict[str, Any]],
    code_filter: str,
) -> str:
    """Render the archive section shared by the merged page's history tab."""
    run_links = "".join(
        "<a class='chip{active}' href='?tab=history&run={run_id}{code}'>{label}</a>".format(
            active=" active" if selected and run.get("_run_id") == selected.get("_run_id") else "",
            run_id=html.escape(str(run.get("_run_id") or "")),
            code=f"&code={html.escape(code_filter)}" if code_filter else "",
            label=html.escape(
                f"{(run.get('generated_at') or '')[:16].replace('T', ' ')} · "
                f"#{html.escape(str(run.get('run_number') or '?'))} · "
                f"{len(run.get('records') or [])} 条"
            ),
        )
        for run in runs
    )
    records = (selected or {}).get("records") or []
    if code_filter:
        needle = code_filter.strip().lower()
        records = [
            record
            for record in records
            if needle in str(record.get("code") or "").lower()
            or needle in str(record.get("name") or "").lower()
        ]
    if not runs:
        return "<p class='empty'>还没有归档记录。每日分析完成后会自动同步到这里。</p>"
    return (
        f"<div class='chips'>{run_links}</div>"
        "<form method='get' class='filter'>"
        "<input type='hidden' name='tab' value='history'>"
        f"<input type='hidden' name='run' value='{html.escape(str((selected or {}).get('_run_id') or ''))}'>"
        "<input name='code' placeholder='按代码/名称筛选' "
        f"value='{html.escape(code_filter)}'><button>筛选</button></form>"
        "<div class='wrap'><table><thead><tr>"
        "<th>时间</th><th>代码</th><th>名称</th><th>趋势</th><th>评分</th><th>建议</th>"
        "<th>均线</th><th>量比</th><th>筹码</th><th>ATR</th><th>60日回撤</th><th>展望</th><th>持仓</th>"
        "</tr></thead><tbody>"
        f"{_history_rows_html(records[:200])}"
        "</tbody></table></div>"
        f"<p class='meta'>共 {len(records)} 条（最多显示 200 条）</p>"
    )


# ---------------------------------------------------------------- dispatch
def _dispatch_daily_analysis(force_run: bool, mode: str = "full") -> Dict[str, Any]:
    """Trigger the analysis workflow on GitHub Actions."""
    token = _setting("GITHUB_DISPATCH_TOKEN")
    repository = _setting("GITHUB_REPOSITORY")
    workflow_file = _env("GITHUB_WORKFLOW_FILE") or _DEFAULT_WORKFLOW_FILE
    ref = _env("GITHUB_DISPATCH_REF") or _DEFAULT_REF

    inputs: Dict[str, Any] = {"mode": mode, "force_run": force_run}
    holdings = load_holdings() if kv_configured() and mode == "full" else None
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
        "mode": mode,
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
        "telegram_webhook": _webhook_status(),
        "holdings_count": len(holdings.get("holdings") or []) if holdings else 0,
        "holdings_as_of": holdings.get("as_of") if holdings else None,
    }


@app.middleware("http")
async def claim_telegram_stream(request: Request, call_next):
    """Register the webhook once per process before serving the first request."""
    if not _WEBHOOK_STATE["registered"]:
        try:
            ensure_telegram_webhook()
        except Exception:  # pragma: no cover - ensure() already swallows
            pass
    return await call_next(request)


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


@app.api_route("/api/quant/run", methods=["POST", "GET"])
def run_quant_cron(
    request: Request,
    force_run: bool = Query(default=False, description="Skip the trading-day check"),
) -> Dict[str, Any]:
    """Dispatch the manual quant history run on GitHub Actions.

    The daily cron never writes the quant series any more; this endpoint and the
    local ``python main.py --quant`` are the only two triggers.
    """
    _verify_cron_auth(request)
    return _dispatch_daily_analysis(force_run, mode="quant")


@app.get("/api/telegram/webhook")
def telegram_webhook_status(request: Request) -> Dict[str, Any]:
    """Report whether this deployment owns the Telegram update stream.

    Guarded by ``CRON_SECRET`` so the registration URL is not public. ``force=1``
    re-registers the webhook, which is the recovery path after a local polling bot
    called ``deleteWebhook``.
    """
    _verify_cron_auth(request)
    if request.query_params.get("force") not in {None, "", "0", "false"}:
        ensure_telegram_webhook(force=True)
    return {"status": "ok", "webhook": _webhook_status()}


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
                    "把东方财富持仓截图直接发给我，我会识别并保存；"
                    "也可以发文字入账，例如「买入 600519 100股 1500」「入金 5000」。"
                    "发送 /holdings 查看当前快照。",
                )
        elif text:
            _handle_text_command(message)
    except Exception as exc:
        logger.error("Telegram webhook processing failed: %s", type(exc).__name__)
        try:
            _send_message(chat_id, f"处理失败：{exc}"[:600])
        except Exception:
            pass

    # Always acknowledge quickly so Telegram does not retry the update.
    return {"ok": True}


@app.post("/api/history/sync")
async def history_sync(request: Request) -> Dict[str, Any]:
    """Store one analysis run exported by the GitHub Actions job."""
    _verify_history_sync(request)
    if not kv_configured():
        raise HTTPException(status_code=503, detail="KV is not configured")

    raw = await request.body()
    if len(raw) > _HISTORY_MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="Payload too large")
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid JSON")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid payload")
    if payload.get("schema_version") not in _HISTORY_SCHEMA_VERSIONS:
        raise HTTPException(status_code=400, detail="Unsupported schema_version")

    try:
        return save_history_run(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/quant/sync")
async def quant_sync(request: Request) -> Dict[str, Any]:
    """Store one day of quant factor history exported by the Actions job."""
    _verify_history_sync(request)
    if not kv_configured():
        raise HTTPException(status_code=503, detail="KV is not configured")

    raw = await request.body()
    if len(raw) > _QUANT_MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="Payload too large")
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid JSON")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid payload")

    try:
        return save_quant_snapshot(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/quant/series")
def quant_series(
    request: Request,
    code: str = Query(default=""),
    limit: int = Query(default=60, ge=1, le=400),
) -> Dict[str, Any]:
    """Return one instrument's stored factor rows (view token required)."""
    _verify_history_view(request)
    if not kv_configured():
        raise HTTPException(status_code=503, detail="KV is not configured")
    rows = load_quant_series(code, limit)
    return {"code": code.strip(), "count": len(rows), "rows": rows}


@app.get("/api/history")
def history_api(
    request: Request,
    limit: int = Query(default=20, ge=1, le=100),
) -> Dict[str, Any]:
    """List archived runs (view token required)."""
    _verify_history_view(request)
    if not kv_configured():
        raise HTTPException(status_code=503, detail="KV is not configured")
    runs = load_history_runs(limit)
    return {
        "runs": [
            {
                "run_id": run.get("_run_id"),
                "run_number": run.get("run_number"),
                "generated_at": run.get("generated_at"),
                "records": len(run.get("records") or []),
            }
            for run in runs
        ]
    }


@app.get("/history")
def history_page(
    request: Request,
    run: str = Query(default=""),
    code: str = Query(default=""),
) -> RedirectResponse:
    """Redirect the legacy standalone history page into the merged overview page."""
    _verify_history_view(request)
    if not kv_configured():
        raise HTTPException(status_code=503, detail="KV is not configured")

    target = "/overview?tab=history"
    if run:
        target += f"&run={quote(run)}"
    if code:
        target += f"&code={quote(code)}"
    response = RedirectResponse(target, status_code=307)
    token = request.query_params.get("token", "")
    if token:
        response.set_cookie(
            _HISTORY_VIEW_COOKIE,
            token,
            max_age=30 * 24 * 3600,
            httponly=True,
            secure=True,
            samesite="lax",
        )
    return response

# ---------------------------------------------------------------- overview
_OVERVIEW_TREND_LIMIT = 20
_SPARK_W, _SPARK_H = 320.0, 96.0


def load_latest_quant_snapshot() -> Tuple[str, List[Dict[str, Any]]]:
    """Return the newest stored quant trade date and its factor rows."""
    if not kv_configured():
        return "", []
    days = _kv_command(["ZREVRANGE", _QUANT_INDEX_KEY, "0", "0"]) or []
    day = next((item for item in days if isinstance(item, str) and item), "")
    if not day:
        return "", []
    raw = _kv_get(f"{_QUANT_DAY_PREFIX}{day}")
    if not raw:
        return "", []
    try:
        snapshot = json.loads(raw)
    except json.JSONDecodeError:
        return "", []
    factors = [
        item for item in snapshot.get("factors") or [] if isinstance(item, dict)
    ]
    factors.sort(key=lambda item: str(item.get("code") or ""))
    return day, factors


_REGIME_LABELS = {
    "trending_bullish": "趋势走强",
    "trending_bearish": "趋势走弱",
    "volatility_squeeze": "波动收敛",
    "oversold_rebound": "超跌反弹",
    "overbought_extension": "超买延伸",
    "range_bound": "区间震荡",
    "insufficient_data": "数据不足",
}


def _regime_text(value: Any) -> str:
    raw = "" if value is None else str(value).strip()
    if not raw:
        return "-"
    label = _REGIME_LABELS.get(raw.lower())
    if not label:
        return html.escape(raw)
    return f"<span title='{html.escape(raw)}'>{label}</span>"


_PHASE_LABELS = {
    "accelerating": "加速",
    "fading": "退潮",
    "accumulating": "蓄势",
    "diverging": "分歧",
}


def load_rotation_snapshot() -> Tuple[str, List[Dict[str, Any]]]:
    """Return the newest sector rotation day and its rows.

    Rotation days are stored separately from factor days because the board
    data source can lag the daily K-line by a session; same-day snapshots
    embedded by older runners are still read as a fallback.
    """
    if not kv_configured():
        return "", []
    days = _kv_command(["ZREVRANGE", _QUANT_ROTATION_INDEX_KEY, "0", "0"]) or []
    day = next((item for item in days if isinstance(item, str) and item), "")
    if day:
        raw = _kv_get(f"{_QUANT_ROTATION_PREFIX}{day}")
        if raw:
            try:
                snapshot = json.loads(raw)
            except json.JSONDecodeError:
                snapshot = {}
            rows = [
                item for item in snapshot.get("rotation") or [] if isinstance(item, dict)
            ]
            if rows:
                rows.sort(
                    key=lambda item: (
                        item.get("rank") if isinstance(item.get("rank"), int) else 999
                    )
                )
                return day, rows
    factor_days = _kv_command(["ZREVRANGE", _QUANT_INDEX_KEY, "0", "0"]) or []
    factor_day = next(
        (item for item in factor_days if isinstance(item, str) and item), ""
    )
    if not factor_day:
        return "", []
    raw = _kv_get(f"{_QUANT_DAY_PREFIX}{factor_day}")
    if not raw:
        return "", []
    try:
        snapshot = json.loads(raw)
    except json.JSONDecodeError:
        return "", []
    rows = [item for item in snapshot.get("rotation") or [] if isinstance(item, dict)]
    if not rows:
        return "", []
    rows.sort(key=lambda item: item.get("rank") if isinstance(item.get("rank"), int) else 999)
    return factor_day, rows


def load_latest_rotation() -> List[Dict[str, Any]]:
    """Return only the newest sector rotation rows (see ``load_rotation_snapshot``)."""
    return load_rotation_snapshot()[1]


def _holdings_rows_html(
    holdings: List[Dict[str, Any]], factors: Dict[str, Dict[str, Any]]
) -> str:
    rows: List[str] = []
    for item in holdings:
        code = str(item.get("symbol") or item.get("code") or "")
        quant = factors.get(code) or {}
        rows.append(
            "<tr>"
            f"<td>{_fmt(code)}</td>"
            f"<td>{_fmt(item.get('name'))}</td>"
            f"<td>{_fmt(item.get('quantity'))}</td>"
            f"<td>{_fmt(item.get('avg_cost', item.get('cost_price')))}</td>"
            f"<td>{_fmt(_score_of(quant))}</td>"
            f"<td>{_regime_text(quant.get('quant_regime'))}</td>"
            f"<td>{_fmt(quant.get('dist_from_high_60_pct'), '%')}</td>"
            f"<td>{_fmt(quant.get('max_drawdown_60_pct'), '%')}</td>"
            "</tr>"
        )
    return "".join(rows)


def _quant_rows_html(factors: List[Dict[str, Any]]) -> str:
    rows: List[str] = []
    for item in factors:
        rows.append(
            "<tr>"
            f"<td>{_fmt(item.get('code'))}</td>"
            f"<td>{_fmt(item.get('close'))}</td>"
            f"<td>{_fmt(_score_of(item))}</td>"
            f"<td>{_regime_text(item.get('quant_regime'))}</td>"
            f"<td>{_fmt(item.get('atr_pct'), '%')}</td>"
            f"<td>{_fmt(item.get('hv_20_annualized_pct'), '%')}</td>"
            f"<td>{_fmt(item.get('dist_from_high_60_pct'), '%')}</td>"
            f"<td>{_fmt(item.get('roc_20_pct'), '%')}</td>"
            f"<td>{_fmt(item.get('adx_14'))}</td>"
            "</tr>"
        )
    return "".join(rows)


def _rotation_rows_html(rows: List[Dict[str, Any]]) -> str:
    cells: List[str] = []
    for item in rows:
        phase = str(item.get("phase") or "").strip()
        change = item.get("rank_change")
        change_text = "-" if change is None else f"{int(change):+d}"
        cells.append(
            "<tr>"
            f"<td>{_fmt(item.get('sector'))}</td>"
            f"<td>{_fmt(item.get('pct_1d'), '%')}</td>"
            f"<td>{_fmt(item.get('pct_5d'), '%')}</td>"
            f"<td>{_fmt(item.get('pct_20d'), '%')}</td>"
            f"<td>{_fmt(item.get('net_inflow_yi'))}</td>"
            f"<td>{change_text}</td>"
            f"<td>{html.escape(_PHASE_LABELS.get(phase, phase))}</td>"
            "</tr>"
        )
    return "".join(cells)


def _run_score(run: Dict[str, Any]) -> Optional[float]:
    scores = [
        float(record["sentiment_score"])
        for record in run.get("records") or []
        if isinstance(record, dict)
        and isinstance(record.get("sentiment_score"), (int, float))
    ]
    return sum(scores) / len(scores) if scores else None


def _history_trend_svg(runs: List[Dict[str, Any]]) -> str:
    """Render the average sentiment score of recent runs as an inline sparkline."""
    ordered = list(reversed(runs))
    scores = [score for score in map(_run_score, ordered) if score is not None]
    if not scores:
        return "<p class='empty'>还没有带评分的历史记录。</p>"
    pad = 12.0
    usable_w = _SPARK_W - pad * 2
    usable_h = _SPARK_H - pad * 2
    span = max(1, len(ordered) - 1)
    coords = [
        (
            pad + usable_w * index / span,
            pad + usable_h * (1.0 - min(max(score, 0.0), 100.0) / 100.0),
        )
        for index, score in enumerate(map(_run_score, ordered))
        if score is not None
    ]
    polyline = " ".join(f"{x:.1f},{y:.1f}" for x, y in coords)
    dots = "".join(
        f"<circle cx='{x:.1f}' cy='{y:.1f}' r='2.5' fill='#1f6feb'/>" for x, y in coords
    )
    baseline = _SPARK_H - pad
    right = _SPARK_W - pad
    return (
        f"<div class='spark'><svg viewBox='0 0 {_SPARK_W:.0f} {_SPARK_H:.0f}' "
        "role='img' aria-label='历史平均评分趋势' width='100%' height='120'>"
        f"<line x1='{pad}' y1='{pad}' x2='{right}' y2='{pad}' stroke='#eaeef2'/>"
        f"<line x1='{pad}' y1='{baseline}' x2='{right}' y2='{baseline}' stroke='#eaeef2'/>"
        f"<polyline fill='none' stroke='#1f6feb' stroke-width='2' points='{polyline}'/>"
        f"{dots}</svg>"
        f"<p class='meta'>最近 {len(scores)} 次分析的个股平均情绪评分"
        "（0-100，越高越偏多）</p></div>"
    )


_OVERVIEW_LEGEND = """<details class='legend'>
<summary>指标说明</summary>
<dl>
<dt>量化分</dt><dd>0-100 的综合评分，越高越偏多：由趋势、动量、波动与资金类因子加权得到；50 附近为中性，40 以下偏谨慎。</dd>
<dt>市场状态</dt><dd>量化状态机给出的当前市场结构：趋势走强 / 趋势走弱 / 波动收敛 / 超跌反弹 / 超买延伸 / 区间震荡 / 数据不足。</dd>
<dt>ATR</dt><dd>平均真实波幅占现价百分比：近 14 日真实波幅均值 ÷ 现价，衡量波动幅度，数值越大波动越剧烈，常作止损距离参考。</dd>
<dt>年化波动</dt><dd>近 20 个交易日日收益标准差 × √252，换算成年化波动率，用于横向比较不同标的的波动水平。</dd>
<dt>距60日高</dt><dd>现价相对近 60 日最高价的涨跌幅（负值表示低于高点），衡量距离阶段高点的空间。</dd>
<dt>20日动量</dt><dd>近 20 个交易日的区间涨跌幅，正值代表中期动量向上。</dd>
<dt>ADX</dt><dd>平均趋向指数：大于 25 通常表示趋势明确，小于 20 多为震荡；只衡量趋势强度，不区分方向。</dd>
<dt>1日 / 5日 / 10日</dt><dd>板块在该区间的涨跌幅。5 日、10 日在数据源不提供时，用已入库的连续日快照复利计算；不足对应交易日数或中间缺日时显示 “-”，不跨缺口估算。</dd>
<dt>5日主力净流入</dt><dd>近 5 日板块主力资金净流入（亿元），仅东方财富数据源提供；按“宁缺勿造”原则，缺失时显示 “-” 而不是 0。</dd>
<dt>排名变化</dt><dd>与上一份快照相比的排名升降，正数代表排名上升（资金在流入该板块），需要至少两份快照才有值。</dd>
<dt>文字台账</dt><dd>Telegram 文字指令（买入/卖出/入金/出金）直接写入云端 KV 的流水：交易按固定业务键幂等，现金按“入金-出金”累计；持仓截图仍是仓位与成本的基准，晚于快照日期的文字交易会叠加在其上。</dd>
<dt>相位</dt><dd>轮动阶段：加速（排名跃升且 5 日为正）、退潮（排名下滑且 5 日为负）、蓄势（动量转正但尚未形成趋势）、分歧（其余情形）。</dd>
<dt>平均评分</dt><dd>当日各条分析记录的个股情绪 / 技术评分均值（0-100），越高越偏多，用来观察整体市场情绪的变化趋势。</dd>
</dl>
<p class='meta'>显示 “-” 表示该指标本次不可用，不会用 0 或估算值代替。</p>
</details>"""


def _tg_ledger_block(ledger: Dict[str, Any]) -> str:
    """Render the text-booked ledger (no photo snapshot required)."""
    trades = ledger.get("trades") or []
    cash_events = ledger.get("cash_events") or []
    cash_total = ledger.get("cash_total")
    positions = ledger.get("positions") or []
    cash_text = "-" if cash_total is None else f"{cash_total:,.2f}"
    source = (
        f"持仓基准来自 {html.escape(str(ledger.get('snapshot_as_of') or '无快照'))}"
        if ledger.get("snapshot_as_of")
        else "没有持仓截图，以下仓位仅由文字交易推导"
    )
    if positions:
        position_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(row.get('symbol') or '-'))}</td>"
            f"<td>{html.escape(str(row.get('name') or '-'))}</td>"
            f"<td>{_fmt(row.get('quantity'))}</td>"
            f"<td>{_fmt(row.get('avg_cost'))}</td>"
            "</tr>"
            for row in positions
        )
        positions_block = (
            "<div class='wrap'><table><thead><tr>"
            "<th>代码</th><th>名称</th><th>数量</th><th>成本</th>"
            "</tr></thead><tbody>"
            f"{position_rows}</tbody></table></div>"
        )
    else:
        positions_block = "<p class='empty'>还没有文字台账仓位。</p>"
    if trades:
        trade_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(row.get('trade_date') or '-'))}</td>"
            f"<td>{html.escape(str(row.get('symbol') or '-'))}</td>"
            f"<td>{'买入' if row.get('side') == 'buy' else '卖出'}</td>"
            f"<td>{_fmt(row.get('quantity'))}</td>"
            f"<td>{_fmt(row.get('price'))}</td>"
            "</tr>"
            for row in trades[:20]
        )
        trades_block = (
            "<div class='wrap'><table><thead><tr>"
            "<th>日期</th><th>代码</th><th>方向</th><th>数量</th><th>价格</th>"
            "</tr></thead><tbody>"
            f"{trade_rows}</tbody></table></div>"
        )
    else:
        trades_block = "<p class='empty'>还没有文字交易记录。</p>"
    cash_lines = "".join(
        f"<li>{html.escape(str(row.get('event_date') or '-'))} "
        f"{'入金' if row.get('direction') == 'in' else '出金'} "
        f"{_fmt(row.get('amount'))}</li>"
        for row in cash_events[:10]
    )
    cash_block = f"<ul>{cash_lines}</ul>" if cash_lines else "<p class='empty'>还没有资金流水。</p>"
    return (
        f"<div class='wrap'><table><thead><tr>"
        f"<th>文字交易</th><th>资金流水</th><th>推算现金</th><th>来源</th>"
        f"</tr></thead><tbody><tr>"
        f"<td>{len(trades)} 笔</td><td>{len(cash_events)} 笔</td>"
        f"<td>{cash_text}</td><td>{source}</td>"
        f"</tr></tbody></table></div>"
        f"{positions_block}<h3>最近交易</h3>{trades_block}"
        f"<h3>资金流水</h3>{cash_block}"
    )


def _render_overview_page(
    holdings: Optional[Dict[str, Any]],
    trade_date: str,
    factors: List[Dict[str, Any]],
    runs: List[Dict[str, Any]],
    rotation: Optional[List[Dict[str, Any]]] = None,
    rotation_as_of: str = "",
    tab: str = "",
    selected: Optional[Dict[str, Any]] = None,
    code_filter: str = "",
) -> str:
    rotation = rotation or []
    if tab == "history":
        return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{_analytics_tags()}
<title>分析历史</title>
<style>
{_BASE_CSS}
</style></head><body>
<h1>分析历史 <a class='chip' href='/overview'>总览</a> <a class='chip' href='/live'>实时行情</a></h1>
{_HISTORY_LEGEND}
{_history_block(runs, selected, code_filter)}
</body></html>"""
    items = list((holdings or {}).get("holdings") or [])
    factors_by_code = {str(item.get("code") or ""): item for item in factors}
    if items:
        holdings_block = (
            "<div class='wrap'><table><thead><tr>"
            "<th>代码</th><th>名称</th><th>数量</th><th>成本</th>"
            "<th>量化分</th><th>市场状态</th><th>距60日高</th><th>60日回撤</th>"
            "</tr></thead><tbody>"
            f"{_holdings_rows_html(items, factors_by_code)}</tbody></table></div>"
        )
    else:
        holdings_block = (
            "<p class='empty'>还没有持仓快照。通过 Telegram 发送持仓截图，"
            "或直接发文字如「买入 600519 100股 1500」即可入账。</p>"
        )
    try:
        ledger_block = _tg_ledger_block(load_tg_ledger())
    except Exception as exc:  # KV hiccup must not take the whole page down
        logger.warning("Failed to render text ledger: %s", type(exc).__name__)
        ledger_block = "<p class='empty'>文字台账暂时不可用。</p>"
    if factors:
        quant_block = (
            "<div class='wrap'><table><thead><tr>"
            "<th>代码</th><th>收盘</th><th>量化分</th><th>市场状态</th>"
            "<th>ATR</th><th>年化波动</th><th>距60日高</th><th>20日动量</th><th>ADX</th>"
            "</tr></thead><tbody>"
            f"{_quant_rows_html(factors[:100])}</tbody></table></div>"
        )
    else:
        quant_block = (
            "<p class='empty'>还没有量化快照。运行 <code>python main.py --quant</code>，"
            "或触发 <code>POST /api/quant/run</code> 并同步后出现。</p>"
        )
    if rotation:
        rotation_block = (
            "<div class='wrap'><table><thead><tr>"
            "<th>板块</th><th>1日</th><th>5日</th><th>10日</th>"
            "<th>5日主力净流入(亿)</th><th>排名变化</th><th>相位</th>"
            "</tr></thead><tbody>"
            f"{_rotation_rows_html(rotation[:30])}</tbody></table></div>"
        )
    else:
        rotation_block = (
            "<p class='empty'>还没有板块轮动快照。运行 "
            "<code>python main.py --sector-rotation</code> 后再同步归档。</p>"
        )
    if runs:
        trend_rows = "".join(            "<tr>"
            f"<td>{(run.get('generated_at') or '')[:16].replace('T', ' ')}</td>"
            f"<td>#{_fmt(run.get('run_number'))}</td>"
            f"<td>{_fmt(len(run.get('records') or []))}</td>"
            f"<td>{_fmt(_run_score(run))}</td>"
            "</tr>"
            for run in runs[:_OVERVIEW_TREND_LIMIT]
        )
        trend_block = (
            f"{_history_trend_svg(runs[:_OVERVIEW_TREND_LIMIT])}"
            "<div class='wrap'><table><thead><tr>"
            "<th>时间</th><th>序号</th><th>记录数</th><th>平均评分</th>"
            "</tr></thead><tbody>"
            f"{trend_rows}</tbody></table></div>"
        )
    else:
        trend_block = "<p class='empty'>还没有归档记录。</p>"
    as_of = str((holdings or {}).get("as_of") or "-")
    quant_as_of = trade_date or "-"
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{_analytics_tags()}
<title>总览</title>
<style>
{_BASE_CSS}
</style></head><body>
<h1>总览 <a class='chip' href='/overview?tab=history'>分析历史</a> <a class='chip' href='/live'>实时行情</a></h1>
{_OVERVIEW_LEGEND}
<div class='cards'>
<div class='card'><div class='k'>持仓</div><div class='v'>{len(items)} 只</div><div class='k'>快照 {html.escape(as_of)}</div></div>
<div class='card'><div class='k'>量化因子</div><div class='v'>{len(factors)} 只</div><div class='k'>快照 {html.escape(quant_as_of)}</div></div>
<div class='card'><div class='k'>板块轮动</div><div class='v'>{len(rotation)} 个板块</div><div class='k'>快照 {html.escape(rotation_as_of or '-')}</div></div>
<div class='card'><div class='k'>历史归档</div><div class='v'>{len(runs)} 次</div><div class='k'>最近 20 次</div></div>
</div>
<h2>持仓</h2>
{holdings_block}
<h2>文字台账</h2>
{ledger_block}
<h2>量化因子</h2>
{quant_block}
<h2>板块轮动</h2>
{rotation_block}
<h2>历史趋势</h2>
{trend_block}
<p class='meta'>显示 “-” 表示该指标本次不可用，不会用 0 或估算值代替。</p>
</body></html>"""


@app.get("/overview", response_class=HTMLResponse)
def overview_page(
    request: Request,
    tab: str = Query(default=""),
    run: str = Query(default=""),
    code: str = Query(default=""),
) -> HTMLResponse:
    """Read-only merged page: overview cards by default, archive table on ?tab=history."""
    _verify_history_view(request)
    if not kv_configured():
        raise HTTPException(status_code=503, detail="KV is not configured")
    runs = load_history_runs(20)
    selected = next((item for item in runs if item.get("_run_id") == run), None)
    if selected is None and runs:
        selected = runs[0]
    if tab == "history":
        response = HTMLResponse(
            _render_overview_page(None, "", [], runs, None, "", tab, selected, code)
        )
    else:
        trade_date, factors = load_latest_quant_snapshot()
        rotation_date, rotation = load_rotation_snapshot()
        response = HTMLResponse(
            _render_overview_page(
                load_holdings(),
                trade_date,
                factors,
                runs,
                rotation,
                rotation_date,
            )
        )
    token = request.query_params.get("token", "")
    if token:
        response.set_cookie(
            _HISTORY_VIEW_COOKIE,
            token,
            max_age=30 * 24 * 3600,
            httponly=True,
            secure=True,
            samesite="lax",
        )
    return response


# ---------------------------------------------------------------- live quotes
# Serverless has no persistent disk, so quotes are fetched per request and kept
# for a few seconds in KV: long enough to collapse concurrent page/API hits,
# short enough that a reload still shows a fresh print.
_LIVE_QUOTE_API = "https://qt.gtimg.cn/q="
_LIVE_QUOTE_TIMEOUT_SECONDS = 6.0
_LIVE_CACHE_PREFIX = "live:quotes:"
_LIVE_CACHE_TTL_SECONDS = 15
_LIVE_MAX_CODES = 60


def _quote_symbol(code: str) -> str:
    """Map a plain 6-digit code to the Tencent symbol (``sh``/``sz``/``bj``)."""
    raw = str(code or "").strip().lower()
    if not raw:
        return ""
    if raw[:2] in {"sh", "sz", "bj"} and raw[2:].isdigit() and len(raw) == 8:
        return raw
    digits = "".join(ch for ch in raw if ch.isdigit())
    if len(digits) != 6:
        return ""
    head = digits[0]
    if head in {"5", "6", "9"}:
        return f"sh{digits}"
    if head in {"0", "1", "2", "3"}:
        return f"sz{digits}"
    if head in {"4", "8"}:
        return f"bj{digits}"
    return ""


def _live_codes_from_store() -> List[str]:
    """Codes the live page should show: holdings first, then quant factors."""
    codes: List[str] = []
    holdings = load_holdings() or {}
    for item in holdings.get("holdings") or []:
        if not isinstance(item, dict):
            continue
        code = str(item.get("symbol") or item.get("code") or "").strip()
        if code:
            codes.append(code)
    _, factors = load_latest_quant_snapshot()
    for item in factors:
        code = str(item.get("code") or "").strip()
        if code:
            codes.append(code)
    seen: set = set()
    unique: List[str] = []
    for code in codes:
        if code in seen:
            continue
        seen.add(code)
        unique.append(code)
    return unique[:_LIVE_MAX_CODES]


def _parse_tencent_quotes(text: str) -> Dict[str, Dict[str, Any]]:
    """Parse Tencent's ``v_sh600519="1~name~code~price~..."`` response."""
    rows: Dict[str, Dict[str, Any]] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("v_") or "=" not in line:
            continue
        key, _, payload = line.partition("=")
        symbol = key[2:].strip()
        parts = payload.strip().rstrip(";").strip('"').split("~")
        if len(parts) < 38:
            continue

        def number(index: int) -> Optional[float]:
            try:
                return float(parts[index])
            except (IndexError, TypeError, ValueError):
                return None

        rows[symbol] = {
            "symbol": symbol,
            "code": parts[2].strip(),
            "name": parts[1].strip(),
            "price": number(3),
            "prev_close": number(4),
            "open": number(5),
            "high": number(33),
            "low": number(34),
            "change": number(31),
            "pct": number(32),
            "volume_hand": number(36),
            "amount_wan": number(37),
            "quote_time": parts[30].strip(),
        }
    return rows


def _fetch_tencent_quotes(symbols: List[str]) -> Dict[str, Dict[str, Any]]:
    url = _LIVE_QUOTE_API + ",".join(symbols)
    try:
        response = httpx.get(
            url,
            timeout=_LIVE_QUOTE_TIMEOUT_SECONDS,
            headers={"User-Agent": "Mozilla/5.0", "Referer": "https://finance.qq.com/"},
        )
        response.raise_for_status()
    except httpx.HTTPError as exc:
        raise RuntimeError(f"quote request failed: {type(exc).__name__}") from None
    return _parse_tencent_quotes(response.content.decode("gbk", "replace"))


def _live_cache_key(symbols: List[str]) -> str:
    digest = hashlib.sha1(",".join(symbols).encode("utf-8")).hexdigest()[:16]
    return f"{_LIVE_CACHE_PREFIX}{digest}"


def load_live_quotes(codes: List[str]) -> Tuple[List[Dict[str, Any]], str]:
    """Fetch live quotes for ``codes``; returns (rows, error)."""
    symbols: List[str] = []
    for code in codes:
        symbol = _quote_symbol(code)
        if symbol and symbol not in symbols:
            symbols.append(symbol)
    if not symbols:
        return [], ""

    cache_key = _live_cache_key(symbols)
    if kv_configured():
        try:
            raw = _kv_get(cache_key)
            if raw:
                cached = json.loads(raw)
                if isinstance(cached, list):
                    return [item for item in cached if isinstance(item, dict)], ""
        except (RuntimeError, ValueError, TypeError):
            logger.warning("Live quote cache read failed; fetching from source")

    try:
        fetched = _fetch_tencent_quotes(symbols)
    except RuntimeError as exc:
        return [], str(exc)

    rows = [fetched[symbol] for symbol in symbols if symbol in fetched]
    if not rows:
        return [], "行情源未返回数据"
    if kv_configured():
        try:
            _kv_set_ex(cache_key, json.dumps(rows, ensure_ascii=False), _LIVE_CACHE_TTL_SECONDS)
        except RuntimeError:
            logger.warning("Live quote cache write failed")
    return rows, ""


def _live_quote_number(value: Any, digits: int = 2, suffix: str = "") -> str:
    if value is None or isinstance(value, bool):
        return "-"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "-"
    return f"{number:.{digits}f}{suffix}"


def _live_quote_time(value: Any) -> str:
    raw = str(value or "").strip()
    if len(raw) == 14 and raw.isdigit():
        try:
            return datetime.strptime(raw, "%Y%m%d%H%M%S").strftime("%m-%d %H:%M:%S")
        except ValueError:
            return html.escape(raw)
    return html.escape(raw) if raw else "-"


def _live_rows_html(rows: List[Dict[str, Any]], codes: List[str]) -> str:
    by_symbol = {str(item.get("symbol") or ""): item for item in rows}
    body: List[str] = []
    for code in codes:
        symbol = _quote_symbol(code)
        item = by_symbol.get(symbol) or {}
        pct = item.get("pct")
        css = "up" if isinstance(pct, (int, float)) and pct > 0 else (
            "down" if isinstance(pct, (int, float)) and pct < 0 else "flat"
        )
        volume = item.get("volume_hand")
        amount = item.get("amount_wan")
        volume_text = "-" if volume is None else f"{volume / 10000.0:.2f}"
        amount_text = "-" if amount is None else f"{amount / 10000.0:.2f}"
        body.append(
            "<tr>"
            f"<td>{html.escape(str(item.get('code') or code))}</td>"
            f"<td>{html.escape(str(item.get('name') or '-'))}</td>"
            f"<td>{_live_quote_number(item.get('price'))}</td>"
            f"<td class='{css}'>{_live_quote_number(item.get('change'))}</td>"
            f"<td class='{css}'>{_live_quote_number(pct, suffix='%')}</td>"
            f"<td>{_live_quote_number(item.get('open'))}</td>"
            f"<td>{_live_quote_number(item.get('high'))}</td>"
            f"<td>{_live_quote_number(item.get('low'))}</td>"
            f"<td>{volume_text}</td>"
            f"<td>{amount_text}</td>"
            f"<td>{_live_quote_time(item.get('quote_time'))}</td>"
            "</tr>"
        )
    return "".join(body)


_LIVE_LEGEND = """<details class='legend'>
<summary>指标说明</summary>
<dl>
<dt>现价</dt><dd>最近一笔成交价，来源腾讯行情；A 股盘中约每 3 秒更新一次。</dd>
<dt>涨跌额 / 涨跌幅</dt><dd>相对上一交易日收盘价的绝对与百分比变化；红涨绿跌，平盘显示灰色。</dd>
<dt>今开 / 最高 / 最低</dt><dd>当日开盘价与盘中最高、最低成交价。</dd>
<dt>成交量</dt><dd>当日累计成交量（万手），1 手 = 100 股。</dd>
<dt>成交额</dt><dd>当日累计成交金额（亿元）。</dd>
<dt>时间</dt><dd>该行行情数据的快照时间（北京时间）。</dd>
</dl>
<p class='meta'>数据只作为查看用途，页面每 30 秒自动刷新；显示 “-” 表示该行本次未取到数据。</p>
</details>"""


def _render_live_page(codes: List[str], rows: List[Dict[str, Any]], error: str) -> str:
    status = ""
    if error:
        status = f"<p class='error'>行情源暂时不可达：{html.escape(error)}</p>"
    elif not codes:
        status = (
            "<p class='empty'>还没有可展示的标的：先通过 Telegram 保存持仓，"
            "或等量化快照写入后再打开本页。</p>"
        )
    table = ""
    if codes:
        table = (
            "<div class='wrap'><table><thead><tr>"
            "<th>代码</th><th>名称</th><th>现价</th><th>涨跌额</th><th>涨跌幅</th>"
            "<th>今开</th><th>最高</th><th>最低</th><th>成交量(万手)</th>"
            "<th>成交额(亿)</th><th>时间</th>"
            "</tr></thead><tbody>"
            f"{_live_rows_html(rows, codes)}</tbody></table></div>"
        )
    as_of = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{_analytics_tags()}
<meta http-equiv="refresh" content="30">
<title>实时行情</title>
<style>
{_BASE_CSS}
</style></head><body>
<h1>实时行情 <a class='chip' href='/overview'>总览</a> <a class='chip' href='/overview?tab=history'>分析历史</a></h1>
{_LIVE_LEGEND}
{status}
{table}
<p class='meta'>页面时间 {html.escape(as_of)}（北京时间），每 30 秒自动刷新；行情来源腾讯财经。</p>
</body></html>"""


@app.get("/api/live/quotes")
def live_quotes_api(
    request: Request,
    codes: str = Query(default=""),
) -> Dict[str, Any]:
    """Return live quotes for ``codes`` (default: holdings + quant factors)."""
    _verify_history_view(request)
    code_list = [item.strip() for item in codes.split(",") if item.strip()]
    if not code_list:
        code_list = _live_codes_from_store()
    rows, error = load_live_quotes(code_list)
    if error and not rows:
        raise HTTPException(status_code=502, detail=error)
    return {
        "as_of": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "count": len(rows),
        "codes": code_list,
        "rows": rows,
        "error": error,
    }


@app.get("/live", response_class=HTMLResponse)
def live_page(
    request: Request,
    codes: str = Query(default=""),
) -> HTMLResponse:
    """Server-rendered live quote table for holdings and quant watchlist codes."""
    _verify_history_view(request)
    code_list = [item.strip() for item in codes.split(",") if item.strip()]
    if not code_list:
        code_list = _live_codes_from_store()
    rows, error = load_live_quotes(code_list)
    response = HTMLResponse(_render_live_page(code_list, rows, error))
    token = request.query_params.get("token", "")
    if token:
        response.set_cookie(
            _HISTORY_VIEW_COOKIE,
            token,
            max_age=30 * 24 * 3600,
            httponly=True,
            secure=True,
            samesite="lax",
        )
    return response
