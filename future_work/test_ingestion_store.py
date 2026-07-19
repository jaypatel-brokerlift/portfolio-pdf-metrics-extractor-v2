"""
test_ingestion_store.py
========================
Exercises the append-only ingestion store against the exact scenarios a
data-infra lead will ask about:

  1. First ingestion records NEW for everything; no RESTATED, no VANISHED.
  2. Re-ingesting identical records = every row UNCHANGED. Idempotent.
  3. The PeopleFlow Q1 2025 restatement (4.7M -> 4.6M, per PeopleFlow's own
     Q2 2025 footnote) lands as a single RESTATED change with both records
     preserved in history.
  4. A VANISHED change when a regex stops finding a previously-extracted value.
  5. History for one cell returns every record ever written, oldest first.
  6. Multiple runs -> the store retains one row per (run, cell), never drops.
  7. sha256 hashing detects "new PDF" vs "same PDF" (restatement vs re-extract).

Runs against a temp directory so it doesn't touch your real store.
"""

import json
import shutil
import tempfile
from pathlib import Path

from ingestion_store import IngestionStore, sha256_file

PASS = "\u2705"
FAIL = "\u274c"
SEP  = "-" * 64


def check(label, condition):
    print(f"  {PASS if condition else FAIL}  {label}")
    return bool(condition)


tmp = Path(tempfile.mkdtemp(prefix="portfolio_store_test_"))
print(f"\n{'='*64}")
print("  Ingestion Store - Test Suite")
print(f"{'='*64}")
print(f"Temp store: {tmp}\n")


# ---------------------------------------------------------------------------
# Fixture: a tiny portfolio of (company, period, metric, value) tuples,
# mirroring the long-format records the real pipeline produces.
# ---------------------------------------------------------------------------
def mk(company_id, period, metric_key, value, source_file, extra=None):
    r = {
        "company_id":       company_id,
        "period":           period,
        "metric_key":       metric_key,
        "value":            value,
        "source_file":      source_file,
        "schema_version":   1,
    }
    if extra:
        r.update(extra)
    return r


# -------- TEST 1: First ingestion -> everything is NEW ---------------------
print("TEST 1: First ingestion -> NEW for everything, nothing else")
print(SEP)

store = IngestionStore(str(tmp / "run"))

run1_records = [
    # PeopleFlow's originally-filed Q1 2025 number, before restatement.
    mk("PEOP_001", "Q1 2025", "revenue",          4.7,   "PeopleFlow_Q1_2025.pdf"),
    mk("PEOP_001", "Q1 2025", "arr",              19.8,  "PeopleFlow_Q1_2025.pdf"),
    mk("PEOP_001", "Q1 2025", "headcount",        90,    "PeopleFlow_Q1_2025.pdf"),
    mk("NOVA_001", "Q2 2025", "revenue",          8.4,   "NovaCloud_Q2_2025.pdf"),
    mk("MEDI_001", "Q2 2025", "gross_margin_pct", 77.0,  "MediSight_Q2_2025.pdf"),
]
log1 = store.record_run(run1_records, run_id="run-001",
                        ingested_at="2025-04-01T10:00:00Z")

check(f"n_new = 5           (got: {log1.n_new})",       log1.n_new == 5)
check(f"n_restated = 0      (got: {log1.n_restated})",  log1.n_restated == 0)
check(f"n_vanished = 0      (got: {log1.n_vanished})",  log1.n_vanished == 0)
check(f"n_unchanged = 0     (got: {log1.n_unchanged})", log1.n_unchanged == 0)
check(f"facts.jsonl has 5 rows",
      sum(1 for _ in store.iter_facts()) == 5)
print()


# -------- TEST 2: Re-ingesting identical records -> UNCHANGED --------------
print("TEST 2: Idempotent re-ingestion -> every row UNCHANGED")
print(SEP)

log2 = store.record_run(run1_records, run_id="run-002",
                        ingested_at="2025-04-02T10:00:00Z")

check(f"n_unchanged = 5     (got: {log2.n_unchanged})", log2.n_unchanged == 5)
check(f"n_new = 0           (got: {log2.n_new})",       log2.n_new == 0)
check(f"n_restated = 0      (got: {log2.n_restated})",  log2.n_restated == 0)
check(f"facts.jsonl has 10 rows (5 per run x 2 runs)",
      sum(1 for _ in store.iter_facts()) == 10)
