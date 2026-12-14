from __future__ import annotations

import json
import shutil
import struct
import subprocess
import zipfile
import zlib
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from audiobook.config import AppConfig
from audiobook.domain.models import FigureBlock, ParagraphBlock
from audiobook.orchestration import ApplicationService
from audiobook.orchestration.book import export_book
from audiobook.packaging.audio import AudioPackagingError
from audiobook.packaging.m4b import audiobook_filename
from audiobook.providers.registry import ProviderConfig
from audiobook.web import create_app

pytestmark = pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
    reason="FFmpeg and ffprobe are required for audiobook packaging tests",
)


@pytest.mark.parametrize(
    ("title", "filename"),
    [
        ("Asia’s Next Giant", "Asia’s Next Giant.m4b"),
        ("../Éast / West: A reader’s guide?", "Éast West A reader’s guide.m4b"),
        (" . / \\ ? ", "Untitled Audiobook.m4b"),
        ("読" * 100, "読" * 66 + ".m4b"),
    ],
)
def test_audiobook_filename_is_readable_and_usable_as_a_basename(title, filename):
    assert audiobook_filename(title) == filename


def _test_image() -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        )

    pixels = (b"\x00" + b"\x34\x67\x91" * 16) * 16
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 16, 16, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(pixels))
        + chunk(b"IEND", b"")
    )


@pytest.fixture
def rendered_book(tmp_path):
    path = tmp_path / "two-chapters.epub"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "META-INF/container.xml",
            '<container><rootfiles><rootfile full-path="OPS/package.opf"/></rootfiles></container>',
        )
        archive.writestr(
            "OPS/package.opf",
            """<package xmlns:dc="http://purl.org/dc/elements/1.1/"><metadata>
            <dc:title>Technical fixture</dc:title><dc:creator>A. Reader</dc:creator>
            </metadata><manifest>
            <item id="first" href="one.xhtml" media-type="application/xhtml+xml"/>
            <item id="second" href="two.xhtml" media-type="application/xhtml+xml"/>
            <item id="image" href="figure.png" media-type="image/png"/>
            </manifest><spine><itemref idref="first"/><itemref idref="second"/></spine></package>""",
        )
        archive.writestr(
            "OPS/one.xhtml",
            """<html xmlns="http://www.w3.org/1999/xhtml"><body>
            <h1>One; rate = 4%</h1><p>First source paragraph.</p>
            <img id="figure-1" src="figure.png" alt="Figure 1: Speed"/>
            </body></html>""",
        )
        archive.writestr(
            "OPS/two.xhtml",
            """<html xmlns="http://www.w3.org/1999/xhtml"><body>
            <h1>Two #2</h1><p>Second source paragraph.</p>
            <table id="table-1"><tr><td>Distance</td><td>5 km</td></tr></table></body></html>""",
        )
        archive.writestr("OPS/figure.png", _test_image())
    service = ApplicationService(
        AppConfig(workspace=tmp_path / "workspace", providers=ProviderConfig(speech="mock"))
    )
    publication = service.import_publication(path)
    _, first = service.synthesize(publication.id, "first")
    _, second = service.synthesize(publication.id, "second")
    return service, publication, first, second


