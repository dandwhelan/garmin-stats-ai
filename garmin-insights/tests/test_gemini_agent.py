"""Tests for Gemini chat, SSE streaming, tool-calling loop, and config provider selection."""

from __future__ import annotations

import json

import pytest

from garmin_insights import agent as agent_mod
from garmin_insights.agent import (
    HealthAgent,
    _anthropic_tools_to_gemini,
    _clean_gemini_schema,
)
from garmin_insights.config import Settings
from garmin_insights.tools.query_tools import get_all_tools_anthropic


def test_settings_active_provider_and_model():
    s_default = Settings(anthropic_api_key="a", gemini_api_key="")
    assert s_default.active_provider == "anthropic"
    assert s_default.active_model == s_default.claude_model

    s_auto_gem = Settings(anthropic_api_key="a", gemini_api_key="g-key")
    assert s_auto_gem.active_provider == "gemini"
    assert s_auto_gem.active_model == "gemini-3.5-flash-lite"

    s_override = Settings(
        gemini_api_key="g-key",
        gemini_model="gemini-3.5-flash-lite",
        gemini_chat_model="gemini-3.5-flash",
    )
    assert s_override.active_model == "gemini-3.5-flash"

    s_force_anth = Settings(ai_provider="anthropic", anthropic_api_key="a", gemini_api_key="g-key")
    assert s_force_anth.active_provider == "anthropic"


def _make_settings(sample_settings, **overrides) -> Settings:
    return Settings(
        sqlite_db_path=sample_settings.sqlite_db_path,
        display_name="Dan",
        biological_sex="Male",
        anthropic_api_key="test-anth-key",
        **overrides,
    )


def test_clean_and_convert_all_42_tools_to_gemini(sample_settings):
    ag = HealthAgent(_make_settings(sample_settings))
    raw_tools = get_all_tools_anthropic(ag._tool_handler)
    converted = _anthropic_tools_to_gemini(raw_tools)
    decls = converted[0]["functionDeclarations"]
    assert len(decls) == len(raw_tools) == 42

    # Verify unsupported schema keys were stripped recursively.
    dumped = json.dumps(decls)
    assert "additionalProperties" not in dumped
    assert "$schema" not in dumped

    cleaned = _clean_gemini_schema({
        "type": ["string", "null"],
        "additionalProperties": False,
        "default": "x",
    })
    assert cleaned == {"type": "string", "nullable": True}


def test_gemini_chat_multi_round_tool_call_and_thought_signature(sample_settings, monkeypatch):
    s = _make_settings(
        sample_settings,
        gemini_api_key="test-key",
        gemini_model="gemini-3.5-flash-lite",
    )
    ag = HealthAgent(s)
    calls: list[dict] = []

    class _FakeResp:
        def __init__(self, body, ok=True, status_code=200):
            self._body = body
            self.ok = ok
            self.status_code = status_code
            self.text = json.dumps(body)

        def json(self):
            return self._body

    responses = [
        _FakeResp({
            "candidates": [{
                "finishReason": "STOP",
                "content": {
                    "role": "model",
                    "parts": [
                        {"text": "Let me check baselines.", "thought": True},
                        {
                            "functionCall": {"name": "get_my_baselines", "args": {}},
                            "thoughtSignature": "sig-abc-123",
                        },
                    ],
                },
            }]
        }),
        _FakeResp({
            "candidates": [{
                "finishReason": "STOP",
                "content": {
                    "role": "model",
                    "parts": [
                        {"text": "internal thought", "thought": True},
                        {"text": "Your baselines look steady."},
                    ],
                },
            }]
        }),
    ]

    def _fake_post(url, headers=None, json=None, timeout=None):
        calls.append({"url": url, "headers": headers, "json": json})
        return responses.pop(0)

    monkeypatch.setattr(agent_mod.requests, "post", _fake_post)
    history: list[dict] = []
    out = ag.chat("How are my baselines?", history=history)

    assert out == "Your baselines look steady."
    assert len(calls) == 2
    assert calls[0]["headers"]["x-goog-api-key"] == "test-key"
    assert "gemini-3.5-flash-lite:generateContent" in calls[0]["url"]
    # Second request must echo the thoughtSignature back on the model turn.
    second_contents = calls[1]["json"]["contents"]
    model_parts = second_contents[-2]["parts"]
    assert any(p.get("thoughtSignature") == "sig-abc-123" for p in model_parts)
    assert second_contents[-1]["parts"][0]["functionResponse"]["name"] == "get_my_baselines"
    assert history == [
        {"role": "user", "content": "How are my baselines?"},
        {"role": "assistant", "content": "Your baselines look steady."},
    ]


def test_gemini_chat_stream_sse_and_rollback(sample_settings, monkeypatch):
    s = _make_settings(
        sample_settings,
        gemini_api_key="test-key",
        gemini_model="gemini-3.5-flash-lite",
    )
    ag = HealthAgent(s)

    class _FakeStreamResp:
        def __init__(self, lines, ok=True, status_code=200):
            self._lines = lines
            self.ok = ok
            self.status_code = status_code
            self.text = "error"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def iter_lines(self, decode_unicode=True):
            yield from self._lines

    stream_resps = [
        _FakeStreamResp([
            "data: " + json.dumps({"candidates": [{"content": {"parts": [{"functionCall": {"name": "get_my_baselines", "args": {}}}]}}]}),
        ]),
        _FakeStreamResp([
            "data: " + json.dumps({"candidates": [{"content": {"parts": [{"text": "thinking...", "thought": True}]}}]}),
            "data: " + json.dumps({"candidates": [{"content": {"parts": [{"text": "Hello "}]}}]}),
            "data: " + json.dumps({"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "Dan!"}]}}]}),
        ]),
    ]

    def _fake_post(url, params=None, headers=None, json=None, stream=False, timeout=None):
        return stream_resps.pop(0)

    monkeypatch.setattr(agent_mod.requests, "post", _fake_post)
    history: list[dict] = []
    events = list(ag.chat_stream("Hi", history=history))

    assert events == [
        {"type": "tool", "names": ["get_my_baselines"]},
        {"type": "text", "text": "Hello "},
        {"type": "text", "text": "Dan!"},
    ]
    assert history[-1] == {"role": "assistant", "content": "Hello Dan!"}

    # Error rolls back dangling user turn cleanly.
    def _fail_post(*a, **kw):
        return _FakeStreamResp([], ok=False, status_code=402)

    monkeypatch.setattr(agent_mod.requests, "post", _fail_post)
    base = len(history)
    err_events = list(ag.chat_stream("Next question", history=history))
    assert err_events[0]["type"] == "error"
    assert len(history) == base
