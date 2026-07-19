"""
extract_metrics_v2.py
=====================
LLM-primary extraction pipeline.

    PDF -> pdfplumber text
        -> EntityResolver  (raw company name -> stable company_id)
        -> MetricRegistry  (enumerate metrics, tag with comparability_flag)
        -> single LLM call per PDF returns every metric for current + prior
        -> two-layer guard (hallucination + keyword) inside llm_extractor
        -> long-format JSON + a pivot CSV for review

Outputs per run (under <output_dir>/):
    metrics_long.json       one row per (company, period, metric)
    metrics_pivot.csv       analyst-friendly grid: rows = company+period, cols = metrics
    resolution_log.json     entity-resolution audit (per PDF)
    failed_files.json       PDFs that errored out (only if any)

Usage:
    python extract_metrics_v2.py --input ./data --output ./output
    python extract_metrics_v2.py --input ./data --output ./output --llm-model gpt-4.1
"""

import re
import csv
import json
import argparse
import logging
from pathlib import Path

import pdfplumber
from dotenv import load_dotenv

logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(message)s")
logger = logging.getLogger(__name__)


PROJECT_ROOT     = Path(__file__).resolve().parent.parent
DEFAULT_MASTER   = PROJECT_ROOT / "config" / "company_master.yaml"
DEFAULT_REGISTRY = PROJECT_ROOT / "config" / "metric_registry.yaml"

# Load .env BEFORE importing modules that read os.environ at import time
# (e.g. llm_extractor checks OPENAI_API_KEY when it constructs the OpenAI client).
# override=False keeps shell-exported vars winning over the .env file.
load_dotenv(PROJECT_ROOT / ".env", override=False)

from entity_resolver import EntityResolver, EntityResolutionError
from metric_registry import MetricRegistry
from llm_extractor   import llm_extract_all


# ---- Helpers ---------------------------------------------------------------

def parse_filename(fname):
    """'ApexFreight_Q2_2025.pdf' -> ('ApexFreight', 'Q2 2025')."""
    stem = Path(fname).stem
    m = re.search(r"^(.+?)_(Q\d)_(\d{4})$", stem)
    if m:
        return m.group(1).replace("_", " "), f"{m.group(2)} {m.group(3)}"
    return stem, "Unknown"


def period_order(p):
    """Sortable int for 'Qx YYYY'. Unknown -> 99.
    e.g. 'Q2 2025' -> 2025*4 + 2 = 8102; 'Q1 2025' -> 8101 (sorts earlier).
    """
    m = re.match(r"Q([1-4]) (\d{4})", p or "")
    return int(m.group(2)) * 4 + int(m.group(1)) if m else 99


def previous_period(p):
    """'Q2 2025' -> 'Q1 2025'; 'Q1 2025' -> 'Q4 2024'."""
    m = re.match(r"Q([1-4]) (\d{4})", p or "")
    if not m:
        return None
    q, y = int(m.group(1)), int(m.group(2))
    return f"Q4 {y-1}" if q == 1 else f"Q{q-1} {y}"


def extract_text(pdf_path):
    with pdfplumber.open(pdf_path) as pdf:
        return "\n".join(p.extract_text() or "" for p in pdf.pages)


# ---- Pipeline --------------------------------------------------------------

