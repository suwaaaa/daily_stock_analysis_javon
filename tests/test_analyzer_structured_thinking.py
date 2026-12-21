# -*- coding: utf-8 -*-
"""Structured analysis turns off hidden reasoning for DeepSeek Flash/Pro.

Reasoning tokens are billed against ``max_tokens``; a long analysis JSON that
hits the cap is truncated mid-string and fails JSON validation. Structured
calls therefore send ``thinking: disabled`` unless config says otherwise.
"""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.agent.llm_adapter import (
    apply_thinking_extra_body_to_model_list,
    get_structured_output_thinking_extra_body,
    get_thinking_extra_body,
)
from src.analyzer import GeminiAnalyzer

_DISABLED = {"thinking": {"type": "disabled"}}


def _make_analyzer() -> GeminiAnalyzer:
    cfg = MagicMock()
    cfg.litellm_model = "deepseek/deepseek-flash"
    cfg.litellm_fallback_models = []
    cfg.deepseek_api_keys = ["sk-deepseek-testkey-1234"]
    cfg.gemini_api_keys = []
    cfg.anthropic_api_keys = []
    cfg.openai_api_keys = []
    cfg.llm_model_list = []
    cfg.openai_base_url = None
    cfg.generation_backend = "litellm"
    cfg.generation_fallback_backend = ""
    analyzer = GeminiAnalyzer.__new__(GeminiAnalyzer)
    analyzer._router = None
    analyzer._litellm_available = True
    analyzer._config_override = cfg
    return analyzer


def test_structured_output_disables_deepseek_thinking_without_touching_other_modes():
    assert get_structured_output_thinking_extra_body("deepseek-flash") == _DISABLED
    assert get_structured_output_thinking_extra_body("DeepSeek-V4-Pro") == _DISABLED
    # Conversational / tool-calling defaults stay untouched.
    assert get_thinking_extra_body("deepseek-flash") is None
    assert get_thinking_extra_body("deepseek-v4-pro") is None
    # Unrelated models keep their existing thinking behaviour.
    assert get_structured_output_thinking_extra_body("MiniMax-M3.1-Flash") == {"reasoning_effort": "low"}
    assert get_structured_output_thinking_extra_body("deepseek-reasoner") is None
    assert get_structured_output_thinking_extra_body("gemini-3-flash-preview") is None


def test_structured_model_list_disables_thinking_and_keeps_explicit_config():
    original = [
        {
            "model_name": "flash",
            "litellm_params": {"model": "deepseek/deepseek-flash", "api_key": "k"},
        },
        {
            "model_name": "explicit-enabled",
            "litellm_params": {
                "model": "deepseek/deepseek-flash",
                "extra_body": {"thinking": {"type": "enabled"}},
            },
        },
        {
            "model_name": "explicit-top-level",
            "litellm_params": {
                "model": "deepseek/deepseek-flash",
                "thinking": {"type": "enabled"},
            },
        },
    ]

    prepared = apply_thinking_extra_body_to_model_list(original, structured_output=True)

    assert prepared[0]["litellm_params"]["extra_body"] == _DISABLED
    assert "extra_body" not in original[0]["litellm_params"]
    assert prepared[1]["litellm_params"]["extra_body"] == {"thinking": {"type": "enabled"}}
    assert "extra_body" not in prepared[2]["litellm_params"]

    # The agent router keeps the conversational defaults for the same models.
    conversational = apply_thinking_extra_body_to_model_list(original)
    assert conversational[0] == original[0]


def test_call_litellm_impl_requests_thinking_disabled_for_deepseek_flash():
    analyzer = _make_analyzer()
    captured = {}
    response_text = (
        '{"sentiment_score": 60, "trend_prediction": "看多", '
        '"operation_advice": "持有", "analysis_summary": "fixture"}'
    )

    def fake_dispatch(model, call_kwargs, **_):
        captured["model"] = model
        captured["kwargs"] = dict(call_kwargs)
        return SimpleNamespace(
            model=model,
            usage=None,
            choices=[SimpleNamespace(message=SimpleNamespace(content=response_text))],
        )

    with patch.object(analyzer, "_dispatch_litellm_completion", side_effect=fake_dispatch):
        text, model, _usage = analyzer._call_litellm_impl(
            "prompt",
            {"max_output_tokens": 8192, "temperature": 0.7},
        )

    assert captured["model"] == "deepseek/deepseek-flash"
    assert captured["kwargs"]["extra_body"] == _DISABLED
    assert captured["kwargs"]["max_tokens"] == 8192
    assert model == "deepseek/deepseek-flash"
    assert response_text in text
