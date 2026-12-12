from pathlib import Path

from audiobook.domain.models import Publication
from audiobook.ingestion.epub import ingest_epub
from audiobook.ingestion.jats import ingest_jats


class UnsupportedInputError(ValueError):
    pass


def ingest(path: Path, *, visual_reference: Path | None = None) -> Publication:
    suffix = path.suffix.lower()
    if suffix in {".xml", ".jats"}:
        return ingest_jats(path, visual_reference=visual_reference)
    if suffix == ".epub":
        return ingest_epub(path)
    if suffix == ".pdf":
        raise UnsupportedInputError(
            "PDF-only extraction is intentionally not enabled for this vertical slice. "
            "Use publisher JATS XML as the source and pass the PDF as --pdf visual reference."
        )
    raise UnsupportedInputError(f"Unsupported input type: {suffix or '<none>'}")


__all__ = ["UnsupportedInputError", "ingest"]
