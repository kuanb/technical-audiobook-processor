from __future__ import annotations

import json
import ssl
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

import certifi

from audiobook.providers.contracts import ProviderError, ProviderErrorCode


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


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
        raise ProviderError(
            f"{provider} returned HTTP {exc.code}. Check that the API key, service and billing are enabled.",
            code=code,
            provider_id=provider,
        ) from None
    except (URLError, TimeoutError, ValueError):
        raise ProviderError(
            f"{provider} did not return a usable response.",
            code=ProviderErrorCode.TRANSIENT,
            provider_id=provider,
        ) from None
