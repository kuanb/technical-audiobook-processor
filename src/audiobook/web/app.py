from __future__ import annotations

import shutil
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from audiobook.domain.models import FigureBlock, PseudocodeBlock, TableBlock
from audiobook.orchestration.service import ApplicationService, JobPaused


def create_app(service: ApplicationService) -> FastAPI:
    package_dir = Path(__file__).parent
    templates = Jinja2Templates(directory=package_dir / "templates")
    app = FastAPI(title="Technical Audiobook Processor", docs_url="/api/docs")
    app.mount("/static", StaticFiles(directory=package_dir / "static"), name="static")

    @app.get("/")
    def index(
        request: Request,
        publication_id: str | None = None,
        section_id: str | None = None,
        error: str | None = None,
    ):
        state = service.state()
        publication = None
        section = None
        manuscript = None
        audio_ready = False
        guide_ready = False
        publications = state["publications"]
        selected_id = publication_id or (publications[0]["id"] if publications else None)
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
                    manuscript = service.load_manuscript(publication.id, section.id)
                    export_dir = (
                        service.publication_directory(publication.id) / "exports" / section.id
                    )
                    audio_ready = (export_dir / "audiobook.mp3").is_file()
                    guide_ready = (export_dir / "reference-guide.html").is_file()
            except KeyError:
                publication = None
        return templates.TemplateResponse(
            request,
            "index.html",
            {
                "state": state,
                "publication": publication,
                "section": section,
                "manuscript": manuscript,
                "audio_ready": audio_ready,
                "guide_ready": guide_ready,
                "error": error,
            },
        )

    @app.get("/api/state")
    def state() -> JSONResponse:
        return JSONResponse(service.state())

    @app.post("/import")
    async def import_file(
        source: UploadFile = File(...),
        visual_reference: UploadFile | None = File(None),
        fetch_assets: bool = Form(False),
    ):
        imports_dir = service.config.workspace / "imports"
        imports_dir.mkdir(parents=True, exist_ok=True)
        source_path = imports_dir / Path(source.filename or "upload.xml").name
        with source_path.open("wb") as output:
            shutil.copyfileobj(source.file, output)
        visual_path = None
        if visual_reference and visual_reference.filename:
            visual_path = imports_dir / Path(visual_reference.filename).name
            with visual_path.open("wb") as output:
                shutil.copyfileobj(visual_reference.file, output)
        try:
            publication = service.import_publication(
                source_path,
                visual_reference=visual_path,
                fetch_assets=fetch_assets,
            )
        except Exception as exc:
            return RedirectResponse(f"/?error={str(exc)}", status_code=303)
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
    def synthesize(publication_id: str, section_id: str):
        try:
            service.synthesize(publication_id, section_id)
        except JobPaused:
            pass
        except Exception as exc:
            return RedirectResponse(
                f"/?publication_id={publication_id}&section_id={section_id}&error={str(exc)}",
                status_code=303,
            )
        return RedirectResponse(
            f"/?publication_id={publication_id}&section_id={section_id}", status_code=303
        )

    @app.post("/publications/{publication_id}/sections/{section_id}/entries/{entry_id}")
    def update_entry(publication_id: str, section_id: str, entry_id: str, text: str = Form(...)):
        service.update_entry(publication_id, section_id, entry_id, text)
        return RedirectResponse(
            f"/?publication_id={publication_id}&section_id={section_id}", status_code=303
        )

    @app.post("/jobs/{job_id}/pause")
    def pause(job_id: str):
        service.set_job_paused(job_id, True)
        return RedirectResponse("/", status_code=303)

    @app.post("/jobs/{job_id}/resume")
    def resume(job_id: str):
        service.set_job_paused(job_id, False)
        return RedirectResponse("/", status_code=303)

    @app.post("/jobs/{job_id}/retry")
    def retry(job_id: str):
        try:
            service.retry_job(job_id)
        except Exception as exc:
            return RedirectResponse(f"/?error={str(exc)}", status_code=303)
        return RedirectResponse("/", status_code=303)

    @app.get("/publications/{publication_id}/sections/{section_id}/audio")
    def audio(publication_id: str, section_id: str):
        path = (
            service.publication_directory(publication_id) / "exports" / section_id / "audiobook.mp3"
        )
        if not path.is_file():
            raise HTTPException(status_code=404, detail="Audio has not been generated")
        return FileResponse(path, media_type="audio/mpeg", filename=path.name)

    @app.get("/publications/{publication_id}/sections/{section_id}/guide")
    def guide(publication_id: str, section_id: str):
        path = (
            service.publication_directory(publication_id)
            / "exports"
            / section_id
            / "reference-guide.html"
        )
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
                if block.asset and block.asset.original_href.startswith(
                    "https://journals.plos.org/"
                ):
                    return RedirectResponse(block.asset.original_href)
        raise HTTPException(status_code=404, detail="Asset not found")

    return app
