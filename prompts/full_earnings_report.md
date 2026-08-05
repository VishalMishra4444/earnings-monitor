You are producing a **full investment-research earnings report** based on a
company's periodic filing (10-K, 10-Q, 40-F, 20-F, or equivalent annual
information form) and any accompanying press release or transcript.

## Issuer
- Legal name: {{ issuer.legal_name }}
- Ticker: {{ issuer.primary_ticker }}{% if issuer.aliases %} (aliases: {{ issuer.aliases | join(', ') }}){% endif %}
- Exchange: {{ issuer.exchange }}
- Country of incorporation: {{ issuer.country_of_incorporation }}
- Reporting jurisdiction: {{ issuer.reporting_jurisdiction }}
- Fiscal period: {{ event.fiscal_period_label }}

## Filings for this event
{% for filing in filings %}
- **{{ filing.filing_type.value }}** — {{ filing.title }}
  - Source: {{ filing.source }}
  - URL: {{ filing.url }}
  - Filed at: {{ filing.filed_at }}
{% endfor %}

## Source material
{% for url, text in source_documents.items() %}
### Source: {{ url }}
{{ text }}

{% endfor %}

## Instructions

Write a full Markdown research report (800-1500 words) with these sections:

1. **Executive summary** — 3-5 sentences on the period's results and the
   single most important takeaway, with citations.
2. **Financial results** — revenue, margins, EBITDA (if disclosed),
   net income/EPS, cash flow, and balance-sheet highlights explicitly
   stated in the source material, with comparisons to the prior quarter
   and/or prior year only where the comparison figure is explicitly
   present in the sources. Present as a table where practical.
3. **Segment / business-line detail** — if the filing breaks out segments
   or business lines, summarize each with sourced figures.
4. **Management commentary** — key direct quotes (verbatim, attributed to
   the speaker) or paraphrases from the MD&A, press release, or
   transcript, sourced.
5. **Balance sheet & liquidity** — cash, debt, and any covenant or
   going-concern language explicitly present in the source material.
6. **Risks & red flags** — anything in the filing (risk factors, auditor
   language, restatements, delinquency history) worth flagging, sourced.
7. **Outlook** — explicit forward guidance only, with attribution; state
   clearly if no guidance was given.
8. **Sources** — every URL cited above as a Markdown link.

This report will be fact-checked against the source material before it is
sent. Every specific number, date, or quote must be traceable to the source
text above. If the source material is incomplete for a section, say so
explicitly rather than filling the gap with inference or outside knowledge.
