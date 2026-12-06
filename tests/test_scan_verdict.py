"""A PDF whose fonts lack a Unicode map extracts as control codes and must count as a scan."""
import pymupdf
import pytest

http_api = pytest.importorskip("pdf2zh_next.http_api")


def test_unreadable_chars():
    assert http_api._is_unreadable_char("\x17")
    assert http_api._is_unreadable_char("�")
    assert http_api._is_unreadable_char("")
    assert not http_api._is_unreadable_char("A")
    assert not http_api._is_unreadable_char("文")


def _pdf(tmp_path, text):
    path = tmp_path / "doc.pdf"
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 100), text, fontsize=12)
    doc.save(path)
    return path


def test_readable_page_is_not_a_scan(tmp_path):
    path = _pdf(tmp_path, "This page has plenty of readable English text on it.")
    assert http_api._is_scanned_pdf(path) is False


def test_garbled_text_counts_as_no_text(monkeypatch):
    class Page:
        def get_texttrace(self):
            return [{"chars": [(0x17, 0)] * 40 + [(ord("A"), 0)] * 5}]

    assert http_api._visible_text_chars(Page()) == 0
