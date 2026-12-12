#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Telegram 持仓机器人（本地后端常驻版）。

Vercel 上的 webhook 只能把持仓截图写进 KV 快照，写不了真正的台账数据库。
本脚本在**后端**（平板 / 电脑）运行，用长轮询直接读写本地 SQLite 台账：

* 文字入账：``买入 600519 100股 1500``、``卖出 601991 200股 4.41``、
  ``入金 5000``、``出金 2000``；``持仓`` / ``/holdings`` 查询快照。
* 图片入账：直接发券商持仓截图，走视觉模型识别后覆盖导入（与 Vercel 同口径）。

启动前注意：同一个 Bot 只能有一个消费入口。本脚本启动时会 ``deleteWebhook``，
之后 Vercel 的 webhook 不再收到消息；如需恢复，重新 setWebhook 即可。

用法::

    export TELEGRAM_BOT_TOKEN=123456:ABC...
    export TELEGRAM_INGEST_CHAT_IDS=123456789
    export PORTFOLIO_ACCOUNT_ID=1          # 可选，缺省用第一个账户
    python scripts/telegram_portfolio_bot.py

``Ctrl+C`` 退出。
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.config import Config  # noqa: E402
from src.services.portfolio_service import PortfolioConflictError, PortfolioService  # noqa: E402
from src.services.portfolio_text_import import (  # noqa: E402
    HELP_TEXT,
    apply_text_command,
    parse_text_command,
)

API_BASE = "https://api.telegram.org/bot{token}/{method}"
LONG_POLL_SECONDS = 30

logger = logging.getLogger("telegram_portfolio_bot")


def _token() -> str:
    token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    if not token:
        raise SystemExit("缺少 TELEGRAM_BOT_TOKEN")
    return token


def _allowed_chats() -> set[int]:
    raw = (os.getenv("TELEGRAM_INGEST_CHAT_IDS") or "").strip()
    if not raw:
        return set()
    chats = set()
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            chats.add(int(part))
    return chats


def _api(token: str, method: str, **payload: Any) -> Dict[str, Any]:
    url = API_BASE.format(token=token, method=method)
    response = requests.post(url, json=payload, timeout=LONG_POLL_SECONDS + 15)
    response.raise_for_status()
    body = response.json()
    if not body.get("ok"):
        raise RuntimeError(f"{method} failed: {body.get('description')}")
    return body.get("result") or {}


def _send(token: str, chat_id: int, text: str) -> None:
    for chunk in [text[i : i + 3800] for i in range(0, len(text), 3800)] or [text]:
        try:
            _api(token, "sendMessage", chat_id=chat_id, text=chunk, disable_web_page_preview=True)
        except Exception as exc:  # 网络抖动不应打断轮询
            logger.warning("sendMessage failed: %s", exc)


def _download_photo(token: str, file_id: str) -> bytes:
    file_info = _api(token, "getFile", file_id=file_id)
    file_path = file_info.get("file_path")
    if not file_path:
        raise RuntimeError("Telegram 未返回 file_path")
    url = f"https://api.telegram.org/file/bot{token}/{file_path}"
    response = requests.get(url, timeout=45)
    response.raise_for_status()
    return response.content


def _detect_mime(data: bytes) -> Optional[str]:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _handle_photo(token: str, chat_id: int, message: Dict[str, Any], account_id: Optional[int]) -> str:
    photos = message.get("photo") or []
    if not photos:
        return "没有收到图片，请直接发送持仓截图（不要用文件形式）。"

    image_bytes = _download_photo(token, photos[-1]["file_id"])
    mime_type = _detect_mime(image_bytes)
    if not mime_type:
        return "无法识别图片格式，请发送 PNG/JPEG/WEBP 截图。"

    from src.services.portfolio_position_import import import_positions, extract_positions_from_image

    positions = extract_positions_from_image(image_bytes, mime_type)
    if not positions:
        return "没有识别到持仓。请确认截图是持仓列表页，包含数量与成本价。"

    service = PortfolioService()
    result = import_positions(
        service,
        positions,
        account_id=account_id,
        trade_date=date.today(),
        replace=True,
    )
    lines = [f"已更新 {len(result['imported'])} 条持仓（{result['trade_date']}）："]
    for row in result["imported"]:
        lines.append(
            f"· {row['symbol']} {row.get('name') or ''} {row['quantity']:g} 股 @ {row['cost_price']:g}"
        )
    if result.get("skipped"):
        lines.append(f"跳过 {len(result['skipped'])} 条（{result['skipped'][0]['reason'][:60]}）")
    return "\n".join(lines)


