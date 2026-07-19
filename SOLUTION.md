# Portfolio Metrics Extraction -- Solution Notes

A pipeline that extracts standardized metrics from quarterly investor PDFs
across a portfolio of 9 companies and presents them in a format that could
feed a review dashboard or internal report.

---

## 1. How I approached the problem

The core problem is that every portfolio company writes its reports a little
differently: different metric labels, different table shapes, different
sectors, occasional prose-only disclosures, and occasional company-specific
definitions of the "same" metric. A useful solution has to be robust to
that variation without pretending the variations don't exist.

I worked in three passes, each solving a distinct failure mode:

1. **Use an LLM as the primary extractor.** Modern small models (`gpt-4.1-mini`)
   are very good at "find this metric in this short document and quote me
   the line." Trying to anticipate every label phrasing with regex is a
   losing game on a portfolio that grows; an LLM generalizes to new
   phrasings, prose disclosures, and two-column tables with no code
   changes per company.
2. **Pin down identity and definitions before extracting numbers.**
   Two real problems in the corpus: the same company is referred to by
   different names across quarters (`FleetLink` -> `Apex Freight
   Solutions Inc.` after a rebrand), and four companies use the label
   "gross margin" to mean four different things. Before any number gets
   stored, the pipeline maps every name to a stable `company_id` and
   tags every value with a `comparability_flag` that says whether it's
   directly comparable to its peers. A dashboard built on this data
   won't quietly compare apples to oranges.
3. **Guard the LLM aggressively.** LLM false positives in an
   investor-facing dataset are worse than LLM false negatives. Two layers
   of validation sit between the model's output and the file the analyst
   sees. Anything the model can't back up with a verbatim quote from the
   source PDF is dropped on the floor.

The aim is a system that is mostly model-driven (so it scales without code
changes), cheap to run, cheap to audit, and honest about where its numbers
came from.

---

## 2. What I chose to implement and why

### LLM-primary extraction (`llm_extractor.py`)

For each PDF the pipeline makes **one** call to a small chat model
(`gpt-4.1-mini` by default). The prompt asks the model to return, for
every metric in the registry, both the **current period** and **prior
period** values along with a short verbatim **evidence quote** from the
source.

A few design choices that make this a real production primitive instead
of a "just call the API" demo:

1. **Schema-constrained output.** The user prompt enumerates exactly
   which `metric_key`s the model is allowed to return -- it cannot
   invent new metrics, only fill values for metrics the registry
   already knows about. The response is forced to JSON via
   `response_format={"type": "json_object"}` so the pipeline never has
   to parse free-form text. The prompt also injects the registry's
   `known_aliases` for each metric (e.g. `"Cash & Restricted Cash"` for
   `cash_balance`, `"Gross Transaction Revenue"` for `revenue`,
   `"Net Dollar Retention"` for `nrr_pct`) so the model knows which
   real-world labels are equivalent without having to guess.
2. **Conservative prompt with anti-examples.** The system prompt names
   the most common confusions explicitly: *"ARR is NOT 'Recognized
   Revenue'"*, *"NRR is NOT '% from expansion'"*, *"TPV is NOT 'Gross
   Transaction Revenue'"*, *"Completed Shipments means physical
   shipments, NOT customer migrations"*. The model is told to return
   `null` whenever a metric is described in related-but-different
   terms.
3. **Unit handling is pinned, not assumed.** The prompt requires the
   model to either return values fully expanded into base units
   (`16900000`) or as the source-suffixed string (`"16.9M"`, `"$0.91M"`),
   never as a stripped float (`0.91`) that loses the suffix. Percentages
   are returned as the printed number (`73`), not a fraction (`0.73`).
4. **Two-column tables solved for free.** Some companies print the
   prior quarter alongside the current one (`Total Recognized Revenue
   $17.3M $16.1M`). The prompt asks for both slots per metric; the
   pipeline emits a prior-period row whenever the LLM filled the prior
   slot for at least one metric on the page. No layout detection or
   table parsing required.
