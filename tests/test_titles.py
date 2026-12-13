from audiobook.domain.titles import clean_source_title, pdf_reading_title


def test_clean_title_preserves_words_while_removing_inline_markup_and_citations():
    original = "Prose &amp; <i>Notes</i> <article-title>Reviewed work</article-title>"
    assert clean_source_title(original) == "Prose & Notes"
    assert (
        clean_source_title("<article-title>A <b>technical</b> paper</article-title>")
        == "A technical paper"
    )
    assert clean_source_title("Comparing x < y in practice") == "Comparing x < y in practice"
    assert clean_source_title("How to use <T>") == "How to use <T>"
    assert (
        clean_source_title("<jats:article-title>Actual title</jats:article-title>")
        == "Actual title"
    )


def test_pdf_title_uses_matching_printed_heading_or_clear_chapter_opening():
    assert (
        pdf_reading_title(
            "Switch in Industrial Leadership - Oxford Scholarship",
            "The Switch in Industrial Leadership\nPrinted from Oxford",
            "source",
        )
        == "The Switch in Industrial Leadership"
    )
    assert (
        pdf_reading_title(
            None,
            "Source note\nCHAPTER ONE\nIndustrializing through\nLearning\nTHE CASE OF KOREA",
            "source",
        )
        == "Industrializing through Learning"
    )
    assert (
        pdf_reading_title(None, "Library copy, received September 12.", "lie-issue") == "Lie issue"
    )
