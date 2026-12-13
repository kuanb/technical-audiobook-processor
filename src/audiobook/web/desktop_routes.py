from __future__ import annotations

import json
import math
import re
import shutil
from contextlib import suppress
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from urllib.parse import urlencode

from fastapi import APIRouter, BackgroundTasks, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from audiobook.domain.models import Publication, Section
from audiobook.orchestration.book import book_audio_path
from audiobook.orchestration.intake import READING_FORMATS, create_project
from audiobook.orchestration.library import (
    book_exports,
    cloud_speech,
    narrated_sections,
    render_book,
)
from audiobook.orchestration.service import ApplicationService
from audiobook.orchestration.spending import MICROS_PER_USD, SpeechBudget
from audiobook.packaging.m4b import audiobook_filename
from audiobook.providers.google_tts import DEFAULT_VOICE
from audiobook.providers.openai_draft import OpenAIDraftProvider
from audiobook.web.desktop_settings import DesktopPreferences, DesktopSettings

MEDIA_TYPES = {
    "reference-guide.html": "text/html",
    "chapters.json": "application/json",
}
BOOK_ID = re.compile(r"(?:partial-)?book-[0-9a-f]{12}")
RenderVoice = Literal["cloud", "local"]


def desktop_routes(
    service: ApplicationService, settings: DesktopSettings, templates: Jinja2Templates
) -> APIRouter:
    router = APIRouter(prefix="/desktop", include_in_schema=False)

    def page(request: Request, view: str, **context):
        return templates.TemplateResponse(request, "desktop.html", {"view": view, **context})

    def redirect(path: str, **params: str):
        return RedirectResponse(path + (f"?{urlencode(params)}" if params else ""), status_code=303)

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

    def remaining_budget(cap: float) -> float:
        configured_cap = service.config.workspace_budget_usd
        if configured_cap is not None:
            cap = min(cap, configured_cap)
        spent = service.speech_budget.summary()["total_micros"]
        cap_micros = int(Decimal(str(cap)) * MICROS_PER_USD)
        return max(0, cap_micros - spent) / MICROS_PER_USD

    def estimate_for(
        selected: ApplicationService, publication: Publication, sections: tuple[Section, ...]
    ) -> float:
        return math.fsum(
            selected.plan_synthesis(publication.id, section.id).estimated_cost_usd
            for section in sections
        )

    def render_options(
        publication: Publication,
        sections: tuple[Section, ...],
        voice: RenderVoice | None,
        run_limit: float | None,
    ) -> dict:
        cap = settings.preferences().workspace_budget_usd
        google_configured = False
        with suppress(ValueError):
            google_configured = settings.has_key("google")
        estimate = None
        if sections:
            with suppress(ValueError, RuntimeError):
                estimate = estimate_for(cloud_speech(service, cap), publication, sections)
        remaining = remaining_budget(cap)
        return {
            "voice": voice or ("cloud" if google_configured else "local"),
            "google_voice": DEFAULT_VOICE,
            "local_voice": service.config.voice,
            "google_configured": google_configured,
            "estimate": estimate,
            "remaining_budget": remaining,
            "run_limit": remaining if run_limit is None else run_limit,
        }

    def approved_cloud(
        publication: Publication,
        sections: tuple[Section, ...],
        run_limit: float,
        approve: bool,
    ) -> ApplicationService:
        cap = settings.preferences().workspace_budget_usd
        if not approve:
            raise ValueError("Check the approval box to render with Google Cloud.")
        if not math.isfinite(run_limit) or not 0 < run_limit <= remaining_budget(cap):
            raise ValueError("Enter a positive run limit within the remaining workspace budget.")
        key = settings.get_key("google")
        if not key:
            raise ValueError("Add a Google Cloud Text-to-Speech key in Settings.")
        selected = cloud_speech(service, cap, key=key, run_limit=run_limit)
        estimate = estimate_for(selected, publication, sections)
        if estimate > run_limit:
            raise ValueError(f"The render estimate is USD {estimate:.6f}. Enter a covering limit.")
        return selected

    def render_error(
        path: str, error: str | Exception, voice: RenderVoice, run_limit: float
    ) -> RedirectResponse:
        return redirect(
            path,
            error=str(error),
            voice=voice,
            run_limit=str(run_limit) if math.isfinite(run_limit) else "0",
        )

    @router.get("/settings")
    def show_settings(request: Request, error: str = "", saved: bool = False):
        keys = {"google": False, "openai": False}
        try:
            keys = {name: settings.has_key(name) for name in keys}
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
            for name, value, clear in (
                ("google", google_key, clear_google),
                ("openai", openai_key, clear_openai),
            ):
                if clear:
                    settings.clear_key(name)
                elif value.strip():
                    settings.save_key(name, value)
            settings.save_preferences(preferences)
        except ValueError as exc:
            return redirect("/desktop/settings", error=str(exc))
        return redirect("/desktop/settings", saved="true")

    @router.get("/new")
    def new_book(request: Request, error: str = ""):
        return page(request, "new", error=error)

    @router.post("/new")
    def add_book(
        request: Request,
        sources: list[UploadFile] = File(...),
        kind: str = Form("collection"),
        title: str = Form(""),
        author: str = Form(""),
        brief: str = Form(""),
        cloud_draft: bool = Form(False),
        max_draft_cost: float = Form(0),
    ):
        try:
            if len(brief) > 10_000 or len(title) > 250 or len(author) > 250:
                raise ValueError("Shorten the title, author, or listening brief.")
            provider = None
            budget = None
            if cloud_draft:
                preferences = settings.preferences()
                if (
                    not math.isfinite(max_draft_cost)
                    or not 0 < max_draft_cost <= preferences.workspace_budget_usd
                ):
                    raise ValueError(
                        "Set a positive draft limit within your workspace budget in Settings."
                    )
                key = settings.get_key("openai")
                if not key:
                    raise ValueError("Add your OpenAI key in Settings first.")
                provider = OpenAIDraftProvider(key)
                cap = preferences.workspace_budget_usd
                if service.config.workspace_budget_usd is not None:
                    cap = min(cap, service.config.workspace_budget_usd)
                budget = SpeechBudget(service.store, cap)
            imports = service.config.workspace / "imports"
            imports.mkdir(exist_ok=True)
            with TemporaryDirectory(dir=imports) as incoming:
                paths = []
                for index, upload in enumerate(sources):
                    if not upload.filename:
                        continue
                    filename = Path(upload.filename).name
                    if Path(filename).suffix.lower() not in READING_FORMATS:
                        raise ValueError(
                            "Use an EPUB, JATS XML, text PDF, Markdown, or plain text source."
                        )
                    if upload.size is not None and upload.size > 150 * 1024 * 1024:
                        raise ValueError(f"{filename} exceeds the 150 MiB import limit.")
                    directory = Path(incoming) / str(index)
                    directory.mkdir()
                    path = directory / filename
                    with path.open("wb") as output:
                        shutil.copyfileobj(upload.file, output)
                    paths.append(path)
                if kind != "collection":
                    paths.sort(key=lambda path: path.suffix.lower() == ".pdf")
                publication = create_project(
                    service,
                    title=title,
                    brief=brief,
                    author=author,
                    kind=kind,
                    sources=tuple(paths),
                    draft_provider=provider,
                    budget=budget,
                    max_draft_cost=max_draft_cost,
                )
        except Exception as exc:
            return page(
                request,
                "new",
                error=str(exc),
                title=title,
                author=author,
                kind=kind,
                brief=brief,
                cloud_draft=cloud_draft,
                max_draft_cost=max_draft_cost,
            )
        return redirect("/", publication_id=publication.id)

    @router.get("/sections/{publication_id}/{section_id}/render")
    def section_audio(
        request: Request,
        publication_id: str,
        section_id: str,
        error: str = "",
        voice: RenderVoice | None = None,
        run_limit: float | None = None,
    ):
        publication = publication_for(publication_id)
        section = section_for(publication, section_id)
        prepared = service.load_manuscript(publication.id, section.id) is not None
        return page(
            request,
            "section",
            publication=publication,
            section=section,
            prepared=prepared,
            error=error,
            **render_options(publication, (section,) if prepared else (), voice, run_limit),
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
        path = f"/desktop/sections/{publication.id}/{section.id}/render"
        live = voice == "cloud"
        try:
            selected = (
                approved_cloud(publication, (section,), run_limit, approve) if live else service
            )
            job = selected.queue_speech(publication.id, section.id, live=live)
            background_tasks.add_task(selected.run_queued_speech, job, live=live)
        except (ValueError, RuntimeError) as exc:
            return render_error(path, exc, voice, run_limit)
        return redirect("/", publication_id=publication.id, section_id=section.id)

    @router.get("/books/{publication_id}")
    def book(
        request: Request,
        publication_id: str,
        error: str = "",
        queued: bool = False,
        voice: RenderVoice | None = None,
        run_limit: float | None = None,
    ):
        publication = publication_for(publication_id)
        sections = narrated_sections(publication)
        prepared = [s for s in sections if service.load_manuscript(publication.id, s.id)]
        return page(
            request,
            "book",
            publication=publication,
            sections=sections,
            ready=len(prepared),
            exports=book_exports(service.publication_directory(publication.id), service.store),
            error=error,
            queued=queued,
            **render_options(
                publication, sections if len(prepared) == len(sections) else (), voice, run_limit
            ),
        )

    @router.post("/books/{publication_id}/prepare")
    def prepare_book(publication_id: str):
        publication = publication_for(publication_id)
        for section in narrated_sections(publication):
            if service.load_manuscript(publication.id, section.id) is None:
                service.prepare(publication.id, section.id)
        return redirect(f"/desktop/books/{publication.id}")

    @router.post("/books/{publication_id}/render")
    def queue_book(
        publication_id: str,
        background_tasks: BackgroundTasks,
        voice: RenderVoice = Form(...),
        run_limit: float = Form(0),
        approve: bool = Form(False),
    ):
        publication = publication_for(publication_id)
        path = f"/desktop/books/{publication.id}"
        sections = narrated_sections(publication)
        if not sections or any(
            service.load_manuscript(publication.id, s.id) is None for s in sections
        ):
            return render_error(path, "Prepare the chapters before rendering.", voice, run_limit)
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
            return render_error(path, exc, voice, run_limit)
        return redirect(path, queued="true")

    @router.get("/books/{publication_id}/{book_id}/{filename}")
    def book_file(publication_id: str, book_id: str, filename: str, download: bool = False):
        publication = publication_for(publication_id)
        root = (service.publication_directory(publication.id) / "exports" / "books").resolve()
        directory = (root / book_id).resolve()
        audio = filename.endswith(".m4b")
        if (
            not BOOK_ID.fullmatch(book_id)
            or directory.parent != root
            or (not audio and filename not in MEDIA_TYPES)
        ):
            raise HTTPException(status_code=404, detail="Export not found")
        if audio:
            manifest_path = (directory / "chapters.json").resolve()
            try:
                if manifest_path.parent != directory:
                    raise ValueError("Invalid manifest path")
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                path = book_audio_path(directory, manifest)
                if filename not in {"audiobook.m4b", path.name}:
                    raise ValueError("Invalid audiobook name")
                download_name = audiobook_filename(
                    manifest.get("title", publication.metadata.title)
                )
            except (AttributeError, OSError, TypeError, ValueError) as exc:
                raise HTTPException(status_code=404, detail="Export not found") from exc
            return FileResponse(
                path, media_type="audio/mp4", filename=download_name if download else None
            )
        path = (directory / filename).resolve()
        if path.parent != directory or not path.is_file():
            raise HTTPException(status_code=404, detail="Export not found")
        return FileResponse(
            path, media_type=MEDIA_TYPES[filename], filename=filename if download else None
        )

    return router
