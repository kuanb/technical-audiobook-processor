"""Entry point for the Mac bundle's private localhost server."""

from __future__ import annotations

import argparse
import os
import socket
from dataclasses import replace
from pathlib import Path

import uvicorn

from audiobook.config import AppConfig
from audiobook.orchestration import ApplicationService
from audiobook.providers.registry import ProviderConfig
from audiobook.web import create_app


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--ready-file", required=True, type=Path)
    args = parser.parse_args()
    config = replace(
        AppConfig.from_env(args.workspace), providers=ProviderConfig(), voice="Samantha"
    )
    service = ApplicationService(config)
    app = create_app(
        service,
        desktop_token=os.environ["AUDIOBOOK_DESKTOP_TOKEN"],
        keychain=Path(os.environ["AUDIOBOOK_KEYCHAIN_HELPER"]),
    )
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(128)
        port = listener.getsockname()[1]
        pending = args.ready_file.with_suffix(".tmp")
        pending.write_text(str(port), encoding="ascii")
        pending.replace(args.ready_file)
        server = uvicorn.Server(
            uvicorn.Config(app, access_log=False, loop="asyncio", http="h11", ws="none")
        )
        server.run(sockets=[listener])


if __name__ == "__main__":
    main()
