"""Append-only run log (one JSON object per line) for documenting each run."""
from __future__ import annotations

import json


def append(path: str, entry: dict):
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")
