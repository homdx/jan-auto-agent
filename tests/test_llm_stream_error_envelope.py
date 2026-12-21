"""Offline checks for non-streaming provider error envelopes."""
import io
import json
import urllib.request

import pytest

from tools.llm_stream import request_completion


def response(payload):
    return io.BytesIO(json.dumps(payload).encode())


def call(monkeypatch, replies, retries=2):
    requests, waits = [], []
    def open_mock(*args, **kwargs):
        requests.append(args[0])
        return response(replies.pop(0))
    monkeypatch.setattr(urllib.request, "urlopen", open_mock)
    def run():
        return request_completion(
            "https://offline.invalid/v1/chat/completions", {}, {"model": "test"},
            10, stream=False, error_retries=retries, error_retry_wait_sec=0,
            _sleep_fn=waits.append)
    return run, requests, waits


def test_transient_error_envelope_retries_then_returns_content(monkeypatch):
    run, requests, waits = call(monkeypatch, [
        {"error": {"code": 429, "message": "rate limited"}},
        {"choices": [{"message": {"content": "allowed"}}]},
    ])
    assert run() == "allowed"
    assert len(requests) == 2
    assert len(waits) == 1


@pytest.mark.parametrize("code", [400, 401, 403, 404])
def test_permanent_error_envelope_is_reported_without_retry(monkeypatch, code):
    run, requests, waits = call(monkeypatch, [
        {"error": {"code": code, "message": "invalid request"}}])
    with pytest.raises(RuntimeError, match=rf"HTTP {code}.*invalid request"):
        run()
    assert len(requests) == 1
    assert waits == []


def test_transient_error_envelope_respects_retry_budget(monkeypatch):
    run, requests, waits = call(monkeypatch, [
        {"error": {"code": 503, "message": "unavailable"}} for _ in range(3)])
    with pytest.raises(RuntimeError, match="HTTP 503.*unavailable"):
        run()
    assert len(requests) == 3
    assert len(waits) == 2


def test_unknown_error_is_reported_without_guessing_a_status(monkeypatch):
    run, requests, waits = call(monkeypatch, [{"error": "backend rejected request"}])
    with pytest.raises(RuntimeError, match="backend rejected request"):
        run()
    assert len(requests) == 1
    assert waits == []


def test_null_error_does_not_hide_valid_content(monkeypatch):
    run, requests, waits = call(monkeypatch, [
        {"error": None, "choices": [{"message": {"content": "ok"}}]}])
    assert run() == "ok"
    assert len(requests) == 1
    assert waits == []
