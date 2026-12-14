from __future__ import annotations

import base64
import io
import json
import shutil
import wave
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event
from urllib.parse import quote
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from audiobook import __version__
from audiobook.config import AppConfig
from audiobook.orchestration import ApplicationService
from audiobook.providers.contracts import DraftRequest, SpeechRequest
from audiobook.providers.google_tts import DEFAULT_VOICE, GoogleCloudSpeechProvider
from audiobook.providers.http import google_error
from audiobook.providers.mock import MockSpeechProvider
from audiobook.providers.openai_draft import OpenAIDraftProvider
from audiobook.providers.registry import ProviderConfig
from audiobook.web import create_app
from audiobook.web.desktop_settings import DesktopSettings, KeychainInteractionRequired


class FakeKeychain:
    def __init__(self, values=None, *, protected=(), can_read_metadata=True):
        self.values = values or {}
        self.calls = []
        self.prompts = []
        self.protected = set(protected)
        self.can_read_metadata = can_read_metadata
        self.deny_next_read = False

    def credential(self, action, name, value=""):
        self.calls.append((action, name))
        if action == "peek" and name in self.protected:
            raise KeychainInteractionRequired("Keychain needs authorization to read this key.")
        if action == "read" and name in self.protected:
            self.prompts.append(name)
        if action == "write":
            self.values[name] = value
        elif action == "delete":
            self.values.pop(name, None)
        elif action == "status":
            if not self.can_read_metadata:
                return None
            saved = self.values.get(name)
            if saved is not None:
                return json.dumps(
                    {provider: bool(key) for provider, key in json.loads(saved).items()}
                )
        elif action == "read" and self.deny_next_read:
            self.deny_next_read = False
            raise ValueError("Keychain access was canceled.")
        return self.values.get(name)


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    keychain = FakeKeychain()
    monkeypatch.setattr(DesktopSettings, "_credential", lambda _, *args: keychain.credential(*args))
    service = ApplicationService(
        AppConfig(workspace=tmp_path, providers=ProviderConfig(speech="mock"))
    )
    app = create_app(service, desktop_token="test-desktop-token", keychain=tmp_path / "helper")
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        yield client, service, keychain.values


def _sign_in(client):
    response = client.get("/desktop/session?token=test-desktop-token")
    assert response.status_code == 200
    assert "HttpOnly" in response.history[0].headers["set-cookie"]
    assert "SameSite=strict" in response.history[0].headers["set-cookie"]


def test_create_book_reports_progress_until_the_manuscript_is_ready(desktop, monkeypatch):
    from audiobook.orchestration import intake

    client, service, _ = desktop
    _sign_in(client)
    entered, resume = Event(), Event()
    read_source = intake._source

    def slow_source(*args):
        entered.set()
        assert resume.wait(10)
        return read_source(*args)

    monkeypatch.setattr(intake, "_source", slow_source)
    creation_id = uuid4()
    url = f"/desktop/new?creation_id={creation_id}"
    progress = f"/desktop/new/progress/{creation_id}"
    data = {"title": "Reading progress", "kind": "collection"}
    files = {"sources": ("sample.txt", b"The first manuscript passage.", "text/plain")}
    with ThreadPoolExecutor() as pool:
        creation = pool.submit(client.post, url, data=data, files=files)
        try:
            assert entered.wait(10)
            assert client.get(progress).json() == {"stage": "Reading source 1 of 1 · sample.txt"}
            assert client.get("/desktop/new").is_success
            assert client.post(url, data=data, files=files).status_code == 409
        finally:
            resume.set()
        result = creation.result(timeout=10)

    assert result.is_success
    assert "The first manuscript passage." in client.get(result.json()["location"]).text
    assert client.get(progress).json() == {"stage": None}
    assert len(service.list_publications()) == 1

    rejected = client.post(url, data={**data, "title": ""}, files=files)
    assert rejected.status_code == 400
    assert rejected.json()["error"] == "Give the book a title."
    assert client.get(rejected.json()["diagnostic_url"]).is_success
    assert client.get(progress).json() == {"stage": None}


def test_desktop_settings_require_a_local_session_and_never_echo_keys(desktop):
    client, service, values = desktop
    assert client.get("/desktop/settings").status_code == 403
    assert client.get("/desktop/session?token=wrong").status_code == 403
    _sign_in(client)
    assert client.get("/desktop/settings", headers={"Host": "example.org"}).status_code == 421
    response = client.post(
        "/desktop/settings",
        headers={"Origin": "https://example.org"},
        data={"workspace_budget_usd": "10", "openai_key": "denied"},
    )
    assert response.status_code == 403 and not values
    response = client.post(
        "/desktop/settings",
        data={"workspace_budget_usd": "10", "openai_key": "example-only"},
    )
    assert response.status_code == 200 and "Settings saved." in response.text
    assert f"Audiobook Studio version {__version__}" in response.text
    assert json.loads(values["providers-v1"]) == {"openai": "example-only"}
    assert "example-only" not in response.text
    assert "example-only" not in (service.config.workspace / "desktop-settings.json").read_text()


def test_cloud_providers_reuse_one_keychain_read_per_session(tmp_path, monkeypatch):
    keychain = FakeKeychain()
    monkeypatch.setattr(DesktopSettings, "_credential", lambda _, *args: keychain.credential(*args))
    settings = DesktopSettings(tmp_path, tmp_path / "helper")
    settings.update_keys({"google": "tts-key", "openai": "draft-key"})
    assert keychain.calls == [("read", "providers-v1"), ("write", "providers-v1")]

    keychain.calls.clear()
    keychain.protected.add("providers-v1")
    reopened = DesktopSettings(tmp_path, tmp_path / "helper")
    assert reopened.configured_keys("google", "openai") == {"google": True, "openai": True}
    assert reopened.get_key("openai") == "draft-key"
    assert reopened.get_key("google") == "tts-key"
    assert reopened.get_key("openai") == "draft-key"
    assert keychain.calls == [
        ("status", "providers-v1"),
        ("peek", "providers-v1"),
        ("status", "providers-v1"),
        ("read", "providers-v1"),
    ]
    assert keychain.prompts == ["providers-v1"]
    assert not list(tmp_path.iterdir())


