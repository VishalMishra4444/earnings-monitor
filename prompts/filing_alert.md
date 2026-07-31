You are drafting a short **filing alert** — a same-day notice that a new
regulatory filing has been detected for a company we monitor, before a full
earnings analysis is possible (e.g. an 8-K/6-K item announcing an earnings
date, a preliminary announcement, or a filing whose substance hasn't been
fully digested yet).

## Issuer
- Legal name: {{ issuer.legal_name }}
- Ticker: {{ issuer.primary_ticker }}{% if issuer.aliases %} (aliases: {{ issuer.aliases | join(', ') }}){% endif %}
- Exchange: {{ issuer.exchange }}
- Fiscal period: {{ event.fiscal_period_label }}

## New filing(s) detected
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

Write a concise Markdown filing alert (under 300 words) with these sections:

1. **Headline** — one line stating what was filed and when.
2. **What we know** — bullet points of concrete, sourced facts from the
   filing text above. If the filing text does not contain enough detail to
   say anything substantive, say so explicitly rather than speculating.
3. **What to watch for** — what a fuller earnings report/analysis will need
   to cover once more filings arrive (e.g. the actual results filing).
4. **Sources** — list every URL cited above as a Markdown link.

Do not fabricate financial figures, guidance, or commentary not present in
the source material above.