def test_export_in_publication_order_with_cover_and_offline_cues(rendered_book, tmp_path):
    service, publication, first, second = rendered_book
    service = ApplicationService(service.config)
    assert service.load_publication(publication.id) == publication
    for section in publication.sections:
        manuscript = service.load_manuscript(publication.id, section.id)
        source_prose = [block.text for block in section.blocks if isinstance(block, ParagraphBlock)]
        spoken_prose = [
            entry.text for entry in manuscript.entries if entry.entry_type == "source_prose"
        ]
        assert spoken_prose == source_prose
    figure = next(
        block for block in publication.sections[0].blocks if isinstance(block, FigureBlock)
    )
    url = f"/publications/{publication.id}/assets/{figure.id}"
    asset = TestClient(create_app(service)).get(url)
    assert asset.status_code == 200
    assert asset.headers["content-type"] == "image/png"
    assert asset.content == _test_image()

    manuscript = service.load_manuscript(publication.id, "first")
    visual = next(entry for entry in manuscript.entries if entry.replacement_id is not None)
    service.update_entry(publication.id, "first", visual.id, "Unrendered later edit.")

    cover = tmp_path / "cover.png"
    cover.write_bytes(_test_image())
    book = export_book(
        store=service.store,
        publication=publication,
        directory=service.publication_directory(publication.id),
        render_ids=[second, first],
        allow_partial=False,
        cover=cover,
    )

    manifest = json.loads(book.manifest_path.read_text())
    assert book.audio_path.name == manifest["audio_file"] == "Technical fixture.m4b"
    assert manifest["partial"] is False
    assert manifest["omitted_section_ids"] == []
    assert [chapter["render_job_id"] for chapter in manifest["chapters"]] == [first, second]
    markers = manifest["chapters"]
    assert markers[0]["start_ms"] == 0
    assert markers[0]["end_ms"] == markers[1]["start_ms"]
    assert markers[1]["clips"][0]["start_ms"] == markers[1]["start_ms"]

    guide = book.guide_path.read_text()
    assert f'src="{quote(book.audio_path.name)}"' in guide
    assert "Figure 1: Speed" in guide and "5 km" in guide
    assert "data:image/png;base64," in guide
    assert f'data-seek="{markers[1]["start_ms"]}"' in guide
    assert "Unrendered later edit." not in guide

    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_chapters",
            "-show_streams",
            "-show_format",
            "-of",
            "json",
            str(book.audio_path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    probe = json.loads(result.stdout)
    assert [chapter["tags"]["title"] for chapter in probe["chapters"]] == [
        "One; rate = 4%",
        "Two #2",
    ]
    tags = probe["format"]["tags"]
    assert tags["title"] == tags["album"] == "Technical fixture"
    assert tags["artist"] == tags["album_artist"] == "A. Reader"
    assert tags["genre"] == "Audiobook" and tags["media_type"] == "2"
    assert any(stream["disposition"]["attached_pic"] for stream in probe["streams"])


def test_partial_selection_requires_opt_in_and_missing_clip_stops_export(rendered_book):
    service, publication, first, _ = rendered_book
    directory = service.publication_directory(publication.id)
    args = {
        "store": service.store,
        "publication": publication,
        "directory": directory,
        "render_ids": [first],
    }

    with pytest.raises(ValueError, match="Use --partial"):
        export_book(**args, allow_partial=False)
    partial = export_book(**args, allow_partial=True)
    assert partial.partial
    manifest = json.loads(partial.manifest_path.read_text())
    assert manifest["omitted_section_ids"] == ["second"]
    assert manifest["title"].endswith("(Partial audiobook)")
    assert partial.audio_path.name == "Technical fixture (Partial audiobook).m4b"

    chunk_id = manifest["chapters"][0]["clips"][0]["chunk_id"]
    (directory / "sections" / "first" / "chunks" / f"{chunk_id}.wav").unlink()
    with pytest.raises(ValueError, match="Missing retained WAV clip"):
        export_book(**args, allow_partial=True)
    assert sorted((directory / "exports" / "books").iterdir()) == [partial.audio_path.parent]


def test_completed_book_can_be_converted_without_the_speech_clips(rendered_book, monkeypatch):
    service, publication, first, second = rendered_book
    directory = service.publication_directory(publication.id)
    book = export_book(
        store=service.store,
        publication=publication,
        directory=directory,
        render_ids=[first, second],
        allow_partial=False,
    )
    # A completed export must work after the underlying speech cache is gone.
    for path in (directory / "sections").glob("*/chunks/*.wav"):
        path.unlink()
    original = book.audio_path.read_bytes()
    jobs = service.store.list_jobs()
    base = f"/desktop/books/{publication.id}/{book.audio_path.parent.name}/formats"
    exports = f"/?publication_id={publication.id}&step=export"
    expected = {"mp3": "mp3", "m4a": "aac", "flac": "flac", "wav": "pcm_s16le"}
    with TestClient(
        create_app(service, desktop_token="test-token", keychain=directory / "unused"),
        base_url="http://127.0.0.1:8765",
    ) as client:
        assert client.get(f"{base}/mp3").status_code == 403
        client.get("/desktop/session?token=test-token")
        assert "Recommended for Google Play Books" in client.get(exports).text
        assert client.get(f"{base}/mp3").status_code == 404
        assert client.post(f"{base}/m4p").status_code == 422
        for key, codec in expected.items():
            route = f"{base}/{key}"
            result = client.post(route, headers={"Accept": "application/json"})
            assert result.is_success and result.json()["download_url"] == route
            converted = next((book.audio_path.parent / "formats").glob(f"*.{key}"))
            download = client.get(route)
            assert download.is_success and download.content == converted.read_bytes()
            assert quote(f"Technical fixture.{key}") in download.headers["content-disposition"]
            assert f"Download {key.upper()}" in client.get(exports).text
            report = json.loads(
                subprocess.check_output(
                    [
                        "ffprobe",
                        "-v",
                        "error",
                        "-select_streams",
                        "a:0",
                        "-show_streams",
                        "-show_chapters",
                        "-of",
                        "json",
                        str(converted),
                    ]
                )
            )
            (audio,) = report["streams"]
            assert audio["codec_name"] == codec
            assert audio["sample_rate"] == "44100"
            assert audio["channels"] == 1
            if key == "mp3":
                assert int(audio["bit_rate"]) >= 128_000
            if key in {"wav", "flac"}:
                assert str(audio.get("bits_per_raw_sample") or audio["bits_per_sample"]) == "16"
            if key == "m4a":
                assert [chapter["tags"]["title"] for chapter in report["chapters"]] == [
                    "One; rate = 4%",
                    "Two #2",
                ]

        def failed_conversion(_source: Path, _path: Path, _format: str):
            raise AudioPackagingError("Pretend FFmpeg is unavailable")

        monkeypatch.setattr("audiobook.web.desktop_routes.convert_audiobook", failed_conversion)
        assert client.post(f"{base}/mp3", headers={"Accept": "application/json"}).is_success
        next((book.audio_path.parent / "formats").glob("*.wav")).unlink()
        failed = client.post(f"{base}/wav", headers={"Accept": "application/json"})
        assert failed.status_code == 400
        assert client.get(failed.json()["diagnostic_url"]).is_success
        assert client.get(f"{base}/wav").status_code == 404
    assert book.audio_path.read_bytes() == original
    assert service.store.list_jobs() == jobs