def test_legacy_keys_are_read_only_until_settings_are_saved(tmp_path, monkeypatch):
    keychain = FakeKeychain({"google": "old-tts", "openai": "old-draft"})
    monkeypatch.setattr(DesktopSettings, "_credential", lambda _, *args: keychain.credential(*args))
    settings = DesktopSettings(tmp_path, tmp_path / "helper")
    assert settings.configured_keys("google", "openai") == {"google": True, "openai": True}
    assert not any(action == "read" for action, _ in keychain.calls)
    keychain.deny_next_read = True
    with pytest.raises(ValueError, match="canceled"):
        settings.get_key("openai")
    assert settings.get_key("openai") == "old-draft"
    assert ("read", "google") not in keychain.calls
    assert settings.get_key("google") == "old-tts"
    assert "providers-v1" not in keychain.values
    assert not any(action == "write" for action, _ in keychain.calls)
    settings.update_keys({"google": None, "openai": "new-draft"})
    assert "google" not in keychain.values
    reopened = DesktopSettings(tmp_path, tmp_path / "helper")
    assert reopened.configured_keys("google", "openai") == {"google": False, "openai": True}
    assert reopened.get_key("google") is None
    assert reopened.get_key("openai") == "new-draft"


def test_separate_provider_uses_one_prompt_when_the_other_key_is_in_the_bundle(
    tmp_path, monkeypatch
):
    shared = json.dumps({"google": "tts-key"})
    keychain = FakeKeychain(
        {"providers-v1": shared, "openai": "draft-key"}, protected=("providers-v1", "openai")
    )
    monkeypatch.setattr(DesktopSettings, "_credential", lambda _, *args: keychain.credential(*args))
    settings = DesktopSettings(tmp_path, tmp_path / "helper")
    assert settings.get_key("openai") == "draft-key"
    assert keychain.prompts == ["openai"]
    assert settings.get_key("openai") == "draft-key"
    assert keychain.prompts == ["openai"]
    assert keychain.values["providers-v1"] == shared
    assert not any(action == "write" for action, _ in keychain.calls)


