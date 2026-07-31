import pytest

from src.document_parser import MalformedDocumentError, parse_document, parse_html, validate_content


def test_parse_html_extracts_text():
    html = "<html><body><p>Revenue grew 10%.</p><script>ignored();</script></body></html>"
    doc = parse_html(html)
    assert "Revenue grew 10%." in doc.text
    assert "ignored" not in doc.text


def test_parse_html_extracts_links_with_absolute_urls():
    html = '<html><body><a href="/investors/press-release">Q1 Earnings Results</a></body></html>'
    doc = parse_html(html, base_url="https://example.com/ir/")
    assert len(doc.links) == 1
    assert doc.links[0].text == "Q1 Earnings Results"
    assert doc.links[0].url == "https://example.com/investors/press-release"


def test_parse_html_extracts_table_rows():
    html = """
    <table>
      <tr><th>Metric</th><th>Value</th></tr>
      <tr><td>Revenue</td><td>$100M</td></tr>
    </table>
    """
    doc = parse_html(html)
    assert doc.tables == [[["Metric", "Value"], ["Revenue", "$100M"]]]


def test_parse_html_with_no_tables_or_links():
    doc = parse_html("<html><body><p>Just text.</p></body></html>")
    assert doc.links == []
    assert doc.tables == []


# --- Malformed content detection ----------------------------------------


def test_validate_content_rejects_empty_bytes():
    with pytest.raises(MalformedDocumentError):
        validate_content(b"", "text/html")


def test_validate_content_rejects_pdf_content_type_without_pdf_header():
    with pytest.raises(MalformedDocumentError):
        validate_content(b"<html>not actually a pdf</html>", "application/pdf")


def test_validate_content_accepts_genuine_pdf_header():
    validate_content(b"%PDF-1.4\n...", "application/pdf")  # should not raise


def test_validate_content_accepts_ordinary_html():
    validate_content(b"<html><body>ok</body></html>", "text/html")  # should not raise


def test_parse_document_raises_on_empty_content():
    with pytest.raises(MalformedDocumentError):
        parse_document(b"", "text/html")


def test_parse_document_raises_on_declared_pdf_that_is_actually_html():
    with pytest.raises(MalformedDocumentError):
        parse_document(b"<html><body>Not a PDF</body></html>", "application/pdf")


def test_parse_document_dispatches_html_by_default():
    doc = parse_document(b"<html><body><p>Revenue up.</p></body></html>", "text/html; charset=utf-8")
    assert "Revenue up." in doc.text
