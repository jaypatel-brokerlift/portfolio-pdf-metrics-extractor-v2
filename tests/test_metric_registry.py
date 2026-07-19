"""
test_metric_registry.py
========================
Exercises the metric schema registry against every scenario in the design doc:

  1. Canonical lookup              - NovaCloud Gross Margin resolves OK
  2. PARTIAL override              - MediSight Gross Margin excludes impl./CS
  3. NOT_COMPARABLE override       - LendBridge Gross Margin is NIM-adjacent
  4. Alias lookup                  - PeopleFlow 'Net Dollar Retention' -> nrr_pct
  5. Versioned rename (no restate) - Credit Loss Rate v1 (Q2 2024) vs v2 (Q4 2024)
  6. Alias collision safety        - 'Net Charge-off Rate' + 'Credit Loss Rate'
                                     both resolve to the same metric_key
  7. Unknown metric = UNKNOWN flag (fail-soft)
  8. Missing report_date           - falls back to latest version
  9. Registry summary              - gross_margin_pct has 5 overrides, v1
 10. JSON-serialisable roundtrip
 11. Dated company override        - PeopleFlow GM: pre-Q4 2024 OK, Q4+ PARTIAL

Run:
    python test_metric_registry.py
"""

import sys
import json
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from metric_registry import MetricRegistry

PASS = "\u2705"
FAIL = "\u274c"
SEP  = "-" * 64


def check(label, condition):
    print(f"  {PASS if condition else FAIL}  {label}")
    return bool(condition)


reg = MetricRegistry(str(PROJECT_ROOT / "config" / "metric_registry.yaml"))

print(f"\n{'='*64}")
print("  Metric Registry - Test Suite")
print(f"{'='*64}\n")
print(f"Loaded {len(reg.list_metrics())} metrics "
      f"(file schema v{reg.registry_schema_version}).\n")


# --- TEST 1 -----------------------------------------------------------------
# Canonical Gross Margin definition has been stable since 2024-01-01 (v1).
# Per-company carve-outs live in company_overrides with their own from_date,
# so the metric never needed a definitional version bump. The version-as-of
# feature is exercised by TEST 5 (credit_loss_rate_pct rename).
print("TEST 1: Canonical lookup - NovaCloud Gross Margin (no override)")
print(SEP)
d = reg.resolve("gross_margin_pct", company_id="NOVA_001", report_date="Q2 2025")
check(f"canonical_name = 'Gross Margin %'    (got: {d.canonical_name!r})",
      d.canonical_name == "Gross Margin %")
check(f"comparability_flag = OK              (got: {d.comparability_flag})",
      d.comparability_flag == "OK")
check(f"has_company_override = False         (got: {d.has_company_override})",
      d.has_company_override is False)
check(f"schema_version = 1 (canonical stable) (got: {d.schema_version})",
      d.schema_version == 1)
print()


# --- TEST 2 -----------------------------------------------------------------
print("TEST 2: PARTIAL override - MediSight Gross Margin")
print(SEP)
d = reg.resolve("gross_margin_pct", company_id="MEDI_001", report_date="Q2 2025")
check(f"comparability_flag = PARTIAL         (got: {d.comparability_flag})",
      d.comparability_flag == "PARTIAL")
check(f"has_company_override = True          (got: {d.has_company_override})",
      d.has_company_override is True)
check("definition_used mentions implementation + customer success",
      "implementation" in d.definition_used.lower()
      and "customer success" in d.definition_used.lower())
check("note warns about overstatement vs peers",
      "overstates" in d.note.lower())
print(f"    definition_used: {d.definition_used[:78]}...")
print(f"    note           : {d.note[:78]}...")
print()


# --- TEST 3 -----------------------------------------------------------------
print("TEST 3: NOT_COMPARABLE override - LendBridge Gross Margin")
print(SEP)
d = reg.resolve("gross_margin_pct", company_id="LEND_001", report_date="Q2 2025")
check(f"comparability_flag = NOT_COMPARABLE  (got: {d.comparability_flag})",
      d.comparability_flag == "NOT_COMPARABLE")