5. **Single call per PDF, deterministic.** All metrics in one round-trip
   with `temperature=0` and `seed=42`, so re-running the pipeline on the
   same inputs produces the same output. Total LLM cost on the 25-PDF
   corpus is roughly $0.02; total wall-clock is ~8-10 seconds per PDF
   on `gpt-4.1-mini`.
6. **Graceful degradation.** If the `openai` package is missing or
   `OPENAI_API_KEY` isn't set, the LLM layer logs a one-line warning
   and returns `{}`. The pipeline still runs end-to-end and writes its
   output files, just with empty value cells -- so a missing key
   surfaces as a visible "0 values extracted" rather than a crash.

### Two-layer guard before any value is accepted

The model is right most of the time, and wrong in interesting ways the
rest of the time -- it'll occasionally pick up a related-but-different
metric, or invent a clean prior value when the source only showed the
current quarter. Two checks run on every proposed value before it can
land in the output:

1. **Hallucination guard.** Every accepted value must come with an
   `evidence` quote that is a verbatim word-sequence in the source PDF.
   Both sides are first lower-cased and reduced to alphanumeric tokens
   joined by single spaces, so the check is robust to the whitespace
   and punctuation noise `pdfplumber` produces but still catches
   genuinely fabricated quotes. If the evidence isn't actually in the
   document, the value is dropped.
2. **Keyword guard.** The evidence must actually mention this specific
   metric -- either the canonical name / a known alias appears as a
   whole phrase, or at least two distinct non-stopword concept tokens
   from the metric's aliases appear. A single shared word like
   `"revenue"` is not enough, because ARR, Recognized Revenue, NRR, and
   TPV all contain that word. This is what catches semantic mismapping
   (the LLM labelling the wrong number with a similar-sounding metric
   name).

These guards are independent and applied to **both** the current and
prior slots. In practice they fire most often on the prior slot of
single-column reports, where the model occasionally tries to fill a
plausible-looking prior value that isn't actually in the source. Every
drop is logged at INFO level so it's visible in the run output.

### Entity resolver (`entity_resolver.py` + `company_master.yaml`)

The resolver maps the company name parsed from the **PDF filename**
(e.g. `FleetLink`, `ApexFreight`) to one stable `company_id`
(`FLEET_001`), so every quarter for the same company lines up in the
output regardless of how the name was spelled.

The lookup table is `company_master.yaml`: one entry per portfolio
company with a stable `company_id`, canonical name, sector, currency,
and every alias the company has been referred to by.

Matching runs in three passes, cheapest first: **exact** alias match ->
**normalized** (lowercase, strip `Inc.`/`Ltd.`/`Corp.`) -> **fuzzy**
(similarity ratio, threshold 0.82) for typos.

**Rebrand handling** -- a real case in the corpus: FleetLink Logistics
Network rebranded to Apex Freight Solutions Inc. on 1 April 2025.
`FleetLink_Q2_2025.pdf` still uses the old name; `ApexFreight_Q3_2025.pdf`
uses the new one. Both aliases live under the same `FLEET_001` with
`valid_from`/`valid_to` dates, so pre- and post-rebrand quarters stitch
together as one continuous history.

Every match decision is written to `resolution_log.json` for audit.
PDFs that don't resolve are recorded in `failed_files.json` with a
clear action message rather than silently dropped.

### Metric registry (`metric_registry.py` + `metric_registry.yaml`)

A YAML-defined registry is the single source of truth for:

- **Canonical names and aliases.** `"Contracted ARR"`, `"Subscription ARR"`,
  `"End-of-Period ARR"` all resolve to the same `arr` key. These same
  aliases feed the LLM's keyword guard, so the model can't slip a
  related metric in under an ARR label.
- **Per-company overrides.** MediSight's gross margin excludes
  implementation costs, LendBridge's is a completely different concept
  (net interest income minus cost of funds), PeopleFlow's excludes
  customer success, ClearPay's excludes platform-access revenue. Each
  override carries its own `from_date`, `comparability_flag`, and
  human-readable note. A dashboard that ignores these is quietly wrong.
