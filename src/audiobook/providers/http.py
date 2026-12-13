from __future__ import annotations

import json
import ssl
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

import certifi

from audiobook.providers.contracts import ProviderError, ProviderErrorCode

_OPENAI_RATE_LIMIT = (
    "OpenAI reached a request or token rate limit. Wait before retrying with a shorter reading."
)
_OPENAI_429_MESSAGES = {
    "credit_balance_exhausted": "Your OpenAI API credit balance is exhausted. Check Billing on the OpenAI API Platform.",
    "insufficient_quota": "OpenAI API billing or usage limits blocked the draft. Check your API credit balance and limits.",
    "organization_usage_limit_exceeded": "Your OpenAI API organization reached its assigned usage limit. Check the organization’s Limits page.",
    "organization_spend_limit_exceeded": "Your OpenAI API organization reached its spending limit. Check the organization’s Limits page.",
    "project_spend_limit_exceeded": "Your OpenAI API project reached its spending limit. Check the project’s Limits page.",
    "api_key_spend_limit_exceeded": "Your OpenAI API key reached its spending limit. Check the key’s settings on the OpenAI API Platform.",
    "rate_limit_exceeded": _OPENAI_RATE_LIMIT,
    "rate_limit_error": _OPENAI_RATE_LIMIT,
    "slow_down": _OPENAI_RATE_LIMIT,
}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _openai_429_message(response: HTTPError) -> str:
    try:
        with response:
            error = json.loads(response.read(16_384)).get("error", {})
        for identifier in (error.get("code"), error.get("type")):
            if isinstance(identifier, str) and identifier in _OPENAI_429_MESSAGES:
                return _OPENAI_429_MESSAGES[identifier]
    except (AttributeError, OSError, ValueError):
        pass
    return "OpenAI limited the draft request. Check your OpenAI API credit balance and limits before retrying."


def post_json(provider: str, url: str, payload: dict, headers: dict[str, str]) -> dict:
    request = Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    opener = build_opener(
        _NoRedirect(), HTTPSHandler(context=ssl.create_default_context(cafile=certifi.where()))
    )
    try:
        with opener.open(request, timeout=90) as response:
            data = response.read(32_000_001)
        if len(data) > 32_000_000:
            raise ValueError("response too large")
        value = json.loads(data)
        if not isinstance(value, dict):
            raise ValueError("unexpected response")
        return value
    except HTTPError as exc:
        code = {
            400: ProviderErrorCode.INVALID_REQUEST,
            401: ProviderErrorCode.UNAVAILABLE,
            403: ProviderErrorCode.UNAVAILABLE,
            429: ProviderErrorCode.RATE_LIMITED,
        }.get(
            exc.code,
            ProviderErrorCode.TRANSIENT if exc.code >= 500 else ProviderErrorCode.PERMANENT,
        )
        message = f"{provider} returned HTTP {exc.code}. Check that the API key, service and billing are enabled."
        if provider == "openai" and exc.code == 429:
            message = _openai_429_message(exc)
        raise ProviderError(message, code=code, provider_id=provider) from None
    except (URLError, TimeoutError, ValueError):
        raise ProviderError(
            f"{provider} did not return a usable response.",
            code=ProviderErrorCode.TRANSIENT,
            provider_id=provider,
        ) from None
