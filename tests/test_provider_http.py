from __future__ import annotations

import io
import json
from urllib.error import HTTPError

import pytest

from audiobook.providers import http
from audiobook.providers.contracts import ProviderError, ProviderErrorCode


@pytest.mark.parametrize(
    ("provider", "error", "expected"),
    [
        ("openai", {"code": "credit_balance_exhausted"}, "credit balance is exhausted"),
        (
            "openai",
            {"code": "project_spend_limit_exceeded", "type": "insufficient_quota"},
            "project reached its spending limit",
        ),
        ("openai", {"code": "api_key_spend_limit_exceeded"}, "key reached its spending limit"),
        ("openai", {"type": "insufficient_quota"}, "billing or usage limits blocked the draft"),
        ("openai", {"code": "rate_limit_exceeded"}, "request or token rate limit"),
        ("openai", {"code": "unknown"}, "Check your OpenAI API credit balance and limits"),
        ("openai", None, "Check your OpenAI API credit balance and limits"),
        ("google", {"code": "rate_limit_exceeded"}, "reached a quota or rate limit"),
    ],
)
def test_post_json_explains_openai_rate_limit_without_showing_provider_text(
    provider, error, expected, monkeypatch
):
    private_message = "Untrusted provider message"
    body = json.dumps({"error": {**error, "message": private_message}}).encode() if error else b""

    class RejectedRequest:
        def open(self, request, *, timeout):
            raise HTTPError(request.full_url, 429, "Too Many Requests", {}, io.BytesIO(body))

    monkeypatch.setattr(http, "build_opener", lambda *handlers: RejectedRequest())
    with pytest.raises(ProviderError) as raised:
        http.post_json(provider, "https://api.example.com", {}, {})

    assert raised.value.code == ProviderErrorCode.RATE_LIMITED
    assert expected in str(raised.value)
    assert private_message not in str(raised.value)


def test_google_invalid_argument_classifies_long_sentences_without_copying_text(monkeypatch):
    private_text = "private text should never appear in diagnostics"
    body = json.dumps(
        {"error": {"message": f"Your input contains sentences that are too long. {private_text}"}}
    ).encode()

    class RejectedRequest:
        def open(self, request, *, timeout):
            raise HTTPError(request.full_url, 400, "Bad Request", {}, io.BytesIO(body))

    monkeypatch.setattr(http, "build_opener", lambda *handlers: RejectedRequest())
    with pytest.raises(ProviderError) as raised:
        http.post_json("google", "https://api.example.com", {}, {})

    assert raised.value.http_status == 400
    assert raised.value.reason == "SENTENCE_TOO_LONG"
    assert raised.value.code == ProviderErrorCode.INPUT_TOO_LONG
    assert "unusually long sentence" in str(raised.value)
    assert private_text not in str(raised.value)