- **Version history.** When a canonical definition changes, historical
  records keep the version that was live when they were extracted.
  Definition changes do not silently restate the past.

The registry runs *after* the LLM, on the raw values. So every output
row carries the right comparability flag for its company-and-period
context, regardless of what the model returned.

### Outputs

Four files, each serving a distinct audience:

| File | Audience | Purpose |
|---|---|---|
| `metrics_long.json` | Engineers / ETL | Source of truth. One row per (company, period, metric). Carries full provenance: `source` (`llm`), `evidence` quote, `schema_version`, `comparability_flag`, `has_company_override`, `note`. |
| `metrics_pivot.csv` | Analyst review | Wide table, one row per (company, period). Analyst-friendly. |
| `resolution_log.json` | Audit | Every entity-resolution decision. |
| `failed_files.json` | Ops | PDFs that failed with reason and action required. |

---

## 3. Metrics I chose and why

Fourteen metrics grouped to cover the portfolio's sectors:

| Category | Metrics | Why |
|---|---|---|
| **Revenue health** | `revenue`, `arr` | Top-line signal. Almost every portfolio company reports at least one of these. |
| **Profitability** | `gross_margin_pct` | The metric with the most company-specific definitions, which is exactly why the registry's comparability flag matters. |
| **Retention** | `nrr_pct`, `logo_churn_pct` | Customer economics. |
| **Operations** | `headcount` | Scale / growth proxy. Often disclosed in commentary rather than a table -- the LLM-primary architecture handles both. |
| **Liquidity** | `cash_balance`, `monthly_net_burn` | Fundraising runway. |
| **Fintech-specific** | `loan_book_gross`, `credit_loss_rate_pct`, `net_interest_margin_pct` | LendBridge-style lenders. |
| **Marketplace / payments** | `take_rate_pct`, `total_payment_volume` | ClearPay-style payment platforms. |
| **Logistics** | `completed_shipments` | FleetLink-style logistics. |

The registry is sector-aware: asking CarbonTrack (an ESG SaaS company)
for `loan_book_gross` returns `None`, which is the correct answer, not
a failure.

---

## 4. Key assumptions

The most important assumptions are listed here; the full list lives in
`docs/Assumptions.txt` and the honest limitations in `docs/flaws.txt`.

1. **Filenames are the source of truth for company and period.** Pattern
   `<Company>_Q<n>_<YYYY>.pdf`. Anything that doesn't match fails entity
   resolution loudly rather than being misfiled.
2. **One PDF per company per quarter.** No de-duplication logic if the
   same file lands in the input folder twice.
3. **PDFs are text-native, not scanned.** `pdfplumber` extracts text
   directly. An OCR fallback (or a vision-capable model) is the natural
   next step but not in scope for the POC.
4. **Reports are English, quarterly, USD or GBP only.** The LLM handles
   either currency natively from the source; downstream FX conversion
   is intentionally out of scope.
5. **The LLM is the only extractor.** No regex fallback; no `--no-llm`
   mode. If the API is unavailable, the pipeline produces an empty
   metrics file (loud warning) rather than degrading silently to a
   partial extraction the analyst can't tell apart from a complete one.
6. **Prior-period values are only emitted when the LLM finds at least
   one prior on the page.** This single check distinguishes two-column
   reports from one-column ones without any layout detection.
7. **Accounting-style negatives like `($0.55M)` for burn are treated as
   negative numbers** when the LLM returns them with a leading sign,
   and as positive (an outflow magnitude) when it returns them
   unsigned. Burn-sign conventions vary across the corpus; the
   convention is consistent within each company.
8. **No FX conversion.** PeopleFlow reports in GBP; others in USD. The
   registry flags this on ARR as `PARTIAL`; the consumer is expected to
   convert.
