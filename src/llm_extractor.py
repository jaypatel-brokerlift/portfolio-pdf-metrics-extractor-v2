"""
llm_extractor.py
================
Primary extraction layer. Single LLM call per PDF returns every requested
metric for both current and prior period (when both are disclosed in the
source).

Two-layer validation guards every accepted value (applied independently to
the current and prior slots):

  (1) Hallucination guard -- evidence must be a verbatim word-sequence from
      the source PDF text (whitespace + punctuation normalized on both sides).
      Catches invented numbers and paraphrased quotes.

  (2) Keyword guard -- evidence must mention this specific metric (full alias
      phrase, OR >=2 distinct concept tokens). Catches semantic mismapping,
      e.g. labelling 'Recognized Revenue' as ARR.

Graceful degradation:
  - openai package not installed -> returns {}, pipeline keeps running with
    empty extraction results.
  - OPENAI_API_KEY not set       -> returns {}, same as above.
  - API call failure of any kind -> returns {}, logged as a warning.

Public surface:
    llm_extract_all(pdf_text, all_metrics, model="gpt-4.1-mini")
        -> {metric_key: {"current": {"value": float, "evidence": str} or None,
                         "prior":   {"value": float, "evidence": str} or None}}
"""

import json
import logging
import os
import re

logger = logging.getLogger(__name__)


_SYSTEM_PROMPT = (
    "You extract specific financial / operating metrics from quarterly "
    "investor reports. Each report covers ONE company.\n\n"
    "CRITICAL RULES:\n"
    "  1. Only return values explicitly stated in the source text.\n"
    "  2. Never compute, infer, or estimate. If unclear, return null.\n"
    "  3. Be CONSERVATIVE about metric identity. Many metrics sound similar "
    "but measure DIFFERENT things. If the source describes a related-but-"
    "different concept, return null. Examples often confused:\n"
    "     - Annual Recurring Revenue (ARR) is NOT 'Recognized Revenue' or "
    "'Total Revenue'. Only fill ARR when the source literally says ARR or "
    "'annual recurring revenue'.\n"
    "     - Net Revenue Retention (NRR) is NOT '% of revenue from expansion' "
    "or '% of ARR from existing customers'. NRR has a specific formula.\n"
    "     - Total Payment Volume (TPV) is NOT 'Gross Transaction Revenue' or "
    "any other revenue line. TPV is the gross $ flowing through a payment "
    "platform.\n"
    "     - Completed Shipments means physical/logistical shipments, NOT "
    "customer migrations, deployments, or sign-ups.\n"
    "  4. For each metric, return BOTH current period and prior period. "
    "Prior is filled ONLY if both periods appear side-by-side in the source "
    "(typically a two-column table). If only the current period is present, "
    "set prior to null. Example: if the source contains the line "
    "'Total Recognized Revenue $17.3M $16.1M' under a header 'Q2 2025 "
    "Q1 2025', then current.value='17.3M' and prior.value='16.1M', and "
    "BOTH evidence quotes should be the full source line (or close to it) "
    "so the verifier can find them. Apply this to EVERY metric where the "
    "report shows two columns -- do not selectively skip metrics.\n"
    "  5. For every non-null value, include a short verbatim quote from the "
    "source where the value appears.\n"
    "  6. Return numbers in ONE of two ways. Be consistent with the source:\n"
    "     - Fully expanded base units: 16900000, 4500000, -980000, 73, 3.8.\n"
    "     - String with the source's unit suffix preserved: '16.9M', "
    "'$0.91M', '258M', '1.07M', '73%', '3.8%'.\n"
    "     NEVER strip the unit suffix and return a bare small number. If "
    "the source says '$0.91M', return either '0.91M' or 910000, NOT 0.91.\n"
    "     Percentages should be returned as the printed number (73, 3.8), "
    "NOT as a fraction (0.73, 0.038).\n"
    "  7. Reply ONLY with a JSON object. Schema is given in the user prompt."
)


# Generic words that appear across many metric names; stripped before token
# matching. Kept short on purpose -- only words that are genuinely shared.
_STOPWORDS = {
    "a", "an", "the", "of", "to", "in", "on", "for", "by", "or", "as", "at",
    "and", "with", "from", "that", "this", "is", "be",
    "total", "average", "effective", "annual", "quarterly", "monthly",
    "period", "ended", "end", "current", "prior", "new",
    "rate", "ratio", "pct", "percent",
}
_LETTERS_RE = re.compile(r"[a-z]+")


def llm_extract_all(pdf_text, all_metrics, model="gpt-4.1-mini"):
    """
    Args:
        pdf_text: full text of the PDF.
        all_metrics: list of MetricDefinition-like objects with attrs
            metric_key, canonical_name, unit, definition_used, known_aliases.
        model: OpenAI chat model name.

    Returns:
        {metric_key: {"current": {"value": float, "evidence": str} or None,
                      "prior":   {"value": float, "evidence": str} or None}}
        Only validated entries are kept. Returns {} on any failure.
    """
    if not all_metrics:
        return {}

    try:
        from openai import OpenAI
    except ImportError:
        logger.warning("openai package not installed; skipping LLM extraction.")
        return {}

    if not os.getenv("OPENAI_API_KEY"):
        logger.warning("OPENAI_API_KEY not set; skipping LLM extraction.")
        return {}

    client = OpenAI()
    user_prompt = _build_prompt(pdf_text, all_metrics)

    try:
        resp = client.chat.completions.create(
            model=model,
            temperature=0,
            seed=42,
            max_tokens=4000,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user",   "content": user_prompt},
            ],
        )
        raw = json.loads(resp.choices[0].message.content)
    except Exception as e:
        logger.warning(f"LLM call failed ({type(e).__name__}): {e}")
        return {}

    return _validate(raw, pdf_text, all_metrics)


