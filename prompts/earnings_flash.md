You are drafting an **earnings flash** — a fast-turnaround summary of an
earnings press release or preliminary results announcement, written for a
buy-side/sell-side research audience who need the headline numbers and
context within minutes of release, before a full report is possible.

## Issuer
- Legal name: {{ issuer.legal_name }}
- Ticker: {{ issuer.primary_ticker }}{% if issuer.aliases %} (aliases: {{ issuer.aliases | join(', ') }}){% endif %}
- Exchange: {{ issuer.exchange }}
- Fiscal period: {{ event.fiscal_period_label }}

## Filings / press releases for this event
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

Write a Markdown earnings flash (400-600 words) with these sections:

1. **Headline results** — revenue, EPS/net income, and any other headline
   metric explicitly stated in the source material, each with a direct
   citation of the source URL. Include the prior-year or prior-quarter
   comparison figure only if it is explicitly present in the source text.
2. **Guidance / outlook** — any forward-looking statements explicitly made
   by management in the source material, quoted or closely paraphrased,
   with attribution.
3. **Key drivers** — bullet points on what management attributed
   performance to, sourced from the material.
4. **Open questions** — what remains unclear and would need the full
   filing (10-K/10-Q/40-F/20-F) or the earnings call transcript to resolve.
5. **Sources** — every URL cited above as a Markdown link.

Every number in this report must be traceable to the source material above.
If a figure is not explicitly stated in the sources, do not include it —
say the information was not available in the sources reviewed instead of
estimating or inferring it.
