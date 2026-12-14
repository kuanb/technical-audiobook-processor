from __future__ import annotations

import json
import math
import re
import shutil
from contextlib import suppress
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from typing import Literal
from urllib.parse import urlencode
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from audiobook import __version__
from audiobook.domain.chapters import reorderable_chapters
from audiobook.domain.models import Publication, Section
from audiobook.domain.titles import clean_source_title
from audiobook.orchestration.audio_status import audio_status
from audiobook.orchestration.book import book_audio_path
from audiobook.orchestration.collections import (
    READING_WORDS_PER_MINUTE,
    add_sources,
    collection_chapters,
    collection_project,
    set_source_included,
)
from audiobook.orchestration.intake import (
    READING_FORMATS,
    Edition,
    create_project,
    recover_original,
)
from audiobook.orchestration.library import (
    book_exports,
    cloud_speech,
    narrated_sections,
    render_book,
)
from audiobook.orchestration.service import ApplicationService, _file_lock
from audiobook.orchestration.spending import MICROS_PER_USD, SpeechBudget
from audiobook.packaging.formats import (
    FORMATS,
    AudioFormat,
    convert_audiobook,
    delivery_path,
    delivery_ready,
)
from audiobook.packaging.m4b import audiobook_filename
from audiobook.providers.google_tts import DEFAULT_VOICE
from audiobook.providers.openai_draft import OpenAIDraftProvider
from audiobook.web.desktop_settings import DesktopPreferences, DesktopSettings, KeyName

MEDIA_TYPES = {
    "reference-guide.html": "text/html",
    "chapters.json": "application/json",
}
BOOK_ID = re.compile(r"(?:partial-)?book-[0-9a-f]{12}")
RenderVoice = Literal["cloud", "local"]
WorkflowStep = Literal["review", "audio", "export"]
AudioScope = Literal["book", "chapter"]


def _remaining_budget(service: ApplicationService, cap: float) -> float:
    configured_cap = service.config.workspace_budget_usd
    if configured_cap is not None:
        cap = min(cap, configured_cap)
    spent = service.speech_budget.summary()["total_micros"]
    cap_micros = int(Decimal(str(cap)) * MICROS_PER_USD)
    return max(0, cap_micros - spent) / MICROS_PER_USD


def _estimate_for(
    selected: ApplicationService, publication: Publication, sections: tuple[Section, ...]
) -> float:
    return math.fsum(
        selected.plan_synthesis(publication.id, section.id).estimated_cost_usd
        for section in sections
    )


