"""Feature 3 — thought traces visible on models where available.

Models that return thinking/reasoning/thought traces (Claude thinking
blocks, OpenAI-compat `reasoning_content`, `message.reasoning`, ...)
render the trace in a dim/secondary color BEFORE the main response.
"""
import io
import json
import os
import sys
from contextlib import redirect_stdout

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import prism32


class _FakeResp:
    def __init__(self, payload):
        self._data = json.dumps(payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self._data


def _drive_ask_ai(payload, **kw):
    """Run a non-streaming ask_ai against a canned response, capturing output."""
    captured = io.StringIO()
    old_urlopen = prism32.urlopen_with_ssl

    def fake_urlopen(req, timeout=None, **_):
        return _FakeResp(payload)

    try:
        prism32.urlopen_with_ssl = fake_urlopen
        with redirect_stdout(captured):
            out = prism32.ask_ai([{"role": "user", "content": "hi"}],
                                 stream=False, retry=0,
                                 api_base="http://127.0.0.1:9/v1",
                                 api_key="sk-test", model="test-model",
                                 **kw)
            print(out)  # the caller renders the response AFTER ask_ai returns
    finally:
        prism32.urlopen_with_ssl = old_urlopen
    return out, captured.getvalue()


class TestNonStreamingThoughtTraces:
    def test_reasoning_content_field_is_shown_first(self):
        out, shown = _drive_ask_ai({
            "choices": [{"message": {"role": "assistant", "content": "the answer",
                                     "reasoning_content": "let me weigh the options"}}]})
        assert out == "the answer"
        assert "let me weigh the options" in shown
        assert shown.index("let me weigh the options") < shown.index("the answer")

    def test_thinking_field_is_shown(self):
        out, shown = _drive_ask_ai({
            "choices": [{"message": {"role": "assistant", "content": "done",
                                     "thinking": "first I inspect the tree"}}]})
        assert out == "done"
        assert "first I inspect the tree" in shown

    def test_reasoning_field_is_shown(self):
        out, shown = _drive_ask_ai({
            "choices": [{"message": {"role": "assistant", "content": "done",
                                     "reasoning": "message.reasoning path"}}]})
        assert out == "done"
        assert "message.reasoning path" in shown

    def test_thought_field_is_shown(self):
        out, shown = _drive_ask_ai({
            "choices": [{"message": {"role": "assistant", "content": "done",
                                     "thought": "a fleeting thought"}}]})
        assert out == "done"
        assert "a fleeting thought" in shown

    def test_response_level_thinking_field_is_shown(self):
        out, shown = _drive_ask_ai({
            "thinking": "top-level response thinking",
            "choices": [{"message": {"role": "assistant", "content": "done"}}]})
        assert out == "done"
        assert "top-level response thinking" in shown

    def test_trace_is_rendered_dim(self):
        old_ansi = prism32._ANSI_ENABLED
        try:
            prism32._ANSI_ENABLED = True  # non-tty runs the plain theme
            out, shown = _drive_ask_ai({
                "choices": [{"message": {"role": "assistant", "content": "ok",
                                         "reasoning_content": "dim me"}}]})
            dim_code = prism32.T()['dim']
        finally:
            prism32._ANSI_ENABLED = old_ansi
        assert "dim me" in shown
        assert dim_code in shown  # rendered in the theme's dim/secondary color

    def test_no_thought_fields_prints_nothing_extra(self):
        out, shown = _drive_ask_ai({
            "choices": [{"message": {"role": "assistant", "content": "plain"}}]})
        assert out == "plain"
        assert shown.strip() == "plain"  # only the response, no trace block


class TestAnthropicThinkingBlocks:
    def test_content_block_type_thinking_is_shown_first(self):
        captured = io.StringIO()
        old_urlopen = prism32.urlopen_with_ssl

        def fake_urlopen(req, timeout=None, **_):
            return _FakeResp({
                "content": [{"type": "thinking", "thinking": "claude ponders"},
                            {"type": "text", "text": "the plan"}],
                "usage": {"input_tokens": 3, "output_tokens": 5}})

        try:
            prism32.urlopen_with_ssl = fake_urlopen
            with redirect_stdout(captured):
                out = prism32._ask_anthropic_native(
                    [{"role": "user", "content": "hi"}], False, 0, 2, None,
                    "https://api.anthropic.com", "sk-test", "claude-x")
                print(out)  # caller renders the response after the call
        finally:
            prism32.urlopen_with_ssl = old_urlopen
        shown = captured.getvalue()
        assert out == "the plan"
        assert "claude ponders" in shown
        assert shown.index("claude ponders") < shown.index("the plan")

    def test_content_block_type_reasoning_is_shown(self):
        captured = io.StringIO()
        old_urlopen = prism32.urlopen_with_ssl

        def fake_urlopen(req, timeout=None, **_):
            return _FakeResp({
                "content": [{"type": "reasoning", "text": "reasoning block text"},
                            {"type": "text", "text": "answer"}],
                "usage": {"input_tokens": 1, "output_tokens": 1}})

        try:
            prism32.urlopen_with_ssl = fake_urlopen
            with redirect_stdout(captured):
                out = prism32._ask_anthropic_native(
                    [{"role": "user", "content": "hi"}], False, 0, 2, None,
                    "https://api.anthropic.com", "sk-test", "claude-x")
        finally:
            prism32.urlopen_with_ssl = old_urlopen
        assert out == "answer"
        assert "reasoning block text" in captured.getvalue()


class TestStreamingThoughtTraces:
    def _stream(self, lines):
        captured = io.StringIO()
        with redirect_stdout(captured):
            out = prism32.stream_response(iter(lines))
        return out, captured.getvalue()

    def test_streaming_thinking_delta_is_shown_first(self):
        out, shown = self._stream([
            b'data: {"choices":[{"delta":{"thinking":"streaming thought"},"index":0}]}\n\n',
            b'data: {"choices":[{"delta":{"content":"final words"},"index":0}]}\n\n',
            b'data: [DONE]\n\n',
        ])
        assert out == "final words"
        assert "streaming thought" in shown
        assert shown.index("streaming thought") < shown.index("final words")

    def test_streaming_thought_delta_is_shown(self):
        out, shown = self._stream([
            b'data: {"choices":[{"delta":{"thought":"short thought"},"index":0}]}\n\n',
            b'data: {"choices":[{"delta":{"content":"body"},"index":0}]}\n\n',
            b'data: [DONE]\n\n',
        ])
        assert out == "body"
        assert "short thought" in shown

    def test_streaming_reasoning_content_still_works(self):
        out, shown = self._stream([
            b'data: {"choices":[{"delta":{"reasoning_content":"legacy trace"},"index":0}]}\n\n',
            b'data: {"choices":[{"delta":{"content":"body"},"index":0}]}\n\n',
            b'data: [DONE]\n\n',
        ])
        assert out == "body"
        assert "legacy trace" in shown

    def test_anthropic_thinking_delta_adapter_maps_trace(self):
        """_AnthropicToOpenAIStream converts thinking_delta so the shared
        renderer shows Claude thought traces too."""
        raw = [
            b'data: {"type":"content_block_delta","delta":{"type":"thinking_delta","thinking":"claude stream thought"}}\n',
            b'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"answer"}}\n',
            b'data: {"type":"message_stop"}\n',
        ]
        out, shown = self._stream(prism32._AnthropicToOpenAIStream(iter(raw)))
        assert out == "answer"
        assert "claude stream thought" in shown
