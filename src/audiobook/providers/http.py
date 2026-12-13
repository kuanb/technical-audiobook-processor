from __future__ import annotations

import json
import re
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
_GOOGLE_REJECTIONS = {
    "API_KEY_INVALID": "Google Cloud rejected the API key. Check the saved key in Settings.",
    "API_KEY_EXPIRED": "The Google Cloud API key expired. Update the key in Settings.",
    "API_KEY_SERVICE_BLOCKED": "This Google Cloud API key does not allow Text-to-Speech.",
    "API_KEY_HTTP_REFERRER_BLOCKED": "Google Cloud blocked this app under the key's website restrictions.",
    "API_KEY_IP_ADDRESS_BLOCKED": "Google Cloud blocked this connection under the key's IP restrictions.",
    "SERVICE_DISABLED": "Cloud Text-to-Speech is disabled in the Google Cloud project.",
    "BILLING_DISABLED": "Google Cloud billing is disabled for the Text-to-Speech project.",
    "SENTENCE_TOO_LONG": "Chirp 3 HD rejected an unusually long sentence.",
}
_HTTP_ERROR_CODES = {
    400: ProviderErrorCode.INVALID_REQUEST,
    401: ProviderErrorCode.UNAVAILABLE,
    403: ProviderErrorCode.UNAVAILABLE,
    429: ProviderErrorCode.RATE_LIMITED,
}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _read_error(response: HTTPError) -> dict:
    try:
        with response:
            error = json.loads(response.read(16_384)).get("error")
        if isinstance(error, dict):
            return error
    except (AttributeError, OSError, ValueError):
        pass
    return {}


def _error_code(status: int) -> ProviderErrorCode:
    fallback = ProviderErrorCode.TRANSIENT if status >= 500 else ProviderErrorCode.PERMANENT
    return _HTTP_ERROR_CODES.get(status, fallback)


def google_error(
    status: int, *, message: object = "", reasons: tuple[object, ...] = ()
) -> ProviderError:
    reason = next(
        (value for value in reasons if isinstance(value, str) and value in _GOOGLE_REJECTIONS),
        None,
    )
    if (
        status == 400
        and isinstance(message, str)
        and re.search(r"\bsentences? (?:that )?(?:is |are )?too long\b", message, re.I)
    ):
        reason = "SENTENCE_TOO_LONG"
    description = _GOOGLE_REJECTIONS.get(reason) if reason else None
    if not description:
        description = {
            400: "Google Cloud rejected the speech input or voice configuration.",
            401: "Google Cloud could not authenticate the request.",
            403: "Google Cloud denied access to Text-to-Speech. Check project billing and API access.",
            429: "Google Cloud Text-to-Speech reached a quota or rate limit.",
        }.get(status, "Google Cloud Text-to-Speech failed to return audio.")
    return ProviderError(
        f"{description} (HTTP {status})",
        code=ProviderErrorCode.INPUT_TOO_LONG
        if reason == "SENTENCE_TOO_LONG"
        else _error_code(status),
        provider_id="google",
        http_status=status,
        reason=reason,
    )


def _provider_http_error(provider: str, exc: HTTPError) -> ProviderError:
    error = _read_error(exc)
    if provider == "google":
        details = error.get("details")
        reasons = (
            tuple(item.get("reason") for item in details if isinstance(item, dict))
            if isinstance(details, list)
            else ()
        )
        return google_error(exc.code, message=error.get("message"), reasons=reasons)

    message = f"{provider} returned HTTP {exc.code}."
    reason = None
    request_id = None
    if provider == "openai":
        header = exc.headers.get("x-request-id", "") if exc.headers else ""
        if re.fullmatch(r"req_[a-fA-F0-9]{16,64}", header):
            request_id = header
        if exc.code == 429:
            for identifier in (error.get("code"), error.get("type")):
                if isinstance(identifier, str) and identifier in _OPENAI_429_MESSAGES:
                    reason = identifier
                    break
            message = (
                _OPENAI_429_MESSAGES[reason]
                if reason
                else "OpenAI limited the draft request. Check your OpenAI API credit balance and limits before retrying."
            )
    return ProviderError(
        message,
        code=_error_code(exc.code),
        provider_id=provider,
        http_status=exc.code,
        reason=reason,
        request_id=request_id,
    )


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
        raise _provider_http_error(provider, exc) from None
    except (URLError, TimeoutError, ValueError):
        raise ProviderError(
            f"{provider} did not return a usable response.",
            code=ProviderErrorCode.TRANSIENT,
            provider_id=provider,
        ) from None