9. **Fuzzy threshold 0.82 is calibrated for a ~9-company portfolio.**
   Scales to ~50 companies; beyond that it needs to become
   embedding-based.
10. **The company master and metric registry are human-curated YAML.**
    Adding a new portfolio company is a YAML edit + rerun; a new metric
    label seen in the wild gets added to `known_aliases`. This is
    intentional -- it keeps every definition change reviewable in a PR
    rather than buried in code.

---

## 5. Results on the sample corpus (25 PDFs)

| | Count |
|---|---|
| PDFs successfully extracted | **24** |
| PDFs failed | 1 (`Portfolio_Snapshot_Q2_2025.pdf` -- a portfolio rollup, not a single-company report) |
| Records with values | **184** |
| Two-column reports auto-detected | 5 (CarbonTrack, ClearPay, ConstructIQ, PeopleFlow Q2 2025, TalentVault) |
| Comparability-flagged values (PARTIAL / NOT_COMPARABLE) | 20 |
| LLM cost (full corpus) | ~$0.02 |
| End-to-end runtime | ~3.5 minutes |
| Model | `gpt-4.1-mini` (configurable via `--llm-model`) |

A side benefit of pure prose extraction: the Q4 2024 NovaCloud report
restates Q3 2024 NRR as 116% in commentary, while the original Q3 2024
report disclosed 117%. Both rows survive in `metrics_long.json` with
their respective evidence quotes -- a quiet restatement that a
table-only extractor would never have surfaced.

The hallucination + keyword guards fire visibly during a run, mostly
on the prior slots of single-column reports where the model occasionally
proposes a tidy-looking prior value that isn't actually in the source.
Every drop is logged so the analyst can audit the model's behaviour.

A few examples of what the LLM picks up that a label-based regex
ruleset would have missed without per-company tuning:

| PDF | Metric | Value | Source quote |
|---|---|---|---|
| FleetLink Q1 2025 | headcount | 199 | "The team ended the quarter at 199 employees" |
| MediSight Q1 2025 | headcount | 114 | "The company ended the period with 114 employees" |
| NovaCloud Q4 2024 | gross_margin_pct | 76 | "Gross margin came in at 76%, a one-point improvement" |
| NovaCloud Q4 2024 | nrr_pct | 119 | "Net dollar retention on a trailing-twelve-month basis reached 119%" |
| PeopleFlow Q2 2025 | gross_margin_pct | 73 | "Gross Margin was 73% in Q2 2025" |
| ClearPay Q2 2025 | revenue (current + Q1 prior) | 17.3M / 16.1M | "Total Recognized Revenue $17.3M $16.1M" |

Three of these PDFs explicitly flag in their own footnotes that the
metric is in commentary only -- the LLM-primary architecture is solving
a problem the PDFs themselves admit they have:

- `FleetLink_Q1_2025.pdf` footnote (4): *"Headcount of 199 at Q1 2025
  period end is disclosed in commentary; not tabled this quarter."*
- `MediSight_Q1_2025.pdf` footnote (2): *"Headcount of 114 is disclosed
  in commentary; not separately tabled this quarter."*
- `PeopleFlow_Q2_2025.pdf` footnote (3): *"Gross Margin of 73% is
  discussed in commentary; not separately tabled this period."*

---

## 6. Quick Start

All commands are run from the project root.

**Install dependencies:**

```bash
pip install -r requirements.txt
```

**Provide your OpenAI key.** Either via a `.env` file at the project
root (recommended) or via a shell export -- the script reads both, with
shell exports taking precedence:

```bash
# Option A: .env file at project root (auto-loaded by the script)
echo 'OPENAI_API_KEY=sk-...' > .env

# Option B: shell export (overrides .env if both are set)
export OPENAI_API_KEY=sk-...
```

**Run the pipeline:**

```bash
python3 src/extract_metrics_v2.py \
    --input  data/Intermediate \
    --output output
```

Optionally swap the model (defaults to `gpt-4.1-mini`):

```bash
python3 src/extract_metrics_v2.py \
    --input  data/Intermediate \
    --output output \
    --llm-model gpt-4.1
```

