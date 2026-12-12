from __future__ import annotations

import io
import wave
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from audiobook.cli import app
from audiobook.config import AppConfig
from audiobook.orchestration import ApplicationService
from audiobook.providers.contracts import (
    ProviderError,
    ProviderErrorCode,
    ProviderUsage,
    SpeechRequest,
)
from audiobook.providers.google_tts import DEFAULT_VOICE, GoogleCloudSpeechProvider


def test_estimate_counts_characters_and_rejects_oversized_utf8(tmp_path):
    provider = GoogleCloudSpeechProvider()
    request = SpeechRequest(
        request_id="preview",
        text="ε é",
        voice=DEFAULT_VOICE,
        output_path=tmp_path / "preview.wav",
    )
    estimate = provider.estimate_cost(request)
    assert estimate.estimated_units == 3
    assert estimate.amount == pytest.approx(0.00009)
    with pytest.raises(ProviderError) as error:
        provider.estimate_cost(request.model_copy(update={"text": "é" * 2501}))
    assert error.value.code == ProviderErrorCode.INVALID_REQUEST


def _wave_bytes():
    data = io.BytesIO()
    with wave.open(data, "wb") as audio:
        audio.setparams((1, 2, 24_000, 0, "NONE", "not compressed"))
        audio.writeframes(b"\0\0" * 2_400)
    return data.getvalue()


def test_google_sdk_request_and_wav_result(monkeypatch, tmp_path):
    tts = pytest.importorskip("google.cloud.texttospeech")
    client = MagicMock()
    transport = client.return_value.__enter__.return_value
    transport.synthesize_speech.return_value = SimpleNamespace(audio_content=_wave_bytes())
    monkeypatch.setattr(tts, "TextToSpeechClient", client)

    provider = GoogleCloudSpeechProvider()
    request = SpeechRequest(
        request_id="preview",
        text="A test paragraph.",
        voice=DEFAULT_VOICE,
        output_path=tmp_path / "preview.wav",
        speaking_rate=0.9,
    )
    result = provider.synthesize(request)
    transport.synthesize_speech.assert_called_once()
    call = transport.synthesize_speech.call_args.kwargs
    assert call["input"].text == request.text
    assert call["voice"].name == request.voice
    assert call["voice"].language_code == request.locale
    assert call["audio_config"].speaking_rate == request.speaking_rate
    assert call["audio_config"].audio_encoding == tts.AudioEncoding.LINEAR16
    assert call["retry"] is None
    assert result.duration_seconds == pytest.approx(0.1)
    assert result.usage.input_units == len(request.text)
    assert result.usage.cost_usd is None
    assert result.audio_path.read_bytes() == _wave_bytes()

    transport.synthesize_speech.return_value = SimpleNamespace(audio_content=b"not WAV")
    invalid = request.model_copy(update={"output_path": tmp_path / "invalid.wav"})
    with pytest.raises(ProviderError, match="invalid PCM audio"):
        provider.synthesize(invalid)
    assert not invalid.output_path.exists()


def test_google_quota_failure_is_normalized(monkeypatch, tmp_path):
    tts = pytest.importorskip("google.cloud.texttospeech")
    errors = pytest.importorskip("google.api_core.exceptions")
    client = MagicMock()
    transport = client.return_value.__enter__.return_value
    transport.synthesize_speech.side_effect = errors.ResourceExhausted("quota")
    monkeypatch.setattr(tts, "TextToSpeechClient", client)
    request = SpeechRequest(
        request_id="preview",
        text="A test paragraph.",
        voice=DEFAULT_VOICE,
        output_path=tmp_path / "preview.wav",
    )

    with pytest.raises(ProviderError) as error:
        GoogleCloudSpeechProvider().synthesize(request)
    assert error.value.code == ProviderErrorCode.RATE_LIMITED
    assert error.value.retryable
    assert not request.output_path.exists()


def test_cli_dry_run_and_budget_guard_do_not_synthesize(monkeypatch, jats_path, tmp_path):
    config = AppConfig.from_env(tmp_path / "workspace")
    service = ApplicationService(config)
    publication = service.import_publication(jats_path)
    service.prepare(publication.id, "sec008")
    synthesis = MagicMock(
        side_effect=lambda request: SimpleNamespace(
            audio_path=request.output_path,
            duration_seconds=0.1,
            usage=ProviderUsage(cost_usd=None),
        )
    )
    monkeypatch.setattr(GoogleCloudSpeechProvider, "synthesize", synthesis)
    runner = CliRunner()
    args = ["preview-voice", publication.id, "--workspace", str(config.workspace)]

    preview = runner.invoke(app, args)
    assert preview.exit_code == 0, preview.output
    assert "Estimated list-price cost" in preview.output
    assert "Dry run" in preview.output
    rejected = runner.invoke(app, [*args, "--live", "--max-cost-usd", "0.00001"])
    assert rejected.exit_code != 0
    assert "explicit positive limit" in rejected.output
    synthesis.assert_not_called()
    assert not (config.workspace / "voice-previews").exists()

    sample = runner.invoke(app, [*args, "--live", "--max-cost-usd", "0.02"])
    assert sample.exit_code == 0, sample.output
    synthesis.assert_called_once()
    request = synthesis.call_args.args[0]
    assert request.output_path.parent == config.workspace / "voice-previews"
    assert request.text == service.load_manuscript(publication.id, "sec008").entries[0].text
    monkeypatch.setenv("AUDIOBOOK_WORKSPACE_BUDGET_USD", str(len(request.text) * 30 / 1_000_000))
    capped = runner.invoke(app, [*args, "--live", "--max-cost-usd", "0.02"])
    assert capped.exit_code == 1, capped.output
    assert "workspace limit" in capped.output
    synthesis.assert_called_once()

    report = runner.invoke(app, ["spending", "--workspace", str(config.workspace)])
    assert report.exit_code == 0, report.output
    assert "1 completed at estimated cost" in report.output