check("latest_view still has exactly 5 keys (no key duplication)",
      len(store.latest_view()) == 5)
print()


# -------- TEST 3: The PeopleFlow restatement --------------------------------
print("TEST 3: PeopleFlow Q1 2025 revenue restated 4.7M -> 4.6M")
print(SEP)

# This is the exact scenario from PeopleFlow's Q2 2025 footnote (2):
#   "Q1 2025 Quarterly Revenue has been restated from 4.7M to 4.6M to reflect
#    the reversal of a contract modification..."
# The same source file name carries the corrected number in this run -
# a reissue of the Q1 report.
restated_records = [
    mk("PEOP_001", "Q1 2025", "revenue",          4.6,   "PeopleFlow_Q1_2025.pdf"),  # RESTATED
    mk("PEOP_001", "Q1 2025", "arr",              19.8,  "PeopleFlow_Q1_2025.pdf"),  # unchanged
    mk("PEOP_001", "Q1 2025", "headcount",        90,    "PeopleFlow_Q1_2025.pdf"),  # unchanged
    mk("NOVA_001", "Q2 2025", "revenue",          8.4,   "NovaCloud_Q2_2025.pdf"),   # unchanged
    mk("MEDI_001", "Q2 2025", "gross_margin_pct", 77.0,  "MediSight_Q2_2025.pdf"),   # unchanged
]
log3 = store.record_run(restated_records, run_id="run-003",
                        ingested_at="2025-04-10T10:00:00Z")

check(f"n_restated = 1      (got: {log3.n_restated})",  log3.n_restated == 1)
check(f"n_unchanged = 4     (got: {log3.n_unchanged})", log3.n_unchanged == 4)
check(f"n_new = 0           (got: {log3.n_new})",       log3.n_new == 0)

restatement = [c for c in log3.changes if c.change_type == "RESTATED"][0]
check(f"RESTATED is PEOP_001 revenue  (got: {restatement.company_id} {restatement.metric_key})",
      restatement.company_id == "PEOP_001" and restatement.metric_key == "revenue")
check(f"previous_value = 4.7  (got: {restatement.previous_value})",
      restatement.previous_value == 4.7)
check(f"new_value = 4.6       (got: {restatement.new_value})",
      restatement.new_value == 4.6)
check(f"previous_run_id = run-002  (got: {restatement.previous_run_id})",
      restatement.previous_run_id == "run-002")
check(f"delta = -0.1          (got: {restatement.delta})",
      abs(restatement.delta - (-0.1)) < 1e-9)
check(f"delta_pct approx -2.13 (got: {restatement.delta_pct})",
      restatement.delta_pct is not None
      and abs(restatement.delta_pct - (-2.1277)) < 0.01)

# Latest view must now show 4.6, not 4.7.
latest = store.latest_view()
latest_rev = latest[("PEOP_001", "Q1 2025", "revenue")]
check(f"latest_view PEOP_001 Q1 revenue = 4.6  (got: {latest_rev['value']})",
      latest_rev["value"] == 4.6)
check(f"latest_view row came from run-003      (got: {latest_rev['run_id']})",
      latest_rev["run_id"] == "run-003")

# But the full history MUST retain both values.
hist = store.history("PEOP_001", "Q1 2025", "revenue")
check(f"history length = 3 (run-001, run-002, run-003)  (got: {len(hist)})",
      len(hist) == 3)
check(f"history[0].value = 4.7 (pre-restatement)  (got: {hist[0]['value']})",
      hist[0]["value"] == 4.7)
check(f"history[-1].value = 4.6 (post-restatement) (got: {hist[-1]['value']})",
      hist[-1]["value"] == 4.6)
check("historical 4.7 record is untouched (still from run-001)",
      hist[0]["run_id"] == "run-001")
print()


# -------- TEST 4: VANISHED (regex broke or report dropped the metric) ------
print("TEST 4: VANISHED - previously had a value, now extracts None")
print(SEP)

vanished_records = [
    mk("PEOP_001", "Q1 2025", "revenue",          4.6,   "PeopleFlow_Q1_2025.pdf"),
    mk("PEOP_001", "Q1 2025", "arr",              None,  "PeopleFlow_Q1_2025.pdf"),  # VANISHED
    mk("PEOP_001", "Q1 2025", "headcount",        90,    "PeopleFlow_Q1_2025.pdf"),
    mk("NOVA_001", "Q2 2025", "revenue",          8.4,   "NovaCloud_Q2_2025.pdf"),
    mk("MEDI_001", "Q2 2025", "gross_margin_pct", 77.0,  "MediSight_Q2_2025.pdf"),
]
log4 = store.record_run(vanished_records, run_id="run-004",
                        ingested_at="2025-04-11T10:00:00Z")

