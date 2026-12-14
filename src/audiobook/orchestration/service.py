from __future__ import annotations

import fcntl
import hashlib
import json
import shutil
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

from audiobook.config import AppConfig
from audiobook.domain.chapters import reorder_sections, reorderable_chapters
from audiobook.domain.models import (
    Diagnostic,
    FigureBlock,
    NarrationManuscript,
    PseudocodeBlock,
    Publication,
    RenderedSection,
    Section,
    SpeechChunk,
    TableBlock,
)
from audiobook.domain.titles import MAX_TITLE_LENGTH, clean_source_title
from audiobook.editorial import assemble_manuscript
from audiobook.editorial.manuscript import preserve_manuscript_edits
from audiobook.ingestion import ingest
from audiobook.ingestion.jats import download_plos_asset
from audiobook.orchestration.pdf_manuscript import (
    PDFReadingProjection,
    narration_after_cleanup,
    pdf_sources,
    read_pdf_projection,
    retained_publication,
    section_cleanup,
    source_cleanup,
)
from audiobook.orchestration.speech import (
    SectionBusy,
    SectionSpeechPlan,
    build_speech_plan,
    estimate_missing_clips,
    section_render_lock,
    split_speech_clip,
    valid_wav,
)
from audiobook.orchestration.spending import SpeechBudget, SpeechReservation
from audiobook.orchestration.store import StateStore
from audiobook.packaging import assemble_mp3, build_reference_guide
from audiobook.providers.contracts import EditorialDetail, ProviderError, ProviderErrorCode
from audiobook.providers.registry import ProviderRegistry


class JobPaused(RuntimeError):
    pass


def _write_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(content, encoding="utf-8")
    temporary.replace(path)


def _retain_file(source: Path, destination: Path) -> None:
    if destination.exists():
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=destination.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            shutil.copy2(source, temporary)
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)


@contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