def run_pipeline(input_dir, output_dir,
                 master_path=DEFAULT_MASTER,
                 metric_registry_path=DEFAULT_REGISTRY,
                 llm_model="gpt-4.1-mini"):

    Path(output_dir).mkdir(parents=True, exist_ok=True)

    resolver = EntityResolver(master_path)
    registry = MetricRegistry(metric_registry_path)

    pdf_files   = sorted(Path(input_dir).glob("*.pdf"))
    metric_keys = [m["metric_key"] for m in registry.list_metrics()]

    print(f"\n{'='*65}")
    print(f"  Portfolio Metrics Extraction Pipeline (LLM-primary)")
    print(f"  {len(pdf_files)} PDFs | {len(metric_keys)} metrics | model={llm_model}")
    print(f"{'='*65}\n")

    long_records   = []
    resolution_log = []
    failed         = []

    for pdf_path in pdf_files:
        raw_name, period = parse_filename(pdf_path.name)

        try:
            entity = resolver.resolve(raw_name, period)
        except EntityResolutionError as e:
            print(f"  ENTITY ERROR [{pdf_path.name}]: {e}")
            failed.append({"file": pdf_path.name, "error": "EntityResolutionError",
                           "detail": str(e)})
            continue

        resolution_log.append({"file": pdf_path.name, "raw_name": raw_name,
                               "period": period, **entity.to_dict()})

        try:
            pdf_text = extract_text(str(pdf_path))

            # Resolve every registered metric in this company's context so the
            # LLM gets the right description + alias hints + (later) the right
            # comparability_flag stamped on the output row.
            all_metrics = [
                registry.resolve(mkey, company_id=entity.company_id,
                                 report_date=period)
                for mkey in metric_keys
            ]

            # Single LLM call per PDF. Returns {mkey: {current: {...}, prior: {...}}}
            # with values that already passed the hallucination + keyword guards.
            llm_results = llm_extract_all(pdf_text, all_metrics, model=llm_model)

            # Prior-period rows are emitted only if the LLM found a prior value
            # for at least one metric (i.e. this is a two-column report).
            has_prior     = any(v.get("prior") for v in llm_results.values())
            prior_p       = previous_period(period) if has_prior else None
            slots_to_emit = [(period, "current")]
            if has_prior:
                slots_to_emit.append((prior_p, "prior"))

            for emit_period, slot in slots_to_emit:
                n_found = 0
                for mkey in metric_keys:
                    slot_data = (llm_results.get(mkey) or {}).get(slot)
                    if slot_data:
                        value    = slot_data["value"]
                        evidence = slot_data["evidence"]
                        source   = "llm"
                        n_found += 1
                    else:
                        value, evidence, source = None, "", ""

                    mdef = registry.resolve(mkey, company_id=entity.company_id,
                                            report_date=emit_period)
                    long_records.append({
                        "company_id":           entity.company_id,
                        "canonical_name":       entity.canonical_name,
                        "sector":               entity.sector,
                        "currency":             entity.currency,
                        "period":               emit_period,
                        "period_order":         period_order(emit_period),
                        "source_file":          pdf_path.name,
                        "metric_key":           mkey,
                        "metric_canonical":     mdef.canonical_name,
                        "value":                value,
                        "unit":                 mdef.unit,
                        "schema_version":       mdef.schema_version,
                        "comparability_flag":   mdef.comparability_flag,
                        "note":                 mdef.note,
                        "has_company_override": mdef.has_company_override,
                        "source":               source,
                        "evidence":             evidence,
                    })
                tag = "" if slot == "current" else "  (prior col)"
                print(f"  [{emit_period}] {raw_name!r:30s} -> {entity.company_id}  "
                      f"({n_found}/{len(metric_keys)} metrics){tag}")

        except Exception as e:
            print(f"  EXTRACT ERROR [{pdf_path.name}]: {e}")
            failed.append({"file": pdf_path.name, "error": "ExtractionError",
                           "detail": str(e)})

    long_records.sort(key=lambda r: (r["company_id"], r["period_order"], r["metric_key"]))

    # ---- Outputs --------------------------------------------------------
    _write_json(Path(output_dir) / "metrics_long.json",   long_records)
    _write_json(Path(output_dir) / "resolution_log.json", resolution_log)
    _write_pivot_csv(Path(output_dir) / "metrics_pivot.csv", long_records)
    if failed:
        _write_json(Path(output_dir) / "failed_files.json", failed)

    # ---- Summary --------------------------------------------------------
    n_values  = sum(1 for r in long_records if r["value"] is not None)
    n_flagged = sum(1 for r in long_records
                    if r["value"] is not None and r["comparability_flag"] != "OK")
    print(f"\n{'='*65}")
    print(f"  Done.")
    print(f"  Long rows written   : {len(long_records)}  ({n_values} with values)")
    print(f"  Flagged (non-OK)    : {n_flagged}")
    print(f"  Files failed        : {len(failed)}")
    print(f"  Outputs             : {output_dir}/")
    print(f"{'='*65}\n")

    return long_records, resolution_log, failed


# ---- IO helpers ------------------------------------------------------------

def _write_json(path, payload):
    path.write_text(json.dumps(payload, indent=2, default=str))


def _write_pivot_csv(path, long_records):
    """Wide grid for analyst review: one row per (company, period), one col per metric."""
    if not long_records:
        path.write_text("")
        return

    metrics = sorted({r["metric_key"] for r in long_records})
    grid    = {}   # (company_id, period) -> {metric_key: (value, flag)}
    meta    = {}   # (company_id, period) -> {canonical_name, currency, period_order}

    for r in long_records:
        key = (r["company_id"], r["period"])
        grid.setdefault(key, {})[r["metric_key"]] = (r["value"], r["comparability_flag"])
        meta.setdefault(key, {
            "canonical_name": r["canonical_name"],
            "currency":       r["currency"],
            "period_order":   r["period_order"],
        })

    rows = sorted(grid.keys(),
                  key=lambda k: (k[0], meta[k]["period_order"]))

    header = ["company_id", "company", "currency", "period"]
    for m in metrics:
        header += [m, f"{m}__flag"]

    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        for k in rows:
            row = [k[0], meta[k]["canonical_name"], meta[k]["currency"], k[1]]
            for m in metrics:
                v, flag = grid[k].get(m, (None, ""))
                row += ["" if v is None else v, "" if v is None else flag]
            w.writerow(row)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--input",           default="./data")
    ap.add_argument("--output",          default="./output")
    ap.add_argument("--master",          default=str(DEFAULT_MASTER))
    ap.add_argument("--metric-registry", default=str(DEFAULT_REGISTRY))
    ap.add_argument("--llm-model",       default="gpt-4.1-mini",
                    help="OpenAI chat model. Requires OPENAI_API_KEY in env or .env.")
    args = ap.parse_args()

    run_pipeline(args.input, args.output, args.master, args.metric_registry,
                 llm_model=args.llm_model)
