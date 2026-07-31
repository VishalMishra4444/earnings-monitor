"""Renders `prompts/*.md` templates into Markdown investment-research reports.

The LLM call itself is abstracted behind `LlmClient` so tests can inject a
deterministic fake instead of hitting a real API.
"""
from __future__ import annotations

from pathlib import Path
from typing import Protocol

from jinja2 import Template

from src.document_parser import ParsedDocument
from src.models import EarningsEvent, Issuer

_KIND_TO_TEMPLATE = {
    "filing_alert": "filing_alert.md",
    "earnings_flash": "earnings_flash.md",
    "full_earnings_report": "full_earnings_report.md",
}


class LlmClient(Protocol):
    def complete(self, *, system: str, prompt: str) -> str: ...


class AnthropicLlmClient:
    """Thin wrapper around the Anthropic SDK, isolating it behind `LlmClient`."""

    def __init__(self, api_key: str, model: str) -> None:
        import anthropic  # imported lazily so the SDK is optional for tests

        self._client = anthropic.Anthropic(api_key=api_key)
        self._model = model

    def complete(self, *, system: str, prompt: str) -> str:
        response = self._client.messages.create(
            model=self._model,
            max_tokens=4096,
            system=system,
            messages=[{"role": "user", "content": prompt}],
        )
        return "".join(block.text for block in response.content if block.type == "text")


def choose_report_kind(event: EarningsEvent) -> str:
    """Pick the report template based on what kind of filings the event has."""
    filing_types = {f.filing_type.value for f in event.filings}
    if {"10-K", "10-Q", "40-F", "20-F", "AIF"} & filing_types:
        return "full_earnings_report"
    if "PRESS_RELEASE" in filing_types or "TRANSCRIPT" in filing_types:
        return "earnings_flash"
    return "filing_alert"


# Which EarningsEvent field a given report kind's output is stored in. The
# two full-length templates ("full_earnings_report") land in the full-report
# field; both pre-filing tiers ("filing_alert", "earnings_flash") land in
# the flash field, since they're both the fast, pre-periodic-filing summary
# the pipeline sends before FILING_COMPLETE.
_KIND_TO_EVENT_FIELD = {
    "filing_alert": "flash_report_markdown",
    "earnings_flash": "flash_report_markdown",
    "full_earnings_report": "full_report_markdown",
}


class ReportGenerator:
    def __init__(self, llm_client: LlmClient, prompts_dir: Path) -> None:
        self._llm_client = llm_client
        self._prompts_dir = prompts_dir

    def _load_template(self, kind: str) -> str:
        filename = _KIND_TO_TEMPLATE.get(kind)
        if filename is None:
            raise ValueError(f"unknown report kind: {kind}")
        return (self._prompts_dir / filename).read_text()

    def generate(
        self,
        issuer: Issuer,
        event: EarningsEvent,
        source_documents: dict[str, ParsedDocument],
        kind: str | None = None,
    ) -> str:
        """Generate a Markdown report for one earnings event and store it on
        the event's `flash_report_markdown` or `full_report_markdown` field,
        depending on `kind` (auto-selected from the event's filings if not
        given explicitly).

        `source_documents` maps a Filing.url to its parsed text/tables, so
        the prompt can cite specific source material and the validator can
        later fact-check claims against the same material.
        """
        kind = kind or choose_report_kind(event)
        template = Template(self._load_template(kind))

        prompt = template.render(
            issuer=issuer,
            event=event,
            filings=event.filings,
            source_documents={
                url: doc.text[:20000] for url, doc in source_documents.items()
            },
        )

        system = (
            "You are a sell-side equity research analyst producing a factual, "
            "sourced report. Only state facts that are directly supported by "
            "the provided source material. Cite the source URL for every "
            "material claim. Never speculate or fabricate numbers."
        )

        markdown = self._llm_client.complete(system=system, prompt=prompt)
        setattr(event, _KIND_TO_EVENT_FIELD[kind], markdown)
        return markdown