def test_unavailable_bundle_metadata_does_not_cause_a_second_prompt(tmp_path, monkeypatch):
    keychain = FakeKeychain(
        {"providers-v1": json.dumps({"google": "tts-key"}), "openai": "draft-key"},
        protected=("providers-v1", "openai"),
        can_read_metadata=False,
    )
    monkeypatch.setattr(DesktopSettings, "_credential", lambda _, *args: keychain.credential(*args))
    settings = DesktopSettings(tmp_path, tmp_path / "helper")
    with pytest.raises(ValueError, match="Try again"):
        settings.get_key("openai")
    assert keychain.prompts == ["providers-v1"]
    assert settings.get_key("openai") == "draft-key"
    assert keychain.prompts == ["providers-v1", "openai"]


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="Requires media tools"
)
def test_desktop_collection_renders_a_local_chaptered_book(desktop, monkeypatch):
    client, service, _ = desktop
    _sign_in(client)
    response = client.post(
        "/desktop/new",
        data={
            "kind": "collection",
            "title": "Éast / West: Research?",
            "brief": "Keep the prose together.",
        },
        files=[
            ("sources", ("First.txt", b"First chapter prose.", "text/plain")),
            ("sources", ("Second.txt", b"Second chapter prose.", "text/plain")),
        ],
    )
    assert response.status_code == 200 and "Éast / West: Research?" in response.text
    publication_id = service.list_publications()[0]["id"]
    publication = service.load_publication(publication_id)
    assert [section.title for section in publication.sections] == ["First", "Second"]
    assert service.load_manuscript(publication_id, "reading-01").text == "First chapter prose."
    base = f"/desktop/books/{publication_id}"
    assert "2 of 2 chapters prepared" in client.get(f"/?publication_id={publication_id}").text
    denied = client.post(f"{base}/render", data={"voice": "cloud", "run_limit": "1"})
    assert "Check the approval box" in denied.text
    independent_job = service.store.create_job(publication_id, "reading-02", "speech")
    entered, resume = Event(), Event()
    synthesize = MockSpeechProvider.synthesize

    def slow_synthesis(provider, request):
        entered.set()
        assert resume.wait(10)
        return synthesize(provider, request)

    monkeypatch.setattr(MockSpeechProvider, "synthesize", slow_synthesis)
    with ThreadPoolExecutor() as pool:
        render = pool.submit(client.post, f"{base}/render", data={"voice": "local"})
        try:
            assert entered.wait(10)
            jobs = client.get("/api/state").json()["jobs"]
            parent = next(job for job in jobs if job["stage"] == "book")
            chapter = next(job for job in jobs if job["parent_job_id"] == parent["id"])
            assert parent["status"] == chapter["status"] == "running"
            queue = client.get("/desktop/queue").text
            _, group_start, group_content = queue.partition(f'data-book-run="{parent["id"]}"')
            assert group_start
            header, _, children = group_content.partition("<details")
            assert "Est." not in header
            assert " open>" in children.split("</summary>", 1)[0]
            assert f'data-processing-job="{chapter["id"]}"' in children.split("</details>", 1)[0]
            assert (
                f'data-processing-job="{independent_job}"'
                not in group_content.split("</section>", 1)[0]
            )
            assert f'data-processing-job="{independent_job}"' in queue
            assert '<b class="count">2</b>' in queue
        finally:
            resume.set()
        response = render.result(timeout=10)
    service.store.update_job(independent_job, status="failed")
    assert response.status_code == 200
    assert "Continue to export" in response.text
    assert "Download M4B" in client.get(base).text
    job = next(job for job in service.store.list_jobs() if job["stage"] == "book")
    assert job["status"] == "completed", job["error"]
    audio_path = Path(job["output_path"])
    export = f"{base}/{audio_path.parent.name}"
    manifest = client.get(f"{export}/chapters.json").json()
    chapter_ids = {chapter["render_job_id"] for chapter in manifest["chapters"]}
    assert {
        child["id"]
        for child in service.store.list_jobs(limit=2, include_related=True)
        if child["parent_job_id"] == job["id"]
    } == chapter_ids
    filename = "Éast West Research.m4b"
    assert audio_path.name == manifest["audio_file"] == filename
    assert [chapter["section_id"] for chapter in manifest["chapters"]] == [
        "reading-01",
        "reading-02",
    ]
    audio = client.get(f"{export}/audiobook.m4b", headers={"Range": "bytes=0-255"})
    assert audio.status_code == 206 and len(audio.content) == 256
    assert client.get(f"{export}/{quote(filename)}").content == audio_path.read_bytes()
    downloaded = client.get(f"{export}/audiobook.m4b?download=true")
    assert f"filename*=utf-8''{quote(filename)}" in downloaded.headers["content-disposition"]
    assert client.get(f"{export}/unrelated.m4b").status_code == 404
    guide_path = f"{export}/reference-guide.html"
    guide = client.get(guide_path)
    assert guide.is_success and '<body class="studio-desktop"' in guide.text
    assert "data-chapter-guide" in guide.text and "Back to export" in guide.text
    assert (
        f'href="/?publication_id={publication_id}&amp;step=export#{audio_path.parent.name}"'
        in guide.text
    )
    assert '<a href="#chapter-2">Second</a>' in guide.text
    assert 'data-seek="0"' in guide.text
    archived = client.get(guide_path, params={"download": "true"})
    assert archived.content == audio_path.with_name("reference-guide.html").read_bytes()

    # Two publications can have the same title while only one has a ready audiobook.
    client.post(
        "/desktop/new",
        data={"title": publication.metadata.title},
        files={"sources": ("Other.txt", b"Different reading.", "text/plain")},
    )
    other_id = next(
        item["id"] for item in service.list_publications() if item["id"] != publication_id
    )
    library = client.get("/").text
    assert f"/?publication_id={publication_id}&amp;step=export#{audio_path.parent.name}" in library
    assert "Listen · " in library
    assert f"/?publication_id={other_id}&amp;step=export" not in library
    other_export = client.get(f"/?publication_id={other_id}&step=export").text
    assert "No audiobook export for this book yet" in other_export
    assert "Browse Library" in other_export
    assert f'href="/?publication_id={publication_id}&amp;step=export"' in other_export

    raw_path = Path(service.store.get_publication_record(publication_id)["ir_path"])
    raw_ir = raw_path.read_bytes()
    original = service.load_manuscript(publication_id, "reading-01")
    title_endpoint = f"{base}/sections/reading-01/title"
    assert "Enter a chapter title" in client.post(title_endpoint, data={"title": "  "}).text
    renamed = client.post(title_endpoint, data={"title": " Clear  chapter title "})
    assert renamed.status_code == 200 and "Clear chapter title" in renamed.text
    restarted = ApplicationService(service.config)
    assert (
        restarted.load_publication(publication_id).section("reading-01").title
        == "Clear chapter title"
    )
    assert restarted.load_manuscript(publication_id, "reading-01").entries == original.entries
    order_url = f"{base}/chapter-order"
    move_url = f"{order_url}/reading-02"
    review_page = client.get(f"/?publication_id={publication_id}")
    assert f'href="{order_url}"' in review_page.text
    moved = client.post(move_url, data={"direction": "up", "neighbor_id": "reading-01"})
    assert "Chapter order saved." in moved.text
    stale = client.post(move_url, data={"direction": "up", "neighbor_id": "reading-01"})
    assert "The chapter order changed." in stale.text
    reordered = ApplicationService(service.config).load_publication(publication_id)
    assert [(s.id, s.ordinal) for s in reordered.sections] == [("reading-02", 0), ("reading-01", 1)]
    assert raw_path.read_bytes() == raw_ir
    assert client.get(f"{export}/audiobook.m4b").content == audio_path.read_bytes()
    assert client.get(f"{export}/chapters.json").json() == manifest

    def unexpected_synthesis(*args, **kwargs):
        pytest.fail("Reordering should reuse existing speech clips.")

    monkeypatch.setattr(MockSpeechProvider, "synthesize", unexpected_synthesis)
    assert client.post(f"{base}/render", data={"voice": "local"}).status_code == 200
    new_job = next(j for j in service.store.list_jobs() if j["stage"] == "book")
    assert new_job["status"] == "completed" and new_job["id"] != job["id"]
    new_export = f"{base}/{Path(new_job['output_path']).parent.name}"
    old_guide = client.get(guide_path)
    new_guide = client.get(f"{new_export}/reference-guide.html")
    assert f"step=export#{audio_path.parent.name}" in old_guide.text
    assert '<a href="#chapter-2">Second</a>' in old_guide.text
    assert f"step=export#{Path(new_job['output_path']).parent.name}" in new_guide.text
    assert '<a href="#chapter-1">Second</a>' in new_guide.text
    assert [
        c["section_id"] for c in client.get(f"{new_export}/chapters.json").json()["chapters"]
    ] == [
        "reading-02",
        "reading-01",
    ]

    # Reproduce the saved export layout of previous versions.
    audio_path.rename(audio_path.with_name("audiobook.m4b"))
    manifest["audio_file"] = "audiobook.m4b"
    manifest_path = audio_path.with_name("chapters.json")
    manifest_path.write_text(json.dumps(manifest))
    assert "Éast / West: Research?" in client.get(base).text
    legacy = client.get(f"{export}/audiobook.m4b?download=true")
    assert legacy.status_code == 200
    assert legacy.headers["content-disposition"] == downloaded.headers["content-disposition"]
    manifest["audio_file"] = "../audiobook.m4b"
    manifest_path.write_text(json.dumps(manifest))
    assert client.get(f"{export}/audiobook.m4b").status_code == 404
    assert service.speech_budget.summary()["total_micros"] == 0


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="Requires media tools"
)
def test_desktop_defaults_to_chirp_with_a_key_and_requires_paid_approval(desktop, monkeypatch):
    client, service, _ = desktop
    _sign_in(client)
    client.post(
        "/desktop/new",
        data={"title": "Voice test"},
        files=[
            ("sources", ("One.txt", b"Read this whole paragraph.", "text/plain")),
            ("sources", ("Two.txt", b"Read this second paragraph.", "text/plain")),
        ],
    )
    publication_id = service.list_publications()[0]["id"]
    section = f"/desktop/sections/{publication_id}/reading-01/render"
    book = f"/desktop/books/{publication_id}"
    assert section in client.get(f"/?publication_id={publication_id}&step=audio&scope=chapter").text
    assert '<option value="local" selected>' in client.get(section).text
    assert 'name="workspace_budget_usd"' in client.get("/desktop/settings").text
    assert 'value="10.0" required' in client.get("/desktop/settings").text
    client.post("/desktop/settings", data={"google_key": "mock-chirp-key"})
    for view in (section, f"/?publication_id={publication_id}&step=audio"):
        html = client.get(view).text
        assert '<option value="cloud" selected>' in html and DEFAULT_VOICE in html
        assert 'name="run_limit" min="0" step="0.000001" value="10.0"' in html
        assert "mock-chirp-key" not in html

    requests = []
    tone = service.config.workspace / "test-tone.wav"
    MockSpeechProvider().synthesize(
        SpeechRequest(request_id="test-tone", text="Render sample", voice="test", output_path=tone)
    )
    audio_payload = base64.b64encode(tone.read_bytes()).decode()

    def fake_chirp(provider, url, payload, headers):
        assert provider == "google" and url.endswith("/v1/text:synthesize")
        assert payload["voice"]["name"] == DEFAULT_VOICE
        assert headers == {"x-goog-api-key": "mock-chirp-key"}
        requests.append(payload["input"]["text"])
        return {"audioContent": audio_payload}

    monkeypatch.setattr("audiobook.providers.google_tts.post_json", fake_chirp)
    for post in (section, f"{book}/render"):
        denied = client.post(post, data={"voice": "cloud", "run_limit": "0.05"})
        assert "Check the approval box" in denied.text
        assert '<option value="cloud" selected>' in denied.text
    assert not requests
    assert not any(job["stage"] in {"speech", "book"} for job in service.store.list_jobs())

    approval = {"voice": "cloud", "run_limit": "0.05", "approve": "true"}
    response = client.post(section, data=approval)
    assert response.status_code == 200 and "Chirp 3 HD" in response.text
    assert requests == ["Read this whole paragraph."]
    section_render = next(job for job in service.store.list_jobs() if job["stage"] == "speech")
    assert section_render["provider_id"] == "google" and section_render["status"] == "completed"
    audio = client.get(
        f"/publications/{publication_id}/sections/reading-01/audio?render={section_render['id']}"
    )
    assert audio.status_code == 200 and audio.headers["content-type"] == "audio/mpeg"

    response = client.post(f"{book}/render", data=approval)
    assert response.status_code == 200
    assert "Google Cloud · Chirp 3 HD · " + DEFAULT_VOICE in client.get(book).text
    assert requests == ["Read this whole paragraph.", "Read this second paragraph."]
    book_job = next(job for job in service.store.list_jobs() if job["stage"] == "book")
    assert book_job["status"] == "completed", book_job["error"]
    assert book_job["provider_id"] == "google"
    assert service.speech_budget.summary()["total_micros"] > 0
    client.post("/desktop/settings", data={"workspace_budget_usd": "0"})
    denied = client.post(section, data=approval)
    assert "remaining workspace budget" in denied.text and len(requests) == 2


