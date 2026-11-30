from app.processing.cleaning import clean_text


def test_unicode_normalized_and_invisible_chars_removed():
    # "ﬁ" is the "fi" ligature; "​" is a zero-width space; " " a non-breaking space
    assert clean_text("ﬁnal​ report") == "final report"


def test_whitespace_collapsed_but_paragraph_breaks_kept():
    text = "Line   one \t here\r\n\r\n\r\n\r\n   Second   paragraph  \n  next line"
    assert clean_text(text) == "Line one here\n\nSecond paragraph\nnext line"


def test_control_characters_removed():
    assert clean_text("a\x00b\x07c") == "abc"


def test_empty_and_blank_input():
    assert clean_text("") == ""
    assert clean_text("  \n \t \n ") == ""
