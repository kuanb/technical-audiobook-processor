from __future__ import annotations

import json
import subprocess
from pathlib import Path


def recognize_pdf_pages(helper: Path, path: Path, page_numbers: list[int]) -> dict[int, str]:
    pages = [str(number) for number in page_numbers]
    try:
        result = subprocess.run(
            [str(helper), str(path), *pages],
            capture_output=True,
            check=True,
            timeout=60 + 15 * len(pages),
        )
        recognized = json.loads(result.stdout)
        if not isinstance(recognized, dict) or set(recognized) != set(pages):
            raise ValueError("Unexpected OCR page results")
        if not all(isinstance(text, str) for text in recognized.values()):
            raise ValueError("Unexpected OCR text results")
    except (OSError, subprocess.SubprocessError, ValueError):
        raise ValueError(
            f"Local text recognition could not read {path.name}. Try an OCR copy."
        ) from None
    return {int(page): text.strip() for page, text in recognized.items()}
