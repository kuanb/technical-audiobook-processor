from __future__ import annotations

import json
import re
import shutil
import subprocess
import unicodedata
import wave
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from audiobook.packaging.audio import AudioPackagingError

SAMPLE_RATE = 24_000
FRAME_BYTES = 2
CHAPTER_PAUSE_MS = 250
INVALID_FILENAME_CHARACTERS = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]+')


@dataclass(frozen=True, slots=True)
class ChapterInput:
    section_id: str
    title: str
    clips: tuple[Path, ...]


@dataclass(frozen=True, slots=True)
class ClipTiming:
    start_ms: int
    end_ms: int


@dataclass(frozen=True, slots=True)
class ChapterTiming:
    section_id: str
    title: str
    start_ms: int
    end_ms: int
    clips: tuple[ClipTiming, ...]


def audiobook_filename(title: str) -> str:
    title = unicodedata.normalize("NFC", title)
    name = " ".join(INVALID_FILENAME_CHARACTERS.sub(" ", title).split()).strip(" .")
    name = name.encode("utf-8")[:200].decode("utf-8", errors="ignore").rstrip(" .")
    return f"{name or 'Untitled Audiobook'}.m4b"


def _run(command: list[str], *, timeout: int = 300) -> bytes:
    try:
        return subprocess.run(command, capture_output=True, check=True, timeout=timeout).stdout
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode("utf-8", errors="replace").strip()
        raise AudioPackagingError(f"{command[0]} failed: {detail}") from exc
    except subprocess.TimeoutExpired as exc:
        raise AudioPackagingError(f"{command[0]} timed out") from exc


def _read_clip(path: Path) -> bytes:
    try:
        with wave.open(str(path), "rb") as audio:
            frames = audio.getnframes()
            frame_bytes = audio.getsampwidth() * audio.getnchannels()
            source = audio.readframes(frames)
            if not frames or len(source) != frames * frame_bytes:
                raise AudioPackagingError(f"Empty or truncated WAV clip: {path.name}")
            if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) == (
                1,
                FRAME_BYTES,
                SAMPLE_RATE,
            ):
                return source
    except (OSError, EOFError, wave.Error) as exc:
        raise AudioPackagingError(f"Missing or invalid WAV clip: {path.name}") from exc

    converted = _run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            "-i",
            str(path),
            "-vn",
            "-ar",
            str(SAMPLE_RATE),
            "-ac",
            "1",
            "-f",
            "s16le",
            "pipe:1",
        ]
    )
    if not converted or len(converted) % FRAME_BYTES:
        raise AudioPackagingError(f"Could not normalize WAV clip: {path.name}")
    return converted


