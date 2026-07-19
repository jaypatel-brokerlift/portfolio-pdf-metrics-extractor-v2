# Future Work — Append-Only Ingestion Store

Deliberately scoped *out* of the crawl-phase pipeline to keep the demo tight.
Both files here are working code with passing tests — the only reason they
aren't wired in is that a 1–2 hour POC didn't need the durability story yet.

## What's here

- `ingestion_store.py` — append-only fact store keyed by
  `(company_id, period, metric_key)`. Writes to `facts.jsonl` (never edited)
  and emits a per-run change log (`NEW` / `RESTATED` / `VANISHED` / `UNCHANGED`)
  with deltas.
- `test_ingestion_store.py` — 8 test groups including the literal PeopleFlow
  Q1 2025 revenue restatement (4.7M ? 4.6M) from the source PDF's footnote.

## Why it matters (the 30-second pitch if asked)

Today the pipeline overwrites `metrics_long.json` on every run. That's fine
for a POC, but the moment a portfolio company restates a prior quarter
(PeopleFlow already does this in their Q2 2025 footnote), an overwrite
silently mutates history. The store fixes that:

- Every record ever ingested lives in `facts.jsonl` forever.
- A `latest_view` reduces by newest `ingested_at` per cell — that's what a
  dashboard reads.
- A change log per run tells auditors exactly what moved and by how much.

## How to wire it back in

In `extract_metrics_v2.py`, after building `long_records`:

```python
from future_work.ingestion_store import IngestionStore, _make_run_id

store      = IngestionStore(Path(output_dir) / "ingestion")
change_log = store.record_run(records=long_records,
                              run_id=_make_run_id())
(Path(output_dir) / "change_log.json").write_text(
    json.dumps(change_log.to_dict(), indent=2, default=str))
```

Five lines. The rest of the pipeline doesn't change.
