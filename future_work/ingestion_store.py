"""
ingestion_store.py
==================
Append-only fact store with a change log.

  * Every run appends to facts.jsonl. Nothing is ever overwritten.
  * A 'latest view' is derived on read - newest ingested_at wins per
    (company_id, period, metric_key).
  * A change log is produced per run: NEW / RESTATED / VANISHED / UNCHANGED.
  * PeopleFlow restates Q1 2025 revenue 4.7M -> 4.6M? Both rows live
    in facts.jsonl forever; the change log flags the RESTATED delta.

Storage:
    <store_dir>/facts.jsonl      all records ever ingested
    <store_dir>/runs.jsonl       one row per pipeline run
    <store_dir>/changes.<run>.json   per-run diff for auditors
"""

import json
import hashlib
import secrets
import logging
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)


# ---- Result types ----------------------------------------------------------

@dataclass
class ChangeEntry:
    change_type:          str          # NEW | RESTATED | VANISHED
    company_id:           str
    period:               str
    metric_key:           str
    new_value:            object
    new_source_file:      str = None
    previous_value:       object = None
    previous_source_file: str = None
    previous_run_id:      str = None
    previous_ingested_at: str = None
    delta:                float = None
    delta_pct:            float = None

    def to_dict(self): return asdict(self)


@dataclass
class ChangeLog:
    run_id:             str
    ingested_at:        str
    n_records_ingested: int = 0
    n_new:              int = 0
    n_restated:         int = 0
    n_vanished:         int = 0
    n_unchanged:        int = 0
    changes:            list = field(default_factory=list)

    def to_dict(self):
        d = asdict(self)
        d["changes"] = [c.to_dict() if hasattr(c, "to_dict") else c for c in self.changes]
        return d


# ---- Store -----------------------------------------------------------------

class IngestionStore:

    def __init__(self, store_dir):
        self.store_dir  = Path(store_dir)
        self.store_dir.mkdir(parents=True, exist_ok=True)
        self.facts_path = self.store_dir / "facts.jsonl"
        self.runs_path  = self.store_dir / "runs.jsonl"

    # ---- Read ----

    def iter_facts(self):
        if not self.facts_path.exists():
            return
        with open(self.facts_path) as f:
            for line in f:
                line = line.strip()
                if line:
                    yield json.loads(line)

    def list_runs(self):
        if not self.runs_path.exists():
            return []
        with open(self.runs_path) as f:
            return [json.loads(ln) for ln in f if ln.strip()]

    def latest_view(self):
        """(company_id, period, metric_key) -> newest record."""
        latest = {}
        for rec in self.iter_facts():
            key = _key(rec)
            cur = latest.get(key)
            if cur is None or _newer(rec, cur):
                latest[key] = rec
        return latest

    def history(self, company_id, period, metric_key):
        hits = [r for r in self.iter_facts()
                if r.get("company_id") == company_id
                and r.get("period") == period
                and r.get("metric_key") == metric_key]
        hits.sort(key=lambda r: (r.get("ingested_at", ""), r.get("run_id", "")))
        return hits

    # ---- Write ----

    def record_run(self, records, run_id=None, ingested_at=None, run_metadata=None):
        """Append records + emit ChangeLog vs the previous latest view."""
        run_id      = run_id      or _make_run_id()
        ingested_at = ingested_at or datetime.now(timezone.utc).isoformat()
        prior       = self.latest_view()

        # Index incoming by key (last write wins within one run).
        incoming = {}
        for r in records:
            r = dict(r)
            r["run_id"]      = run_id
            r["ingested_at"] = ingested_at
            incoming[_key(r)] = r

        with open(self.facts_path, "a") as f:
            for rec in incoming.values():
                f.write(json.dumps(rec, default=str) + "\n")

        log = ChangeLog(run_id=run_id, ingested_at=ingested_at,
                        n_records_ingested=len(incoming))

        for key, new_rec in incoming.items():
            prev     = prior.get(key)
            new_val  = new_rec.get("value")
            prev_val = prev.get("value") if prev else None

            if prev is None:
                if new_val is None:
                    continue                               # never seen, no value = skip
                log.n_new += 1
                log.changes.append(ChangeEntry(
                    change_type="NEW",
                    company_id=key[0], period=key[1], metric_key=key[2],
                    new_value=new_val,
                    new_source_file=new_rec.get("source_file"),
                ))
            elif _same(prev_val, new_val):
                log.n_unchanged += 1
            elif new_val is None:
                log.n_vanished += 1
                log.changes.append(ChangeEntry(
                    change_type="VANISHED",
                    company_id=key[0], period=key[1], metric_key=key[2],
                    new_value=None,
                    new_source_file=new_rec.get("source_file"),
                    previous_value=prev_val,
                    previous_source_file=prev.get("source_file"),
                    previous_run_id=prev.get("run_id"),
                    previous_ingested_at=prev.get("ingested_at"),
                ))
            else:
                delta, delta_pct = _delta(prev_val, new_val)
                log.n_restated += 1
                log.changes.append(ChangeEntry(
                    change_type="RESTATED",
                    company_id=key[0], period=key[1], metric_key=key[2],
                    new_value=new_val,
                    new_source_file=new_rec.get("source_file"),
                    previous_value=prev_val,
                    previous_source_file=prev.get("source_file"),
                    previous_run_id=prev.get("run_id"),
                    previous_ingested_at=prev.get("ingested_at"),
                    delta=delta, delta_pct=delta_pct,
                ))

        order = {"RESTATED": 0, "VANISHED": 1, "NEW": 2}
        log.changes.sort(key=lambda c: (order.get(c.change_type, 99),
                                        c.company_id, c.period, c.metric_key))

        run_row = {
            "run_id":             run_id,
            "ingested_at":        ingested_at,
            "n_records_ingested": log.n_records_ingested,
            "n_new":              log.n_new,
            "n_restated":         log.n_restated,
            "n_vanished":         log.n_vanished,
            "n_unchanged":        log.n_unchanged,
        }
        if run_metadata:
            run_row.update(run_metadata)
        with open(self.runs_path, "a") as f:
            f.write(json.dumps(run_row, default=str) + "\n")

        (self.store_dir / f"changes.{run_id}.json").write_text(
            json.dumps(log.to_dict(), indent=2, default=str)
        )

        logger.info(f"run {run_id}: new={log.n_new} restated={log.n_restated} "
                    f"vanished={log.n_vanished} unchanged={log.n_unchanged}")
        return log


# ---- Helpers ---------------------------------------------------------------

def _key(r):
    return (r.get("company_id", ""), r.get("period", ""), r.get("metric_key", ""))

def _newer(a, b):
    return (a.get("ingested_at", ""), a.get("run_id", "")) > \
           (b.get("ingested_at", ""), b.get("run_id", ""))

def _same(a, b):
    if a is None and b is None: return True
    if a is None or b is None:  return False
    try:    return float(a) == float(b)
    except (TypeError, ValueError): return a == b

def _delta(prev, new):
    try:
        p, n = float(prev), float(new)
    except (TypeError, ValueError):
        return None, None
    d = round(n - p, 6)
    return d, (round((n - p) / p * 100.0, 4) if p != 0 else None)

def _make_run_id():
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(3)

def sha256_file(path, chunk=1 << 20):
    """sha256 of a file's bytes - used to tag source PDFs."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return "sha256:" + h.hexdigest()
