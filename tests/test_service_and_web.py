from __future__ import annotations

from fastapi.testclient import TestClient

from audiobook.config import AppConfig
from audiobook.orchestration import ApplicationService
from audiobook.providers.registry import ProviderConfig
from audiobook.web import create_app


def config_for(workspace):
    return AppConfig(
        workspace=workspace,
        providers=ProviderConfig(editorial="mock", speech="mock", verifier="mock"),
        voice="test",
    )


def test_artifacts_and_state_survive_service_restart(jats_path, tmp_path):
    config = config_for(tmp_path / "workspace")
    service = ApplicationService(config)
    publication = service.import_publication(jats_path)
    manuscript, _ = service.prepare(publication.id, "sec008")

    restarted = ApplicationService(config)
    assert restarted.list_publications()[0]["id"] == publication.id
    assert restarted.load_publication(publication.id) == service.load_publication(publication.id)
    restored_manuscript = restarted.load_manuscript(publication.id, "sec008")
    assert restored_manuscript is not None
    assert restored_manuscript.text == manuscript.text


def test_web_ui_displays_persisted_section_and_real_jobs(jats_path, tmp_path):
    service = ApplicationService(config_for(tmp_path / "workspace"))
    publication = service.import_publication(jats_path)
    service.prepare(publication.id, "sec008")
    client = TestClient(create_app(service))

    response = client.get(f"/?publication_id={publication.id}&section_id=sec008")
    assert response.status_code == 200
    assert "3.2. Path flexibility" in response.text
    assert "Fig 3" in response.text
    assert "Editorial insert" in response.text
    assert "Editable manuscript ready" in response.text
    state = client.get("/api/state").json()
    assert state["jobs"][0]["status"] == "completed"
    assert state["jobs"][0]["actual_cost_usd"] == 0
