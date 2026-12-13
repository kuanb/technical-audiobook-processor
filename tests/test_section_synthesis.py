from __future__ import annotations

import shutil
from dataclasses import replace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from audiobook.cli import app
from audiobook.config import AppConfig
from audiobook.domain.models import RenderedSection
from audiobook.orchestration import ApplicationService
from audiobook.orchestration.book import export_book
from audiobook.orchestration.speech import section_render_lock
from audiobook.providers.contracts import (
    ProviderError,
    ProviderErrorCode,
    ProviderUsage,
    SpeechRequest,
)
from audiobook.providers.google_tts import DEFAULT_VOICE, GoogleCloudSpeechProvider
from audiobook.providers.http import google_error
from audiobook.providers.mock import MockSpeechProvider
from audiobook.providers.registry import ProviderConfig
from audiobook.web import create_app


@pytest.fixture
def section_for_synthesis(jats_path, tmp_path):
    config = AppConfig(
        workspace=tmp_path,
        providers=ProviderConfig(speech="mock"),
        voice="offline",
    )
    service = ApplicationService(config)
    publication = service.import_publication(jats_path)
    manuscript, _ = service.prepare(publication.id, "sec008")
    text = "État du trafic stable. " * 300
    service.update_entry(publication.id, "sec008", manuscript.entries[0].id, text)
    return service, publication


def _google_config(service, *, limit):
    providers = replace(
        service.config.providers,
        speech="google",
        allow_paid_providers=True,
        max_external_cost_usd=limit,
    )
    return replace(service.config, providers=providers, voice=DEFAULT_VOICE)