If no API key is set, the pipeline runs end-to-end but the LLM layer
logs a warning and returns no values -- the output files are written
empty, which is the correct loud-failure mode.

**Run the tests:**

```bash
python3 tests/test_entity_resolver.py
python3 tests/test_metric_registry.py
```

---

## 7. File map

```
.
|-- SOLUTION.md                          this file -- the submission
|-- requirements.txt                     pinned deps (pdfplumber, pyyaml, openai, python-dotenv)
|-- .env                                 OPENAI_API_KEY (gitignored)
|-- .gitignore
|
|-- src/
|   |-- extract_metrics_v2.py            main pipeline (LLM call, two-column emit, writers)
|   |-- entity_resolver.py               three-pass company name resolution + audit log
|   |-- metric_registry.py               canonical/aliases/version/overrides loader
|   `-- llm_extractor.py                 LLM call + hallucination + keyword guards
|
|-- config/
|   |-- company_master.yaml              canonical companies + aliases + currency
|   `-- metric_registry.yaml             metric definitions, aliases, overrides
|
|-- tests/
|   |-- test_entity_resolver.py          all three resolution passes + fail-loud cases
|   `-- test_metric_registry.py          aliases, overrides, versioning, sector gating
|
|-- docs/
|   |-- Assumptions.txt                  full list of POC scoping assumptions
|   `-- flaws.txt                        honest list of known limitations + fixes
|
|-- data/                                input PDFs (Intermediate/ + the challenge brief)
|
|-- output/                              metrics_long.json, metrics_pivot.csv,
|                                        resolution_log.json, failed_files.json
|
`-- future_work/                         IngestionStore for restatement tracking
                                         (built, tested, deferred to keep POC focused)
```

---

## 8. What I would build next

In priority order, if this were to become a production tool:

1. **Structured output via `response_format=json_schema`.** Today the
   pipeline asks for free-form JSON and the response_format only
   guarantees it parses. A strict JSON schema (Pydantic-defined)
   guarantees the *shape*, eliminates an entire class of "model
   skipped a metric_key" bugs, and lets the SDK do the validation
   instead of the validator function.
2. **Vision input for image-only PDFs.** Several real-world reports
   are PDFs of scanned slides where `pdfplumber` returns nothing.
   `gpt-4.1-mini` is multimodal -- swap text input for the page image
   when extracted text is suspiciously short. This subsumes a separate
   OCR step entirely.
3. **Per-metric confidence scores.** Ask the model for a confidence
   value alongside each extracted number. Surface anything below a
   threshold to a human review queue rather than auto-accepting it.
   Cheap to add (a few prompt lines + a column in the output) and
   directly addresses the "what should an analyst look at first?"
   question.
4. **Few-shot examples for the gnarly metrics.** ARR vs Recognized
   Revenue, TPV vs Gross Transaction Revenue, NRR vs % from expansion
   are the cases the keyword guard catches today. A few in-prompt
   examples would catch them at the model layer instead of the
   validator -- fewer drops, less work for the guards.
5. **Re-enable the `IngestionStore`.** Track restatements (PeopleFlow
   Q1 2025 revenue 4.7M -> 4.6M is a real example in the corpus).
   Today a rerun silently overwrites; the restatement history is lost.
6. **FX conversion.** Join an FX rate table keyed on `(currency,
   period)` and add an explicit `value_usd` column.
7. **Pytest + CI.** The current tests are runnable scripts that print
   check-marks; convert them to pytest so CI can fail a PR.
8. **Embedding-based entity resolution** once the portfolio crosses
   ~50 companies (fuzzy at 0.82 will start colliding).
9. **Database backing for the registry + small CRUD UI** for the deal
   team so adding a company doesn't require a code PR.
10. **Swap OpenAI direct for Azure OpenAI** for contractual data
    isolation in a regulated environment. The LLM abstraction is thin
    on purpose -- it's a ~5-line change in one file.
