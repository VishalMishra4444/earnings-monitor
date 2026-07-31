"""Validates a generated report against its source documents before send.

Two layers of defense:
1. A deterministic heuristic that flags numeric figures appearing in the
   report but not found anywhere in the concatenated source text — cheap,
   fast, and catches the most common failure mode (hallucinated numbers).
2. An LLM-based fact-check pass (`fact_checker.md`) that can catch
   qualitative misstatements the heuristic can't, e.g. misattributed
   quotes or reversed year-over-year direction.

A report is rejected (not sent) if either layer reports a blocking issue.
"""
from __future__ import annotations

import re
from pathlib import Path

from jinja2 import Template

from src.document_parser import ParsedDocument
from src.models import EarningsEvent, ReportValidationIssue, ReportValidationResult
from src.report_generator import LlmClient

_NUMBER_PATTERN = re.compile(r"\$?\d[\d,]*(?:\.\d+)?%?")
_MIN_DIGITS_TO_CHECK = 3  # ignore small numbers like "10-K", "Q3", list markers


def _significant_numbers(text: str) -> set[str]:
    numbers = set()
    for match in _NUMBER_PATTERN.findall(text):
        digits = re.sub(r"[^\d]", "", match)
        if len(digits) >= _MIN_DIGITS_TO_CHECK:
            numbers.add(match)
    return numbers


def check_numeric_grounding(report_markdown: str, source_documents: dict[str, ParsedDocument]) -> list[ReportValidationIssue]:
    combined_source_text = " ".join(doc.text for doc in source_documents.values())
    source_numbers = _significant_numbers(combined_source_text)
    report_numbers = _significant_numbers(report_markdown)

    ungrounded = sorted(report_numbers - source_numbers)
    return [
        ReportValidationIssue(
            claim=number,
            reason="Number appears in the generated report but not in any source document.",
            severity="blocking",
        )
        for number in ungrounded
    ]


class ReportValidator:
    def __init__(self, llm_client: LlmClient, prompts_dir: Path) -> None:
        self._llm_client = llm_client
        self._prompts_dir = prompts_dir

    def _fact_check_with_llm(
        self, report_markdown: str, source_documents: dict[str, ParsedDocument]
    ) -> list[ReportValidationIssue]:
        template = Template((self._prompts_dir / "fact_checker.md").read_text())
        prompt = template.render(
            report_markdown=report_markdown,
            source_documents={url: doc.text[:20000] for url, doc in source_documents.items()},
        )
        system = (
            "You are a meticulous fact-checker. Compare the report against the "
            "source documents and list every claim not directly supported by "
            "the sources. Respond with one issue per line in the format "
            "'SEVERITY: claim -- reason', where SEVERITY is BLOCKING or WARNING. "
            "If there are no issues, respond with exactly 'NO_ISSUES'."
        )
        response = self._llm_client.complete(system=system, prompt=prompt)
        return _parse_fact_checker_response(response)

    def validate(
        self, event: EarningsEvent, source_documents: dict[str, ParsedDocument]
    ) -> ReportValidationResult:
        if not event.report_markdown:
            return ReportValidationResult(
                passed=False,
                issues=[ReportValidationIssue(claim="", reason="No report to validate.", severity="blocking")],
            )

        issues = check_numeric_grounding(event.report_markdown, source_documents)
        issues.extend(self._fact_check_with_llm(event.report_markdown, source_documents))

        passed = not any(issue.severity == "blocking" for issue in issues)
        return ReportValidationResult(passed=passed, issues=issues)


def _parse_fact_checker_response(response: str) -> list[ReportValidationIssue]:
    response = response.strip()
    if not response or response == "NO_ISSUES":
        return []

    issues = []
    for line in response.splitlines():
        line = line.strip()
        if not line:
            continue
        match = re.match(r"(BLOCKING|WARNING):\s*(.+?)\s*--\s*(.+)", line)
        if not match:
            continue
        severity_raw, claim, reason = match.groups()
        issues.append(
            ReportValidationIssue(
                claim=claim,
                reason=reason,
                severity="blocking" if severity_raw == "BLOCKING" else "warning",
            )
        )
    return issues