check("definition_used mentions net interest income / cost of funds",
      "cost of funds" in d.definition_used.lower()
      and "interest" in d.definition_used.lower())
check("note warns against charting with SaaS peers",
      "do not" in d.note.lower() or "not comparable" in d.note.lower()
      or "saas gross margin" in d.note.lower())
print(f"    note: {d.note[:88]}...")
print()


# --- TEST 4 -----------------------------------------------------------------
print("TEST 4: Alias lookup - PeopleFlow 'Net Dollar Retention'")
print(SEP)
mkey = reg.lookup_alias("Net Dollar Retention")
check(f"'Net Dollar Retention' -> nrr_pct    (got: {mkey!r})",
      mkey == "nrr_pct")

d = reg.resolve("Net Pound Retention", company_id="PEOP_001", report_date="Q2 2025")
check(f"'Net Pound Retention' -> nrr_pct     (got: {d.metric_key!r})",
      d.metric_key == "nrr_pct")
check(f"PeopleFlow NRR override flag = OK    (got: {d.comparability_flag})",
      d.comparability_flag == "OK")
check("definition_used mentions GBP (currency footnote)",
      "gbp" in d.definition_used.lower())
print(f"    definition_used: {d.definition_used[:78]}...")
print()


# --- TEST 5: The version-bump scenario -------------------------------------
print("TEST 5: Versioned rename - credit_loss_rate_pct across LendBridge periods")
print(SEP)

v_q2_2024 = reg.get_version_as_of("credit_loss_rate_pct", "Q2 2024")
v_q3_2024 = reg.get_version_as_of("credit_loss_rate_pct", "Q3 2024")
v_q4_2024 = reg.get_version_as_of("credit_loss_rate_pct", "Q4 2024")
v_q2_2025 = reg.get_version_as_of("credit_loss_rate_pct", "Q2 2025")

check(f"Q2 2024 -> v1  (got: v{v_q2_2024})", v_q2_2024 == 1)
check(f"Q3 2024 -> v1  (got: v{v_q3_2024})", v_q3_2024 == 1)
check(f"Q4 2024 -> v2  (got: v{v_q4_2024})", v_q4_2024 == 2)
check(f"Q2 2025 -> v2  (got: v{v_q2_2025})", v_q2_2025 == 2)
check("Historical Q2 2024 records keep schema_version=1 (no restatement)",
      v_q2_2024 == 1)
print()


# --- TEST 6: Alias collision safety ----------------------------------------
print("TEST 6: Both labels for the same calc resolve to one metric_key")
print(SEP)
check(f"'Net Charge-off Rate'     -> credit_loss_rate_pct",
      reg.lookup_alias("Net Charge-off Rate") == "credit_loss_rate_pct")
check(f"'Credit Loss Rate'        -> credit_loss_rate_pct",
      reg.lookup_alias("Credit Loss Rate") == "credit_loss_rate_pct")
check(f"'Credit Loss Rate (LTM)'  -> credit_loss_rate_pct",
      reg.lookup_alias("Credit Loss Rate (LTM)") == "credit_loss_rate_pct")
print()


# --- TEST 7 -----------------------------------------------------------------
print("TEST 7: Unknown metric -> UNKNOWN flag (not an exception)")
print(SEP)
d = reg.resolve("this_metric_is_not_real", company_id="NOVA_001",
                report_date="Q2 2025")
check(f"comparability_flag = UNKNOWN  (got: {d.comparability_flag})",
      d.comparability_flag == "UNKNOWN")
check(f"schema_version = 0            (got: {d.schema_version})",
      d.schema_version == 0)
print()


# --- TEST 8 -----------------------------------------------------------------
print("TEST 8: resolve() without report_date -> latest version")
print(SEP)
d_gm  = reg.resolve("gross_margin_pct", company_id="NOVA_001")
d_clr = reg.resolve("credit_loss_rate_pct", company_id="LEND_001")
check(f"gross_margin_pct -> v1 (canonical stable)  (got: {d_gm.schema_version})",
      d_gm.schema_version == 1)