def book_workflow(
    service: ApplicationService,
    settings: DesktopSettings,
    publication: Publication,
    section: Section | None,
    jobs: list[dict],
    *,
    step: WorkflowStep,
    scope: AudioScope,
    voice: RenderVoice | None,
    run_limit: float | None,
) -> dict:
    sections = narrated_sections(publication)
    prepared_count = sum(
        service.manuscript_path(publication.id, item.id).is_file() for item in sections
    )
    book_ready = bool(sections) and prepared_count == len(sections)
    chapter = section if scope == "chapter" else None
    targets = (chapter,) if chapter else sections
    ready = (
        chapter in sections and service.manuscript_path(publication.id, chapter.id).is_file()
        if chapter
        else book_ready
    )
    chapters = reorderable_chapters(publication.sections)
    project = collection_project(service.config.workspace, publication.id)
    learning_order = project.get("learning_order") if project else None
    chapter_ids = tuple(section.id for section in chapters)
    workflow = {
        "chapter_count": len(sections),
        "can_reorder_chapters": len(chapters) > 1,
        "can_manage_sources": project is not None,
        "learning_module": learning_order is not None,
        "learning_sequence_changed": learning_order is not None
        and tuple(learning_order) != chapter_ids,
        "prepared_count": prepared_count,
        "book_ready": book_ready,
        "render_ready": ready,
    }
    if step == "review":
        if section:
            source = service.publication_pdf_source(publication.id, section.id)
            if source:
                projection = service.pdf_projection(publication.id, section.id)
                workflow["pdf_cleanup_count"] = len(projection.cleanup) if projection else 0
                workflow["pdf_article_pages"] = projection.article_pdf_pages if projection else None
                workflow["pdf_source_ready"] = source.is_file()
                workflow["review_issue_presenter"] = bool(
                    workflow["pdf_article_pages"]
                    and learning_order is not None
                    and section.id in learning_order
                    and not (project and project.get("learning_article_scoped"))
                )
        return workflow

    book_job = next(
        (job for job in jobs if job["publication_id"] == publication.id and job["stage"] == "book"),
        None,
    )
    chapter_job = next(
        (
            job
            for job in jobs
            if chapter
            and job["publication_id"] == publication.id
            and job["stage"] == "speech"
            and job["section_id"] == chapter.id
        ),
        None,
    )
    exports = book_exports(service.publication_directory(publication.id), service.store)
    latest = next((item for item in exports if not item["partial"]), None)
    comparison = audio_status(service, publication, latest if not chapter else None)
    if chapter:
        comparison["chapters"] = [
            item for item in comparison["chapters"] if item["id"] == chapter.id
        ]
    workflow.update(
        render_job=chapter_job if chapter else book_job,
        exports=exports,
        latest_book_export=latest,
        audio_comparison=comparison,
    )
    if step == "export":
        workflow["export_formats"] = FORMATS
        return workflow
    if not ready:
        return workflow

    cap = settings.preferences().workspace_budget_usd
    google_configured = False
    with suppress(ValueError):
        google_configured = settings.has_key("google")
    estimate = None
    with suppress(ValueError, RuntimeError):
        estimate = _estimate_for(cloud_speech(service, cap), publication, targets)
    remaining = _remaining_budget(service, cap)
    workflow.update(
        voice=voice or ("cloud" if google_configured else "local"),
        google_voice=DEFAULT_VOICE,
        local_voice=service.config.voice,
        google_configured=google_configured,
        estimate=estimate,
        remaining_budget=remaining,
        run_limit=remaining if run_limit is None else run_limit,
    )
    return workflow


def _save_source_uploads(incoming: Path, uploads: list[UploadFile]) -> list[Path]:
    paths = []
    for index, upload in enumerate(uploads):
        if not upload.filename:
            continue
        filename = Path(upload.filename).name
        if Path(filename).suffix.lower() not in READING_FORMATS:
            raise ValueError("Use an EPUB, JATS XML, PDF, Markdown, or plain text source.")
        if upload.size is not None and upload.size > 150 * 1024 * 1024:
            raise ValueError(f"{filename} exceeds the 150 MiB import limit.")
        directory = incoming / str(index)
        directory.mkdir()
        path = directory / filename
        with path.open("wb") as output:
            shutil.copyfileobj(upload.file, output)
        paths.append(path)
    return paths