def _handle_message(
    token: str,
    message: Dict[str, Any],
    *,
    allowed_chats: set[int],
    account_id: Optional[int],
) -> None:
    chat_id = (message.get("chat") or {}).get("id")
    if not isinstance(chat_id, int):
        return
    if allowed_chats and chat_id not in allowed_chats:
        logger.warning("Rejected chat %s (not in TELEGRAM_INGEST_CHAT_IDS)", chat_id)
        _send(token, chat_id, "未授权：该会话不在白名单内。")
        return

    if message.get("photo"):
        try:
            _send(token, chat_id, _handle_photo(token, chat_id, message, account_id))
        except Exception as exc:
            logger.exception("photo import failed")
            _send(token, chat_id, f"图片处理失败：{type(exc).__name__}: {exc}"[:600])
        return

    text = (message.get("text") or "").strip()
    if not text:
        return
    if text.lower() in {"/start", "/help", "help"}:
        _send(token, chat_id, HELP_TEXT)
        return

    command = parse_text_command(text)
    if command is None:
        _send(token, chat_id, "没看懂这条消息。\n\n" + HELP_TEXT)
        return

    service = PortfolioService()
    try:
        result = apply_text_command(
            service,
            command,
            account_id=account_id,
            trade_uid=f"tg-{chat_id}-{message.get('message_id')}",
            event_uid=f"tg-{chat_id}-{message.get('message_id')}",
        )
        _send(token, chat_id, result["reply"])
    except PortfolioConflictError:
        _send(token, chat_id, "这条消息已经入账过，未重复写入。")
    except Exception as exc:
        logger.warning("text command failed: %s", exc)
        _send(token, chat_id, f"入账失败：{exc}"[:600])


def _skip_backlog(token: str) -> int:
    """Return the offset that skips every update queued before this process started."""
    try:
        pending = _api(token, "getUpdates", offset=-1, timeout=0, allowed_updates=["message"])
    except Exception as exc:
        logger.warning("skip-backlog probe failed (starting from 0): %s", exc)
        return 0
    if not pending:
        logger.info("No pending updates; watching for new messages")
        return 0
    last_id = int(pending[-1].get("update_id", 0))
    logger.info("Skipping %d pending update(s) queued before startup (last id=%s)", len(pending), last_id)
    return last_id + 1


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )
    Config.get_instance()
    token = _token()
    allowed_chats = _allowed_chats()
    raw_account = (os.getenv("PORTFOLIO_ACCOUNT_ID") or "").strip()
    account_id = int(raw_account) if raw_account.isdigit() else None

    try:
        _api(token, "deleteWebhook", drop_pending_updates=False)
        logger.info("Webhook removed; this bot now owns the update stream")
    except Exception as exc:
        logger.warning("deleteWebhook failed (continuing): %s", exc)

    logger.info("Polling as account_id=%s, allowlist=%s", account_id, sorted(allowed_chats) or "all")

    # 只消费上线之后的新消息：历史积压里的旧截图如果被重放，会叠加成一次截图导入。
    offset = _skip_backlog(token)

    while True:
        try:
            updates: List[Dict[str, Any]] = _api(
                token,
                "getUpdates",
                offset=offset,
                timeout=LONG_POLL_SECONDS,
                allowed_updates=["message"],
            )
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            logger.warning("getUpdates failed: %s", exc)
            time.sleep(5)
            continue
        for update in updates or []:
            offset = max(offset, int(update.get("update_id", 0)) + 1)
            message = update.get("message")
            if isinstance(message, dict):
                try:
                    _handle_message(token, message, allowed_chats=allowed_chats, account_id=account_id)
                except Exception:
                    logger.exception("message handling failed")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nstopped")
