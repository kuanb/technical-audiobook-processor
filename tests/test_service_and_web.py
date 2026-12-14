from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from audiobook.cli import app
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


def test_prepare_preserves_legacy_prose_and_editorial_edits(jats_path, tmp_path):
    config = config_for(tmp_path / "workspace")
    service = ApplicationService(config)
    publication = service.import_publication(jats_path)
    section = publication.section("sec008")
    manuscript, _ = service.prepare(publication.id, section.id)
    source_entry, visual_entry = manuscript.entries[:2]
    service.update_entry(publication.id, section.id, source_entry.id, "Edited spoken prose.")
    saved = service.update_entry(
        publication.id, section.id, visual_entry.id, "Edited figure description."
    )
    # Reproduce the saved JSON format before entries carried an explicit edit flag.
    service.manuscript_path(publication.id, section.id).write_text(
        saved.model_dump_json(exclude={"entries": {"__all__": {"edited"}}})
    )

    restarted = ApplicationService(config)
    prepared_again, _ = restarted.prepare(publication.id, section.id)
    entries = {entry.id: entry for entry in prepared_again.entries}
    assert prepared_again.created_at == manuscript.created_at
    assert entries[source_entry.id].text == "Edited spoken prose."
    assert entries[visual_entry.id].text == "Edited figure description."
    assert entries[source_entry.id].edited and entries[visual_entry.id].edited
    replacement = next(
        item for item in prepared_again.replacements if item.id == visual_entry.replacement_id
    )
    assert replacement.provenance == "user"
    assert replacement.text == entries[visual_entry.id].text
    assert restarted.load_publication(publication.id).section(section.id) == section
    assert Path(publication.source_path).read_bytes() == jats_path.read_bytes()

    client = TestClient(create_app(restarted))
    page = client.get(f"/?publication_id={publication.id}&section_id={section.id}")
    assert "Edited narration" in page.text and "Edited locally" in page.text


def test_manuscript_removal_survives_reprepare_and_excludes_blocks_from_speech(jats_path, tmp_path):
    config = config_for(tmp_path / "workspace")
    service = ApplicationService(config)
    publication = service.import_publication(jats_path)
    section = publication.section("sec008")
    manuscript, _ = service.prepare(publication.id, section.id)
    source, visual, *remaining = manuscript.entries
    assert source.entry_type == "source_prose"
    assert visual.entry_type == "editorial_replacement"
    section_url = f"/publications/{publication.id}/sections/{section.id}"
    source_url = f"{section_url}/entries/{source.id}"
    visual_url = f"{section_url}/entries/{visual.id}"
    client = TestClient(create_app(service))
    missing = client.post(source_url, data={"action": "save"})
    assert "Narration text is missing." in missing.text
    assert source_url in missing.text

    deleted = client.post(source_url, data={"action": "remove", "text": source.text})
    assert deleted.is_success
    assert source_url not in deleted.text
    assert f"Remove block {visual.source_block_id} from narration" in deleted.text
    blank = client.post(visual_url, data={"text": ""})
    assert blank.is_success
    assert visual_url not in blank.text
    assert f'id="source-{visual.source_block_id}"' in blank.text

    restarted = ApplicationService(config)
    prepared_again, _ = restarted.prepare(publication.id, section.id)
    assert [entry for entry in prepared_again.entries if entry.text] == remaining
    assert all(entry.edited for entry in prepared_again.entries if not entry.text)
    plan = restarted.plan_synthesis(publication.id, section.id)
    assert {identifier for clip in plan.clips for identifier in clip.chunk.entry_ids} == {
        entry.id for entry in remaining
    }
    assert restarted.load_publication(publication.id).section(section.id) == section
    assert Path(publication.source_path).read_bytes() == jats_path.read_bytes()


def test_import_preserves_originals_and_reuses_identical_source(jats_path, tmp_path):
    service = ApplicationService(config_for(tmp_path / "workspace"))
    reference = tmp_path / "sample.pdf"
    reference.write_bytes(b"%PDF-1.4 original visual reference")
    original = service.import_publication(jats_path, visual_reference=reference)

    duplicate = tmp_path / "copy.xml"
    duplicate.write_bytes(jats_path.read_bytes())
    assert service.import_publication(duplicate) == original
    assert len(service.list_publications()) == 1

    reference.write_bytes(b"%PDF-1.4 updated visual reference")
    with_new_reference = service.import_publication(duplicate, visual_reference=reference)
    assert original.visual_reference_path != with_new_reference.visual_reference_path
    assert Path(original.visual_reference_path).read_bytes().endswith(b"original visual reference")
    assert Path(with_new_reference.visual_reference_path).read_bytes() == reference.read_bytes()

    duplicate.write_text(duplicate.read_text().replace("preserves prose", "has a different text"))
    with pytest.raises(ValueError, match="different retained source"):
        service.import_publication(duplicate)
    assert service.load_publication(original.id) == with_new_reference
    assert Path(original.source_path).read_bytes() == jats_path.read_bytes()


def test_inspect_section_reports_saved_text_references_and_estimate(
    jats_path, tmp_path, monkeypatch
):
    config = config_for(tmp_path / "workspace")
    jats_path.write_text(
        jats_path.read_text().replace('rid="pone.0362515.g003"', 'rid="figure-absent"')
    )
    service = ApplicationService(config)
    publication = service.import_publication(jats_path)
    manuscript, _ = service.prepare(publication.id, "sec008")
    monkeypatch.setenv("AUDIOBOOK_SPEECH_PROVIDER", "google")
    runner = CliRunner()
    args = ["inspect", publication.id, "--section", "sec008", "--workspace", str(config.workspace)]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert "prose words" in result.output
    assert "unresolved-cross-reference" in result.output and "figure-absent" in result.output
    assert manuscript.entries[0].text in result.output
    assert "estimated list-price cost $0." in result.output
    assert not [job for job in service.store.list_jobs() if job["stage"] == "speech"]
    exported = runner.invoke(app, [*args, "--json"])
    assert json.loads(exported.stdout)["id"] == "sec008"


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