check(f"credit_loss_rate_pct -> v2 (post-rename)   (got: {d_clr.schema_version})",
      d_clr.schema_version == 2)
print()


# --- TEST 9 -----------------------------------------------------------------
# gross_margin_pct stays on v1: adding company overrides does NOT bump the
# canonical version. Override additions are tracked via from_date instead.
print("TEST 9: gross_margin_pct has 5 company overrides and is on v1")
print(SEP)
summary = [m for m in reg.list_metrics() if m["metric_key"] == "gross_margin_pct"][0]
check(f"n_overrides = 5       (got: {summary['n_overrides']})",
      summary["n_overrides"] == 5)
check(f"current_version = 1   (got: {summary['current_version']})",
      summary["current_version"] == 1)
print()


# --- TEST 10 ----------------------------------------------------------------
print("TEST 10: MetricDefinition.to_dict() is JSON-serialisable")
print(SEP)
d = reg.resolve("gross_margin_pct", company_id="MEDI_001", report_date="Q2 2025")
try:
    serialized = json.dumps(d.to_dict(), indent=2)
    check(f"JSON serialisation succeeded  ({len(serialized)} chars)", True)
except TypeError as e:
    check(f"JSON serialisation failed: {e}", False)
print()


# --- TEST 11: Dated company override ----------------------------------------
# PeopleFlow disclosed its non-standard gross margin definition in the
# Q4 2024 footnote. Periods before that disclosure should stamp OK; Q4 2024
# onward should stamp PARTIAL. This is the override-as-of-date contract.
print("TEST 11: Dated override - PeopleFlow Gross Margin (Q4 2024 cutover)")
print(SEP)

d_pre  = reg.resolve("gross_margin_pct", company_id="PEOP_001", report_date="Q3 2024")
d_q4   = reg.resolve("gross_margin_pct", company_id="PEOP_001", report_date="Q4 2024")
d_q1   = reg.resolve("gross_margin_pct", company_id="PEOP_001", report_date="Q1 2025")
d_q2   = reg.resolve("gross_margin_pct", company_id="PEOP_001", report_date="Q2 2025")
d_now  = reg.resolve("gross_margin_pct", company_id="PEOP_001")  # no date -> latest

check(f"Q3 2024 -> OK            (got: {d_pre.comparability_flag})",
      d_pre.comparability_flag == "OK")
check(f"Q3 2024 -> no override   (got: has_override={d_pre.has_company_override})",
      d_pre.has_company_override is False)
check(f"Q4 2024 -> PARTIAL       (got: {d_q4.comparability_flag})",
      d_q4.comparability_flag == "PARTIAL")
check(f"Q1 2025 -> PARTIAL       (got: {d_q1.comparability_flag})",
      d_q1.comparability_flag == "PARTIAL")
check(f"Q2 2025 -> PARTIAL       (got: {d_q2.comparability_flag})",
      d_q2.comparability_flag == "PARTIAL")
check(f"no report_date -> latest (got: {d_now.comparability_flag})",
      d_now.comparability_flag == "PARTIAL")
check("get_override_as_of returns None for pre-disclosure period",
      reg.get_override_as_of("gross_margin_pct", "PEOP_001", "Q3 2024") is None)
check("get_override_as_of carries evidence pointer for Q4 2024",
      (reg.get_override_as_of("gross_margin_pct", "PEOP_001", "Q4 2024") or {})
          .get("evidence", "").startswith("PeopleFlow_Q4_2024.pdf"))
print()


# --- End-to-end example record (matches the scenario JSON) ------------------
print("Example record - the exact shape downstream dashboards consume:")
print(SEP)
d = reg.resolve("gross_margin_pct", company_id="MEDI_001", report_date="Q2 2025")
example = {
    "company":            "MediSight",
    "company_id":         "MEDI_001",
    "period":             "Q2 2025",
    "metric":             d.metric_key,
    "value":              77.0,
    "schema_version":     d.schema_version,
    "comparability_flag": d.comparability_flag,
    "note":               d.note,
}
print(json.dumps(example, indent=2))
print()


print(f"{'='*64}")
print("  All tests complete.")
print(f"{'='*64}\n")