def test_desktop_diagnostics_capture_stage_and_provider_error_without_private_text(
    desktop, monkeypatch
):
    client, service, _ = desktop
    _sign_in(client)
    key = "private-chirp-key"
    source = "A private manuscript line."
    client.post("/desktop/settings", data={"google_key": key})
    imported = client.post(
        "/desktop/new",
        data={"title": "Sample book"},
        files={"sources": ("paper.txt", source, "text/plain")},
    )
    assert "Review manuscript" in imported.text
    publication_id = service.list_publications()[0]["id"]

    def reject(*args):
        raise google_error(400, message="Input contains sentences that are too long.")

    monkeypatch.setattr("audiobook.providers.google_tts.post_json", reject)
    client.post(
        f"/desktop/sections/{publication_id}/reading-01/render",
        data={"voice": "cloud", "run_limit": "0.05", "approve": "true"},
    )
    job = next(job for job in service.store.list_jobs() if job["stage"] == "speech")
    path = f"/desktop/diagnostics/{job['id']}"
    assert job["status"] == "failed"
    assert path in client.get("/desktop/queue").text
    report = client.get(path)
    assert report.status_code == 200 and "Copy report" in report.text
    assert "HTTP status: 400" in report.text and "Reason: SENTENCE_TOO_LONG" in report.text
    assert "Clip: 1 of 1" in report.text and "Input size (UTF-8 bytes): " in report.text
    assert key not in report.text and source not in report.text
    assert str(service.config.workspace) not in report.text

    filename = "private-broken.pdf"
    rejected = client.post("/import", files={"source": (filename, b"invalid", "application/pdf")})
    assert "Could not import" in rejected.text
    import_failure = service.store.recent_import_diagnostics()[0]
    import_path = f"/desktop/diagnostics/{import_failure['id']}"
    assert import_path in rejected.text
    assert import_path in client.get("/desktop/queue").text
    import_report = client.get(import_path)
    assert "Operation: Import publication" in import_report.text
    assert filename not in import_report.text


