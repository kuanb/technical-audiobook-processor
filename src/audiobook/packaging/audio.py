from __future__ import annotations

import shutil
import subprocess
from pathlib import Path


class AudioPackagingError(RuntimeError):
    pass


def run_media_tool(command: list[str], *, timeout: int = 300) -> bytes:
    try:
        return subprocess.run(command, capture_output=True, check=True, timeout=timeout).stdout
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode("utf-8", errors="replace").strip()
        raise AudioPackagingError(f"{command[0]} failed: {detail}") from exc
    except subprocess.TimeoutExpired as exc:
        raise AudioPackagingError(f"{command[0]} timed out") from exc


def assemble_mp3(
    clips: list[Path],
    output_path: Path,
    *,
    title: str,
    author: str,
    ffmpeg_binary: str = "ffmpeg",
) -> Path:
    if not clips:
        raise AudioPackagingError("Cannot assemble audio without clips")
    missing = [str(path) for path in clips if not path.is_file()]
    if missing:
        raise AudioPackagingError(f"Missing audio clips: {', '.join(missing)}")
    if not shutil.which(ffmpeg_binary):
        raise AudioPackagingError("FFmpeg is not installed")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    concat_file = output_path.with_suffix(".concat.txt")
    temporary_output = output_path.with_suffix(".tmp.mp3")
    concat_file.write_text(
        "".join(
            f"file '{str(path.resolve()).replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'\n"
            for path in clips
        ),
        encoding="utf-8",
    )
    command = [
        ffmpeg_binary,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(concat_file),
        "-codec:a",
        "libmp3lame",
        "-q:a",
        "3",
        "-metadata",
        f"title={title}",
        "-metadata",
        f"artist={author}",
        str(temporary_output),
    ]
    try:
        subprocess.run(command, check=True, capture_output=True, text=True, timeout=300)
        temporary_output.replace(output_path)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        detail = getattr(exc, "stderr", None) or str(exc)
        raise AudioPackagingError(f"FFmpeg assembly failed: {detail}") from exc
    finally:
        concat_file.unlink(missing_ok=True)
        temporary_output.unlink(missing_ok=True)
    return output_path
