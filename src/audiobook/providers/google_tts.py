from __future__ import annotations

import base64
import binascii
import io
import re
import wave
from pathlib import Path
from tempfile import NamedTemporaryFile

from audiobook.providers.contracts import (
    CostEstimate,
    ProviderCapabilities,
    ProviderError,
    ProviderErrorCode,
    ProviderUsage,
    SpeechRequest,
    SpeechResult,
)
from audiobook.providers.http import google_error, post_json

MODEL_ID = "Chirp3-HD"
DEFAULT_VOICE = "en-US-Chirp3-HD-Kore"
USD_PER_MILLION_CHARACTERS = 30
MAX_INPUT_BYTES = 5_000
# Chirp rejects some sentences that fit within the overall request byte limit.
MAX_SENTENCE_BYTES = 450
VOICE_NAME = re.compile(r"(?P<locale>[a-z]{2,3}-[A-Z]{2})-Chirp3-HD-[A-Za-z]+")


class GoogleCloudSpeechProvider:
    def __init__(self, api_key: str | None = None) -> None:
        self._api_key = api_key

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            provider_id="google",
            models=(MODEL_ID,),
            max_input_bytes=MAX_INPUT_BYTES,
            max_sentence_bytes=MAX_SENTENCE_BYTES,
            output_formats=("wav",),
            local=False,
        )

    def estimate_cost(self, request: SpeechRequest) -> CostEstimate:
        match = VOICE_NAME.fullmatch(request.voice)
        if match is None or match["locale"] != request.locale:
            raise _error(
                f"Use the full voice name beginning with {request.locale}-Chirp3-HD-",
                ProviderErrorCode.INVALID_REQUEST,
            )
        if not request.text.strip() or len(request.text.encode("utf-8")) > MAX_INPUT_BYTES:
            raise _error(
                f"Send nonempty plain text of at most {MAX_INPUT_BYTES:,} UTF-8 bytes",
                ProviderErrorCode.INVALID_REQUEST,
            )
        if not 0.25 <= request.speaking_rate <= 4.0:
            raise _error(
                "Chirp 3 HD rate must be between 0.25 and 4", ProviderErrorCode.INVALID_REQUEST
            )

        characters = len(request.text)
        return CostEstimate(
            amount=characters * USD_PER_MILLION_CHARACTERS / 1_000_000,
            estimated_units=characters,
            unit_name="characters",
            uncertainty="Google Cloud list rate in USD. Credits, taxes, and account pricing may differ.",
        )

    def synthesize(self, request: SpeechRequest) -> SpeechResult:
        estimate = self.estimate_cost(request)
        output = request.output_path
        output.parent.mkdir(parents=True, exist_ok=True)
        data = self._with_key(request, self._api_key) if self._api_key else self._with_adc(request)
        duration = _wav_duration(data)
        with NamedTemporaryFile(dir=output.parent, delete=False) as temporary:
            temporary_path = Path(temporary.name)
            try:
                temporary.write(data)
                temporary.close()
                temporary_path.replace(output)
            finally:
                temporary_path.unlink(missing_ok=True)

        return SpeechResult(
            request_id=request.request_id,
            audio_path=output,
            duration_seconds=duration,
            provider_id=self.capabilities.provider_id,
            model_id=MODEL_ID,
            usage=ProviderUsage(input_units=estimate.estimated_units, cost_usd=None),
        )

    @staticmethod
    def _with_key(request: SpeechRequest, key: str) -> bytes:
        response = post_json(
            "google",
            "https://texttospeech.googleapis.com/v1/text:synthesize",
            {
                "input": {"text": request.text},
                "voice": {"languageCode": request.locale, "name": request.voice},
                "audioConfig": {"audioEncoding": "LINEAR16", "speakingRate": request.speaking_rate},
            },
            {"x-goog-api-key": key},
        )
        try:
            return base64.b64decode(response["audioContent"], validate=True)
        except (KeyError, ValueError, TypeError, binascii.Error):
            raise _error(
                "Google Cloud returned invalid audio", ProviderErrorCode.PERMANENT
            ) from None

    @staticmethod
    def _with_adc(request: SpeechRequest) -> bytes:
        try:
            from google.api_core import exceptions as google_errors
            from google.auth.exceptions import GoogleAuthError
            from google.cloud import texttospeech
        except ImportError as exc:
            raise _error(
                "Install the optional Google Cloud speech dependency with pip install '.[google]'",
                ProviderErrorCode.UNAVAILABLE,
            ) from exc

        try:
            with texttospeech.TextToSpeechClient() as client:
                response = client.synthesize_speech(
                    input=texttospeech.SynthesisInput(text=request.text),
                    voice=texttospeech.VoiceSelectionParams(
                        language_code=request.locale, name=request.voice
                    ),
                    audio_config=texttospeech.AudioConfig(
                        audio_encoding=texttospeech.AudioEncoding.LINEAR16,
                        speaking_rate=request.speaking_rate,
                    ),
                    retry=None,
                    timeout=60,
                )
        except GoogleAuthError as exc:
            raise _error(
                "Google Cloud authentication failed. Check Application Default Credentials.",
                ProviderErrorCode.UNAVAILABLE,
            ) from exc
        except google_errors.TooManyRequests as exc:
            raise _error(
                "Google Cloud TTS quota exceeded", ProviderErrorCode.RATE_LIMITED, retryable=True
            ) from exc
        except (
            google_errors.DeadlineExceeded,
            google_errors.ServiceUnavailable,
            google_errors.InternalServerError,
        ) as exc:
            raise _error(
                "Google Cloud TTS did not confirm the result. Check usage before retrying.",
                ProviderErrorCode.TRANSIENT,
                retryable=True,
            ) from exc
        except google_errors.BadRequest as exc:
            raise google_error(400, message=exc.message, reasons=(exc.reason,)) from None
        except (google_errors.Unauthorized, google_errors.Forbidden) as exc:
            raise _error(
                "Google Cloud TTS access was denied. Check project billing, API access, and credentials.",
                ProviderErrorCode.UNAVAILABLE,
            ) from exc
        except google_errors.GoogleAPICallError as exc:
            raise _error("Google Cloud TTS request failed", ProviderErrorCode.PERMANENT) from exc

        return response.audio_content


def _error(message: str, code: ProviderErrorCode, *, retryable: bool = False) -> ProviderError:
    return ProviderError(message, code=code, provider_id="google", retryable=retryable)


def _wav_duration(data: bytes) -> float:
    try:
        with wave.open(io.BytesIO(data), "rb") as audio:
            frames = audio.getnframes()
            rate = audio.getframerate()
            if (
                frames > 0
                and rate > 0
                and audio.getsampwidth() == 2
                and audio.getnchannels() == 1
                and len(audio.readframes(frames)) == frames * 2
            ):
                return frames / rate
    except (EOFError, wave.Error):
        pass
    raise _error(
        "Google Cloud TTS returned incomplete or invalid PCM audio. Check usage before retrying.",
        ProviderErrorCode.PERMANENT,
    )