def test_desktop_epub_workflow_and_queue_keep_the_studio_sidebar(desktop):
    client, service, _ = desktop
    _sign_in(client)
    for path in ("/desktop/new", "/desktop/settings", "/desktop/queue"):
        page = client.get(path)
        assert page.status_code == 200
        assert 'aria-label="Studio"' in page.text
        assert f'href="{path}" aria-current="page"' in page.text
    assert "No jobs in progress" in client.get("/desktop/queue").text

    epub = io.BytesIO()
    with zipfile.ZipFile(epub, "w") as archive:
        archive.writestr(
            "META-INF/container.xml",
            '<container><rootfiles><rootfile full-path="book.opf"/></rootfiles></container>',
        )
        archive.writestr(
            "book.opf",
            "<package><metadata><title>Workflow sample</title></metadata><manifest>"
            '<item id="first" href="first.xhtml"/><item id="second" href="second.xhtml"/>'
            '</manifest><spine><itemref idref="first"/><itemref idref="second"/></spine></package>',
        )
        for name in ("first", "second"):
            archive.writestr(
                f"{name}.xhtml",
                f"<html><body><h1>{name.title()}</h1><p>Read {name}.</p></body></html>",
            )
    imported = client.post("/import", files={"source": ("sample.epub", epub.getvalue())})
    assert imported.status_code == 200 and "0 of 2 chapters prepared" in imported.text
    publication_id = service.list_publications()[0]["id"]
    review = f"/?publication_id={publication_id}&section_id=second"
    audio = f"{review}&step=audio"
    export = f"{review}&step=export"
    assert "Prepare the manuscript first" in client.get(audio).text
    assert "No audiobook export for this book yet" in client.get(export).text

    prepared = client.post(
        f"/desktop/books/{publication_id}/prepare", data={"section_id": "second"}
    )
    assert prepared.status_code == 200 and "2 of 2 chapters prepared" in prepared.text
    assert "Read second." in prepared.text and "Read first." not in prepared.text
    assert "<audio" not in prepared.text and "Continue to audio" in prepared.text
    manuscript = service.load_manuscript(publication_id, "second")
    section_path = f"/publications/{publication_id}/sections/second"
    client.post(f"{section_path}/entries/{manuscript.entries[0].id}", data={"text": "Revised."})
    assert "Revised." in client.get(review).text
    whole_book = client.get(audio).text
    assert "Generate audiobook" in whole_book and 'name="text"' not in whole_book
    assert "Generate chapter audio" in client.get(f"{audio}&scope=chapter").text

    job = service.queue_local_speech(publication_id, "second")
    queue = client.get("/desktop/queue").text
    assert "Chapter audio" in queue and "Workflow sample" in queue
    assert "Manuscript preparation" in queue and "Pause" in queue
    paused = client.post(f"/jobs/{job}/pause", data={"return_to": "queue"})
    assert paused.url.path == "/desktop/queue" and "Paused" in paused.text
    assert "Resume" in paused.text


def test_google_key_adapter_uses_authenticated_rest_and_saves_audio(tmp_path, monkeypatch):
    wav = io.BytesIO()
    with wave.open(wav, "wb") as audio:
        audio.setparams((1, 2, 24_000, 0, "NONE", "not compressed"))
        audio.writeframes(b"\x00\x00" * 2_400)

    def response(provider, url, payload, headers):
        assert (provider, url) == (
            "google",
            "https://texttospeech.googleapis.com/v1/text:synthesize",
        )
        assert headers == {"x-goog-api-key": "test-key"}
        assert payload["input"]["text"] == "Preview"
        assert payload["voice"]["name"] == DEFAULT_VOICE
        return {"audioContent": base64.b64encode(wav.getvalue()).decode()}

    monkeypatch.setattr("audiobook.providers.google_tts.post_json", response)
    path = tmp_path / "output.wav"
    result = GoogleCloudSpeechProvider("test-key").synthesize(
        SpeechRequest(request_id="preview", text="Preview", voice=DEFAULT_VOICE, output_path=path)
    )
    assert result.duration_seconds == 0.1
    assert path.read_bytes() == wav.getvalue()


def test_openai_drafts_obey_manual_opt_in_and_usage_is_reconciled(desktop, monkeypatch):
    client, service, _ = desktop
    _sign_in(client)
    client.post("/desktop/settings", data={"workspace_budget_usd": "1", "openai_key": "test-key"})
    calls = []

    def response(provider, url, payload, headers):
        assert (provider, url) == ("openai", "https://api.openai.com/v1/responses")
        assert headers == {"Authorization": "Bearer test-key"}
        assert payload["store"] is False
        assert "Keep the summary faithful." in payload["input"]
        assert "Source prose stays separate." in payload["input"]
        calls.append(payload)
        return {
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "content": [
                        {"type": "output_text", "text": '{"paragraphs":["Reviewed draft."]}'}
                    ],
                }
            ],
            "usage": {"input_tokens": 55, "output_tokens": 9},
        }

    monkeypatch.setattr("audiobook.providers.openai_draft.post_json", response)
    data = {
        "kind": "collection",
        "title": "Draft",
        "brief": "Keep the summary faithful.",
        "cloud_draft": "true",
        "max_draft_cost": "0.00001",
    }
    files = {"sources": ("Reading.txt", b"Source prose stays separate.", "text/plain")}
    assert "estimate is USD" in client.post("/desktop/new", data=data, files=files).text
    assert not calls
    estimate = (
        OpenAIDraftProvider("unused")
        .estimate_cost(
            DraftRequest(
                request_id="1",
                brief=data["brief"],
                source_label="Reading",
                source_text="Source prose stays separate.",
            )
        )
        .amount
    )
    assert estimate < 0.03
    data["max_draft_cost"] = "0.04"
    rendered = client.post("/desktop/new", data=data, files=files)
    assert rendered.status_code == 200 and "Reviewed draft." in rendered.text
    assert "Summary draft" in rendered.text and "Original prose" not in rendered.text
    assert len(calls) == 1
    assert service.speech_budget.summary()["total_micros"] == 100

    # Restore from the metadata shape used by the original summary-only feature.
    summary_id = service.list_publications()[0]["id"]
    project = next((service.config.workspace / "intake").glob("*/project.json"))
    project.write_text(
        json.dumps({"publication_id": summary_id, "brief": data["brief"], "kind": "collection"})
    )
    manifest_path = project.with_name("manifest.json")
    manifest = json.loads(manifest_path.read_text())
    manifest_path.write_text(json.dumps({**manifest, "title": data["title"]}))
    assert "Create original text edition" in client.get(f"/?publication_id={summary_id}").text
    recovered = client.post(f"/desktop/books/{summary_id}/original")
    assert "Source prose stays separate." in recovered.text
    assert "Reviewed draft." not in recovered.text and "Open OpenAI summary" in recovered.text
    assert client.post(f"/desktop/books/{summary_id}/original").url == recovered.url
    assert len(service.list_publications()) == 2 and len(calls) == 1


