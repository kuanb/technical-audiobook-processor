from __future__ import annotations

import json
import shutil
import wave
from datetime import UTC, datetime
from pathlib import Path

from audiobook.config import AppConfig
from audiobook.domain.models import (
    Diagnostic,
    FigureBlock,
    NarrationManuscript,
    PseudocodeBlock,
    Publication,
    TableBlock,
)
from audiobook.editorial import assemble_manuscript
from audiobook.ingestion import ingest
from audiobook.ingestion.jats import download_plos_asset
from audiobook.narration import plan_chunks
from audiobook.orchestration.store import StateStore
from audiobook.packaging import assemble_mp3, build_reference_guide
from audiobook.providers.contracts import ProviderError, ProviderErrorCode, SpeechRequest
from audiobook.providers.registry import ProviderRegistry


class JobPaused(RuntimeError):
    pass


def _write_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(content, encoding="utf-8")
    temporary.replace(path)


def _valid_wav(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        with wave.open(str(path), "rb") as audio:
            return audio.getnframes() > 0 and audio.getframerate() > 0
    except (EOFError, wave.Error):
        return False


class ApplicationService:
    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.config.workspace.mkdir(parents=True, exist_ok=True)
        self.store = StateStore(self.config.workspace / "state.sqlite3")
        self.providers = ProviderRegistry.from_config(config.providers)

    def publication_directory(self, publication_id: str) -> Path:
        return self.config.workspace / "publications" / publication_id

    def import_publication(
        self,
        source: Path,
        *,
        visual_reference: Path | None = None,
        fetch_assets: bool = False,
    ) -> Publication:
        if not source.is_file():
            raise FileNotFoundError(source)
        preliminary = ingest(source, visual_reference=visual_reference)
        publication_dir = self.publication_directory(preliminary.id)
        source_dir = publication_dir / "source"
        source_dir.mkdir(parents=True, exist_ok=True)
        retained_source = source_dir / source.name
        if source.resolve() != retained_source.resolve():
            shutil.copy2(source, retained_source)
        retained_visual = None
        if visual_reference:
            retained_visual = source_dir / visual_reference.name
            if visual_reference.resolve() != retained_visual.resolve():
                shutil.copy2(visual_reference, retained_visual)
        publication = ingest(retained_source, visual_reference=retained_visual)
        if fetch_assets:
            publication = self._materialize_assets(publication, source_dir / "assets")
        ir_path = publication_dir / "publication.json"
        _write_atomic(ir_path, publication.to_versioned_json())
        self.store.save_publication(publication, ir_path)
        return publication

    def _materialize_assets(self, publication: Publication, asset_dir: Path) -> Publication:
        sections = []
        diagnostics = list(publication.diagnostics)
        cache = {}
        for section in publication.sections:
            blocks = []
            for block in section.blocks:
                if isinstance(block, (FigureBlock, TableBlock, PseudocodeBlock)) and block.asset:
                    try:
                        materialized = cache.get(block.asset.original_href)
                        if materialized is None:
                            destination = asset_dir / f"{block.original_identifier}.png"
                            materialized = download_plos_asset(block.asset, destination)
                            cache[block.asset.original_href] = materialized
                        block = block.model_copy(update={"asset": materialized})
                    except Exception as exc:
                        diagnostics.append(
                            Diagnostic(
                                severity="warning",
                                code="asset-download-failed",
                                message=f"Could not retain {block.original_identifier} locally: {exc}",
                                source=block.source,
                            )
                        )
                blocks.append(block)
            sections.append(section.model_copy(update={"blocks": tuple(blocks)}))
        return publication.model_copy(
            update={"sections": tuple(sections), "diagnostics": tuple(diagnostics)}
        )

    def list_publications(self) -> list[dict]:
        return self.store.list_publications()

    def load_publication(self, publication_id: str) -> Publication:
        return self.store.load_publication(publication_id)

    def manuscript_path(self, publication_id: str, section_id: str) -> Path:
        return (
            self.publication_directory(publication_id) / "sections" / section_id / "manuscript.json"
        )

    def load_manuscript(self, publication_id: str, section_id: str) -> NarrationManuscript | None:
        path = self.manuscript_path(publication_id, section_id)
        return NarrationManuscript.model_validate_json(path.read_text()) if path.is_file() else None

    def save_manuscript(self, manuscript: NarrationManuscript) -> None:
        manuscript.updated_at = datetime.now(UTC)
        path = self.manuscript_path(manuscript.publication_id, manuscript.section_id)
        _write_atomic(path, manuscript.model_dump_json(indent=2))
        _write_atomic(path.with_suffix(".txt"), manuscript.text + "\n")

    def _check_budget(self, amount: float) -> None:
        if amount > self.config.providers.max_external_cost_usd:
            raise ProviderError(
                f"Estimated cost ${amount:.4f} exceeds configured limit "
                f"${self.config.providers.max_external_cost_usd:.4f}",
                code=ProviderErrorCode.BUDGET_EXCEEDED,
                provider_id="orchestrator",
            )

    def prepare(self, publication_id: str, section_id: str) -> tuple[NarrationManuscript, str]:
        job_id = self.store.create_job(publication_id, section_id, "editorial")
        try:
            self.store.update_job(
                job_id, status="running", progress=0.1, message="Reading source IR"
            )
            publication = self.load_publication(publication_id)
            manuscript = assemble_manuscript(publication, section_id, self.providers.editorial)
            estimates = []
            for replacement in manuscript.replacements:
                if replacement.provenance == "provider":
                    estimates.append(0.0)
            estimate = sum(estimates)
            self._check_budget(estimate)
            self.save_manuscript(manuscript)
            self.store.update_job(
                job_id,
                status="completed",
                progress=1.0,
                message="Editable manuscript ready",
                estimated_cost_usd=estimate,
                actual_cost_usd=0,
                output_path=str(self.manuscript_path(publication_id, section_id)),
            )
            self.store.add_activity(publication_id, "success", f"Prepared {manuscript.title}")
            return manuscript, job_id
        except Exception as exc:
            self.store.update_job(
                job_id, status="failed", error=str(exc), message="Editorial failed"
            )
            self.store.add_activity(publication_id, "error", f"Editorial failed: {exc}")
            raise

    def update_entry(
        self, publication_id: str, section_id: str, entry_id: str, text: str
    ) -> NarrationManuscript:
        manuscript = self.load_manuscript(publication_id, section_id)
        if manuscript is None:
            raise KeyError("Manuscript has not been prepared")
        entry = next((item for item in manuscript.entries if item.id == entry_id), None)
        if entry is None:
            raise KeyError(f"Unknown manuscript entry: {entry_id}")
        entry.text = text.strip()
        if entry.replacement_id:
            replacement = next(
                (item for item in manuscript.replacements if item.id == entry.replacement_id), None
            )
            if replacement:
                replacement.text = entry.text
                replacement.provenance = "user"
                replacement.author = "local user"
        self.save_manuscript(manuscript)
        self.store.add_activity(publication_id, "info", f"Saved narration edit for {entry_id}")
        return manuscript

    def synthesize(self, publication_id: str, section_id: str) -> tuple[Path, str]:
        manuscript = self.load_manuscript(publication_id, section_id)
        if manuscript is None:
            manuscript, _ = self.prepare(publication_id, section_id)
        job_id = self.store.create_job(publication_id, section_id, "speech")
        section_dir = self.publication_directory(publication_id) / "sections" / section_id
        chunks_dir = section_dir / "chunks"
        export_dir = self.publication_directory(publication_id) / "exports" / section_id
        try:
            speech = self.providers.speech
            chunks = plan_chunks(
                manuscript,
                provider=speech.capabilities.provider_id,
                voice=self.config.voice,
                max_characters=speech.capabilities.max_input_characters or 1_800,
            )
            _write_atomic(
                section_dir / "chunks.json",
                json.dumps([chunk.model_dump(mode="json") for chunk in chunks], indent=2),
            )
            estimates = [
                speech.estimate_cost(
                    SpeechRequest(
                        request_id=chunk.id,
                        text=chunk.text,
                        output_path=chunks_dir / f"{chunk.id}.wav",
                        voice=self.config.voice,
                    )
                ).amount
                for chunk in chunks
            ]
            estimate = sum(estimates)
            self._check_budget(estimate)
            self.store.update_job(
                job_id,
                status="running",
                progress=0,
                message=f"Rendering {len(chunks)} local speech chunks",
                estimated_cost_usd=estimate,
            )
            clip_paths = []
            actual_cost = 0.0
            for index, chunk in enumerate(chunks):
                job = self.store.get_job(job_id)
                if job["paused"]:
                    self.store.update_job(job_id, status="paused", message="Paused between chunks")
                    raise JobPaused(job_id)
                output_path = chunks_dir / f"{chunk.id}.wav"
                clip_paths.append(output_path)
                if not _valid_wav(output_path):
                    output_path.unlink(missing_ok=True)
                    result = speech.synthesize(
                        SpeechRequest(
                            request_id=chunk.id,
                            text=chunk.text,
                            output_path=output_path,
                            voice=self.config.voice,
                        )
                    )
                    actual_cost += result.usage.cost_usd or 0.0
                self.store.update_job(
                    job_id,
                    progress=(index + 1) / max(1, len(chunks)) * 0.85,
                    message=f"Rendered chunk {index + 1} of {len(chunks)}",
                    actual_cost_usd=actual_cost,
                )
            publication = self.load_publication(publication_id)
            output_path = export_dir / "audiobook.mp3"
            assemble_mp3(
                clip_paths,
                output_path,
                title=f"{publication.metadata.title} — {manuscript.title}",
                author=", ".join(publication.metadata.authors),
            )
            build_reference_guide(publication, manuscript, export_dir / "reference-guide.html")
            self.store.update_job(
                job_id,
                status="completed",
                progress=1,
                message="MP3 and visual reference ready",
                actual_cost_usd=actual_cost,
                output_path=str(output_path),
            )
            self.store.add_activity(
                publication_id, "success", f"Exported audio for {manuscript.title}"
            )
            return output_path, job_id
        except JobPaused:
            raise
        except Exception as exc:
            self.store.update_job(job_id, status="failed", error=str(exc), message="Speech failed")
            self.store.add_activity(publication_id, "error", f"Speech failed: {exc}")
            raise

    def set_job_paused(self, job_id: str, paused: bool) -> None:
        job = self.store.get_job(job_id)
        status = "paused" if paused else ("queued" if job["status"] == "paused" else job["status"])
        self.store.update_job(
            job_id,
            paused=int(paused),
            status=status,
            message="Paused by user" if paused else "Resume requested",
        )

    def retry_job(self, job_id: str) -> str:
        job = self.store.get_job(job_id)
        if job["stage"] == "editorial":
            _, new_id = self.prepare(job["publication_id"], job["section_id"])
        else:
            _, new_id = self.synthesize(job["publication_id"], job["section_id"])
        return new_id

    def state(self) -> dict:
        return {
            "publications": self.store.list_publications(),
            "jobs": self.store.list_jobs(),
            "activity": self.store.list_activity(),
            "providers": {
                "editorial": self.providers.editorial.capabilities.model_dump(),
                "speech": self.providers.speech.capabilities.model_dump(),
                "verifier": self.providers.verifier.capabilities.model_dump(),
            },
            "budget": {
                "limit_usd": self.config.providers.max_external_cost_usd,
                "paid_enabled": self.config.providers.allow_paid_providers,
            },
        }
