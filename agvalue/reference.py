"""reference.csv loader (Part 3).

Columns: item_id, item, business_use, target_or_budget, unit, criticality,
owner, decision_deadline.
"""
from __future__ import annotations

import csv
import os

COLUMNS = ["item_id", "item", "business_use", "target_or_budget", "unit", "criticality", "owner", "decision_deadline"]
CRIT_RANK = {"high": 3, "medium": 2, "low": 1}


def load(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        missing = [c for c in COLUMNS if c not in (reader.fieldnames or [])]
        if missing:
            raise ValueError(f"reference.csv is missing columns: {missing}")
        out = {}
        for row in reader:
            row = {k: (v or "").strip() for k, v in row.items()}
            try:
                row["target"] = float(row["target_or_budget"])
            except ValueError:
                row["target"] = None
            out[row["item_id"]] = row
        return out


def crit_rank(ref_row) -> int:
    return CRIT_RANK.get(((ref_row or {}).get("criticality") or "").lower(), 0)
