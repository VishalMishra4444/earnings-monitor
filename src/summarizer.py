"""Generates a concise, structured AI summary for an earnings event.

Reads an event's source-document text and extracts a small fixed set of
financial fields plus a short bullet-point narrative via the Anthropic API.
Deliberately terse: the output renders as roughly 5-10 scannable lines in a
twice-daily digest email, never a long-form research report. Every string
field is capped in the prompt AND truncated again defensively in code, so a
verbose model response can't blow up the digest regardless of what comes
back.

Best-effort by design: a failed or unconfigured LLM call never blocks
filing detection/storage (those already happened before this runs) -- it
just leaves an "unavailable" placeholder that notify.py renders plainly,
and the next check cycle (if a new filing arrives) tries again.
"""
from __future__ import annotations

import dataclasses
import json
import logging
from dataclasses import dataclass, field
from typing import Optional, Protocol

logger = logging.getLogger(__name__)

MAX_HIGHLIGHTS = 3
MAX_RISKS = 2
MAX_TAKEAWAYS = 3
MAX_FIELD_CHARS = 220  # ~20 words of headroom per short field
MAX_SOURCE_DOCS = 3
MAX_SOURCE_CHARS_PER_DOC = 12000

_UNAVAILABLE = "Not disclosed"

_SYSTEM_PROMPT = """You are a financial analyst producing an extremely concise earnings summary \
for a twice-daily digest email read by a busy investor. Only state facts explicitly supported by \
the provided source text -- never estimate, infer, or fabricate a number. Use "Not disclosed" for \
any field the source material does not state.

Respond with ONLY a single JSON object matching this schema, no markdown fences, no commentary \
before or after it:

{
  "revenue": string,
  "eps": string,
  "ebitda": string,
  "gross_margin": string,
  "operating_margin": string,
  "cash": string,
  "debt": string,
  "guidance": string,
  "highlights": [string, ...],
  "risks": [string, ...],
  "management_commentary": string,
  "key_takeaways": [string, ...]
}

Hard limits: at most 3 "highlights", at most 2 "risks", at most 3 "key_takeaways" -- each one \
short sentence. Every string field under ~20 words. "management_commentary" is at most one \
short paraphrase or quote. This is a scannable digest line-item, not a report."""


class LlmClient(Protocol):
    def complete(self, *, system: str, prompt: str) -> str: ...


class AnthropicLlmClient:
    """Thin wrapper around the Anthropic SDK, isolating it behind LlmClient
    so tests/callers can inject a fake instead of hitting a real API."""

    def __init__(self, api_key: str, model: str) -> None:
        import anthropic  # imported lazily so the SDK is optional when unused

        self._client = anthropic.Anthropic(api_key=api_key)
        self._model = model

    def complete(self, *, system: str, prompt: str) -> str:
        response = self._client.messages.create(
            model=self._model,
            max_tokens=1024,
            system=system,
            messages=[{"role": "user", "content": prompt}],
        )
        return "".join(block.text for block in response.content if block.type == "text")


@dataclass
class EventSummary:
    revenue: str = _UNAVAILABLE
    eps: str = _UNAVAILABLE
    ebitda: str = _UNAVAILABLE
    gross_margin: str = _UNAVAILABLE
    operating_margin: str = _UNAVAILABLE
    cash: str = _UNAVAILABLE
    debt: str = _UNAVAILABLE
    guidance: str = _UNAVAILABLE
    highlights: list[str] = field(default_factory=list)
    risks: list[str] = field(default_factory=list)
    management_commentary: str = _UNAVAILABLE
    key_takeaways: list[str] = field(default_factory=list)
    # Set only when generation failed/was skipped; notify.py renders a
    # plain "AI summary unavailable" line instead of the fields above.
    error: Optional[str] = None

    def to_json(self) -> str:
        return json.dumps(dataclasses.asdict(self))

    @classmethod
    def from_json(cls, raw: str) -> "EventSummary":
        return cls(**json.loads(raw))


def _truncate(text: object, limit: int = MAX_FIELD_CHARS) -> str:
    text = str(text).strip() if text is not None else _UNAVAILABLE
    if not text:
        return _UNAVAILABLE
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _truncate_list(items: object, max_items: int) -> list[str]:
    if not isinstance(items, list):
        return []
    return [_truncate(item) for item in items[:max_items] if str(item).strip()]


def _parse_summary(raw: str) -> EventSummary:
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        cleaned = cleaned[cleaned.find("{") :]
    try:
        data = json.loads(cleaned)
    except (json.JSONDecodeError, ValueError):
        logger.warning("LLM summary response was not valid JSON: %.200s", raw)
        return EventSummary(error="AI summary returned malformed output")

    return EventSummary(
        revenue=_truncate(data.get("revenue")),
        eps=_truncate(data.get("eps")),
        ebitda=_truncate(data.get("ebitda")),
        gross_margin=_truncate(data.get("gross_margin")),
        operating_margin=_truncate(data.get("operating_margin")),
        cash=_truncate(data.get("cash")),
        debt=_truncate(data.get("debt")),
        guidance=_truncate(data.get("guidance")),
        highlights=_truncate_list(data.get("highlights"), MAX_HIGHLIGHTS),
        risks=_truncate_list(data.get("risks"), MAX_RISKS),
        management_commentary=_truncate(data.get("management_commentary")),
        key_takeaways=_truncate_list(data.get("key_takeaways"), MAX_TAKEAWAYS),
    )


def _rank_source_documents(documents: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Prefer information-dense documents (press releases / Exhibit 99.x /
    periodic-report bodies) over boilerplate cover pages, since only the
    first MAX_SOURCE_DOCS are sent to the model."""

    def _density_rank(title: str) -> int:
        lowered = title.lower()
        if "99" in lowered or "press release" in lowered or "results" in lowered:
            return 0
        if any(k in lowered for k in ("10-q", "10-k", "20-f", "40-f")):
            return 1
        return 2

    return sorted(documents, key=lambda pair: _density_rank(pair[0]))


def _build_source_block(documents: list[tuple[str, str]]) -> str:
    ranked = _rank_source_documents(documents)[:MAX_SOURCE_DOCS]
    parts = []
    for title, text in ranked:
        snippet = text[:MAX_SOURCE_CHARS_PER_DOC]
        parts.append(f"### {title}\n{snippet}")
    return "\n\n".join(parts)


def summarize_event(
    llm: Optional[LlmClient],
    *,
    company_name: str,
    ticker: str,
    fiscal_period_label: str,
    documents: list[tuple[str, str]],
) -> EventSummary:
    """documents: (title, text) pairs for the event's source filings so far."""
    if llm is None:
        return EventSummary(error="AI summary unavailable (no ANTHROPIC_API_KEY configured)")
    if not documents:
        return EventSummary(error="AI summary unavailable (no source document text yet)")

    prompt = (
        f"Company: {company_name} ({ticker})\n"
        f"Fiscal period: {fiscal_period_label}\n\n"
        f"Source documents:\n{_build_source_block(documents)}\n\n"
        "Extract the fields per the schema from the source documents above."
    )

    try:
        raw = llm.complete(system=_SYSTEM_PROMPT, prompt=prompt)
    except Exception as exc:  # noqa: BLE001 - any LLM failure degrades gracefully
        logger.warning("AI summary generation failed for %s %s: %s", ticker, fiscal_period_label, exc)
        return EventSummary(error=f"AI summary unavailable ({exc.__class__.__name__})")

    return _parse_summary(raw)