def test_cloud_dry_run_and_gate_do_not_call_synthesis(monkeypatch, section_for_synthesis):
    service, publication = section_for_synthesis
    render = Mock()
    monkeypatch.setattr(GoogleCloudSpeechProvider, "synthesize", render)
    cloud = ApplicationService(_google_config(service, limit=0.01))
    before = service.store.list_jobs()

    args = [
        "synthesize",
        publication.id,
        "--workspace",
        str(service.config.workspace),
        "--provider",
        "google",
        "--dry-run",
    ]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    assert "Dry run" in result.output
    assert "Estimated list-price cost" in result.output

    with pytest.raises(ProviderError, match="explicitly approve"):
        cloud.synthesize(publication.id, "sec008")
    with pytest.raises(ProviderError, match="exceeds configured limit"):
        cloud.synthesize(publication.id, "sec008", live=True)

    assert service.store.list_jobs() == before
    assert not (service.publication_directory(publication.id) / "exports").exists()
    assert service.speech_budget.summary()["total_micros"] == 0
    render.assert_not_called()


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required for audio assembly")
def test_cloud_render_resumes_cached_clips_and_is_playable(monkeypatch, section_for_synthesis):
    service, publication = section_for_synthesis
    local_audio, _ = service.synthesize(publication.id, "sec008")
    local_contents = local_audio.read_bytes()
    cloud = ApplicationService(_google_config(service, limit=1.0))
    calls = []

    def mock_cloud(self, request):
        calls.append(request)
        if len(calls) == 2:
            raise ProviderError(
                "Simulated timeout", code=ProviderErrorCode.TRANSIENT, provider_id="google"
            )
        clip = MockSpeechProvider().synthesize(request)
        return clip.model_copy(
            update={"usage": ProviderUsage(input_units=len(request.text), cost_usd=None)}
        )

    monkeypatch.setattr(GoogleCloudSpeechProvider, "synthesize", mock_cloud)
    plan = cloud.plan_synthesis(publication.id, "sec008")
    assert len(plan.clips) >= 2
    assert all(len(clip.request.text.encode("utf-8")) <= 5_000 for clip in plan.clips)
    assert plan.characters_to_synthesize == sum(len(clip.request.text) for clip in plan.clips)
    assert plan.estimated_cost_usd == pytest.approx(plan.characters_to_synthesize * 0.00003)

    section_dir = service.publication_directory(publication.id) / "sections" / "sec008"
    with (
        section_render_lock(section_dir),
        pytest.raises(ValueError, match="already being rendered"),
    ):
        cloud.synthesize(publication.id, "sec008", live=True)
    assert not calls

    with pytest.raises(ProviderError, match="Simulated timeout"):
        cloud.synthesize(publication.id, "sec008", live=True)
    failed = cloud.store.list_jobs()[0]
    assert failed["status"] == "failed"
    assert failed["actual_cost_usd"] is None
    with pytest.raises(ValueError, match="original provider"):
        service.retry_job(failed["id"])

    resumed_plan = cloud.plan_synthesis(publication.id, "sec008")
    assert sum(clip.cached for clip in resumed_plan.clips) == 1
    assert resumed_plan.estimated_cost_usd < plan.estimated_cost_usd
    failed_spend = cloud.speech_budget.summary()
    assert failed_spend == {
        "total_micros": sum(len(request.text) * 30 for request in calls),
        "reserved": 0,
        "unconfirmed": 1,
        "estimated": 1,
        "reconciled": 0,
    }
    capped = ApplicationService(
        replace(cloud.config, workspace_budget_usd=failed_spend["total_micros"] / 1_000_000)
    )
    with pytest.raises(ProviderError, match="workspace limit"):
        capped.synthesize(publication.id, "sec008", live=True)
    assert len(calls) == 2

    cloud_audio, job_id = cloud.synthesize(publication.id, "sec008", live=True)
    assert len(calls) == len(plan.clips) + 1
    assert sum(request.request_id == calls[0].request_id for request in calls) == 1
    assert cloud_audio.is_file() and cloud_audio != local_audio
    assert local_audio.read_bytes() == local_contents
    assert cloud.store.get_job(job_id)["estimated_cost_usd"] == resumed_plan.estimated_cost_usd
    assert cloud.plan_synthesis(publication.id, "sec008").estimated_cost_usd == 0
    assert cloud.speech_budget.summary()["estimated"] == len(plan.clips)
    assert cloud.speech_budget.summary()["unconfirmed"] == 1

    client = TestClient(create_app(service))
    section_url = f"/publications/{publication.id}/sections/sec008"
    page = client.get(f"/?publication_id={publication.id}&section_id=sec008")
    assert DEFAULT_VOICE in page.text
    assert "Actual from cloud billing" in page.text
    assert page.text.count("data-playback-speed") == 2
    assert 'aria-label="Local narration playback speed"' in page.text
    assert f'aria-label="{DEFAULT_VOICE} playback speed"' in page.text
    assert page.text.count('<option value="1" selected>1×</option>') == 2
    assert client.get(f"{section_url}/audio").content == local_contents
    assert client.get(f"{section_url}/audio?render={job_id}").content == cloud_audio.read_bytes()
    assert client.get(f"{section_url}/guide?render={job_id}").status_code == 200
    assert client.get(f"{section_url}/audio?render={failed['id']}").status_code == 404


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required for audio assembly")
@pytest.mark.parametrize("cap", [None, "run", "workspace"])
def test_chirp_splits_rejected_clip_and_continues_within_budget(
    monkeypatch, section_for_synthesis, cap
):
    service, publication = section_for_synthesis
    config = _google_config(service, limit=1.0)
    cloud = ApplicationService(config)
    plan = cloud.plan_synthesis(publication.id, "sec008")
    first, rejected, *_ = plan.clips
    if cap == "run":
        cloud = ApplicationService(_google_config(service, limit=plan.estimated_cost_usd))
    elif cap == "workspace":
        cloud = ApplicationService(replace(config, workspace_budget_usd=plan.estimated_cost_usd))
    calls = []

    def mock_chirp(self, request):
        calls.append(request)
        if request.request_id == rejected.request.request_id:
            raise google_error(400, message="Input contains sentences that are too long.")
        result = MockSpeechProvider().synthesize(request)
        return result.model_copy(update={"usage": ProviderUsage(cost_usd=None)})

    monkeypatch.setattr(GoogleCloudSpeechProvider, "synthesize", mock_chirp)
    if cap:
        with pytest.raises(ProviderError, match=f"{cap} limit"):
            cloud.synthesize(publication.id, "sec008", live=True)
        assert calls == [first.request, rejected.request]
        # A fresh process remembers the split and reuses the first completed clip.
        cloud = ApplicationService(config)
    _, job_id = cloud.synthesize(publication.id, "sec008", live=True)
    assert calls[:2] == [first.request, rejected.request]
    assert "".join(call.text for call in calls[2:4]) == rejected.request.text
    assert len(calls) == len(plan.clips) + 2
    spend = cloud.speech_budget.summary()
    assert spend["unconfirmed"] == 1 and spend["reserved"] == 0
    assert spend["total_micros"] == sum(len(request.text) * 30 for request in calls)
    section = cloud.manuscript_path(publication.id, "sec008").parent
    snapshot = RenderedSection.model_validate_json(
        (section / "renders" / f"{job_id}.json").read_bytes()
    )
    assert snapshot.chunks[1].text + snapshot.chunks[2].text == rejected.request.text
    rendered = export_book(
        store=cloud.store,
        publication=publication,
        directory=cloud.publication_directory(publication.id),
        render_ids=[job_id],
        allow_partial=True,
    )
    assert rendered.audio_path.is_file()
    assert cloud.plan_synthesis(publication.id, "sec008").estimated_cost_usd == 0


