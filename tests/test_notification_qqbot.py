# -*- coding: utf-8 -*-
"""Tests for the official QQ Bot proactive notification channel."""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.config import Config
from src.core.config_registry import get_field_definition, get_registered_field_keys
from src.notification import NotificationChannel, NotificationService
from src.notification_routing import ROUTABLE_NOTIFICATION_CHANNELS, split_notification_route_channels
from src.notification_sender import QqbotSender
from src.notification_sender.qqbot_sender import (
    QQBOT_API_BASE,
    QQBOT_MAX_MESSAGE_CHARS,
    QQBOT_TOKEN_URL,
)


def _make_response(status_code: int, payload=None):
    response = mock.MagicMock()
    response.status_code = status_code
    response.json.return_value = payload if payload is not None else {}
    return response


def _make_config(**overrides) -> Config:
    return Config(stock_list=[], **overrides)


def _qqbot_config(**overrides) -> Config:
    values = {
        "qqbot_app_id": "1900000001",
        "qqbot_client_secret": "client-secret",
        "qqbot_target_id": "OPENID-123",
        "qqbot_target_type": "c2c",
    }
    values.update(overrides)
    return _make_config(**values)


class QqbotSenderTestCase(unittest.TestCase):
    def test_static_configuration_requires_all_three_keys(self):
        self.assertTrue(QqbotSender.is_static_configured(_qqbot_config()))
        self.assertTrue(QqbotSender.is_static_configured(_qqbot_config(qqbot_target_type="group")))
        self.assertFalse(QqbotSender.is_static_configured(_make_config()))
        self.assertFalse(QqbotSender.is_static_configured(_qqbot_config(qqbot_client_secret="")))
        self.assertFalse(QqbotSender.is_static_configured(_qqbot_config(qqbot_target_id="  ")))
        self.assertFalse(QqbotSender.is_static_configured(_qqbot_config(qqbot_target_type="channel")))

    @mock.patch("src.notification_sender.qqbot_sender.requests.post")
    def test_send_to_c2c_uses_official_token_and_message_api(self, mock_post):
        mock_post.side_effect = [
            _make_response(200, {"access_token": "tok-1", "expires_in": "7200"}),
            _make_response(200, {"id": "msg-1"}),
        ]
        sender = QqbotSender(_qqbot_config())

        ok = sender.send_to_qqbot("正文内容")

        self.assertTrue(ok)
        self.assertEqual(mock_post.call_count, 2)
        token_call, message_call = mock_post.call_args_list
        self.assertEqual(token_call.args[0], QQBOT_TOKEN_URL)
        self.assertEqual(token_call.kwargs["json"], {"appId": "1900000001", "clientSecret": "client-secret"})
        self.assertEqual(message_call.args[0], f"{QQBOT_API_BASE}/v2/users/OPENID-123/messages")
        self.assertEqual(message_call.kwargs["json"], {"content": "正文内容", "msg_type": 0})
        self.assertEqual(message_call.kwargs["headers"]["Authorization"], "QQBot tok-1")
        self.assertEqual(message_call.kwargs["headers"]["Content-Type"], "application/json")

    @mock.patch("src.notification_sender.qqbot_sender.requests.post")
    def test_group_target_prepends_title_and_reuses_cached_token(self, mock_post):
        mock_post.side_effect = [
            _make_response(200, {"access_token": "tok-1", "expires_in": 7200}),
            _make_response(200, {"id": "msg-1"}),
            _make_response(200, {"id": "msg-2"}),
        ]
        sender = QqbotSender(_qqbot_config(qqbot_target_type="group", qqbot_target_id="GROUP-9"))

        self.assertTrue(sender.send_to_qqbot("第一段", title="日报"))
        self.assertTrue(sender.send_to_qqbot("第二段"))

        self.assertEqual(mock_post.call_count, 3)
        first_token_calls = [
            call for call in mock_post.call_args_list if call.args[0] == QQBOT_TOKEN_URL
        ]
        self.assertEqual(len(first_token_calls), 1)
        message_calls = [
            call for call in mock_post.call_args_list if call.args[0] != QQBOT_TOKEN_URL
        ]
        self.assertEqual(len(message_calls), 2)
        self.assertEqual(message_calls[0].args[0], f"{QQBOT_API_BASE}/v2/groups/GROUP-9/messages")
        self.assertEqual(message_calls[0].kwargs["json"]["content"], "日报\n\n第一段")
        self.assertEqual(message_calls[1].kwargs["json"]["content"], "第二段")

    @mock.patch("src.notification_sender.qqbot_sender.requests.post")
    def test_401_refreshes_token_and_retries_the_chunk_once(self, mock_post):
        mock_post.side_effect = [
            _make_response(200, {"access_token": "tok-old", "expires_in": 7200}),
            _make_response(401, {"message": "token expired"}),
            _make_response(200, {"access_token": "tok-new", "expires_in": 7200}),
            _make_response(200, {"id": "msg-1"}),
        ]
        sender = QqbotSender(_qqbot_config())

        ok = sender.send_to_qqbot("content")

        self.assertTrue(ok)
        self.assertEqual(mock_post.call_count, 4)
        self.assertEqual(mock_post.call_args_list[1].kwargs["headers"]["Authorization"], "QQBot tok-old")
        self.assertEqual(mock_post.call_args_list[3].kwargs["headers"]["Authorization"], "QQBot tok-new")

    @mock.patch("src.notification_sender.qqbot_sender.requests.post")
    def test_persistent_401_after_refresh_fails(self, mock_post):
        mock_post.side_effect = [
            _make_response(200, {"access_token": "tok-old", "expires_in": 7200}),
            _make_response(401, {}),
            _make_response(200, {"access_token": "tok-new", "expires_in": 7200}),
            _make_response(401, {}),
        ]
        sender = QqbotSender(_qqbot_config())

        self.assertFalse(sender.send_to_qqbot("content"))
        self.assertEqual(mock_post.call_count, 4)

    def test_split_content_respects_limit_and_keeps_every_character(self):
        lines = [f"第{i:04d}行 " + ("数据" * 20) + "\n" for i in range(60)]
        lines.append("X" * 2500 + "\n")
        text = "".join(lines)

        chunks = QqbotSender._split_content(text, limit=QQBOT_MAX_MESSAGE_CHARS)

        self.assertGreater(len(chunks), 2)
        total = len(chunks)
        for index, chunk in enumerate(chunks, start=1):
            self.assertLessEqual(len(chunk), QQBOT_MAX_MESSAGE_CHARS)
            prefix = f"（{index}/{total}）\n"
            self.assertTrue(chunk.startswith(prefix))
        rebuilt = "".join(chunk.split("\n", 1)[1] for chunk in chunks)
        self.assertEqual(rebuilt, text)

    def test_split_content_keeps_short_text_single_chunk(self):
        self.assertEqual(QqbotSender._split_content("short"), ["short"])

    @mock.patch("src.notification_sender.qqbot_sender.requests.post")
    def test_long_message_is_sent_as_multiple_chunks(self, mock_post):
        body = ("line\n" * 600).strip()
        chunks = QqbotSender._split_content(body)
        self.assertGreater(len(chunks), 1)
        mock_post.side_effect = [
            _make_response(200, {"access_token": "tok-1", "expires_in": 7200})
        ] + [_make_response(200, {"id": f"msg-{i}"}) for i in range(len(chunks))]
        sender = QqbotSender(_qqbot_config())

        self.assertTrue(sender.send_to_qqbot(body))

        self.assertEqual(mock_post.call_count, 1 + len(chunks))
        for call, chunk in zip(mock_post.call_args_list[1:], chunks):
            self.assertEqual(call.kwargs["json"]["content"], chunk)

    @mock.patch("src.notification_sender.qqbot_sender.requests.post")
    def test_missing_configuration_or_empty_content_skips_request(self, mock_post):
        self.assertFalse(QqbotSender(_make_config()).send_to_qqbot("正文"))
        self.assertFalse(QqbotSender(_qqbot_config()).send_to_qqbot("   "))
        mock_post.assert_not_called()

    @mock.patch("src.notification_sender.qqbot_sender.requests.post")
    def test_token_failure_returns_false_without_sending(self, mock_post):
        mock_post.return_value = _make_response(500, {"message": "boom"})

        self.assertFalse(QqbotSender(_qqbot_config()).send_to_qqbot("content"))
        self.assertEqual(mock_post.call_count, 1)

    @mock.patch("src.notification_sender.qqbot_sender.requests.post")
    def test_message_failure_returns_false(self, mock_post):
        mock_post.side_effect = [
            _make_response(200, {"access_token": "tok-1", "expires_in": 7200}),
            _make_response(500, {"message": "boom"}),
        ]

        self.assertFalse(QqbotSender(_qqbot_config()).send_to_qqbot("content"))


