"""
metric_registry.py
==================
Loads metric_registry.yaml and answers one question:

    "For this metric, at this company, on this date - what does the number
     actually mean, and how comparable is it to peers?"

Returned MetricDefinition carries: schema_version, comparability_flag,
note, definition_used, canonical_name, unit, has_company_override.
Downstream records get stamped with those fields so dashboards can warn
when a cell does not match the canonical definition.
"""

import re
import yaml
from dataclasses import dataclass, asdict, field
from datetime import date
from pathlib import Path


@dataclass
class MetricDefinition:
    metric_key:            str
    canonical_name:        str
    unit:                  str
    schema_version:        int
    comparability_flag:    str    # OK | PARTIAL | NOT_COMPARABLE | UNKNOWN
    note:                  str
    definition_used:       str
    has_company_override:  bool
    known_aliases:         list = field(default_factory=list)

    def to_dict(self):
        return asdict(self)


class MetricRegistry:
    """Loads metric_registry.yaml and resolves (metric, company, date) contexts."""

    def __init__(self, path="metric_registry.yaml"):
        self.path = Path(path)
        data = yaml.safe_load(self.path.read_text()) or {}
        self.registry_schema_version = data.get("registry_schema_version", 1)
        self._metrics = data.get("metrics", {}) or {}
        # alias (lowercased) -> metric_key
        self._aliases = {}
        for mkey, spec in self._metrics.items():
            for name in [mkey, spec["canonical_name"], *spec.get("known_aliases", [])]:
                self._aliases[name.strip().lower()] = mkey

    # ---- Introspection ---------------------------------------------------

    def list_metrics(self):
        """Return a summary row per metric (used by the pipeline banner + tests)."""
        out = []
        for mkey, spec in self._metrics.items():
            out.append({
                "metric_key":      mkey,
                "canonical_name":  spec["canonical_name"],
                "current_version": spec.get("version", 1),
                "n_overrides":     len(spec.get("company_overrides") or {}),
            })
        return out

    def lookup_alias(self, alias):
        """Any known alias -> metric_key (or None)."""
        return self._aliases.get(alias.strip().lower())

    def get_version_as_of(self, metric_key, report_date):
        """Which definition version was LIVE on report_date?"""
        spec = self._metrics.get(metric_key)
        if not spec:
            return 0
        history = spec.get("version_history", [])
        if not history:
            return spec.get("version", 1)
        entry = (_latest_as_of(history, "date", report_date)
                 or min(history, key=lambda h: _parse_date(h["date"])))
        return entry["version"]

    def get_override_as_of(self, metric_key, company_id, report_date=None):
        """Active override entry for (company, date), or None.

        company_overrides[company_id] is a list of dated entries:
            - from_date: YYYY-MM-DD
              definition / comparability_flag / note / evidence
        Returns the entry with the latest from_date <= report_date.
        Returns None if no entry has yet taken effect (the override was
        not yet disclosed as of report_date).
        """
        spec = self._metrics.get(metric_key)
        if not spec or not company_id:
            return None
        entries = (spec.get("company_overrides") or {}).get(company_id) or []
        return _latest_as_of(entries, "from_date", report_date)

    # ---- Core API --------------------------------------------------------

    def resolve(self, metric_or_alias, company_id=None, report_date=None):
        """Return a MetricDefinition stamped with the right version + flag."""
        mkey = self.lookup_alias(metric_or_alias) or metric_or_alias
        spec = self._metrics.get(mkey)

        if not spec:
            return MetricDefinition(
                metric_key=mkey, canonical_name=mkey, unit="",
                schema_version=0, comparability_flag="UNKNOWN",
                note="Not in registry.", definition_used="",
                has_company_override=False,
            )

        version = (self.get_version_as_of(mkey, report_date)
                   if report_date else spec.get("version", 1))

        ov = self.get_override_as_of(mkey, company_id, report_date)

        return MetricDefinition(
            metric_key           = mkey,
            canonical_name       = spec["canonical_name"],
            unit                 = spec.get("unit", ""),
            schema_version       = version,
            comparability_flag   = ov["comparability_flag"] if ov else "OK",
            note                 = _flat(ov["note"]) if ov else "",
            definition_used      = _flat(ov["definition"] if ov else spec.get("description", "")),
            has_company_override = ov is not None,
            known_aliases        = list(spec.get("known_aliases") or []),
        )


# ---- Helpers ---------------------------------------------------------------

def _latest_as_of(entries, date_field, report_date):
    """Latest entry whose <date_field> is <= report_date, or None.

    With report_date=None, returns the latest entry overall (= "current").
    Both `version_history` and `company_overrides[company_id]` are walked
    by this single helper - same as-of-date semantics for both.
    """
    if not entries:
        return None
    if report_date is None:
        return max(entries, key=lambda e: _parse_date(e[date_field]))
    rd = _parse_date(report_date)
    eligible = [e for e in entries if _parse_date(e[date_field]) <= rd]
    return max(eligible, key=lambda e: _parse_date(e[date_field])) if eligible else None


def _parse_date(value):
    if isinstance(value, date):
        return value
    s = str(value).strip()
    try:
        return date.fromisoformat(s)
    except ValueError:
        pass
    m = re.match(r"Q(\d)\s+(\d{4})", s, re.IGNORECASE)
    if m:
        q, yr = int(m.group(1)), int(m.group(2))
        qend = {1: (3, 31), 2: (6, 30), 3: (9, 30), 4: (12, 31)}[q]
        return date(yr, *qend)
    raise ValueError(f"Cannot parse date: {value!r}")


def _flat(s):
    return re.sub(r"\s+", " ", s or "").strip()
