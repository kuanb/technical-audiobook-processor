from __future__ import annotations

import shutil
import subprocess
import wave

from audiobook.providers.contracts import (
    CostEstimate,
    ProviderCapabilities,
    ProviderError,
    ProviderErrorCode,
    ProviderUsage,
    SpeechRequest,
    SpeechResult,
)


class MacOSSaySpeechProvider:
    def __init__(self, *, ffmpeg_binary: str = "ffmpeg") -> None:
        self.ffmpeg_binary = ffmpeg_binary

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            provider_id="macos",
            models=("say",),
            max_input_characters=5_000,
            output_formats=("wav",),
            local=True,
        )

    def estimate_cost(self, request: SpeechRequest) -> CostEstimate:
        return CostEstimate(amount=0, estimated_units=len(request.text), unit_name="characters")

    def synthesize(self, request: SpeechRequest) -> SpeechResult:
        if not shutil.which("say"):
            raise ProviderError(
                "macOS say command is unavailable",
                code=ProviderErrorCode.UNAVAILABLE,
                provider_id="macos",
            )
        if not shutil.which(self.ffmpeg_binary):
            raise ProviderError(
                "FFmpeg is required to normalize local speech clips",
                code=ProviderErrorCode.UNAVAILABLE,
                provider_id="macos",
            )
        request.output_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = request.output_path.with_suffix(".aiff")
        words_per_minute = max(80, min(360, round(175 * request.speaking_rate)))
        say_command = [
            "say",
            "-v",
            request.voice,
            "-r",
            str(words_per_minute),
            "-o",
            str(temporary),
            request.text,
        ]
        try:
            subprocess.run(say_command, check=True, capture_output=True, text=True, timeout=180)
            subprocess.run(
                [
                    self.ffmpeg_binary,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-i",
                    str(temporary),
                    "-ar",
                    "22050",
                    "-ac",
                    "1",
                    str(request.output_path),
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=180,
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            detail = getattr(exc, "stderr", None) or str(exc)
            raise ProviderError(
                f"Local speech synthesis failed: {detail}",
                code=ProviderErrorCode.PERMANENT,
                provider_id="macos",
            ) from exc
        finally:
            temporary.unlink(missing_ok=True)
        with wave.open(str(request.output_path), "rb") as audio:
            duration = audio.getnframes() / audio.getframerate()
        if duration <= 0:
            request.output_path.unlink(missing_ok=True)
            raise ProviderError(
                "macOS say produced an empty audio clip",
                code=ProviderErrorCode.PERMANENT,
                provider_id="macos",
            )
        return SpeechResult(
            request_id=request.request_id,
            audio_path=request.output_path,
            duration_seconds=duration,
            provider_id="macos",
            model_id=f"say:{request.voice}",
            usage=ProviderUsage(input_units=len(request.text)),
        )
