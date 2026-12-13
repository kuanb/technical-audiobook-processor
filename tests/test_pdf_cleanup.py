from audiobook.editorial.pdf_cleanup import clean_pdf_pages


def test_pdf_cleanup_preserves_surrounding_prose_and_cues_only_recognized_visuals():
    notice = (
        "The chapter\nPage {page} of 3\n"
        "PRINTED FROM OXFORD SCHOLARSHIP ONLINE (example.org). (c) Copyright.\n"
        "Rights Reserved. Subscriber: Library; date: 29\nNovember 2018\n"
    )
    first = notice.format(page=1) + (
        "Book title\nPrint ISBN-13: 9780000000000\nDOI: 10.1234/book\n"
        "Abstract and Keywords\nThe argument starts here.\nKeywords: factories, trade\n"
        "Industrial Change\nSubsequent analysis follows.\nOxford Scholarship Online"
    )
    second = notice.format(page=2) + (
        "The data appear in\nTable 10.2. The second result differs.\n"
        "Table 10.2 Results\nIndustry First Second\nTextiles 2.0 3.1\nSteel 4.1 5.9\n"
        "A later passage explains why."
    )
    third = (
        "The author discusses copyright and quotes the notice in the body.",
        "Plot 1: Relationship between productivity and wages.",
    )
    assert clean_pdf_pages(((first,), (second,), third)) == (
        ("The argument starts here. Industrial Change Subsequent analysis follows.",),
        (
            "The data appear in Table 10.2. The second result differs. "
            "See Table 10.2 in the source PDF. A later passage explains why.",
        ),
        (
            third[0],
            "See Plot 1 in the source PDF. Relationship between productivity and wages.",
        ),
    )


def test_jstor_cover_is_skipped_only_with_a_following_page_and_specific_markers():
    cover = (
        "Stable URL: http://www.jstor.org/stable/0000\n"
        "Your use of the JSTOR archive indicates your acceptance of its terms.\n"
        "The publishers are collaborating with JSTOR to digitize this work."
    )
    second = ("The review starts here.",)
    assert clean_pdf_pages(((cover,), second)) == (("",), second)
    assert clean_pdf_pages(((cover,),))[0][0].startswith("Stable URL:")


def test_numbered_running_heads_are_removed_when_they_recur_on_distinct_pages():
    pages = (
        ("The first page of prose.",),
        (
            "4\nA Book in Print\nA sentence carries onto this page.",
            "5 Continued Chapter\nMore text.",
        ),
        ("6\nA BOOK IN PRINT\nThe next paragraph.", "Continued Chapter 7\nAdditional text."),
        ("8\nA number heading appears only once.",),
    )
    assert clean_pdf_pages(pages) == (
        (pages[0][0],),
        ("A sentence carries onto this page.", "More text."),
        ("The next paragraph.", "Additional text."),
        ("8 A number heading appears only once.",),
    )


def test_pdf_cleanup_keeps_content_and_drops_a_confirmed_trailing_list():
    pages = (
        ("Research findings.\nSources\nThe context for selecting datasets matters.",),
        (
            "Closing argument.\nGlossary\nCapital: Equipment and property used in production.",
            "Productivity: Output per unit of input.\nPublished glossary ends here.",
        ),
    )
    assert clean_pdf_pages(pages) == (
        (pages[0][0].replace("\n", " "),),
        ("Closing argument.", ""),
    )


def test_ocr_removes_repeating_page_numbers_after_the_running_title():
    pages = (
        ("Chapter opening.",),
        ("Industrializing through Learning\n17\nThe analysis continues.",),
        ("industrializing through Learning\n21\nThe argument concludes.",),
    )
    assert clean_pdf_pages(pages) == (
        ("Chapter opening.",),
        ("The analysis continues.",),
        ("The argument concludes.",),
    )