def desktop_routes(
    service: ApplicationService, settings: DesktopSettings, templates: Jinja2Templates
) -> APIRouter:
    router = APIRouter(prefix="/desktop", include_in_schema=False)
    creations: dict[UUID, str] = {}
    creation_lock = Lock()

    def page(request: Request, view: str, **context):
        return templates.TemplateResponse(
            request,
            "desktop.html",
            {"view": view, "desktop_enabled": True, "state": service.state(), **context},
        )

    def redirect(path: str, **params: str | float | None):
        query = urlencode({name: value for name, value in params.items() if value is not None})
        return RedirectResponse(path + (f"?{query}" if query else ""), status_code=303)

    def publication_for(identifier: str) -> Publication:
        try:
            return service.load_publication(identifier)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Book not found") from exc

    def section_for(publication: Publication, identifier: str) -> Section:
        try:
            return publication.section(identifier)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Section not found") from exc

    def approved_cloud(
        publication: Publication,
        sections: tuple[Section, ...],
        run_limit: float,
        approve: bool,
    ) -> ApplicationService:
        cap = settings.preferences().workspace_budget_usd
        if not approve:
            raise ValueError("Check the approval box to render with Google Cloud.")
        if not math.isfinite(run_limit) or not 0 < run_limit <= _remaining_budget(service, cap):
            raise ValueError("Enter a positive run limit within the remaining workspace budget.")
        key = settings.get_key("google")
        if not key:
            raise ValueError("Add a Google Cloud Text-to-Speech key in Settings.")
        selected = cloud_speech(service, cap, key=key, run_limit=run_limit)
        estimate = _estimate_for(selected, publication, sections)
        if estimate > run_limit:
            raise ValueError(f"The render estimate is USD {estimate:.6f}. Enter a covering limit.")
        return selected

    def render_error(
        error: str | Exception, voice: RenderVoice, run_limit: float, **location: str
    ) -> RedirectResponse:
        return redirect(
            "/",
            **location,
            error=str(error),
            voice=voice,
            run_limit=str(run_limit) if math.isfinite(run_limit) else "0",
        )

    @router.get("/settings")
    def show_settings(request: Request, error: str = "", saved: bool = False):
        keys = {"google": False, "openai": False}
        try:
            keys = settings.configured_keys("google", "openai")
        except ValueError as exc:
            error = error or str(exc)
        return page(
            request,
            "settings",
            keys=keys,
            error=error,
            saved=saved,
            preferences=settings.preferences(),
            spent=service.speech_budget.summary()["total_micros"] / MICROS_PER_USD,
            workspace=service.config.workspace,
            app_version=__version__,
        )

    @router.post("/settings")
    def update_settings(
        workspace_budget_usd: float | None = Form(None),
        google_key: str = Form(""),
        openai_key: str = Form(""),
        clear_google: bool = Form(False),
        clear_openai: bool = Form(False),
    ):
        try:
            preferences = (
                settings.preferences()
                if workspace_budget_usd is None
                else DesktopPreferences(workspace_budget_usd=workspace_budget_usd)
            )
            changes: dict[KeyName, str | None] = {}
            fields: tuple[tuple[KeyName, str, bool], ...] = (
                ("google", google_key, clear_google),
                ("openai", openai_key, clear_openai),
            )
            for name, value, clear in fields:
                if clear:
                    changes[name] = None
                elif value.strip():
                    changes[name] = value
            settings.update_keys(changes)
            settings.save_preferences(preferences)
        except ValueError as exc:
            return redirect("/desktop/settings", error=str(exc))
        return redirect("/desktop/settings", saved="true")

    @router.get("/new")
    def new_book(request: Request, error: str = ""):
        return page(request, "new", error=error)

    @router.get("/new/progress/{creation_id}")
    def creation_progress(creation_id: UUID):
        with creation_lock:
            stage = creations.get(creation_id)
        return JSONResponse({"stage": stage}, headers={"Cache-Control": "no-store"})

    @router.get("/queue")
    def queue(request: Request, error: str = ""):
        return page(
            request, "queue", error=error, import_failures=service.store.recent_import_diagnostics()
        )

    @router.get("/diagnostics/{identifier}")
    def show_diagnostic(request: Request, identifier: str):
        recorded = service.store.diagnostic(identifier)
        fields = {"Report ID": identifier}
        if identifier.startswith("job-"):
            try:
                job = service.store.get_job(identifier)
            except KeyError:
                raise HTTPException(status_code=404, detail="Report not found") from None
            if job["status"] != "failed":
                raise HTTPException(status_code=404, detail="Report not found")
            fields.update(
                {
                    "Job stage": job["stage"],
                    "Failed at (UTC)": job["updated_at"],
                    "Progress": f"{job['progress']:.0%}",
                }
            )
            if job["provider_id"]:
                fields["Provider"] = job["provider_id"]
            if job["voice_name"]:
                fields["Voice"] = job["voice_name"]
        elif recorded is None:
            raise HTTPException(status_code=404, detail="Report not found")
        if recorded:
            fields["Operation"] = recorded["operation"]
            fields["Failed at (UTC)"] = recorded["created_at"]
            fields.update(recorded["details"])
        report = "\n".join(
            [
                "Audiobook Studio diagnostic report",
                "",
                *(f"{name}: {value}" for name, value in fields.items()),
            ]
        )
        return page(request, "diagnostic", report=report, recorded=recorded is not None)

    @router.get("/library/removed")
    def removed_books(request: Request, removed: bool = False):
        return page(
            request, "removed", books=service.store.list_removed_publications(), removed=removed
        )

    @router.get("/books/{publication_id}/sections/{section_id}/source-pdf")
    def source_pdf(publication_id: str, section_id: str):
        try:
            section = service.load_publication(publication_id).section(section_id)
        except KeyError as exc:
            raise HTTPException(404, "Chapter not found") from exc
        source = service.publication_pdf_source(publication_id, section.id)
        if source is None or not source.is_file():
            raise HTTPException(404, "The retained source PDF is unavailable")
        return FileResponse(
            source,
            media_type="application/pdf",
            filename=source.name,
            content_disposition_type="inline",
        )

    @router.get("/books/{publication_id}/sources")
    def manage_sources(request: Request, publication_id: str, error: str = "", saved: str = ""):
        publication = publication_for(publication_id)
        project = collection_project(service.config.workspace, publication.id)
        if project is None:
            raise HTTPException(404, "This book has no editable collection sources")
        return page(
            request,
            "sources",
            publication=publication,
            error=error,
            saved=saved,
            sources=collection_chapters(service, publication, with_statistics=True),
            reading_pace=READING_WORDS_PER_MINUTE,
            summary_edition=project.get("summary_id") == publication.id,
        )

    @router.post("/books/{publication_id}/sources")
    def add_readings(
        publication_id: str, sources: list[UploadFile] = File(...), max_draft_cost: float = Form(0)
    ):
        publication = publication_for(publication_id)
        url = f"/desktop/books/{publication.id}/sources"
        project = collection_project(service.config.workspace, publication.id)
        if project is None:
            raise HTTPException(404, "This book has no editable collection sources")
        try:
            provider, budget = None, None
            if project.get("summary_id") == publication.id:
                cap = settings.preferences().workspace_budget_usd
                if service.config.workspace_budget_usd is not None:
                    cap = min(cap, service.config.workspace_budget_usd)
                if not math.isfinite(max_draft_cost) or not 0 < max_draft_cost <= cap:
                    raise ValueError("Enter a positive draft limit within the workspace budget.")
                key = settings.get_key("openai")
                if not key:
                    raise ValueError("Add your OpenAI key in Settings first.")
                provider, budget = OpenAIDraftProvider(key), SpeechBudget(service.store, cap)
            imports = service.config.workspace / "imports"
            imports.mkdir(exist_ok=True)
            with TemporaryDirectory(dir=imports) as incoming:
                paths = _save_source_uploads(Path(incoming), sources)
                add_sources(
                    service,
                    publication.id,
                    tuple(paths),
                    provider=provider,
                    budget=budget,
                    limit=max_draft_cost,
                )
        except (OSError, ValueError, RuntimeError) as exc:
            service.store.record_diagnostic("Add collection sources", exc)
            return redirect(url, error=str(exc))
        return redirect(url, saved="Sources added.")

    @router.post("/books/{publication_id}/sources/{section_id}")
    def change_source(publication_id: str, section_id: str, include: bool = Form(...)):
        publication = publication_for(publication_id)
        url = f"/desktop/books/{publication.id}/sources"
        try:
            set_source_included(service, publication.id, section_id, include=include)
        except (ValueError, RuntimeError) as exc:
            return redirect(url, error=str(exc))
        return redirect(url, saved="Source restored." if include else "Source removed.")

    @router.get("/books/{publication_id}/chapter-order")
    def chapter_order(request: Request, publication_id: str, saved: bool = False, error: str = ""):
        publication = publication_for(publication_id)
        chapters = reorderable_chapters(publication.sections)
        return page(
            request,
            "chapter_order",
            publication=publication,
            chapters=chapters,
            saved=saved,
            error=error,
        )

    @router.post("/books/{publication_id}/chapter-order/{chapter_id}")
    def move_chapter(
        publication_id: str,
        chapter_id: str,
        neighbor_id: str = Form(...),
        direction: Literal["up", "down"] = Form(...),
    ):
        publication = publication_for(publication_id)
        path = f"/desktop/books/{publication.id}/chapter-order"
        try:
            service.move_chapter(
                publication.id, chapter_id, neighbor_id, -1 if direction == "up" else 1
            )
        except ValueError as exc:
            return redirect(path, error=str(exc))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Book not found") from exc
        return redirect(path, saved="true")

    @router.post("/books/{publication_id}/sections/{section_id}/title")
    def rename_chapter(publication_id: str, section_id: str, title: str = Form(...)):
        publication = publication_for(publication_id)
        section = section_for(publication, section_id)
        try:
            service.rename_chapter(publication.id, section.id, title)
        except ValueError as exc:
            return redirect(
                "/", publication_id=publication.id, section_id=section.id, error=str(exc)
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Book not found") from exc
        return redirect("/", publication_id=publication.id, section_id=section.id)

    @router.get("/books/{publication_id}/remove")
    def confirm_remove(request: Request, publication_id: str):
        return page(request, "remove", book=publication_for(publication_id))

    @router.post("/books/{publication_id}/remove")
    def remove_book(request: Request, publication_id: str):
        publication = publication_for(publication_id)
        try:
            service.store.remove_publication(publication.id)
        except ValueError as exc:
            return page(request, "remove", book=publication, error=str(exc))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Book not found") from exc
        return redirect("/desktop/library/removed", removed="true")

    @router.post("/books/{publication_id}/restore")
    def restore_book(publication_id: str):
        try:
            service.store.restore_publication(publication_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Book not found") from exc
        return redirect("/", publication_id=publication_id)

    @router.post("/books/{publication_id}/original")
    def original_edition(publication_id: str):
        publication = publication_for(publication_id)
        try:
            original = recover_original(service, publication.id)
        except (OSError, ValueError, RuntimeError) as exc:
            return redirect("/", publication_id=publication.id, error=str(exc))
        return redirect("/", publication_id=original.id)

    @router.post("/new")
    def add_book(
        request: Request,
        sources: list[UploadFile] = File(...),
        creation_id: UUID | None = None,
        kind: str = Form("collection"),
        title: str = Form(""),
        author: str = Form(""),
        brief: str = Form(""),
        edition: Edition | None = Form(None),
        cloud_draft: bool = Form(False),
        learning_order: Literal["suggested", "uploaded"] = Form("suggested"),
        max_draft_cost: float = Form(0),
    ):
        edition = edition or ("summary" if cloud_draft else "original")

        def progress(stage: str) -> None:
            if creation_id is not None:
                with creation_lock:
                    creations[creation_id] = stage

        if creation_id is not None:
            with creation_lock:
                if creation_id in creations:
                    return JSONResponse(
                        {"error": "This book is already being created."}, status_code=409
                    )
                creations[creation_id] = "Checking book settings…"
        try:
            if len(brief) > 10_000 or len(title) > 250 or len(author) > 250:
                raise ValueError("Shorten the title, author, or listening brief.")
            if edition == "learning" and kind != "collection":
                raise ValueError("Choose Collection of readings to create a learning module.")
            provider = None
            budget = None
            if edition != "original":
                preferences = settings.preferences()
                if (
                    not math.isfinite(max_draft_cost)
                    or not 0 < max_draft_cost <= preferences.workspace_budget_usd
                ):
                    raise ValueError(
                        "Set a positive draft limit within your workspace budget in Settings."
                    )
                progress("Checking access to the OpenAI key in Mac Keychain…")
                key = settings.get_key("openai")
                if not key:
                    raise ValueError("Add your OpenAI key in Settings first.")
                provider = OpenAIDraftProvider(key)
                cap = preferences.workspace_budget_usd
                if service.config.workspace_budget_usd is not None:
                    cap = min(cap, service.config.workspace_budget_usd)
                budget = SpeechBudget(service.store, cap)
            progress("Saving source files…")
            imports = service.config.workspace / "imports"
            imports.mkdir(exist_ok=True)
            with TemporaryDirectory(dir=imports) as incoming:
                paths = _save_source_uploads(Path(incoming), sources)
                if kind != "collection":
                    paths.sort(key=lambda path: path.suffix.lower() == ".pdf")
                publication = create_project(
                    service,
                    title=title,
                    brief=brief,
                    author=author,
                    kind=kind,
                    sources=tuple(paths),
                    edition=edition,
                    draft_provider=provider,
                    learning_provider=provider if edition == "learning" else None,
                    choose_learning_order=learning_order == "suggested",
                    budget=budget,
                    max_draft_cost=max_draft_cost,
                    progress=progress,
                )
        except Exception as exc:
            diagnostic_id = service.store.record_diagnostic("Create book", exc)
            if creation_id is not None:
                return JSONResponse(
                    {"error": str(exc), "diagnostic_url": f"/desktop/diagnostics/{diagnostic_id}"},
                    status_code=400,
                )
            return page(
                request,
                "new",
                error=str(exc),
                diagnostic_id=diagnostic_id,
                title=title,
                author=author,
                kind=kind,
                brief=brief,
                edition=edition,
                learning_order=learning_order,
                max_draft_cost=max_draft_cost,
            )
        finally:
            if creation_id is not None:
                with creation_lock:
                    creations.pop(creation_id, None)
        response = redirect("/", publication_id=publication.id)
        if creation_id is not None:
            return JSONResponse({"location": response.headers["location"]})
        return response

    @router.get("/sections/{publication_id}/{section_id}/render")
    def section_audio(
        publication_id: str,
        section_id: str,
        error: str = "",
        voice: RenderVoice | None = None,
        run_limit: float | None = None,
    ):
        publication = publication_for(publication_id)
        section = section_for(publication, section_id)
        return redirect(
            "/",
            publication_id=publication.id,
            section_id=section.id,
            step="audio",
            scope="chapter",
            error=error or None,
            voice=voice,
            run_limit=run_limit,
        )

    @router.post("/sections/{publication_id}/{section_id}/render")
    def queue_section(
        publication_id: str,
        section_id: str,
        background_tasks: BackgroundTasks,
        voice: RenderVoice = Form(...),
        run_limit: float = Form(0),
        approve: bool = Form(False),
    ):
        publication = publication_for(publication_id)
        section = section_for(publication, section_id)
        location = {
            "publication_id": publication.id,
            "section_id": section.id,
            "step": "audio",
            "scope": "chapter",
        }
        live = voice == "cloud"
        try:
            selected = (
                approved_cloud(publication, (section,), run_limit, approve) if live else service
            )
            job = selected.queue_speech(publication.id, section.id, live=live)
            background_tasks.add_task(selected.run_queued_speech, job, live=live)
        except (ValueError, RuntimeError) as exc:
            return render_error(exc, voice, run_limit, **location)
        return redirect("/", **location)

    @router.get("/books/{publication_id}")
    def book(
        publication_id: str,
        error: str = "",
        queued: bool = False,
        voice: RenderVoice | None = None,
        run_limit: float | None = None,
    ):
        publication = publication_for(publication_id)
        return redirect(
            "/",
            publication_id=publication.id,
            step="audio" if error or queued or voice else "export",
            error=error or None,
            voice=voice,
            run_limit=run_limit,
        )

    @router.post("/books/{publication_id}/prepare")
    def prepare_book(publication_id: str, section_id: str = Form("")):
        publication = publication_for(publication_id)
        path = {"publication_id": publication.id, "section_id": section_id}
        try:
            for section in narrated_sections(publication):
                if service.load_manuscript(publication.id, section.id) is None:
                    service.prepare(publication.id, section.id)
        except (ValueError, RuntimeError) as exc:
            return redirect("/", **path, error=str(exc))
        return redirect("/", **path)

    @router.post("/books/{publication_id}/render")
    def queue_book(
        publication_id: str,
        background_tasks: BackgroundTasks,
        voice: RenderVoice = Form(...),
        run_limit: float = Form(0),
        approve: bool = Form(False),
        section_id: str = Form(""),
    ):
        publication = publication_for(publication_id)
        location = {"publication_id": publication.id, "section_id": section_id, "step": "audio"}
        sections = narrated_sections(publication)
        if not sections or any(
            service.load_manuscript(publication.id, s.id) is None for s in sections
        ):
            return render_error(
                "Prepare the chapters before rendering.", voice, run_limit, **location
            )
        live = voice == "cloud"
        try:
            selected = (
                approved_cloud(publication, sections, run_limit, approve) if live else service
            )
            job = service.store.create_job(
                publication.id,
                None,
                "book",
                provider_id=selected.providers.speech.capabilities.provider_id,
                voice_name=selected.config.voice,
            )
            background_tasks.add_task(render_book, selected, publication.id, job, live=live)
        except (ValueError, RuntimeError) as exc:
            return render_error(exc, voice, run_limit, **location)
        return redirect("/", **location)

    def book_directory(publication_id: str, book_id: str) -> tuple[Publication, Path]:
        publication = publication_for(publication_id)
        root = (service.publication_directory(publication.id) / "exports" / "books").resolve()
        directory = (root / book_id).resolve()
        if not BOOK_ID.fullmatch(book_id) or directory.parent != root or directory.name != book_id:
            raise HTTPException(status_code=404, detail="Export not found")
        return publication, directory

    def completed_book_audio(directory: Path, publication: Publication) -> tuple[Path, str]:
        manifest_path = (directory / "chapters.json").resolve()
        try:
            if manifest_path.parent != directory:
                raise ValueError("Invalid manifest path")
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            path = book_audio_path(directory, manifest)
            title = clean_source_title(manifest.get("title", "")) or publication.metadata.title
        except (AttributeError, OSError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=404, detail="Export not found") from exc
        return path, title

    @router.post("/books/{publication_id}/{book_id}/formats/{output_format}")
    def create_delivery_format(
        request: Request, publication_id: str, book_id: str, output_format: AudioFormat
    ):
        publication, directory = book_directory(publication_id, book_id)
        audio, _ = completed_book_audio(directory, publication)
        json_response = request.headers.get("accept") == "application/json"
        spec = FORMATS[output_format]
        try:
            path = delivery_path(audio, output_format)
            with _file_lock(path.with_suffix(f".{output_format}.lock")):
                if not delivery_ready(path):
                    convert_audiobook(audio, path, output_format)
        except (OSError, RuntimeError, ValueError) as exc:
            diagnostic = service.store.record_diagnostic(f"Convert audiobook to {spec.label}", exc)
            error = f"Could not convert the audiobook to {spec.label}."
            if json_response:
                return JSONResponse(
                    {"error": error, "diagnostic_url": f"/desktop/diagnostics/{diagnostic}"},
                    status_code=400,
                )
            return redirect(
                "/",
                publication_id=publication.id,
                step="export",
                error=error,
                diagnostic_id=diagnostic,
            )
        if json_response:
            return JSONResponse({"download_url": request.url.path})
        return redirect("/", publication_id=publication.id, step="export")

    @router.get("/books/{publication_id}/{book_id}/formats/{output_format}")
    def download_delivery_format(publication_id: str, book_id: str, output_format: AudioFormat):
        publication, directory = book_directory(publication_id, book_id)
        audio, title = completed_book_audio(directory, publication)
        try:
            path = delivery_path(audio, output_format)
            if not delivery_ready(path):
                raise ValueError("The converted file is unavailable")
        except (OSError, RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=404, detail="Export not found") from exc
        filename = Path(audiobook_filename(title)).with_suffix(f".{output_format}").name
        return FileResponse(path, media_type=FORMATS[output_format].media_type, filename=filename)

    @router.get("/books/{publication_id}/{book_id}/{filename}")
    def book_file(
        request: Request, publication_id: str, book_id: str, filename: str, download: bool = False
    ):
        publication, directory = book_directory(publication_id, book_id)
        audio = filename.endswith(".m4b")
        if not audio and filename not in MEDIA_TYPES:
            raise HTTPException(status_code=404, detail="Export not found")
        if audio:
            path, title = completed_book_audio(directory, publication)
            if filename not in {"audiobook.m4b", path.name}:
                raise HTTPException(status_code=404, detail="Export not found")
            return FileResponse(
                path,
                media_type="audio/mp4",
                filename=audiobook_filename(title) if download else None,
            )
        path = (directory / filename).resolve()
        if path.parent != directory or not path.is_file():
            raise HTTPException(status_code=404, detail="Export not found")
        if filename == "reference-guide.html" and not download:
            try:
                archive = path.read_text(encoding="utf-8")
            except (OSError, ValueError) as exc:
                raise HTTPException(status_code=404, detail="Chapter guide not found") from exc
            # Use the saved guide so older exports keep their original timings and visuals.
            _, body_tag, body = archive.partition("<body>")
            content, script_tag, _ = body.partition("<script>")
            query = urlencode({"publication_id": publication.id, "step": "export"})
            return templates.TemplateResponse(
                request,
                "chapter_guide.html",
                {
                    "desktop_enabled": True,
                    "state": service.state(),
                    "publication": publication,
                    "back_url": f"/?{query}#{book_id}",
                    "guide_content": content if body_tag and script_tag else None,
                },
            )
        return FileResponse(
            path, media_type=MEDIA_TYPES[filename], filename=filename if download else None
        )

    return router