def test_reservations_recover_and_recheck_provider_reported_cost(
    monkeypatch, section_for_synthesis
):
    service, _ = section_for_synthesis
    budget = ApplicationService(replace(service.config, workspace_budget_usd=0.10)).speech_budget
    provider = GoogleCloudSpeechProvider()
    plan = {"first": 0.03, "second": 0.03}
    request = SpeechRequest(
        request_id="first",
        text="Example",
        output_path=service.config.workspace / "test.wav",
        voice=DEFAULT_VOICE,
    )
    fake_result = MockSpeechProvider().synthesize(request)
    fake_result = fake_result.model_copy(update={"usage": ProviderUsage(cost_usd=0.09)})
    fake_request = Mock(return_value=fake_result)
    monkeypatch.setattr(provider, "synthesize", fake_request)
    with service.store.connect() as connection:
        connection.execute(
            """INSERT INTO speech_spending
            (batch_id, request_id, provider_id, state, estimate_micros)
            VALUES ('abandoned', 'unsent', 'google', 'reserved', 90000)"""
        )
    with budget.reserve("google", plan, 0.15) as reservation:
        assert budget.summary()["total_micros"] == 60_000
        assert budget.summary()["reserved"] == 2
        with (
            pytest.raises(ValueError, match="Another paid speech run"),
            budget.reserve("google", {"other": 0.01}, 0.15),
        ):
            pytest.fail("The second run acquired the same workspace")
        reservation.synthesize(provider, request)
        with pytest.raises(ProviderError, match="workspace limit"):
            reservation.synthesize(provider, request.model_copy(update={"request_id": "second"}))
        fake_request.assert_called_once_with(request)
    assert budget.summary() == {
        "total_micros": 90_000,
        "reserved": 0,
        "unconfirmed": 0,
        "estimated": 0,
        "reconciled": 1,
    }


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required for audio assembly")
def test_studio_resume_restores_paused_job_and_reuses_audio(monkeypatch, section_for_synthesis):
    service, publication = section_for_synthesis
    section_id = "sec008"
    plan = service.plan_synthesis(publication.id, section_id)
    assert len(plan.clips) >= 2
    original_synthesize = MockSpeechProvider.synthesize
    rendered = []

    def pause_after_first_clip(self, request):
        result = original_synthesize(self, request)
        rendered.append(request.request_id)
        if len(rendered) == 1:
            job = next(job for job in service.store.list_jobs() if job["status"] == "running")
            service.pause_speech_job(job["id"])
        return result

    monkeypatch.setattr(MockSpeechProvider, "synthesize", pause_after_first_clip)
    section_url = f"/publications/{publication.id}/sections/{section_id}"
    with TestClient(create_app(service)) as client:
        assert client.post(f"{section_url}/synthesize").status_code == 200
    paused = service.store.list_jobs()[0]
    assert paused["status"] == "paused"
    assert paused["paused"]
    assert len(rendered) == 1

    restarted = ApplicationService(service.config)
    with TestClient(create_app(restarted)) as client:
        assert client.post(f"/jobs/{paused['id']}/resume").status_code == 200
        audio = client.get(f"{section_url}/audio", headers={"Range": "bytes=0-127"})
        assert audio.status_code == 206 and len(audio.content) == 128

    completed = restarted.store.get_job(paused["id"])
    assert completed["status"] == "completed"
    assert not completed["paused"]
    assert rendered == [clip.request.request_id for clip in plan.clips]


def test_studio_recovers_interrupted_local_job(section_for_synthesis):
    service, publication = section_for_synthesis
    job_id = service.queue_local_speech(publication.id, "sec008")
    service.store.update_job(job_id, status="running")
    section_dir = service.publication_directory(publication.id) / "sections" / "sec008"
    with section_render_lock(section_dir), TestClient(create_app(service)):
        assert service.store.get_job(job_id)["status"] == "running"

    with TestClient(create_app(service)):
        job = service.store.get_job(job_id)
        assert job["status"] == "failed"
        assert job["message"] == "Speech interrupted"
        assert "retained speech clips" in job["error"]