class QqbotChannelIntegrationTestCase(unittest.TestCase):
    @mock.patch("src.notification_sender.qqbot_sender.requests.post")
    @mock.patch("src.notification.get_config")
    def test_service_detects_channel_and_sends_through_it(self, mock_get_config, mock_post):
        mock_get_config.return_value = _qqbot_config()
        mock_post.side_effect = [
            _make_response(200, {"access_token": "tok-1", "expires_in": 7200}),
            _make_response(200, {"id": "msg-1"}),
        ]
        service = NotificationService()

        self.assertIn(NotificationChannel.QQBOT, service.get_available_channels())
        self.assertTrue(service.send_to_qqbot("QQ 正文"))
        self.assertEqual(mock_post.call_args_list[1].kwargs["json"]["content"], "QQ 正文")

    def test_routing_allows_qqbot(self):
        self.assertIn("qqbot", ROUTABLE_NOTIFICATION_CHANNELS)
        valid, invalid = split_notification_route_channels(["qqbot", "telegram", "bogus"])
        self.assertEqual(valid, ["qqbot", "telegram"])
        self.assertEqual(invalid, ["bogus"])

    @mock.patch("src.notification.get_config")
    def test_empty_routes_prefer_configured_qqbot(self, mock_get_config):
        mock_get_config.return_value = _qqbot_config(
            wechat_webhook_url="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test",
            pushplus_token="pushplus-token",
        )
        service = NotificationService()

        self.assertEqual(
            set(service.get_available_channels()),
            {NotificationChannel.QQBOT, NotificationChannel.WECHAT, NotificationChannel.PUSHPLUS},
        )
        for route_type in ("report", "alert", "system_error"):
            self.assertEqual(service.get_channels_for_route(route_type), [NotificationChannel.QQBOT])

    @mock.patch("src.notification.get_config")
    def test_explicit_route_can_select_wecom_or_wechat_pushplus(self, mock_get_config):
        mock_get_config.return_value = _qqbot_config(
            wechat_webhook_url="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test",
            pushplus_token="pushplus-token",
            notification_report_channels=["pushplus"],
            notification_alert_channels=["wechat"],
        )
        service = NotificationService()

        self.assertEqual(service.get_channels_for_route("report"), [NotificationChannel.PUSHPLUS])
        self.assertEqual(service.get_channels_for_route("alert"), [NotificationChannel.WECHAT])
        self.assertEqual(service.get_channels_for_route("system_error"), [NotificationChannel.QQBOT])

    @mock.patch.dict(
        os.environ,
        {
            "QQBOT_APP_ID": "1900000001",
            "QQBOT_CLIENT_SECRET": "client-secret",
            "QQBOT_TARGET_ID": "OPENID-123",
            "QQBOT_TARGET_TYPE": "GROUP",
        },
        clear=False,
    )
    def test_config_from_env_reads_qqbot_settings(self):
        cfg = Config._load_from_env()

        self.assertEqual(cfg.qqbot_app_id, "1900000001")
        self.assertEqual(cfg.qqbot_client_secret, "client-secret")
        self.assertEqual(cfg.qqbot_target_id, "OPENID-123")
        self.assertEqual(cfg.qqbot_target_type, "group")

    def test_config_registry_registers_qqbot_fields(self):
        keys = set(get_registered_field_keys())
        for key in ("QQBOT_APP_ID", "QQBOT_CLIENT_SECRET", "QQBOT_TARGET_ID", "QQBOT_TARGET_TYPE"):
            self.assertIn(key, keys)
        secret = get_field_definition("QQBOT_CLIENT_SECRET")
        self.assertTrue(secret["is_sensitive"])
        target_type = get_field_definition("QQBOT_TARGET_TYPE")
        self.assertEqual(target_type["default_value"], "c2c")
        self.assertEqual([option["value"] for option in target_type["options"]], ["c2c", "group"])


if __name__ == "__main__":
    unittest.main()