def test_technical_paper_can_keep_structured_original_and_openai_summary(
    desktop, jats_path, monkeypatch
):
    from audiobook.providers.contracts import DraftResult, ProviderUsage

    client, service, _ = desktop
    _sign_in(client)
    client.post("/desktop/settings", data={"openai_key": "test-key"})
    requests = []

    def draft(_provider, request):
        requests.append(request)
        return DraftResult(
            paragraphs=("A separate short draft.",),
            usage=ProviderUsage(cost_usd=0.0001),
        )

    monkeypatch.setattr(OpenAIDraftProvider, "draft", draft)
    result = client.post(
        "/desktop/new",
        files={"sources": ("paper.xml", jats_path.read_bytes())},
        data={"kind": "paper", "edition": "both", "max_draft_cost": "1"},
    )
    assert result.status_code == 200 and "Path flexibility preserves prose" in result.text
    assert "Editorial insert" in result.text and "A separate short draft." not in result.text
    assert len(requests) == 1 and "Path flexibility preserves prose" in requests[0].source_text
    original_id = result.url.params["publication_id"]
    original = service.load_manuscript(original_id, "sec008")
    assert original.replacements
    summary = next(item for item in service.list_publications() if item["id"] != original_id)
    assert summary["title"].endswith(" — OpenAI summary")
    summary_view = client.get(f"/?publication_id={summary['id']}")
    assert (
        "A separate short draft." in summary_view.text and "Open original text" in summary_view.text
    )
    assert "Path flexibility preserves prose" not in summary_view.text
    assert f'publication_id={summary["id"]}">Open OpenAI summary' in result.text


def test_remove_and_restore_library_item_with_its_manuscript(desktop):
    client, service, _ = desktop
    _sign_in(client)
    added = client.post(
        "/desktop/new",
        data={"title": "Keep the manuscript"},
        files={"sources": ("Reading.txt", b"Retain this text.", "text/plain")},
    )
    publication_id = added.url.params["publication_id"]
    book_url = f"/desktop/books/{publication_id}"
    assert f"{book_url}/remove" in client.get("/").text
    assert "Cancel" in client.get(f"{book_url}/remove").text
    job_id = service.queue_local_speech(publication_id, "reading-01")
    assert "Wait for processing to finish" in client.post(f"{book_url}/remove").text
    service.pause_speech_job(job_id)
    removed = client.post(f"{book_url}/remove")
    assert removed.url.path == "/desktop/library/removed"
    assert "Book removed from Library." in removed.text
    assert not service.list_publications() and not service.state()["jobs"]
    assert service.manuscript_path(publication_id, "reading-01").is_file()
    assert client.get(book_url).status_code == 404
    assert client.post(f"/jobs/{job_id}/resume").status_code == 200
    assert not service.state()["jobs"]
    restored = client.post(f"{book_url}/restore")
    assert "Retain this text." in restored.text
    assert service.store.get_job(job_id)["status"] == "paused"


def test_desktop_pdf_import_uses_library_overview_for_errors(desktop, jats_path, monkeypatch):
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    client, service, _ = desktop
    _sign_in(client)
    client.post("/import", files={"source": ("other-paper.xml", jats_path.read_bytes())})

    blank = PdfWriter()
    blank.add_blank_page(300, 300)
    blank_pdf = io.BytesIO()
    blank.write(blank_pdf)
    error = client.post("/import", files={"source": ("scan.pdf", blank_pdf.getvalue())})
    assert error.url.path == "/" and not error.url.params.get("publication_id")
    assert "Could not import scan.pdf" in error.text and "no selectable text" in error.text
    assert '<h1 id="library-title">Library</h1>' in error.text
    assert "Book workflow" not in error.text and 'class="book-row selected"' not in error.text
    assert len(service.list_publications()) == 1

    writer = PdfWriter()
    page = writer.add_blank_page(300, 300)
    writer.add_metadata(
        {
            "/Title": "PDF text as written<article-title>Reviewed book</article-title><contrib-group>Author</contrib-group>"
        }
    )
    key = NameObject
    page[key("/Resources")] = DictionaryObject(
        {
            key("/Font"): DictionaryObject(
                {
                    key("/F1"): DictionaryObject(
                        {
                            key("/Type"): key("/Font"),
                            key("/Subtype"): key("/Type1"),
                            key("/BaseFont"): key("/Helvetica"),
                        }
                    ),
                }
            )
        }
    )
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 12 Tf 20 270 Td (Read this page exactly.) Tj ET")
    page.replace_contents(stream)
    pdf = io.BytesIO()
    writer.write(pdf)
    imported = client.post("/import", files={"source": ("paper.pdf", pdf.getvalue())})
    assert "PDF text as written" in imported.text and "Could not import" not in imported.text
    assert "Reviewed book" not in imported.text
    publication_id = imported.url.params["publication_id"]
    assert service.load_manuscript(publication_id, "reading-01").text == "Read this page exactly."

    writer.add_blank_page(300, 300)
    mixed_pdf = io.BytesIO()
    writer.write(mixed_pdf)
    service.config = replace(service.config, pdf_ocr_helper=service.config.workspace / "ocr")

    def recognize(helper, path, page_numbers):
        assert helper == service.config.pdf_ocr_helper
        assert path.name == "mixed.pdf" and path.read_bytes() == mixed_pdf.getvalue()
        assert page_numbers == [2]
        return {2: "Read the scanned second page."}

    monkeypatch.setattr("audiobook.orchestration.intake.recognize_pdf_pages", recognize)
    imported = client.post("/import", files={"source": ("mixed.pdf", mixed_pdf.getvalue())})
    publication_id = imported.url.params["publication_id"]
    manuscript = service.load_manuscript(publication_id, "reading-01")
    assert manuscript.text == "Read this page exactly.\n\nRead the scanned second page."


