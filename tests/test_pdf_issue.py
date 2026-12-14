import json
from pathlib import Path

from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from audiobook.config import AppConfig
from audiobook.editorial import assemble_manuscript
from audiobook.editorial.pdf_issue import issue_article_pages
from audiobook.orchestration.intake import _readings
from audiobook.orchestration.pdf_manuscript import pdf_draft_pages
from audiobook.orchestration.service import ApplicationService
from audiobook.providers.registry import ProviderConfig
from audiobook.web import create_app

FIXTURE = Path(__file__).parent / "fixtures" / "pdf_issue" / "continued-columns.json"


def _make_pdf(path: Path) -> dict:
    example = json.loads(FIXTURE.read_text())
    key = NameObject
    writer = PdfWriter()

    def page(*sections, rules=False):
        page = writer.add_blank_page(width=620, height=800)
        page[key("/Resources")] = DictionaryObject(
            {
                key("/Font"): DictionaryObject(
                    {
                        key("/F1"): DictionaryObject(
                            {
                                key("/Type"): key("/Font"),
                                key("/Subtype"): key("/Type1"),
                                key("/BaseFont"): key("/Helvetica"),
                                key("/Encoding"): key("/WinAnsiEncoding"),
                            }
                        ),
                    }
                ),
            }
        )
        commands = ["44 304 250 3 re f", "325 189 250 3 re f"] if rules else []
        for lines, x, top, size, pitch in sections:
            for index, line in enumerate(lines):
                literal = line.translate({92: r"\\", 40: r"\(", 41: r"\)"})
                commands.append(
                    f"BT /F1 {size} Tf 1 0 0 1 {x} {top - pitch * index} Tm ({literal}) Tj ET"
                )
        stream = DecodedStreamObject()
        stream.set_data("\n".join(commands).encode("cp1252"))
        page.replace_contents(stream)

    for name in ("cover", "issue_matter", "earlier_article"):
        page((example[name], 45, 730, 10, 13))
    page(
        (example["review_heading"], 45, 730, 13, 16),
        (example["left_body"], 45, 570, 10, 17),
        (example["body_quote"], 57, 440, 8.3, 10),
        (example["left_notes"], 45, 284, 8.3, 10),
        (example["right_body"], 330, 405, 10, 24),
        (example["right_notes"], 330, 176, 8.3, 10),
        (["66", example["footer"]], 45, 35, 8, 12),
        rules=True,
    )
    page((["On the next page, the reviewer compares two policies."], 45, 730, 10, 12))
    page((example["after"], 45, 730, 10, 13))
    writer.write(path)
    return example


def test_issue_requires_a_matching_author_title_and_confirmed_end():
    example = json.loads(FIXTURE.read_text())
    pages = tuple(
        ("\n".join(example[key]),)
        for key in ("cover", "earlier_article", "review_heading", "after")
    )
    assert issue_article_pages(pages, "doe-issue.pdf") == range(2, 3)
    assert issue_article_pages(pages, "west-issue.pdf") == range(1, 2)
    assert issue_article_pages(pages, "issue.pdf") is None
    assert issue_article_pages(pages[:-1], "doe-issue.pdf") is None
    wrong_byline = (pages[2][0].replace("Jordan Doe", "Someone Else"),)
    assert issue_article_pages((*pages[:2], wrong_byline, pages[3]), "doe-issue.pdf") is None


def test_existing_manuscript_keeps_the_review_and_skips_both_columns_of_footnotes(tmp_path):
    pdf = tmp_path / "doe-issue.pdf"
    example = _make_pdf(pdf)
    service = ApplicationService(
        AppConfig(workspace=tmp_path / "library", providers=ProviderConfig(speech="mock"))
    )
    with TestClient(
        create_app(service, desktop_token="token", keychain=tmp_path / "unused"),
        base_url="http://127.0.0.1:8765",
    ) as client:
        client.get("/desktop/session?token=token")
        imported = client.post("/import", files={"source": (pdf.name, pdf.read_bytes())})
        publication_id = imported.url.params["publication_id"]
        raw = service.store.load_publication(publication_id)
        assembler = assemble_manuscript(raw, "reading-01", service.providers.editorial)
        service.save_manuscript(assembler)
        saved = service.manuscript_path(publication_id, "reading-01")
        original = saved.read_bytes()

        review = client.get(
            "/", params={"publication_id": publication_id, "section_id": "reading-01"}
        )
        assert "PDF pages 4–5" in review.text and "source-pdf#page=4" in review.text
        assert "The presenter script was drafted from the full journal issue" not in review.text
        kept = service.load_manuscript(publication_id, "reading-01")
        spoken = " ".join(
            clip.request.text for clip in service.plan_synthesis(publication_id, "reading-01").clips
        )
        (reading,) = _readings(tmp_path, (pdf,), "", None)
        excerpt = "\n".join(part for page in pdf_draft_pages(reading, tmp_path) for part in page)
        for output in (kept.text, spoken, excerpt):
            for key in ("left_body", "body_quote", "right_body"):
                assert all(line in output for line in example[key])
            for key in ("issue_matter", "earlier_article", "left_notes", "right_notes", "after"):
                assert all(line not in output for line in example[key])
            assert example["footer"] not in output
        assert saved.read_bytes() == original

        project_path = next(service.config.workspace.glob("intake/*/project.json"))
        project = json.loads(project_path.read_text())
        project.update(kind="collection", learning_order=["reading-01"])
        project_path.write_text(json.dumps(project))
        legacy_review = client.get(
            "/", params={"publication_id": publication_id, "section_id": "reading-01"}
        )
        assert "The presenter script was drafted from the full journal issue" in legacy_review.text
