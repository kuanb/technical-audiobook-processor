from __future__ import annotations

import shutil
from contextlib import asynccontextmanager
from functools import partial
from hmac import compare_digest
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlencode

from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from audiobook.domain.models import FigureBlock, PseudocodeBlock, TableBlock
from audiobook.domain.titles import MAX_TITLE_LENGTH
from audiobook.ingestion.epub import read_epub_image
from audiobook.orchestration.intake import create_project, edition_details
from audiobook.orchestration.library import book_exports, recover_interrupted_books
from audiobook.orchestration.service import ApplicationService
from audiobook.web.desktop_routes import (
    AudioScope,
    RenderVoice,
    WorkflowStep,
    book_workflow,
    desktop_routes,
)
from audiobook.web.desktop_settings import DesktopSettings
from audiobook.web.processing import processing_groups


def _verified_render_path(export_dir: Path, output_path: str) -> Path | None:
    path = Path(output_path).resolve()
    if (
        path.is_relative_to(export_dir.resolve())
        and path.name == "audiobook.mp3"
        and path.is_file()
    ):
        return path
    return None


def _studio_redirect(**parameters: str) -> RedirectResponse:
    return RedirectResponse(f"/?{urlencode(parameters)}", status_code=303)


def create_app(
    service: ApplicationService,
    *,
    desktop_token: str | None = None,
    keychain: Path | None = None,
) -> FastAPI:
    package_dir = Path(__file__).parent
    templates = Jinja2Templates(directory=package_dir / "templates")
    templates.env.globals["processing_groups"] = partial(processing_groups, service)
    desktop_settings = (
        DesktopSettings(service.config.workspace, keychain) if desktop_token and keychain else None
    )
    desktop_enabled = desktop_settings is not None

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        service.recover_interrupted_speech()
        if desktop_enabled:
            service.recover_interrupted_speech("google")
            recover_interrupted_books(service)
        yield

    app = FastAPI(title="Technical Audiobook Processor", docs_url="/api/docs", lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=package_dir / "static"), name="static")
    if desktop_token and desktop_settings:
        app.include_router(desktop_routes(service, desktop_settings, templates))

        @app.middleware("http")
        async def desktop_session(request: Request, call_next):
            if request.url.hostname != "127.0.0.1":
                return Response(status_code=421)
            if request.url.path == "/desktop/session":
                token = request.query_params.get("token", "").encode()
                if request.method != "GET" or not compare_digest(token, desktop_token.encode()):
                    return Response(status_code=403)
                response = _studio_redirect()
                response.set_cookie(
                    "audiobook_desktop", desktop_token, httponly=True, samesite="strict"
                )
                response.headers["Referrer-Policy"] = "no-referrer"
                response.headers["Cache-Control"] = "no-store"
                return response
            cookie = request.cookies.get("audiobook_desktop", "").encode()
            origin = request.headers.get("origin")
            if not compare_digest(cookie, desktop_token.encode()) or (
                origin and origin != str(request.base_url).rstrip("/")
            ):
                return Response(status_code=403)
            return await call_next(request)

    def export_directory(publication_id: str, section_id: str, render: str | None) -> Path:
        try:
            publication = service.load_publication(publication_id)
            section = publication.section(section_id)
            base = service.publication_directory(publication.id) / "exports" / section.id
            if render is None:
                return base
            job = service.store.get_job(render)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Export not found") from exc
        if (
            job["publication_id"] == publication.id
            and job["section_id"] == section.id
            and job["stage"] == "speech"
            and job["status"] == "completed"
            and job["output_path"]
        ):
            path = _verified_render_path(base, job["output_path"])
            if path is not None:
                return path.parent
        raise HTTPException(status_code=404, detail="Export not found")

    @app.get("/")
    def index(
        request: Request,
        publication_id: str | None = None,
        section_id: str | None = None,
        error: str | None = None,
        import_file_name: str | None = None,
        diagnostic_id: str | None = None,
        step: WorkflowStep = "review",
        scope: AudioScope = "book",
        voice: RenderVoice | None = None,
        run_limit: float | None = None,
    ):
        state = service.state()
        publication = None
        section = None
        manuscript = None
        audio_ready = False
        guide_ready = False
        local_render = None
        alternate_renders = []
        publications = state["publications"]
        selected_id = publication_id
        if not selected_id and not desktop_enabled and not import_file_name and publications:
            selected_id = publications[0]["id"]
        if selected_id:
            try:
                publication = service.load_publication(selected_id)
                if publication.sections:
                    requested = section_id or (
                        "sec008"
                        if any(item.id == "sec008" for item in publication.sections)
                        else publication.sections[0].id
                    )
                    section = publication.section(requested)
                    if not desktop_enabled or step == "review":
                        manuscript = service.load_manuscript(publication.id, section.id)
                    if not desktop_enabled or (step == "audio" and scope == "chapter"):
                        export_dir = (
                            service.publication_directory(publication.id) / "exports" / section.id
                        )
                        audio_ready = (export_dir / "audiobook.mp3").is_file()
                        guide_ready = (export_dir / "reference-guide.html").is_file()
                        for job in service.store.list_completed_speech_jobs(
                            publication.id, section.id
                        ):
                            path = _verified_render_path(export_dir, job["output_path"])
                            if path is None:
                                continue
                            if path.parent == export_dir.resolve():
                                local_render = job
                            else:
                                alternate_renders.append(job)
            except KeyError:
                publication = None
        workflow = {}
        library_audio = {}
        if desktop_settings is not None and publication is not None:
            workflow = book_workflow(
                service,
                desktop_settings,
                publication,
                section,
                state["jobs"],
                step=step,
                scope=scope,
                voice=voice,
                run_limit=run_limit,
            )
            workflow.update(edition_details(service, publication.id))
        elif desktop_enabled:
            for item in publications:
                exports = book_exports(service.publication_directory(item["id"]), service.store)
                if exports:
                    library_audio[item["id"]] = exports[0]
        return templates.TemplateResponse(
            request,
            "index.html",
            {
                "state": state,
                "publication": publication,
                "section": section,
                "manuscript": manuscript,
                "replacements": (
                    {item.id: item for item in manuscript.replacements} if manuscript else {}
                ),
                "audio_ready": audio_ready,
                "guide_ready": guide_ready,
                "local_render": local_render,
                "alternate_renders": alternate_renders,
                "error": error,
                "import_file_name": import_file_name,
                "diagnostic_id": diagnostic_id,
                "desktop_enabled": desktop_enabled,
                "library_audio": library_audio,
                "max_title_length": MAX_TITLE_LENGTH,
                "step": step,
                "scope": scope,
                **workflow,
            },
        )

    @app.get("/api/state")
    def state() -> JSONResponse:
        return JSONResponse(service.state())

    @app.post("/import")
    def import_file(
        source: UploadFile = File(...),
        visual_reference: UploadFile | None = File(None),
        fetch_assets: bool = Form(False),
    ):
        filename = Path(source.filename or "upload.xml").name
        try:
            imports_dir = service.config.workspace / "imports"
            imports_dir.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(dir=imports_dir) as incoming:
                upload_dir = Path(incoming)
                source_path = upload_dir / filename
                with source_path.open("wb") as output:
                    shutil.copyfileobj(source.file, output)
                visual_path = None
                if visual_reference and visual_reference.filename:
                    reference_dir = upload_dir / "reference"
                    reference_dir.mkdir()
                    visual_path = reference_dir / Path(visual_reference.filename).name
                    with visual_path.open("wb") as output:
                        shutil.copyfileobj(visual_reference.file, output)
                if desktop_enabled and source_path.suffix.lower() == ".pdf":
                    publication = create_project(
                        service, title="", brief="", kind="paper", sources=(source_path,)
                    )
                else:
                    publication = service.import_publication(
                        source_path,
                        visual_reference=visual_path,
                        fetch_assets=fetch_assets,
                    )
        except Exception as exc:
            if desktop_enabled:
                diagnostic_id = service.store.record_diagnostic("Import publication", exc)
                return _studio_redirect(
                    error=str(exc), import_file_name=filename, diagnostic_id=diagnostic_id
                )
            return _studio_redirect(error=str(exc), import_file_name=filename)
        return RedirectResponse(f"/?publication_id={publication.id}", status_code=303)

    @app.post("/publications/{publication_id}/sections/{section_id}/prepare")
    def prepare(publication_id: str, section_id: str):
        try:
            service.prepare(publication_id, section_id)
        except Exception as exc:
            return RedirectResponse(
                f"/?publication_id={publication_id}&section_id={section_id}&error={str(exc)}",
                status_code=303,
            )
        return RedirectResponse(
            f"/?publication_id={publication_id}&section_id={section_id}", status_code=303
        )

    @app.post("/publications/{publication_id}/sections/{section_id}/synthesize")
    def synthesize(publication_id: str, section_id: str, background_tasks: BackgroundTasks):
        try:
            job_id = service.queue_local_speech(publication_id, section_id)
            background_tasks.add_task(service.run_queued_speech, job_id)
        except Exception as exc:
            return _studio_redirect(
                publication_id=publication_id, section_id=section_id, error=str(exc)
            )
        return _studio_redirect(publication_id=publication_id, section_id=section_id)

    @app.post("/publications/{publication_id}/sections/{section_id}/entries/{entry_id}")
    async def update_entry(publication_id: str, section_id: str, entry_id: str, request: Request):
        async with request.form() as form:
            action = form.get("action", "save")
            text = "" if action == "remove" else form.get("text")
        if action not in ("save", "remove") or not isinstance(text, str):
            return _studio_redirect(
                publication_id=publication_id,
                section_id=section_id,
                error="Narration text is missing.",
            )
        try:
            await run_in_threadpool(
                service.update_entry, publication_id, section_id, entry_id, text
            )
        except KeyError:
            return _studio_redirect(
                publication_id=publication_id,
                section_id=section_id,
                error="This narration block is no longer available.",
            )
        return _studio_redirect(publication_id=publication_id, section_id=section_id)

    def job_redirect(return_to: str, **parameters) -> RedirectResponse:
        if desktop_enabled and return_to == "queue":
            error = parameters.get("error")
            query = f"?{urlencode({'error': error})}" if error else ""
            return RedirectResponse(f"/desktop/queue{query}", status_code=303)
        return _studio_redirect(**parameters)

    @app.post("/jobs/{job_id}/pause")
    def pause(job_id: str, return_to: str = Form("")):
        try:
            job = service.pause_speech_job(job_id)
        except (KeyError, ValueError) as exc:
            return job_redirect(return_to, error=str(exc))
        return job_redirect(
            return_to, publication_id=job["publication_id"], section_id=job["section_id"]
        )

    @app.post("/jobs/{job_id}/resume")
    def resume(job_id: str, background_tasks: BackgroundTasks, return_to: str = Form("")):
        try:
            job = service.resume_speech_job(job_id)
            background_tasks.add_task(service.run_queued_speech, job_id)
        except (KeyError, ValueError) as exc:
            return job_redirect(return_to, error=str(exc))
        return job_redirect(
            return_to, publication_id=job["publication_id"], section_id=job["section_id"]
        )

    @app.post("/jobs/{job_id}/retry")
    def retry(job_id: str, background_tasks: BackgroundTasks, return_to: str = Form("")):
        try:
            job = service.store.get_job(job_id)
            if job["stage"] == "speech":
                new_job_id = service.queue_speech_retry(job_id)
                background_tasks.add_task(service.run_queued_speech, new_job_id)
            else:
                service.retry_job(job_id)
        except Exception as exc:
            return job_redirect(return_to, error=str(exc))
        return job_redirect(
            return_to, publication_id=job["publication_id"], section_id=job["section_id"]
        )

    @app.get("/publications/{publication_id}/sections/{section_id}/audio")
    def audio(publication_id: str, section_id: str, render: str | None = None):
        path = export_directory(publication_id, section_id, render) / "audiobook.mp3"
        if not path.is_file():
            raise HTTPException(status_code=404, detail="Audio has not been generated")
        return FileResponse(path, media_type="audio/mpeg", filename=path.name)

    @app.get("/publications/{publication_id}/sections/{section_id}/guide")
    def guide(publication_id: str, section_id: str, render: str | None = None):
        path = export_directory(publication_id, section_id, render) / "reference-guide.html"
        if not path.is_file():
            raise HTTPException(status_code=404, detail="Reference guide has not been generated")
        return FileResponse(path, media_type="text/html")

    @app.get("/publications/{publication_id}/assets/{block_id}")
    def asset(publication_id: str, block_id: str):
        publication = service.load_publication(publication_id)
        for section in publication.sections:
            for block in section.blocks:
                if block.id != block_id or not isinstance(
                    block, (FigureBlock, TableBlock, PseudocodeBlock)
                ):
                    continue
                if (
                    block.asset
                    and block.asset.local_path
                    and Path(block.asset.local_path).is_file()
                ):
                    return FileResponse(block.asset.local_path)
                if block.asset and block.source.source_format == "epub":
                    image = read_epub_image(
                        Path(publication.source_path), block.asset.original_href
                    )
                    if image is not None:
                        data, media_type = image
                        return Response(
                            data,
                            media_type=media_type,
                            headers={
                                "Content-Security-Policy": "sandbox; default-src 'none'",
                                "X-Content-Type-Options": "nosniff",
                            },
                        )
                if block.asset and block.asset.original_href.startswith(
                    "https://journals.plos.org/"
                ):
                    return RedirectResponse(block.asset.original_href)
        raise HTTPException(status_code=404, detail="Asset not found")

    return app
