# -*- coding: utf-8 -*-
"""QQ 机器人（官方开放平台）主动消息发送服务。"""

import logging
import threading
import time
from typing import Optional
from urllib.parse import quote

import requests

from src.config import Config
from src.formatters import strip_hidden_markdown_metadata


logger = logging.getLogger(__name__)

QQBOT_TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"
QQBOT_API_BASE = "https://api.sgroup.qq.com"
QQBOT_MAX_MESSAGE_CHARS = 1800
QQBOT_TARGET_TYPES = ("c2c", "group")


class QqbotSender:
    """通过 QQ 官方机器人开放平台发送主动消息（C2C 或群）。"""

    def __init__(self, config: Config):
        self._app_id = (getattr(config, "qqbot_app_id", None) or "").strip()
        self._client_secret = (getattr(config, "qqbot_client_secret", None) or "").strip()
        self._target_id = (getattr(config, "qqbot_target_id", None) or "").strip()
        target_type = (getattr(config, "qqbot_target_type", None) or "c2c").strip().lower()
        self._target_type = target_type if target_type in QQBOT_TARGET_TYPES else "c2c"
        self._token: Optional[str] = None
        self._token_expires_at = 0.0
        self._token_lock = threading.Lock()

    @staticmethod
    def is_static_configured(config: Config) -> bool:
        app_id = (getattr(config, "qqbot_app_id", None) or "").strip()
        client_secret = (getattr(config, "qqbot_client_secret", None) or "").strip()
        target_id = (getattr(config, "qqbot_target_id", None) or "").strip()
        target_type = (getattr(config, "qqbot_target_type", None) or "c2c").strip().lower()
        return bool(app_id and client_secret and target_id and target_type in QQBOT_TARGET_TYPES)

    def _fetch_access_token(self, timeout_seconds: Optional[float] = None) -> Optional[str]:
        try:
            response = requests.post(
                QQBOT_TOKEN_URL,
                json={"appId": self._app_id, "clientSecret": self._client_secret},
                timeout=timeout_seconds or 15,
            )
        except requests.RequestException as exc:
            logger.error("QQ Bot token request failed: %s", type(exc).__name__)
            return None
        if response.status_code != 200:
            logger.error("QQ Bot token request failed: HTTP %s", response.status_code)
            return None
        try:
            payload = response.json()
        except ValueError:
            logger.error("QQ Bot token response is not JSON")
            return None
        token = str((payload or {}).get("access_token") or "").strip()
        if not token:
            logger.error("QQ Bot token response has no access_token")
            return None
        try:
            expires_in = int((payload or {}).get("expires_in") or 7200)
        except (TypeError, ValueError):
            expires_in = 7200
        self._token = token
        self._token_expires_at = time.monotonic() + max(expires_in - 60, 60)
        return token

    def _get_access_token(
        self,
        *,
        timeout_seconds: Optional[float] = None,
        force_refresh: bool = False,
    ) -> Optional[str]:
        with self._token_lock:
            if not force_refresh and self._token and time.monotonic() < self._token_expires_at:
                return self._token
            self._token = None
            return self._fetch_access_token(timeout_seconds=timeout_seconds)

    def _message_url(self) -> str:
        target = quote(self._target_id, safe="")
        if self._target_type == "group":
            return f"{QQBOT_API_BASE}/v2/groups/{target}/messages"
        return f"{QQBOT_API_BASE}/v2/users/{target}/messages"

    @staticmethod
    def _split_content(text: str, limit: int = QQBOT_MAX_MESSAGE_CHARS) -> list:
        """Split long text into page-sized chunks no longer than ``limit`` chars."""
        if len(text) <= limit:
            return [text]
        # Reserve room for a page marker such as "（12/34）\n".
        body_limit = max(limit - 16, 100)
        raw_chunks = []
        current: list = []
        current_len = 0
        for line in text.splitlines(keepends=True):
            if len(line) > body_limit:
                if current:
                    raw_chunks.append("".join(current))
                    current = []
                    current_len = 0
                for start in range(0, len(line), body_limit):
                    raw_chunks.append(line[start:start + body_limit])
                continue
            if current_len + len(line) > body_limit and current:
                raw_chunks.append("".join(current))
                current = []
                current_len = 0
            current.append(line)
            current_len += len(line)
        if current:
            raw_chunks.append("".join(current))
        total = len(raw_chunks)
        if total <= 1:
            return raw_chunks or [text]
        return [f"（{index}/{total}）\n{chunk}" for index, chunk in enumerate(raw_chunks, start=1)]

    def _post_message(
        self,
        content: str,
        token: str,
        *,
        timeout_seconds: Optional[float] = None,
    ) -> requests.Response:
        return requests.post(
            self._message_url(),
            headers={
                "Authorization": f"QQBot {token}",
                "Content-Type": "application/json",
            },
            json={"content": content, "msg_type": 0},
            timeout=timeout_seconds or 15,
        )

    def send_to_qqbot(
        self,
        content: str,
        title: Optional[str] = None,
        *,
        timeout_seconds: Optional[float] = None,
    ) -> bool:
        """发送 QQ 机器人主动消息；全部分片成功才返回 True。"""
        if not (self._app_id and self._client_secret and self._target_id):
            logger.warning("QQ Bot credentials not fully configured, skipping notification")
            return False
        sanitized = strip_hidden_markdown_metadata(content).strip()
        if not sanitized:
            logger.warning("QQ Bot message content is empty, skipping notification")
            return False
        text = f"{title}\n\n{sanitized}" if title else sanitized
        chunks = self._split_content(text)
        try:
            for index, chunk in enumerate(chunks, start=1):
                token = self._get_access_token(timeout_seconds=timeout_seconds)
                if not token:
                    return False
                try:
                    response = self._post_message(chunk, token, timeout_seconds=timeout_seconds)
                    if response.status_code == 401:
                        token = self._get_access_token(
                            timeout_seconds=timeout_seconds,
                            force_refresh=True,
                        )
                        if not token:
                            return False
                        response = self._post_message(chunk, token, timeout_seconds=timeout_seconds)
                except requests.RequestException as exc:
                    logger.error("QQ Bot message request failed: %s", type(exc).__name__)
                    return False
                if response.status_code != 200:
                    logger.error(
                        "QQ Bot message send failed: HTTP %s (chunk %s/%s)",
                        response.status_code,
                        index,
                        len(chunks),
                    )
                    return False
            logger.info("QQ Bot message sent (%s chunk(s))", len(chunks))
            return True
        except Exception as exc:  # pragma: no cover - defensive boundary
            logger.error("Failed to send QQ Bot message: %s", type(exc).__name__)
            return False