# ---- Internals -------------------------------------------------------------

def _build_prompt(pdf_text, all_metrics):
    # Each metric line gives the model: canonical name, unit, description,
    # AND the full alias list. The aliases are how every portfolio company
    # actually labels the metric in their own deck (e.g. "Gross Transaction
    # Revenue", "Platform Revenue", "Cash & Restricted Cash"). Without them
    # the model has to guess which labels are equivalent, and it'll be
    # over-conservative.
    def _line(m):
        aliases = ", ".join(f'"{a}"' for a in (m.known_aliases or []) if a)
        alias_part = f" Source labels seen for this metric: {aliases}." if aliases else ""
        return (
            f"  - {m.metric_key} ({m.canonical_name}, unit={m.unit}): "
            f"{m.definition_used or '(no description)'}"
            f"{alias_part}"
        )
    schema = "\n".join(_line(m) for m in all_metrics)
    return (
        f"Metrics to extract:\n{schema}\n\n"
        f"Source text:\n```\n{pdf_text}\n```\n\n"
        f"Return JSON shaped EXACTLY like this, including EVERY metric_key "
        f"listed above:\n"
        f"{{\n"
        f'  "<metric_key>": {{\n'
        f'    "current": {{"value": <number|string|null>, "evidence": "<verbatim quote or empty>"}},\n'
        f'    "prior":   {{"value": <number|string|null>, "evidence": "<verbatim quote or empty>"}}\n'
        f"  }},\n"
        f"  ...\n"
        f"}}\n"
        f"If a metric is not present in the source, set both current and "
        f"prior to {{\"value\": null, \"evidence\": \"\"}}."
    )


def _validate(raw, pdf_text, all_metrics):
    """
    Apply hallucination + keyword guards independently to current and prior
    slots. A slot survives only if both guards pass and the value is parsable.
    """
    by_key     = {m.metric_key: m for m in all_metrics}
    # Word-sequence view of the source: lowercase, alphanumeric tokens joined
    # by single spaces. Robust to PDF line-wraps, double spaces, and the
    # LLM's tendency to tidy punctuation at quote boundaries.
    text_words = " ".join(re.findall(r"\w+", pdf_text.lower()))
    out = {}

    for key, entry in (raw or {}).items():
        mdef = by_key.get(key)
        if mdef is None or not isinstance(entry, dict):
            continue

        out_entry = {"current": None, "prior": None}
        for slot in ("current", "prior"):
            slot_data = entry.get(slot)
            if not isinstance(slot_data, dict):
                continue
            value    = slot_data.get("value")
            evidence = (slot_data.get("evidence") or "").strip()
            if value is None or not evidence:
                continue

            # (1) hallucination guard
            evidence_words = " ".join(re.findall(r"\w+", evidence.lower()))
            if not evidence_words or evidence_words not in text_words:
                logger.info(f"LLM dropped {key!r}/{slot}: evidence not in source.")
                continue

            # (2) keyword guard
            if not _keyword_guard(evidence, mdef):
                logger.info(
                    f"LLM dropped {key!r}/{slot}: evidence doesn't mention the "
                    f"metric ({mdef.canonical_name!r}). evidence={evidence[:80]!r}"
                )
                continue

            normalized = _normalize_value(value)
            if normalized is None:
                continue
            out_entry[slot] = {"value": normalized, "evidence": evidence}

        if out_entry["current"] is not None or out_entry["prior"] is not None:
            out[key] = out_entry

    return out


def _keyword_guard(evidence, mdef):
    """
    Verify evidence is plausibly about THIS metric (not a related-but-different
    one). Passes if any of:
      (a) The canonical_name or any alias appears in evidence as a whole
          word/phrase.
      (b) >=2 distinct non-stopword tokens from canonical/aliases appear in
          evidence.
    Single shared tokens like 'revenue' alone are NOT enough -- multiple
    metrics (ARR, Revenue, NRR, TPV) all contain the word 'revenue'.
    """
    e = evidence.lower()
    aliases = [a.strip() for a in (mdef.known_aliases or [])]
    phrases = [mdef.canonical_name, *aliases]

    # (a) any canonical/alias appears as a whole word/phrase
    for p in phrases:
        clean = p.lower().rstrip(" %").strip()
        if clean and re.search(rf"\b{re.escape(clean)}\b", e):
            return True

    # (b) >= 2 distinct non-stopword token hits
    tokens = set()
    for phrase in phrases:
        for w in _LETTERS_RE.findall(phrase.lower()):
            if len(w) >= 3 and w not in _STOPWORDS:
                tokens.add(w)
    hits = sum(1 for t in tokens if re.search(rf"\b{re.escape(t)}\b", e))
    return hits >= 2


def _normalize_value(v):
    """Accept floats, ints, or strings like '16.9M' / '5,500,000' / '$316M' / '73%'."""
    if isinstance(v, (int, float)):
        return float(v)
    if not isinstance(v, str):
        return None
    s = v.strip().replace("$", "").replace("\xa3", "").replace(",", "").replace("%", "")
    mult = 1
    if   s.upper().endswith("M"): mult, s = 1_000_000,    s[:-1]
    elif s.upper().endswith("B"): mult, s = 1_000_000_000, s[:-1]
    elif s.upper().endswith("K"): mult, s = 1_000,        s[:-1]
    try:
        return round(float(s) * mult, 2)
    except (ValueError, TypeError):
        return None