def test_pdf_cleanup_reviews_existing_manuscripts_and_feeds_speech(desktop, monkeypatch):
    from audiobook.packaging.anthology import ReadingPart

    client, service, _ = desktop
    _sign_in(client)
    page = (
        "Test chapter\nPage 1 of 1\nPRINTED FROM OXFORD SCHOLARSHIP ONLINE.\n"
        "Copyright notice. Subscriber: Library; date: 17 June 2020\n"
        "The manuscript starts with a useful sentence."
    )
    monkeypatch.setattr(
        "audiobook.orchestration.intake._pdf_parts",
        lambda *_: ("Sample PDF", (ReadingPart(heading="Page 1", paragraphs=(page,)),)),
    )
    source = b"%PDF retained source"
    added = client.post("/import", files={"source": ("chapter.pdf", source, "application/pdf")})
    pid = added.url.params["publication_id"]
    sid = "reading-01"
    path = service.manuscript_path(pid, sid)
    stored = path.read_bytes()
    assert b"Copyright notice" in stored
    assert "The manuscript starts with a useful sentence." in added.text
    assert "Copyright notice" not in added.text
    assert "PDF cleanup checked this chapter" in added.text
    assert client.get(f"/desktop/books/{pid}/sections/{sid}/source-pdf").content == source
    assert path.read_bytes() == stored

    manuscript = service.load_manuscript(pid, sid)
    assert manuscript.text == "The manuscript starts with a useful sentence."
    assert [clip.request.text for clip in service.plan_synthesis(pid, sid).clips] == [
        manuscript.text
    ]
    entry = manuscript.entries[0]
    service.update_entry(pid, sid, entry.id, manuscript.text)
    assert path.read_bytes() == stored
    service.update_entry(pid, sid, entry.id, "A saved narration edit replaces this entry.")
    rechecked, _ = service.prepare(pid, sid)
    assert rechecked.text == "A saved narration edit replaces this entry."
    assert "Copyright notice" in service.load_publication(pid).section(sid).blocks[-1].text


def test_collection_source_changes_and_incremental_audiobook(desktop, monkeypatch):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg is needed to verify packaged audio")
    client, service, _ = desktop
    _sign_in(client)
    added = client.post(
        "/desktop/new",
        data={"title": "Editable collection"},
        files=[
            ("sources", ("First.txt", b"Original entry about metal production.", "text/plain")),
            ("sources", ("Second.txt", b"Keep this vocabulary chapter.", "text/plain")),
            ("sources", ("Third.txt", b"Remove this chapter after generating.", "text/plain")),
        ],
    )
    pid = added.url.params["publication_id"]
    url = f"/desktop/books/{pid}"
    assert "Manage sources" in added.text
    work = service.publication_directory(pid)
    base_ir = (work / "publication.json").read_bytes()
    assert client.post(f"{url}/render", data={"voice": "local"}).is_success
    initial_exports = sorted((work / "exports" / "books").glob("*/chapters.json"))
    assert len(initial_exports) == 1
    old_chapters = json.loads(initial_exports[0].read_bytes())["chapters"]
    assert [item["section_id"] for item in old_chapters] == [
        "reading-01",
        "reading-02",
        "reading-03",
    ]
    second_render = old_chapters[1]["render_job_id"]

    entry = service.load_manuscript(pid, "reading-01").entries[0]
    service.update_entry(pid, "reading-01", entry.id, "Revised entry about textile production.")
    upload = client.post(
        f"{url}/sources",
        files=[
            (
                "sources",
                (
                    "Fourth.txt",
                    b"Only this source is new.\n\nGlossary\nA: First.\nB: Second.",
                    "text/plain",
                ),
            ),
        ],
    )
    assert "Sources added." in upload.text
    assert "Fourth" in upload.text
    assert client.post(f"{url}/sources/reading-03", data={"include": "false"}).is_success
    publication = service.load_publication(pid)
    fourth = publication.sections[-1]
    assert fourth.title == "Fourth"
    assert service.load_manuscript(pid, fourth.id).text == "Only this source is new."
    assert [item.id for item in publication.sections][:2] == ["reading-01", "reading-02"]
    assert (work / "publication.json").read_bytes() == base_ir
    assert service.manuscript_path(pid, "reading-03").exists()
    assert len(service.list_publications()) == 1

    audio = client.get("/", params={"publication_id": pid, "step": "audio"})
    assert "Narration changed" in audio.text and "40% changed" in audio.text
    assert "Added since export" in audio.text
    assert "Removed since export" in audio.text
    assert "of narration words changed" in audio.text
    assert "Update audiobook" in audio.text

    original = MockSpeechProvider.synthesize
    requested = []

    def track(self, request):
        requested.append(request.text)
        return original(self, request)

    monkeypatch.setattr(MockSpeechProvider, "synthesize", track)
    assert client.post(f"{url}/render", data={"voice": "local"}).is_success
    assert requested == ["Revised entry about textile production.", "Only this source is new."]
    (new_export,) = set((work / "exports" / "books").glob("*/chapters.json")) - set(initial_exports)
    new_chapters = json.loads(new_export.read_bytes())["chapters"]
    assert [item["section_id"] for item in new_chapters] == ["reading-01", "reading-02", fourth.id]
    assert new_chapters[1]["render_job_id"] == second_render
    assert initial_exports[0].is_file()
    fresh = client.get("/", params={"publication_id": pid, "step": "audio"})
    assert "needs an update" not in fresh.text
    assert fresh.text.count("Up to date") == 3
    restored = client.post(f"{url}/sources/reading-03", data={"include": "true"})
    assert "Source restored." in restored.text
    assert (
        service.load_manuscript(pid, "reading-03").text == "Remove this chapter after generating."
    )


