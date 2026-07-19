"""
entity_resolver.py
==================
Resolves raw company name strings to stable canonical company_ids using
company_master.yaml.

  * Date-aware     "FleetLink" before 2025-04-01 and "ApexFreight" after
                   both resolve to FLEET_001 (same company, rebranded).
  * Fail-loud      Unknown companies raise EntityResolutionError -
                   never silently create a ghost record.
  * Fuzzy fallback Catches minor typos (confidence >= 0.82).
"""

import re
import yaml
import logging
from pathlib import Path
from datetime import date
from difflib import SequenceMatcher

logger = logging.getLogger(__name__)


class EntityResolutionError(Exception):
    """Raised when a raw name cannot be matched. Pipeline must NOT silently ignore."""


class ResolvedEntity:
    def __init__(self, company_id, canonical_name, sector, currency,
                 current_legal_name, notes, match_type, matched_alias,
                 confidence, raw_input):
        self.company_id         = company_id
        self.canonical_name     = canonical_name
        self.sector             = sector
        self.currency           = currency
        self.current_legal_name = current_legal_name
        self.notes              = notes
        self.match_type         = match_type     # exact | normalized | fuzzy
        self.matched_alias      = matched_alias
        self.confidence         = confidence
        self.raw_input          = raw_input

    def to_dict(self):
        return {
            "company_id":         self.company_id,
            "canonical_name":     self.canonical_name,
            "sector":             self.sector,
            "currency":           self.currency,
            "current_legal_name": self.current_legal_name,
            "match_type":         self.match_type,
            "matched_alias":      self.matched_alias,
            "confidence":         self.confidence,
            "raw_input":          self.raw_input,
        }


class EntityResolver:
    FUZZY_THRESHOLD = 0.82

    def __init__(self, master_path="company_master.yaml"):
        self.master_path = Path(master_path)
        if not self.master_path.exists():
            raise FileNotFoundError(f"Company master not found: {self.master_path}")
        data = yaml.safe_load(self.master_path.read_text())
        self._companies = data.get("companies", [])
        logger.info(f"Loaded {len(self._companies)} companies from {self.master_path}")

    # ---- Public API ------------------------------------------------------

    def resolve(self, raw_name, report_date):
        """Resolve raw_name (+ date for alias validity) -> ResolvedEntity.

        Tries exact -> normalized -> fuzzy. Raises EntityResolutionError on miss.
        """
        rd = _parse_date(report_date)

        for match_fn, match_type, confidence in (
            (self._exact,      "exact",      1.0),
            (self._normalized, "normalized", 0.95),
            (self._fuzzy,      "fuzzy",      None),     # fuzzy supplies its own score
        ):
            hit = match_fn(raw_name, rd)
            if hit:
                company, alias, score = hit
                conf = score if confidence is None else confidence
                if match_type == "fuzzy":
                    logger.warning(f"Fuzzy match '{raw_name}' -> '{company['canonical_name']}' "
                                   f"(conf={conf:.2f}). Consider adding as explicit alias.")
                return _build(company, alias, match_type, conf, raw_name)

        raise EntityResolutionError(self._fail_message(raw_name, report_date, rd))

    def list_companies(self, active_only=True):
        out = self._companies
        if active_only:
            out = [c for c in out if c.get("active", True)]
        return [{"company_id": c["company_id"], "canonical_name": c["canonical_name"],
                 "sector": c["sector"], "currency": c["currency"]} for c in out]

    # ---- Matching passes -------------------------------------------------

    def _exact(self, raw, rd):
        target = raw.strip().lower()
        for c in self._companies:
            for a in c.get("known_names", []):
                if _date_ok(a, rd) and a["name"].strip().lower() == target:
                    return c, a, 1.0
        return None

    def _normalized(self, raw, rd):
        target = _normalize(raw)
        for c in self._companies:
            for a in c.get("known_names", []):
                if _date_ok(a, rd) and _normalize(a["name"]) == target:
                    return c, a, 0.95
        return None

    def _fuzzy(self, raw, rd):
        target    = _normalize(raw)
        best      = (None, None, 0.0)
        for c in self._companies:
            for a in c.get("known_names", []):
                if not _date_ok(a, rd):
                    continue
                score = SequenceMatcher(None, target, _normalize(a["name"])).ratio()
                if score > best[2]:
                    best = (c, a, score)
        if best[2] >= self.FUZZY_THRESHOLD:
            return best[0], best[1], round(best[2], 3)
        return None

    # ---- Failure message -------------------------------------------------

    def _fail_message(self, raw_name, report_date, rd):
        active = [f"{a['name']} ({c['company_id']})"
                  for c in self._companies
                  for a in c.get("known_names", [])
                  if _date_ok(a, rd)]
        lines = [
            "",
            "  ENTITY RESOLUTION FAILED",
            f"    Raw name    : '{raw_name}'",
            f"    Report date : {report_date}",
            "",
            "    Active aliases on this date:",
        ]
        lines += [f"      - {a}" for a in sorted(active)]
        lines += ["", f"    ACTION REQUIRED: add '{raw_name}' to company_master.yaml."]
        return "\n".join(lines)


# ---- Module helpers --------------------------------------------------------

_LEGAL_SUFFIXES = (r"\binc\.?$", r"\bllc\.?$", r"\bltd\.?$", r"\bcorp\.?$",
                   r"\bco\.?$",  r"\bplc\.?$", r"\bgmbh\.?$", r"\bsa\.?$")

def _normalize(name):
    out = name.strip().lower()
    for s in _LEGAL_SUFFIXES:
        out = re.sub(s, "", out, flags=re.IGNORECASE).strip()
    out = re.sub(r"[^\w\s]", " ", out)
    out = re.sub(r"\s+", " ", out).strip()
    return out

def _date_ok(alias, rd):
    vf = date.fromisoformat(alias["valid_from"])
    vt = date.fromisoformat(alias["valid_to"]) if alias.get("valid_to") else date.max
    return vf <= rd <= vt

def _parse_date(s):
    """Parse a report-date string into a `datetime.date` object.

    Accepts three formats; quarters and bare years collapse to the
    last day of the period so date comparisons are unambiguous.
        '2025-06-30' -> date(2025, 6, 30)   # ISO, used as-is
        'Q2 2025'    -> date(2025, 6, 30)   # quarter -> quarter-end
        '2025'       -> date(2025, 12, 31)  # year    -> year-end
    Raises ValueError on anything else.
    """
    s = str(s).strip()
    try:
        return date.fromisoformat(s)
    except ValueError:
        pass
    m = re.match(r"Q(\d)\s+(\d{4})", s, re.IGNORECASE)
    if m:
        q, yr = int(m.group(1)), int(m.group(2))
        mo, dy = {1: (3, 31), 2: (6, 30), 3: (9, 30), 4: (12, 31)}[q]
        return date(yr, mo, dy)
    m = re.match(r"(\d{4})$", s)
    if m:
        return date(int(m.group(1)), 12, 31)
    raise ValueError(f"Cannot parse report_date: '{s}'")

def _build(company, alias, match_type, confidence, raw_input):
    return ResolvedEntity(
        company_id         = company["company_id"],
        canonical_name     = company["canonical_name"],
        sector             = company["sector"],
        currency           = company["currency"],
        current_legal_name = company["current_legal_name"],
        notes              = company.get("notes", ""),
        match_type         = match_type,
        matched_alias      = alias["name"],
        confidence         = confidence,
        raw_input          = raw_input,
    )
