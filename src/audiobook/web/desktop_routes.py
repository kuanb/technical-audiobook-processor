from __future__ import annotations

import math
import re
import shutil
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlencode

from fastapi import APIRouter, BackgroundTasks, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from audiobook.orchestration.intake import READING_FORMATS, create_project
from audiobook.orchestration.library import (
    book_exports,
    cloud_speech,
    narrated_sections,
    render_book,
)
from audiobook.orchestration.service import ApplicationService
from audiobook.orchestration.spending import MICROS_PER_USD, SpeechBudget
from audiobook.providers.openai_draft import OpenAIDraftProvider
from audiobook.web.desktop_settings import DesktopPreferences, DesktopSettings

MEDIA_TYPES = {
    "audiobook.m4b": "audio/mp4",
    "reference-guide.html": "text/html",
    "chapters.json": "application/json",
}
BOOK_ID = re.compile(r"(?:partial-)?book-[0-9a-f]{12}")


def desktop_routes(
    service: ApplicationService, settings: DesktopSettings, templates: Jinja2Templates
) -> APIRouter:
    router = APIRouter(prefix="/desktop", include_in_schema=False)

    def page(request: Request, view: str, **context):
        return templates.TemplateResponse(request, "desktop.html", {"view": view, **context})

    def redirect(path: str, **params: str):
        return RedirectResponse(path + (f"?{urlencode(params)}" if params else ""), status_code=303)

    def publication_for(identifier: str):
        try:
            return service.load_publication(identifier)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Book not found") from exc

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
        workspace_budget_usd: float = Form(0),
        google_key: str = Form(""),
        openai_key: str = Form(""),
        clear_google: bool = Form(False),
        clear_openai: bool = Form(False),
    ):
        try:
            preferences = DesktopPreferences(workspace_budget_usd=workspace_budget_usd)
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

    @router.get("/books/{publication_id}")
    def book(request: Request, publication_id: str, error: str = "", queued: bool = False):
        publication = publication_for(publication_id)
        sections = narrated_sections(publication)
        prepared = [s for s in sections if service.load_manuscript(publication.id, s.id)]
        preference = settings.preferences()
        estimate = None
        if sections and len(prepared) == len(sections):
            cloud = cloud_speech(service, preference.workspace_budget_usd)
            with suppress(ValueError, RuntimeError):
                estimate = math.fsum(
                    cloud.plan_synthesis(publication.id, s.id).estimated_cost_usd for s in sections
                )
        return page(
            request,
            "book",
            publication=publication,
            sections=sections,
            ready=len(prepared),
            exports=book_exports(service.publication_directory(publication.id)),
            estimate=estimate,
            error=error,
            queued=queued,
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
        voice: str = Form("local"),
        run_limit: float = Form(0),
        approve: bool = Form(False),
    ):
        publication = publication_for(publication_id)
        path = f"/desktop/books/{publication.id}"
        sections = narrated_sections(publication)
        if not sections or any(
            service.load_manuscript(publication.id, s.id) is None for s in sections
        ):
            return redirect(path, error="Prepare the chapters before rendering.")
        live = voice == "cloud"
        selected = service
        try:
            if live:
                preference = settings.preferences()
                if (
                    not approve
                    or not math.isfinite(run_limit)
                    or not 0 < run_limit <= preference.workspace_budget_usd
                ):
                    raise ValueError("Approve a run limit within the workspace budget in Settings.")
                key = settings.get_key("google")
                if not key:
                    raise ValueError("Add a Google Cloud Text-to-Speech key in Settings.")
                selected = cloud_speech(
                    service, preference.workspace_budget_usd, key=key, run_limit=run_limit
                )
                estimate = math.fsum(
                    selected.plan_synthesis(publication.id, s.id).estimated_cost_usd
                    for s in sections
                )
                if estimate > run_limit:
                    raise ValueError(
                        f"The render estimate is USD {estimate:.5f}. Enter a covering limit."
                    )
            job = service.store.create_job(publication.id, None, "book")
            background_tasks.add_task(render_book, selected, publication.id, job, live=live)
        except (ValueError, RuntimeError) as exc:
            return redirect(path, error=str(exc))
        return redirect(path, queued="true")

    @router.get("/books/{publication_id}/{book_id}/{filename}")
    def book_file(publication_id: str, book_id: str, filename: str, download: bool = False):
        publication = publication_for(publication_id)
        root = service.publication_directory(publication.id) / "exports" / "books"
        if not BOOK_ID.fullmatch(book_id) or filename not in MEDIA_TYPES:
            raise HTTPException(status_code=404, detail="Export not found")
        path = (root / book_id / filename).resolve()
        if not path.is_relative_to(root.resolve()) or not path.is_file():
            raise HTTPException(status_code=404, detail="Export not found")
        return FileResponse(
            path, media_type=MEDIA_TYPES[filename], filename=filename if download else None
        )

    return router