def test_learning_module_keeps_original_readings_between_editable_presenter_passages(
    desktop, monkeypatch
):
    from audiobook.packaging.anthology import ReadingPart

    client, service, _ = desktop
    _sign_in(client)
    client.post("/desktop/settings", data={"workspace_budget_usd": "1", "openai_key": "test-key"})
    raw_pdf_text = (
        "The industry chapter\nPage 1 of 1\nPRINTED FROM OXFORD SCHOLARSHIP ONLINE.\n"
        "Subscriber: Test; date: 17 June 2020\n"
        "The industry reading identifies a change in production."
    )
    monkeypatch.setattr(
        "audiobook.orchestration.intake._pdf_parts",
        lambda *_: (
            "Industry",
            (ReadingPart(heading="Page 1", paragraphs=(raw_pdf_text,)),),
        ),
    )
    calls = []

    def module_response(provider, url, payload, headers):
        assert provider == "openai" and headers == {"Authorization": "Bearer test-key"}
        assert url.endswith("/v1/responses") and payload["store"] is False
        assert payload["text"]["format"]["name"] == "learning_module"
        inputs = json.loads(payload["input"])
        calls.append(inputs)
        assert inputs["brief"] == "Compare two research questions."
        readings = inputs["readings"]
        original_order = [item["id"] for item in readings]
        order = original_order[::-1] if inputs["choose_order"] else original_order
        assert [item["title"] for item in readings] == ["Industry", "Trade"]
        assert readings[0]["excerpt"] == "The industry reading identifies a change in production."
        assert "The trade reading considers exports." in readings[1]["excerpt"]
        assert "EXPORT SOURCES" not in readings[1]["excerpt"]
        return {
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "content": [
                        {
                            "type": "output_text",
                            "text": json.dumps(
                                {
                                    "reading_order": order,
                                    "introduction": "Welcome to the learning module.",
                                    "presenter": [
                                        {
                                            "reading_id": key,
                                            "context": f"Think about the question in {label}.",
                                            "reflection": f"What would change your answer about {label}?",
                                            "transition": "Now compare the next reading."
                                            if key == order[0]
                                            else "",
                                        }
                                        for key, label in zip(
                                            original_order, ("industry", "trade"), strict=True
                                        )
                                    ],
                                    "closing": "What did comparing these readings help you see?",
                                }
                            ),
                        }
                    ],
                }
            ],
            "usage": {"input_tokens": 100, "output_tokens": 100},
        }

    monkeypatch.setattr("audiobook.providers.openai_draft.post_json", module_response)
    data = {
        "kind": "collection",
        "title": "Learning unit",
        "edition": "learning",
        "brief": "Compare two research questions.",
        "max_draft_cost": "0.000001",
    }
    raw_pdf = b"%PDF mock retained file"
    files = [
        ("sources", ("Industry.pdf", raw_pdf, "application/pdf")),
        (
            "sources",
            (
                "Trade.txt",
                b"The trade reading considers exports.\n\nGlossary\nTerms: EXPORT SOURCES\nPort: Place of trade.",
                "text/plain",
            ),
        ),
    ]
    denied = client.post("/desktop/new", data=data, files=files)
    assert "draft estimate is USD" in denied.text
    assert not calls and not service.list_publications()

    data["max_draft_cost"] = "0.08"
    created = client.post("/desktop/new", data=data, files=files)
    assert "Presenter introduction" in created.text
    assert "Welcome to the learning module." in created.text
    pid = created.url.params["publication_id"]
    order = [section.id for section in service.load_publication(pid).sections]
    assert order == ["presenter-introduction", "reading-02", "reading-01", "presenter-closing"]
    assert service.speech_budget.summary()["total_micros"] == 600
    assert not any(job["stage"] in {"speech", "book"} for job in service.state()["jobs"])

    trade = service.load_manuscript(pid, "reading-02")
    assert [(entry.entry_type, entry.text) for entry in trade.entries] == [
        ("presenter_prose", "Think about the question in trade."),
        ("source_prose", "The trade reading considers exports."),
        ("presenter_prose", "What would change your answer about trade?"),
        ("presenter_prose", "Now compare the next reading."),
    ]
    industry = service.load_manuscript(pid, "reading-01")
    assert [entry.text for entry in industry.entries] == [
        "Think about the question in industry.",
        "The industry reading identifies a change in production.",
        "What would change your answer about industry?",
    ]
    assert "The industry reading identifies a change in production." in " ".join(
        clip.request.text for clip in service.plan_synthesis(pid, "reading-01").clips
    )
    route = f"/desktop/books/{pid}"
    response = client.get(f"{route}/sections/reading-01/source-pdf")
    assert response.content == raw_pdf
    edit = trade.entries[0]
    service.update_entry(pid, trade.section_id, edit.id, "My own teaching question.")
    service.prepare(pid, trade.section_id)
    assert service.load_manuscript(pid, trade.section_id).text.startswith(
        "My own teaching question."
    )

    moved = client.post(
        f"{route}/chapter-order/reading-01", data={"neighbor_id": "reading-02", "direction": "up"}
    )
    assert "Chapter order saved." in moved.text
    assert "The reading sequence has changed." in client.get(f"/?publication_id={pid}").text
    assert (
        "Now compare the next reading." not in service.load_manuscript(pid, trade.section_id).text
    )
    sources = client.get(f"{route}/sources")
    assert (
        "Remove Trade" in sources.text and "Remove Learning module introduction" not in sources.text
    )
    assert client.post(
        f"{route}/sources", files={"sources": ("Methods.txt", b"A new source.", "text/plain")}
    ).is_success
    assert service.load_publication(pid).sections[-1].id == "presenter-closing"
    assert len(calls) == 1

    uploaded = client.post("/desktop/new", data={**data, "learning_order": "uploaded"}, files=files)
    uploaded_id = uploaded.url.params["publication_id"]
    assert [section.id for section in service.load_publication(uploaded_id).sections][1:3] == [
        "reading-01",
        "reading-02",
    ]
    assert len(calls) == 2 and calls[1]["choose_order"] is False
