"""Technical Audiobook Processor."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("technical-audiobook-processor")
except PackageNotFoundError:
    __version__ = "Unknown"