class ApplicationService:
    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.config.workspace.mkdir(parents=True, exist_ok=True)
        self.store = StateStore(self.config.workspace / "state.sqlite3")
        self.speech_budget = SpeechBudget(self.store, config.workspace_budget_usd)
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
        with _file_lock(source_dir / ".import.lock"):
            try:
                publication = self.store.load_publication(preliminary.id, include_removed=True)
            except KeyError:
                retained_source = source_dir / source.name
                _retain_file(source, retained_source)
                publication = ingest(retained_source)
            if publication.source_sha256 != preliminary.source_sha256:
                raise ValueError("This publication ID already has a different retained source")
            _retain_file(source, Path(publication.source_path))

            if visual_reference:
                with visual_reference.open("rb") as reference:
                    digest = hashlib.file_digest(reference, "sha256").hexdigest()
                retained_visual = source_dir / "references" / digest / visual_reference.name
                _retain_file(visual_reference, retained_visual)
                publication = publication.model_copy(
                    update={"visual_reference_path": str(retained_visual)}
                )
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
                        if block.asset.local_path and Path(block.asset.local_path).is_file():
                            materialized = block.asset
                        elif materialized is None:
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
        publications = self.store.list_publications()
        for item in publications:
            item["title"] = clean_source_title(item["title"]) or "Untitled publication"
        return publications

    def load_publication(self, publication_id: str) -> Publication:
        publication = self.store.load_publication(publication_id)
        titles = self.store.section_titles(publication_id)
        sources = self.store.collection_sources(publication_id)
        excluded = {row["section_id"] for row in sources if not row["included"]}
        added = tuple(
            Section.model_validate_json(row["section_json"])
            for row in sources
            if row["section_json"] and row["included"]
        )
        pdfs = self._publication_pdf_sources(publication_id, sources)
        sections = tuple(
            (
                read_pdf_projection(section, pdfs[section.id]).section_with_tables(section)
                if section.id in pdfs
                else section
            ).model_copy(
                update={
                    "title": titles.get(section.id)
                    or clean_source_title(section.title)
                    or "Untitled chapter"
                }
            )
            for section in (*publication.sections, *added)
            if section.id not in excluded
        )
        if sources:
            sections = tuple(
                section.model_copy(update={"ordinal": i}) for i, section in enumerate(sections)
            )
        metadata = publication.metadata.model_copy(
            update={
                "title": clean_source_title(publication.metadata.title) or "Untitled publication"
            }
        )
        sections = reorder_sections(sections, self.store.chapter_order(publication_id))
        return publication.model_copy(update={"metadata": metadata, "sections": sections})

    def move_chapter(
        self, publication_id: str, chapter_id: str, neighbor_id: str, step: int
    ) -> None:
        publication = self.load_publication(publication_id)
        chapters = tuple(section.id for section in reorderable_chapters(publication.sections))
        self.store.move_chapter(publication.id, chapters, chapter_id, neighbor_id, step)

    def rename_chapter(self, publication_id: str, section_id: str, title: str) -> None:
        section = self.load_publication(publication_id).section(section_id)
        title = " ".join(title.split())
        if not 0 < len(title) <= MAX_TITLE_LENGTH:
            raise ValueError(f"Enter a chapter title between 1 and {MAX_TITLE_LENGTH} characters.")
        self.store.set_section_title(publication_id, section.id, title)

    def manuscript_path(self, publication_id: str, section_id: str) -> Path:
        return (
            self.publication_directory(publication_id) / "sections" / section_id / "manuscript.json"
        )

    def _publication_pdf_sources(
        self, publication_id: str, additions: list[dict]
    ) -> dict[str, Path]:
        sources = pdf_sources(self.config.workspace, publication_id)
        retained = self.publication_directory(publication_id) / "collection-sources"
        for item in additions:
            if item["source_path"]:
                source = Path(item["source_path"])
                if source.suffix.lower() == ".pdf" and source.resolve().is_relative_to(
                    retained.resolve()
                ):
                    sources[item["section_id"]] = source
        return sources

    def publication_pdf_source(self, publication_id: str, section_id: str) -> Path | None:
        additions = self.store.collection_sources(publication_id)
        return self._publication_pdf_sources(publication_id, additions).get(section_id)

    def pdf_projection(self, publication_id: str, section_id: str) -> PDFReadingProjection | None:
        additions = self.store.collection_sources(publication_id)
        source = self._publication_pdf_sources(publication_id, additions).get(section_id)
        if source is None:
            return None
        addition = next(
            (
                row["section_json"]
                for row in additions
                if row["section_id"] == section_id and row["section_json"]
            ),
            None,
        )
        ir_path = self.publication_directory(publication_id) / "publication.json"
        section = (
            Section.model_validate_json(addition)
            if addition
            else retained_publication(ir_path).section(section_id)
        )
        return read_pdf_projection(section, source)

    def _non_pdf_cleanup(self, publication_id: str, section_id: str) -> dict[str, tuple[str, str]]:
        addition = next(
            (
                row
                for row in self.store.collection_sources(publication_id)
                if row["section_id"] == section_id and row["section_json"]
            ),
            None,
        )
        if addition:
            return section_cleanup(Section.model_validate_json(addition["section_json"]))
        ir_path = self.publication_directory(publication_id) / "publication.json"
        return source_cleanup(ir_path).get(section_id, {})

    def _checked_manuscript(self, manuscript: NarrationManuscript) -> NarrationManuscript:
        projection = self.pdf_projection(manuscript.publication_id, manuscript.section_id)
        if projection:
            manuscript = projection.manuscript_with_tables(manuscript)
            cleanup = projection.cleanup
        else:
            cleanup = self._non_pdf_cleanup(manuscript.publication_id, manuscript.section_id)
        manuscript = narration_after_cleanup(manuscript, cleanup)
        if not any(entry.presenter_next_id for entry in manuscript.entries):
            return manuscript
        publication = self.load_publication(manuscript.publication_id)
        chapters = tuple(section.id for section in reorderable_chapters(publication.sections))
        following = dict(zip(chapters[:-1], chapters[1:], strict=True)).get(manuscript.section_id)
        return manuscript.model_copy(
            update={
                "entries": [
                    entry
                    for entry in manuscript.entries
                    if not entry.presenter_next_id or entry.presenter_next_id == following
                ]
            }
        )

    def load_manuscript(self, publication_id: str, section_id: str) -> NarrationManuscript | None:
        manuscript = self._load_stored_manuscript(publication_id, section_id)
        return self._checked_manuscript(manuscript) if manuscript is not None else None

    def _load_stored_manuscript(
        self, publication_id: str, section_id: str
    ) -> NarrationManuscript | None:
        path = self.manuscript_path(publication_id, section_id)
        if not path.is_file():
            return None
        manuscript = NarrationManuscript.model_validate_json(path.read_text())
        override = self.store.section_titles(publication_id).get(section_id)
        manuscript.title = override or clean_source_title(manuscript.title) or "Untitled chapter"
        return manuscript

    def save_manuscript(self, manuscript: NarrationManuscript) -> None:
        manuscript.updated_at = datetime.now(UTC)
        path = self.manuscript_path(manuscript.publication_id, manuscript.section_id)
        _write_atomic(path, manuscript.model_dump_json(indent=2))
        _write_atomic(path.with_suffix(".txt"), self._checked_manuscript(manuscript).text + "\n")

    def _check_budget(self, amount: float) -> None:
        if amount > self.config.providers.max_external_cost_usd:
            raise ProviderError(
                f"Estimated cost ${amount:.4f} exceeds configured limit "
                f"${self.config.providers.max_external_cost_usd:.4f}",
                code=ProviderErrorCode.BUDGET_EXCEEDED,
                provider_id="orchestrator",
            )

    def prepare(
        self,
        publication_id: str,
        section_id: str,
        *,
        detail: EditorialDetail = EditorialDetail.BALANCED,
    ) -> tuple[NarrationManuscript, str]:
        job_id = self.store.create_job(publication_id, section_id, "editorial")
        try:
            self.store.update_job(
                job_id, status="running", progress=0.1, message="Reading source IR"
            )
            publication = self.load_publication(publication_id)
            manuscript = assemble_manuscript(
                publication, section_id, self.providers.editorial, detail=detail
            )
            estimates = []
            for replacement in manuscript.replacements:
                if replacement.provenance == "provider":
                    estimates.append(0.0)
            estimate = sum(estimates)
            self._check_budget(estimate)
            with _file_lock(
                self.manuscript_path(publication.id, manuscript.section_id).with_suffix(".lock")
            ):
                saved = self._load_stored_manuscript(publication.id, manuscript.section_id)
                if saved is not None:
                    preserve_manuscript_edits(manuscript, saved)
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
            return self._checked_manuscript(manuscript), job_id
        except Exception as exc:
            self.store.fail_job(job_id, exc, "Manuscript preparation failed")
            self.store.add_activity(publication_id, "error", f"Editorial failed: {exc}")
            raise

    def update_entry(
        self, publication_id: str, section_id: str, entry_id: str, text: str
    ) -> NarrationManuscript:
        publication = self.load_publication(publication_id)
        section_id = publication.section(section_id).id
        with _file_lock(self.manuscript_path(publication.id, section_id).with_suffix(".lock")):
            manuscript = self._load_stored_manuscript(publication.id, section_id)
            if manuscript is None:
                raise KeyError("Manuscript has not been prepared")
            if projection := self.pdf_projection(publication.id, section_id):
                manuscript = projection.manuscript_with_tables(manuscript)
            entry = next((item for item in manuscript.entries if item.id == entry_id), None)
            if entry is None:
                raise KeyError(f"Unknown manuscript entry: {entry_id}")
            checked = self._checked_manuscript(manuscript)
            current = next((item for item in checked.entries if item.id == entry_id), None)
            if current is None:
                raise KeyError(f"Unknown manuscript entry: {entry_id}")
            text = text.strip()
            if text == current.text:
                return checked
            # A saved blank edit keeps the omission when the manuscript is prepared again.
            entry.text = text
            entry.edited = True
            if entry.replacement_id:
                replacement = next(
                    (item for item in manuscript.replacements if item.id == entry.replacement_id),
                    None,
                )
                if replacement:
                    replacement.text = entry.text
                    replacement.provenance = "user"
                    replacement.author = "local user"
            self.save_manuscript(manuscript)
        message = (
            f"Saved narration edit for {entry_id}"
            if text
            else f"Removed narration block {entry.source_block_id}"
        )
        self.store.add_activity(publication_id, "info", message)
        return self._checked_manuscript(manuscript)

    def plan_synthesis(self, publication_id: str, section_id: str) -> SectionSpeechPlan:
        section = self.load_publication(publication_id).section(section_id)
        manuscript = self.load_manuscript(publication_id, section.id)
        if manuscript is None:
            raise ValueError("Prepare and review the manuscript before planning synthesis")
        return self._speech_plan(manuscript)

    def _speech_plan(self, manuscript: NarrationManuscript) -> SectionSpeechPlan:
        return build_speech_plan(
            self.publication_directory(manuscript.publication_id),
            manuscript,
            self.providers.speech,
            self.config,
        )

    def synthesize(
        self,
        publication_id: str,
        section_id: str,
        *,
        live: bool = False,
        parent_job_id: str | None = None,
    ) -> tuple[Path, str]:
        self._require_speech_approval(live)
        publication = self.load_publication(publication_id)
        section = publication.section(section_id)
        section_dir = self.publication_directory(publication.id) / "sections" / section.id
        with section_render_lock(section_dir):
            return self._synthesize_section(publication, section, parent_job_id=parent_job_id)

    def _require_speech_approval(self, live: bool) -> None:
        capabilities = self.providers.speech.capabilities
        if not capabilities.local and (
            not live
            or not self.config.providers.allow_paid_providers
            or self.config.providers.max_external_cost_usd <= 0
        ):
            raise ProviderError(
                "Run a dry run, then explicitly approve live synthesis with a positive cost limit",
                code=ProviderErrorCode.BUDGET_EXCEEDED,
                provider_id=capabilities.provider_id,
            )

    def _synthesize_section(
        self,
        publication: Publication,
        section: Section,
        *,
        job_id: str | None = None,
        parent_job_id: str | None = None,
    ) -> tuple[Path, str]:
        capabilities = self.providers.speech.capabilities
        manuscript = self.load_manuscript(publication.id, section.id)
        if manuscript is None:
            if not capabilities.local:
                raise ValueError("Prepare and review the manuscript before live synthesis")
            manuscript, _ = self.prepare(publication.id, section.id)
        plan = self._speech_plan(manuscript)
        self._check_budget(plan.estimated_cost_usd)
        if not capabilities.local:
            estimates = estimate_missing_clips(plan.clips)
            if estimates:
                with self.speech_budget.reserve(
                    capabilities.provider_id,
                    estimates,
                    self.config.providers.max_external_cost_usd,
                ) as reservation:
                    return self._render_speech(
                        publication,
                        manuscript,
                        plan,
                        reservation,
                        job_id=job_id,
                        parent_job_id=parent_job_id,
                    )
        return self._render_speech(
            publication, manuscript, plan, job_id=job_id, parent_job_id=parent_job_id
        )

    def _render_speech(
        self,
        publication: Publication,
        manuscript: NarrationManuscript,
        plan: SectionSpeechPlan,
        reservation: SpeechReservation | None = None,
        *,
        job_id: str | None = None,
        parent_job_id: str | None = None,
    ) -> tuple[Path, str]:
        speech = self.providers.speech
        capabilities = speech.capabilities
        job_id = job_id or self.store.create_job(
            publication.id,
            manuscript.section_id,
            "speech",
            provider_id=capabilities.provider_id,
            voice_name=self.config.voice,
            parent_job_id=parent_job_id,
        )
        diagnostic_context: dict[str, str | int] = {"Phase": "Planning speech"}
        try:
            self.store.update_job(
                job_id,
                status="running",
                progress=0,
                message=f"Rendering {len(plan.clips)} speech chunks with {capabilities.provider_id}",
                estimated_cost_usd=plan.estimated_cost_usd,
            )
            clip_paths = []
            rendered_chunks: list[SpeechChunk] = []
            pending = deque(plan.clips)
            total_characters = sum(len(clip.request.text) for clip in pending)
            rendered_characters = 0
            estimated_cost = plan.estimated_cost_usd
            actual_cost = 0.0
            actual_cost_known = True
            while pending:
                clip = pending.popleft()
                index = len(rendered_chunks) + 1
                clip_count = index + len(pending)
                diagnostic_context = {
                    "Phase": "Checking cached clip" if clip.cached else "Synthesizing speech",
                    "Clip": f"{index} of {clip_count}",
                    "Clip ID": clip.request.request_id,
                    "Input size (UTF-8 bytes)": len(clip.request.text.encode("utf-8")),
                }
                self._check_job_paused(job_id)
                clip_path = clip.request.output_path
                if clip.cached:
                    if not valid_wav(clip_path):
                        raise ValueError(
                            "A cached clip changed during rendering. Run a new estimate."
                        )
                else:
                    try:
                        if reservation is not None:
                            self.store.update_job(job_id, actual_cost_known=0)
                            result = reservation.synthesize(speech, clip.request)
                        else:
                            result = speech.synthesize(clip.request)
                    except ProviderError as exc:
                        if exc.code != ProviderErrorCode.INPUT_TOO_LONG:
                            raise
                        replacements = split_speech_clip(clip, speech)
                        if not replacements:
                            raise
                        clip.split_marker.parent.mkdir(parents=True, exist_ok=True)
                        clip.split_marker.touch()
                        estimates = estimate_missing_clips(replacements)
                        if reservation is not None:
                            reservation.reserve_additional(capabilities.provider_id, estimates)
                            actual_cost_known = False
                        estimated_cost += sum(estimates.values())
                        pending.extendleft(reversed(replacements))
                        self.store.update_job(
                            job_id,
                            message="Splitting a rejected speech clip into shorter requests",
                            estimated_cost_usd=estimated_cost,
                        )
                        continue
                    if result.audio_path != clip_path or not valid_wav(clip_path):
                        raise ValueError("The speech provider did not produce a valid WAV clip")
                    cost = result.usage.cost_usd
                    if cost is None:
                        actual_cost_known = False
                    else:
                        actual_cost += cost
                clip_paths.append(clip_path)
                rendered_chunks.append(clip.chunk.model_copy(update={"ordinal": index - 1}))
                rendered_characters += len(clip.request.text)
                self.store.update_job(
                    job_id,
                    progress=rendered_characters / total_characters * 0.85,
                    message=f"{'Reused' if clip.cached else 'Rendered'} chunk {index} of {clip_count}",
                    actual_cost_usd=actual_cost,
                    actual_cost_known=int(actual_cost_known),
                )
            self._check_job_paused(job_id)
            diagnostic_context = {"Phase": "Packaging chapter audio"}
            output_path = plan.export_dir / "audiobook.mp3"
            _write_atomic(
                plan.manifest_path,
                json.dumps([chunk.model_dump(mode="json") for chunk in rendered_chunks], indent=2),
            )
            assemble_mp3(
                clip_paths,
                output_path,
                title=f"{publication.metadata.title} — {manuscript.title}",
                author=", ".join(publication.metadata.authors),
            )
            build_reference_guide(publication, manuscript, plan.export_dir / "reference-guide.html")
            snapshot = RenderedSection(
                publication_sha256=publication.source_sha256,
                manuscript=manuscript,
                chunks=tuple(rendered_chunks),
            )
            _write_atomic(
                plan.manifest_path.parent / "renders" / f"{job_id}.json",
                snapshot.model_dump_json(indent=2),
            )
            self.store.update_job(
                job_id,
                status="completed",
                progress=1,
                message="MP3 and visual reference ready",
                actual_cost_usd=actual_cost,
                output_path=str(output_path),
                paused=0,
            )
            self.store.add_activity(
                publication.id, "success", f"Exported audio for {manuscript.title}"
            )
            return output_path, job_id
        except JobPaused:
            raise
        except Exception as exc:
            self.store.fail_job(job_id, exc, "Speech failed", **diagnostic_context)
            self.store.add_activity(publication.id, "error", f"Speech failed: {exc}")
            raise

    def _check_job_paused(self, job_id: str) -> None:
        if self.store.get_job(job_id)["paused"]:
            self.store.update_job(job_id, status="paused", message="Paused between chunks")
            raise JobPaused(job_id)

    def queue_local_speech(self, publication_id: str, section_id: str) -> str:
        return self.queue_speech(publication_id, section_id)

    def queue_speech(self, publication_id: str, section_id: str, *, live: bool = False) -> str:
        self._require_speech_approval(live)
        capabilities = self.providers.speech.capabilities
        publication = self.load_publication(publication_id)
        section = publication.section(section_id)
        return self.store.create_job(
            publication.id,
            section.id,
            "speech",
            provider_id=capabilities.provider_id,
            voice_name=self.config.voice,
        )

    def run_queued_speech(self, job_id: str, *, live: bool = False) -> None:
        try:
            job = self._speech_job(job_id, live=live)
            publication = self.load_publication(job["publication_id"])
            section = publication.section(job["section_id"])
            section_dir = self.publication_directory(publication.id) / "sections" / section.id
            with section_render_lock(section_dir, wait=True):
                started = self.store.update_job(
                    job_id,
                    if_status=("queued",),
                    status="running",
                    message="Planning speech chunks",
                    progress=0,
                )
                if started:
                    self._synthesize_section(publication, section, job_id=job_id)
        except JobPaused:
            return
        except Exception as exc:
            self.store.fail_job(
                job_id,
                exc,
                "Speech failed",
                if_status=("queued", "running"),
                Phase="Planning speech",
            )

    def recover_interrupted_speech(self, provider_id: str | None = None) -> None:
        capabilities = self.providers.speech.capabilities
        if provider_id is None and not capabilities.local:
            return
        for job in self.store.list_unfinished_speech_jobs(provider_id or capabilities.provider_id):
            section_dir = (
                self.publication_directory(job["publication_id"]) / "sections" / job["section_id"]
            )
            try:
                with section_render_lock(section_dir):
                    self.store.update_job(
                        job["id"],
                        if_status=(job["status"],),
                        status="failed",
                        paused=0,
                        message="Speech interrupted",
                        error=(
                            "Choose the same voice again to continue from retained speech clips."
                            if provider_id
                            else "Retry to continue from the retained speech clips."
                        ),
                    )
            except SectionBusy:
                continue

    def _speech_job(self, job_id: str, *, live: bool = False) -> dict:
        self._require_speech_approval(live)
        job = self.store.get_job(job_id)
        capabilities = self.providers.speech.capabilities
        if (
            job["stage"] != "speech"
            or job["provider_id"] not in (None, capabilities.provider_id)
            or job["voice_name"] not in (None, self.config.voice)
        ):
            raise ValueError("Use the original speech provider and voice to continue this job")
        return job

    def pause_speech_job(self, job_id: str) -> dict:
        job = self._speech_job(job_id)
        queued = self.store.update_job(
            job_id, if_status=("queued",), paused=1, status="paused", message="Paused by user"
        )
        if not queued:
            self.store.update_job(
                job_id, if_status=("running",), paused=1, message="Pausing after the current clip"
            )
        return job

    def resume_speech_job(self, job_id: str) -> dict:
        job = self._speech_job(job_id)
        resumed = self.store.update_job(
            job_id,
            if_status=("paused",),
            paused=0,
            status="queued",
            message="Queued to resume",
        )
        if not resumed:
            raise ValueError("Only paused speech jobs can be resumed")
        return job

    def queue_speech_retry(self, job_id: str) -> str:
        job = self._speech_job(job_id)
        if job["status"] != "failed":
            raise ValueError("Only failed speech jobs can be retried")
        return self.queue_local_speech(job["publication_id"], job["section_id"])

    def retry_job(self, job_id: str) -> str:
        job = self.store.get_job(job_id)
        if job["stage"] == "editorial":
            _, new_id = self.prepare(job["publication_id"], job["section_id"])
        else:
            capabilities = self.providers.speech.capabilities
            if not capabilities.local or job["provider_id"] not in (None, capabilities.provider_id):
                raise ValueError(
                    "Retry from the CLI with the original provider and a new cost estimate"
                )
            _, new_id = self.synthesize(job["publication_id"], job["section_id"])
        return new_id

    def state(self) -> dict:
        activity = self.store.list_activity()
        for item in activity:
            for prefix in ("Prepared ", "Exported audio for "):
                if item["message"].startswith(prefix):
                    item["message"] = prefix + clean_source_title(item["message"][len(prefix) :])
                    break
        return {
            "publications": self.list_publications(),
            "jobs": self.store.list_jobs(include_related=True),
            "activity": activity,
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