check(f"n_vanished = 1      (got: {log4.n_vanished})",  log4.n_vanished == 1)
vanished = [c for c in log4.changes if c.change_type == "VANISHED"][0]
check(f"VANISHED is PEOP_001 arr  (got: {vanished.company_id} {vanished.metric_key})",
      vanished.company_id == "PEOP_001" and vanished.metric_key == "arr")
check(f"previous_value = 19.8 preserved  (got: {vanished.previous_value})",
      vanished.previous_value == 19.8)
check(f"new_value = None                 (got: {vanished.new_value})",
      vanished.new_value is None)
print()


# -------- TEST 5: history() returns all runs for one cell ------------------
print("TEST 5: history() reconstructs the full restatement trail")
print(SEP)

hist = store.history("PEOP_001", "Q1 2025", "revenue")
check(f"history has 4 entries across 4 runs  (got: {len(hist)})", len(hist) == 4)
values_by_run = [(h["run_id"], h["value"]) for h in hist]
expected = [
    ("run-001", 4.7),
    ("run-002", 4.7),
    ("run-003", 4.6),
    ("run-004", 4.6),
]
check(f"order and values correct  (got: {values_by_run})",
      values_by_run == expected)
print()


# -------- TEST 6: runs.jsonl preserves one row per run ---------------------
print("TEST 6: runs.jsonl has one metadata row per run")
print(SEP)

runs = store.list_runs()
check(f"4 run rows (got: {len(runs)})", len(runs) == 4)
check("run IDs are run-001..run-004 in order",
      [r["run_id"] for r in runs] == ["run-001", "run-002", "run-003", "run-004"])
check("run-003 run row records 1 restated, 4 unchanged",
      next(r for r in runs if r["run_id"] == "run-003")["n_restated"] == 1)
print()


# -------- TEST 7: sha256_file produces stable digest -----------------------
print("TEST 7: source_file_hash distinguishes same-PDF from new-PDF")
print(SEP)

# Write two test files: identical content = identical hash; changed byte = different hash.
f1 = tmp / "sample_v1.txt"
f2 = tmp / "sample_v2.txt"
f1.write_text("PeopleFlow Q1 2025: Revenue 4.7M")
f2.write_text("PeopleFlow Q1 2025: Revenue 4.6M")  # restated
h1a = sha256_file(str(f1))
h1b = sha256_file(str(f1))
h2  = sha256_file(str(f2))
check(f"same bytes -> same hash            (got: {h1a == h1b})", h1a == h1b)
check(f"different bytes -> different hash  (got: {h1a != h2})",  h1a != h2)
print(f"    v1 hash: {h1a}")
print(f"    v2 hash: {h2}")
print()


# -------- TEST 8: changes.<run_id>.json is written on disk -----------------
print("TEST 8: Per-run change log is written to disk for auditors")
print(SEP)

for rid in ("run-001", "run-002", "run-003", "run-004"):
    p = store.store_dir / f"changes.{rid}.json"
    check(f"{p.name} exists  ({p.exists()})", p.exists())

r3 = json.loads((store.store_dir / "changes.run-003.json").read_text())
check(f"run-003 file reports n_restated=1  (got: {r3['n_restated']})",
      r3["n_restated"] == 1)
check(f"run-003 file lists the RESTATED PEOP_001 revenue change",
      any(c["change_type"] == "RESTATED"
          and c["company_id"] == "PEOP_001"
          and c["metric_key"] == "revenue"
          and c["previous_value"] == 4.7
          and c["new_value"] == 4.6
          for c in r3["changes"]))
print()


# -------- Example record (matches what the pipeline now stores) ------------
print("Example RESTATED change entry, as written to change_log.json:")
print(SEP)
print(json.dumps(restatement.to_dict(), indent=2))
print()


# ---------------------------------------------------------------------------
shutil.rmtree(tmp, ignore_errors=True)
print(f"{'='*64}")
print("  All tests complete.")
print(f"{'='*64}\n")
