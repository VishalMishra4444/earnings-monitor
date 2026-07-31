from src.document_parser import parse_html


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
