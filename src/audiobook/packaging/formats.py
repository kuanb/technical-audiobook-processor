"""Create delivery copies of a completed audiobook with local media tools."""

from __future__ import annotations

import hashlib
import json
import math
import shutil
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from audiobook.packaging.audio import AudioPackagingError, run_media_tool

AudioFormat = Literal["mp3", "m4a", "flac", "wav"]
DELIVERY_SAMPLE_RATE = 44_100


@dataclass(frozen=True, slots=True)
class Format:
    label: str
    description: str
    media_type: str
    encoder: str
    codec: str
    muxer: str
    mono_bitrate: str | None = None
    chapters: bool = False
    flags: tuple[str, ...] = ()


FORMATS: dict[AudioFormat, Format] = {
    "mp3": Format(
        "MP3", "Recommended for Google Play Books", "audio/mpeg", "libmp3lame", "mp3", "mp3", "128k"
    ),
    "m4a": Format(
        "M4A",
        "AAC audio with chapter markers",
        "audio/mp4",
        "aac",
        "aac",
        "ipod",
        "160k",
        chapters=True,
        flags=("-movflags", "+faststart"),
    ),
    "flac": Format(
        "FLAC",
        "Compressed 16-bit audio",
        "audio/flac",
        "flac",
        "flac",
        "flac",
        flags=("-sample_fmt", "s16"),
    ),
    "wav": Format(
        "WAV",
        "Uncompressed 16-bit PCM audio",
        "audio/wav",
        "pcm_s16le",
        "pcm_s16le",
        "wav",
        flags=("-rf64", "auto"),
    ),
}


def delivery_path(source: Path, output_format: AudioFormat) -> Path:
    folder = source.parent / "formats"
    if folder.is_symlink():
        raise AudioPackagingError("The audiobook formats folder must be inside the export.")
    stat = source.stat()
    signature = f"{source.name}:{stat.st_size}:{stat.st_mtime_ns}"
    key = hashlib.sha256(signature.encode()).hexdigest()[:16]
    return folder / f"{key}.{output_format}"


def delivery_ready(path: Path) -> bool:
    return not path.is_symlink() and path.is_file() and path.stat().st_size > 0


def _probe(path: Path) -> tuple[dict, float]:
    report = json.loads(
        run_media_tool(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "a:0",
                "-show_entries",
                "stream=codec_name,channels,sample_rate,bits_per_raw_sample,bits_per_sample:format=duration",
                "-of",
                "json",
                str(path),
            ]
        )
    )
    try:
        duration = float(report["format"]["duration"])
        stream = report["streams"][0]
    except (IndexError, KeyError, TypeError, ValueError) as exc:
        raise AudioPackagingError("Could not inspect the audiobook audio stream.") from exc
    if not math.isfinite(duration) or duration <= 0:
        raise AudioPackagingError("The audiobook has no measurable audio duration.")
    return stream, duration


def convert_audiobook(source: Path, target: Path, output_format: AudioFormat) -> None:
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        raise AudioPackagingError("Audio conversion requires FFmpeg and ffprobe.")
    spec = FORMATS[output_format]
    stream, duration = _probe(source)
    channels = min(int(stream["channels"]), 2)
    bitrate = ["-b:a", spec.mono_bitrate if channels == 1 else "256k"] if spec.mono_bitrate else []
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent) as temporary:
        staged = Path(temporary) / target.name
        run_media_tool(
            [
                "ffmpeg",
                "-v",
                "error",
                "-nostdin",
                "-i",
                str(source),
                "-map",
                "0:a:0",
                "-map_metadata",
                "0",
                "-map_chapters",
                "0" if spec.chapters else "-1",
                "-ar",
                str(DELIVERY_SAMPLE_RATE),
                "-ac",
                str(channels),
                "-c:a",
                spec.encoder,
                *bitrate,
                *spec.flags,
                "-f",
                spec.muxer,
                str(staged),
            ],
            timeout=max(300, math.ceil(duration / 4)),
        )
        encoded, encoded_duration = _probe(staged)
        if (
            encoded["codec_name"] != spec.codec
            or int(encoded["sample_rate"]) != DELIVERY_SAMPLE_RATE
            or encoded["channels"] != channels
            or abs(encoded_duration - duration) > 0.2
        ):
            raise AudioPackagingError("The converted file does not match the audiobook audio.")
        if delivery_path(source, output_format) != target:
            raise AudioPackagingError(
                "The original audiobook changed during conversion. Try again."
            )
        staged.replace(target)
