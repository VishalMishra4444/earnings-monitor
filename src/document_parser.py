"""Extracts text, links, and tables from HTML and PDF filing documents."""
from __future__ import annotations

import io
from dataclasses import dataclass, field
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from pypdf import PdfReader


@dataclass
class ParsedLink:
    text: str
    url: str


@dataclass
class ParsedDocument:
    text: str
    links: list[ParsedLink] = field(default_factory=list)
    tables: list[list[list[str]]] = field(default_factory=list)


def parse_html(content: str | bytes, base_url: str = "") -> ParsedDocument:
    soup = BeautifulSoup(content, "lxml")

    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()

    text = " ".join(soup.get_text(separator=" ").split())

    links = [
        ParsedLink(text=" ".join(a.get_text(separator=" ").split()), url=urljoin(base_url, a["href"]))
        for a in soup.find_all("a", href=True)
    ]

    tables: list[list[list[str]]] = []
    for table_tag in soup.find_all("table"):
        rows: list[list[str]] = []
        for row_tag in table_tag.find_all("tr"):
            cells = [
                " ".join(cell.get_text(separator=" ").split())
                for cell in row_tag.find_all(["td", "th"])
            ]
            if cells:
                rows.append(cells)
        if rows:
            tables.append(rows)

    return ParsedDocument(text=text, links=links, tables=tables)


def parse_pdf(content: bytes) -> ParsedDocument:
    reader = PdfReader(io.BytesIO(content))
    pages_text = [page.extract_text() or "" for page in reader.pages]
    text = " ".join(" ".join(pages_text).split())
    return ParsedDocument(text=text)


def parse_document(content: bytes, content_type: str, base_url: str = "") -> ParsedDocument:
    if "pdf" in content_type.lower():
        return parse_pdf(content)
    return parse_html(content, base_url=base_url)