def _prepare_audio(
    chapters: tuple[ChapterInput, ...], merged_audio: Path
) -> tuple[ChapterTiming, ...]:
    def milliseconds(frames: int) -> int:
        return frames * 1_000 // SAMPLE_RATE

    timeline = []
    position = 0
    gap_frames = CHAPTER_PAUSE_MS * SAMPLE_RATE // 1_000
    with wave.open(str(merged_audio), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(FRAME_BYTES)
        audio.setframerate(SAMPLE_RATE)
        for index, chapter in enumerate(chapters):
            if not chapter.clips:
                raise AudioPackagingError(f"No retained audio for {chapter.title}")
            start = milliseconds(position)
            clip_times = []
            for path in chapter.clips:
                pcm = _read_clip(path)
                clip_start = milliseconds(position)
                audio.writeframesraw(pcm)
                position += len(pcm) // FRAME_BYTES
                clip_times.append(ClipTiming(clip_start, milliseconds(position)))
            if index < len(chapters) - 1:
                audio.writeframesraw(bytes(gap_frames * FRAME_BYTES))
                position += gap_frames
            end = milliseconds(position)
            if end <= start:
                raise AudioPackagingError(f"Chapter is too short to index: {chapter.title}")
            timeline.append(
                ChapterTiming(chapter.section_id, chapter.title, start, end, tuple(clip_times))
            )
    return tuple(timeline)


def _metadata_value(value: str) -> str:
    value = " ".join(value.splitlines())
    for character in ("\\", "=", ";", "#"):
        value = value.replace(character, "\\" + character)
    return value


def _write_metadata(path: Path, tags: dict[str, str], timeline: tuple[ChapterTiming, ...]) -> None:
    lines = [";FFMETADATA1", *(f"{key}={_metadata_value(value)}" for key, value in tags.items())]
    for chapter in timeline:
        lines.extend(
            [
                "[CHAPTER]",
                "TIMEBASE=1/1000",
                f"START={chapter.start_ms}",
                f"END={chapter.end_ms}",
                f"title={_metadata_value(chapter.title)}",
            ]
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _verify_audiobook(
    path: Path, timeline: tuple[ChapterTiming, ...], has_cover: bool, tags: dict[str, str]
) -> None:
    report = json.loads(
        _run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_chapters",
                "-show_streams",
                "-show_format",
                "-of",
                "json",
                str(path),
            ]
        )
    )
    written_tags = report["format"].get("tags", {})
    for key, value in tags.items():
        if value and written_tags.get(key) != " ".join(value.splitlines()):
            raise AudioPackagingError(f"Encoded audiobook is missing the expected {key} tag")
    markers = report.get("chapters", [])
    if len(markers) != len(timeline):
        raise AudioPackagingError("Encoded audiobook has an unexpected chapter count")
    for marker, chapter in zip(markers, timeline, strict=True):
        if (
            marker.get("tags", {}).get("title") != " ".join(chapter.title.splitlines())
            or abs(float(marker["start_time"]) * 1_000 - chapter.start_ms) > 2
            or abs(float(marker["end_time"]) * 1_000 - chapter.end_ms) > 2
        ):
            raise AudioPackagingError(f"Encoded chapter marker does not match {chapter.title}")
    if abs(float(report["format"]["duration"]) * 1_000 - timeline[-1].end_ms) > 100:
        raise AudioPackagingError("Encoded duration does not match the retained audio")
    streams = report.get("streams", [])
    if not any(stream.get("codec_name") == "aac" for stream in streams):
        raise AudioPackagingError("No AAC audio stream in the encoded audiobook")
    if has_cover and not any(
        stream.get("disposition", {}).get("attached_pic") for stream in streams
    ):
        raise AudioPackagingError("Encoded audiobook is missing its cover image")


def assemble_m4b(
    chapters: tuple[ChapterInput, ...],
    output: Path,
    *,
    title: str,
    author: str,
    cover: Path | None = None,
) -> tuple[ChapterTiming, ...]:
    if not chapters:
        raise AudioPackagingError("Choose at least one completed chapter")
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        raise AudioPackagingError("M4B export requires FFmpeg and ffprobe")
    if cover is not None and (
        not cover.is_file() or cover.suffix.lower() not in {".png", ".jpg", ".jpeg"}
    ):
        raise AudioPackagingError("Choose an existing PNG or JPEG cover image")

    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as temporary:
        staging = Path(temporary)
        pcm, metadata, encoded = (
            staging / name for name in ("audio.wav", "book.ffmeta", "book.m4b")
        )
        timeline = _prepare_audio(chapters, pcm)
        tags = {
            "title": title,
            "album": title,
            "artist": author,
            "album_artist": author,
            "genre": "Audiobook",
            "media_type": "2",
        }
        _write_metadata(metadata, tags, timeline)
        command = [
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            "-i",
            str(pcm),
            "-f",
            "ffmetadata",
            "-i",
            str(metadata),
        ]
        if cover is not None:
            command.extend(["-i", str(cover)])
        command.extend(["-map", "0:a:0", "-map_chapters", "1", "-map_metadata", "1"])
        if cover is not None:
            command.extend(["-map", "2:v:0", "-c:v", "mjpeg", "-disposition:v:0", "attached_pic"])
        command.extend(
            [
                "-af",
                "loudnorm=I=-18:TP=-1.5:LRA=11",
                "-ar",
                str(SAMPLE_RATE),
                "-c:a",
                "aac",
                "-b:a",
                "64k",
                "-movflags",
                "+faststart",
                "-f",
                "ipod",
                str(encoded),
            ]
        )
        _run(command)
        _verify_audiobook(encoded, timeline, cover is not None, tags)
        encoded.replace(output)
    return timeline
