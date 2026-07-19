"""
test_entity_resolver.py
========================
Demonstrates all three resolution passes and the fail-loud behaviour.
Run from project root with:  python tests/test_entity_resolver.py
"""

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from entity_resolver import EntityResolver, EntityResolutionError

resolver = EntityResolver(str(PROJECT_ROOT / "config" / "company_master.yaml"))

PASS  = "✅"
FAIL  = "❌"
SEP   = "-" * 60

def check(label, condition):
    icon = PASS if condition else FAIL
    print(f"  {icon}  {label}")

print(f"\n{'='*60}")
print("  Entity Resolver – Test Suite")
print(f"{'='*60}\n")

# ── TEST 1: Exact match ───────────────────────────────────────────
print("TEST 1: Exact match")
print(SEP)
r = resolver.resolve("FleetLink", "Q4 2024")
check(f"company_id = FLEET_001  (got: {r.company_id})",  r.company_id == "FLEET_001")
check(f"match_type = exact       (got: {r.match_type})", r.match_type == "exact")
check(f"confidence = 1.0         (got: {r.confidence})", r.confidence == 1.0)
check(f"currency   = USD         (got: {r.currency})",   r.currency == "USD")
print()

# ── TEST 2: Date-aware — same name, different periods ─────────────
print("TEST 2: Date-aware match (FleetLink valid in Q4 2024, ApexFreight valid in Q2 2025)")
print(SEP)
r1 = resolver.resolve("FleetLink",   "Q4 2024")
r2 = resolver.resolve("ApexFreight", "Q2 2025")
check(f"FleetLink Q4 2024   → FLEET_001  (got: {r1.company_id})", r1.company_id == "FLEET_001")
check(f"ApexFreight Q2 2025 → FLEET_001  (got: {r2.company_id})", r2.company_id == "FLEET_001")
check(f"Both resolve to same entity",                              r1.company_id == r2.company_id)
print()

# ── TEST 3: Normalized match (legal suffix stripped) ──────────────
print("TEST 3: Normalized match (legal suffixes stripped)")
print(SEP)
r = resolver.resolve("LendBridge Capital Corp.", "Q2 2025")
check(f"company_id = LEND_001  (got: {r.company_id})",  r.company_id == "LEND_001")
# Try without the legal suffix — should also work via exact alias
r2 = resolver.resolve("LendBridge", "Q2 2025")
check(f"'LendBridge' alone → LEND_001 (got: {r2.company_id})", r2.company_id == "LEND_001")
print()

# ── TEST 4: Fuzzy match (typo tolerance) ──────────────────────────
print("TEST 4: Fuzzy match (minor typos)")
print(SEP)
typos = [
    ("NovaCloudd",    "Q2 2025"),   # double letter
    ("PeopleFlw",     "Q2 2025"),   # missing character
    ("Medisight",     "Q2 2025"),   # wrong capitalisation (handled by lower())
    ("Talentvault",   "Q2 2025"),   # all lowercase
]
expected = ["NOVA_001", "PEOP_001", "MEDI_001", "TALV_001"]
for (name, period), exp in zip(typos, expected):
    r = resolver.resolve(name, period)
    check(f"'{name}' → {exp}  (got: {r.company_id}, type={r.match_type}, conf={r.confidence:.2f})",
          r.company_id == exp)
print()

# ── TEST 5: GBP currency preserved ───────────────────────────────
print("TEST 5: Currency metadata from master")
print(SEP)
r = resolver.resolve("PeopleFlow", "Q2 2025")
check(f"PeopleFlow currency = GBP  (got: {r.currency})", r.currency == "GBP")
r2 = resolver.resolve("NovaCloud",  "Q2 2025")
check(f"NovaCloud  currency = USD  (got: {r2.currency})", r2.currency == "USD")
print()

# ── TEST 6: Fail loud on unknown company ──────────────────────────
print("TEST 6: Fail loud on unknown company")
print(SEP)
try:
    resolver.resolve("MysteryCorpXYZ", "Q2 2025")
    check("Should have raised EntityResolutionError — DID NOT ❌", False)
except EntityResolutionError as e:
    check("EntityResolutionError raised correctly", True)
    check("Error message contains ACTION REQUIRED", "ACTION REQUIRED" in str(e))
    print(f"\n  Error message preview:")
    for line in str(e).split("\n")[:6]:
        print(f"  {line}")
print()

# ── TEST 7: Expired alias fails after rebrand date ────────────────
print("TEST 7: Expired alias fails after rebrand date")
print(SEP)
# "FleetLink Logistics Network" expired 2025-03-31
# Trying to use it for a Q3 2025 report should fail
try:
    resolver.resolve("FleetLink Logistics Network", "Q3 2025")
    check("Should have raised EntityResolutionError — DID NOT ❌", False)
except EntityResolutionError as e:
    check("Expired alias correctly rejected for Q3 2025", True)
print()

print(f"{'='*60}")
print("  All tests complete.")
print(f"{'='*60}\n")
