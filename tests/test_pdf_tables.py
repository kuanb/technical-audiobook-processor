from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from audiobook.config import AppConfig
from audiobook.domain.models import TableBlock
from audiobook.editorial import assemble_manuscript
from audiobook.ingestion.pdf_tables import extract_pdf_tables
from audiobook.orchestration.service import ApplicationService
from audiobook.packaging.guide import build_reference_guide
from audiobook.providers.registry import ProviderConfig
from audiobook.web import create_app

FIXTURE = Path(__file__).parent / "fixtures" / "pdf_tables" / "continued-dated-table.json"


def _example():
    return json.loads(FIXTURE.read_text())


def test_captioned_mixed_table_keeps_continuation_headers_and_notes():
    example = _example()
    plain = {page: tuple(text.splitlines()) for page, text in enumerate(example["plain"], 1)}
    (table,) = extract_pdf_tables(plain, lambda page: example["layout"][page - 1])

    assert table.label == "Table 4.2"
    assert table.caption == "Equipment additions at Harbor Mill"
    assert table.header == ("Date", "Equipment", "Supplier", "Output")
    assert table.rows == (
        ("Apr., 1978", "Looms, 14", "West Works", "Canvas"),
        ("Jun., 1981", "Frames, 20", "Nord Machines (Denmark)", "Coarse thread"),
        ("", "Looms, 8", "River Engineering", "Canvas"),
        ("Mar., 1984", "Spindles, 35", "Cedar Engineering (Canada)", "Spun yarn for netting"),
        ("Aug., 1986", "Frames, 10", "Bay Works", "Fine thread"),
    )
    assert [span.page for span in table.spans] == [1, 2]
    assert table.spans[0].start_line == 1
    assert table.spans[1].end_line == len(plain[2]) - 1
    assert table.notes == (
        "Note: Dates are installation dates.",
        "Source: Harbor Mill maintenance records.",
    )


def test_a_mismatched_continuation_leaves_the_source_unclassified():
    example = _example()
    plain = {page: tuple(text.splitlines()) for page, text in enumerate(example["plain"], 1)}
    plain[2] = tuple(line.replace("Spindles, 35", "Spindles, 53") for line in plain[2])

    assert extract_pdf_tables(plain, lambda page: example["layout"][page - 1]) == ()


def test_another_caption_keeps_adjacent_tables_separate_even_with_the_same_columns():
    example = _example()
    new_caption = "Table 4.3 Equipment additions at another mill"
    example["layout"][1] = new_caption + "\n\n" + example["layout"][1]
    example["plain"][1] = new_caption + "\n" + example["plain"][1]
    plain = {page: tuple(text.splitlines()) for page, text in enumerate(example["plain"], 1)}

    results = extract_pdf_tables(plain, lambda page: example["layout"][page - 1])
    assert [(item.label, len(item.spans), len(item.rows)) for item in results] == [
        ("Table 4.2", 1, 3),
        ("Table 4.3", 1, 2),
    ]


def _make_pdf(path: Path) -> None:
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    key = NameObject
    writer = PdfWriter()
    writer.add_metadata({"/Title": "Industry chapter"})
    for text in _example()["layout"]:
        page = writer.add_blank_page(width=780, height=580)
        page[key("/Resources")] = DictionaryObject(
            {
                key("/Font"): DictionaryObject(
                    {
                        key("/F1"): DictionaryObject(
                            {
                                key("/Type"): key("/Font"),
                                key("/Subtype"): key("/Type1"),
                                key("/BaseFont"): key("/Courier"),
                            }
                        ),
                    }
                ),
            }
        )
        lines = []
        for line in text.splitlines():
            literal = line.translate({92: r"\\", 40: r"\(", 41: r"\)"})
            lines.append(f"({literal}) Tj T*")
        stream = DecodedStreamObject()
        stream.set_data(("BT /F1 9 Tf 17 TL 28 535 Td " + "\n".join(lines) + " ET").encode("ascii"))
        page.replace_contents(stream)
    writer.write(path)


def test_existing_pdf_manuscript_exposes_table_for_review_and_speech(tmp_path):
    pdf = tmp_path / "industry.pdf"
    _make_pdf(pdf)
    service = ApplicationService(
        AppConfig(workspace=tmp_path / "library", providers=ProviderConfig(speech="mock"))
    )
    app = create_app(service, desktop_token="test-token", keychain=tmp_path / "unused")
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        client.get("/desktop/session?token=test-token")
        response = client.post(
            "/desktop/new",
            data={"title": "Mill readings", "kind": "collection"},
            files={"sources": (pdf.name, pdf.read_bytes())},
        )
        publication_id = response.url.params["publication_id"]
        section_id = "reading-01"

        # The old importer stored all extracted blocks as prose.
        raw = service.store.load_publication(publication_id)
        assert not any(isinstance(block, TableBlock) for block in raw.section(section_id).blocks)
        saved = assemble_manuscript(raw, section_id, service.providers.editorial)
        service.save_manuscript(saved)
        manuscript_path = service.manuscript_path(publication_id, section_id)
        old_json = manuscript_path.read_bytes()

        current = service.load_publication(publication_id)
        (table,) = [
            block for block in current.section(section_id).blocks if isinstance(block, TableBlock)
        ]
        assert (table.source.page_start, table.source.page_end) == (1, 2)
        assert table.rows[-2] == (
            "Mar., 1984",
            "Spindles, 35",
            "Cedar Engineering (Canada)",
            "Spun yarn for netting",
        )
        review = client.get(
            "/", params={"publication_id": publication_id, "section_id": section_id}
        )
        assert f'id="source-{table.id}"' in review.text
        assert f'href="#source-{table.id}"' in review.text
        assert f"source-pdf#page={table.source.page_start}" in review.text
        assert "<td>River Engineering</td>" in review.text
        assert "Note: Dates are installation dates." in review.text

        manuscript = service.load_manuscript(publication_id, section_id)
        cue = next(item for item in manuscript.entries if item.source_block_id == table.id)
        assert cue.entry_type == "editorial_replacement"
        assert manuscript.text.count("See Table 4.2 in the source PDF.") == 1
        assert "Conditions before the upgrades varied by season." in manuscript.text
        assert "As shown in Table 4.2, output changed after the installations." in manuscript.text
        assert "Cedar Engineering" not in manuscript.text
        assert manuscript_path.read_bytes() == old_json

        sources = client.get(f"/desktop/books/{publication_id}/sources")
        assert f"{len(manuscript.text.split()):,} words" in sources.text
        assert "About 1 min" in sources.text
        assert "1 technical item (1 table)" in sources.text

        plan = service.plan_synthesis(publication_id, section_id)
        spoken = " ".join(clip.request.text for clip in plan.clips)
        assert "See Table 4.2 in the source PDF." in spoken
        assert "Cedar Engineering" not in spoken
        guide = tmp_path / "guide.html"
        build_reference_guide(current, manuscript, guide)
        assert "Spun yarn for netting" in guide.read_text()

        edited = service.update_entry(
            publication_id, section_id, cue.id, "Refer to the equipment table."
        )
        assert "Refer to the equipment table." in edited.text
        rebuilt, _ = service.prepare(publication_id, section_id)
        assert "Refer to the equipment table." in rebuilt.text
        assert "See Table 4.2 in the source PDF." not in rebuilt.text
        revised_sources = client.get(f"/desktop/books/{publication_id}/sources")
        assert f"{len(rebuilt.text.split()):,} words" in revised_sources.text
