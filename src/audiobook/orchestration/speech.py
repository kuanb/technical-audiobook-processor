from __future__ import annotations

import fcntl
import hashlib
import math
import re
import wave
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from audiobook.config import AppConfig
from audiobook.domain.models import NarrationManuscript, SpeechChunk
from audiobook.narration import plan_chunks
from audiobook.providers.contracts import SpeechProvider, SpeechRequest

_MAX_SPLIT_DEPTH = 4
_MIN_SPLIT_CHARACTERS = 48


@dataclass(frozen=True, slots=True)
class PlannedClip:
    chunk: SpeechChunk
    request: SpeechRequest
    cached: bool
    estimated_cost_usd: float
    split_depth: int = 0

    @property
    def split_marker(self) -> Path:
        return self.request.output_path.with_suffix(".split")


@dataclass(frozen=True, slots=True)
class SectionSpeechPlan:
    clips: tuple[PlannedClip, ...]
    estimated_cost_usd: float
    characters_to_synthesize: int
    export_dir: Path
    manifest_path: Path


def estimate_missing_clips(clips: tuple[PlannedClip, ...]) -> dict[str, float]:
    return {clip.request.request_id: clip.estimated_cost_usd for clip in clips if not clip.cached}


def _planned_clip(
    chunk: SpeechChunk, request: SpeechRequest, provider: SpeechProvider, split_depth: int = 0
) -> PlannedClip:
    cached = valid_wav(request.output_path)
    estimate = 0.0 if cached else provider.estimate_cost(request).amount
    return PlannedClip(chunk, request, cached, estimate, split_depth)


def split_speech_clip(clip: PlannedClip, provider: SpeechProvider) -> tuple[PlannedClip, ...]:
    text = clip.request.text
    if clip.split_depth >= _MAX_SPLIT_DEPTH or len(text) < _MIN_SPLIT_CHARACTERS:
        return ()

    # Prefer a break between words, keeping the original whitespace with the left clip.
    midpoint = len(text) // 2
    start, end = len(text) // 4, len(text) * 3 // 4
    boundaries = (match.end() for match in re.finditer(r"\s+", text) if start <= match.end() <= end)
    split = min(boundaries, key=lambda position: abs(position - midpoint), default=midpoint)
    parts = (text[:split], text[split:])
    if not all(part.strip() for part in parts):
        return ()

    children = []
    for index, part in enumerate(parts):
        text_hash = hashlib.sha256(part.encode()).hexdigest()
        identity = hashlib.sha256(f"{clip.chunk.id}:{index}:{text_hash}".encode()).hexdigest()[:20]
        chunk_id = f"chunk-{identity}"
        chunk = clip.chunk.model_copy(
            update={"id": chunk_id, "text": part, "text_sha256": text_hash}
        )
        request = clip.request.model_copy(
            update={
                "request_id": chunk_id,
                "text": part,
                "output_path": clip.request.output_path.with_name(f"{chunk_id}.wav"),
            }
        )
        child = _planned_clip(chunk, request, provider, clip.split_depth + 1)
        children.extend(_expand_saved_splits(child, provider))
    return tuple(children)


def _expand_saved_splits(clip: PlannedClip, provider: SpeechProvider) -> tuple[PlannedClip, ...]:
    if not clip.cached and clip.split_marker.is_file():
        children = split_speech_clip(clip, provider)
        if children:
            return children
    return (clip,)


def valid_wav(path: Path) -> bool:
    try:
        with wave.open(str(path), "rb") as audio:
            last_frame = audio.getnframes() - 1
            if last_frame < 0 or audio.getframerate() <= 0:
                return False
            audio.setpos(last_frame)
            return len(audio.readframes(1)) == audio.getnchannels() * audio.getsampwidth()
    except (FileNotFoundError, EOFError, wave.Error):
        return False


class SectionBusy(ValueError):
    pass


@contextmanager
def section_render_lock(section_dir: Path, *, wait: bool = False) -> Iterator[None]:
    section_dir.mkdir(parents=True, exist_ok=True)
    with (section_dir / ".render.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise SectionBusy("This section is already being rendered") from exc
        yield


def build_speech_plan(
    publication_dir: Path,
    manuscript: NarrationManuscript,
    provider: SpeechProvider,
    config: AppConfig,
) -> SectionSpeechPlan:
    capabilities = provider.capabilities
    section_dir = publication_dir / "sections" / manuscript.section_id
    export_dir = publication_dir / "exports" / manuscript.section_id
    manifest_name = "chunks.json"
    variant = ""
    if not capabilities.local or config.locale != "en-US" or config.speaking_rate != 1.0:
        variant = f"{','.join(capabilities.models)}:{config.locale}:{config.speaking_rate!r}"
        label = f"{capabilities.provider_id}:{config.voice}:{variant}"
        export_id = hashlib.sha256(label.encode()).hexdigest()[:16]
        export_dir = export_dir / capabilities.provider_id / export_id
        manifest_name = f"chunks-{export_id}.json"

    chunks = plan_chunks(
        manuscript,
        provider=capabilities.provider_id,
        voice=config.voice,
        max_characters=capabilities.max_input_characters or 5_000,
        max_bytes=capabilities.max_input_bytes,
        max_sentence_bytes=capabilities.max_sentence_bytes,
        cache_variant=variant,
    )
    if not chunks:
        raise ValueError("This manuscript contains no narration to synthesize")

    clips = []
    for chunk in chunks:
        path = section_dir / "chunks" / f"{chunk.id}.wav"
        request = SpeechRequest(
            request_id=chunk.id,
            text=chunk.text,
            output_path=path,
            voice=config.voice,
            locale=config.locale,
            speaking_rate=config.speaking_rate,
        )
        clips.extend(_expand_saved_splits(_planned_clip(chunk, request, provider), provider))

    return SectionSpeechPlan(
        clips=tuple(clips),
        estimated_cost_usd=math.fsum(clip.estimated_cost_usd for clip in clips),
        characters_to_synthesize=sum(len(clip.request.text) for clip in clips if not clip.cached),
        export_dir=export_dir,
        manifest_path=section_dir / manifest_name,
    )
