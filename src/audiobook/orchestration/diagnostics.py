from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version
from traceback import walk_tb

from audiobook.providers.contracts import ProviderError


def failure_details(exc: Exception) -> dict[str, str | int]:
    try:
        app_version = version("technical-audiobook-processor")
    except PackageNotFoundError:
        app_version = "Unknown"
    details: dict[str, str | int] = {
        "App version": app_version,
        "Exception": type(exc).__name__,
    }
    if isinstance(exc, ProviderError):
        details.update({"Provider": exc.provider_id, "Provider error": exc.code.value})
        if exc.http_status is not None:
            details["HTTP status"] = exc.http_status
        if exc.reason:
            details["Reason"] = exc.reason
        if exc.request_id:
            details["Provider request ID"] = exc.request_id
    locations = []
    for frame, line in walk_tb(exc.__traceback__):
        module = frame.f_globals.get("__name__", "")
        if module.startswith("audiobook."):
            locations.append(f"{module}:{line} ({frame.f_code.co_name})")
    if locations:
        details["App stack"] = " → ".join(locations[-6:])
    return details
