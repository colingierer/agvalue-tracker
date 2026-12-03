"""USDA AMS MyMarketNews (MARS) API retrieval and parsing.

Fetched content is data only. The parser reads a fixed set of fields
(row-filter fields, the report date, the value field, the unit) from the JSON
and never executes, evaluates, or acts on any text in the response. Nothing
fetched can change recipients, config, or program flow beyond the reading's
own value/status.

The API key is read from the environment variable named in config.json and is
only passed as the basic-auth username. It is never printed or logged.
"""
from __future__ import annotations

import math
import os
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone

import requests

NOT_STATED = "Not stated"


@dataclass
class Reading:
    item_id: str
    item: str
    unit: str
    source_url: str
    retrieved: str                   # ISO UTC timestamp of this run's retrieval
    value: float | None = None       # only ever a value retrieved in THIS run
    as_of: str = NOT_STATED          # source-stated report date (YYYY-MM-DD) or "Not stated"
    status: str = "OK"               # OK | FAILED
    reason: str = ""                 # timeout, error (HTTP n), blocked (...), no data found (...)
    attempts: int = 0
    notes: list = field(default_factory=list)
    # filled by the history store
    label: str = ""                  # New | Changed | No change | Failed
    previous: float | None = None
    previous_as_of: str = ""
    change: float | None = None
    pct: float | None = None
    date_advanced: bool | None = None

    def to_dict(self):
        return asdict(self)


class FetchError(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _get_json(url: str, params: dict, auth, fetch_cfg: dict, reading: Reading):
    """GET with timeout + configured retries. Raises FetchError(reason)."""
    headers = {"User-Agent": fetch_cfg.get("user_agent", "AgValueTracker/1.0"), "Accept": "application/json"}
    tries = 1 + int(fetch_cfg.get("retries", 1))
    last = "error"
    for attempt in range(1, tries + 1):
        reading.attempts += 1
        try:
            resp = requests.get(url, params=params, auth=auth, headers=headers,
                                timeout=fetch_cfg.get("timeout_seconds", 60))
        except requests.Timeout:
            last = "timeout"
        except requests.RequestException as exc:   # class name only: never headers/auth
            last = f"error (connection failed: {type(exc).__name__})"
        else:
            if resp.status_code in (401, 403, 429, 451):
                last = f"blocked (HTTP {resp.status_code})"
            elif resp.status_code >= 400:
                last = f"error (HTTP {resp.status_code})"
            else:
                try:
                    return resp.json()
                except ValueError:
                    last = "error (response was not JSON)"
        if attempt < tries:
            reading.notes.append(f"{reading.item}: attempt {attempt} failed ({last}); retried.")
    raise FetchError(last)


def _parse_mdy(s) -> date | None:
    try:
        return datetime.strptime(str(s).strip(), "%m/%d/%Y").date()
    except (TypeError, ValueError):
        return None


def _to_number(v) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        f = float(v)
    else:
        try:
            f = float(str(v).strip().replace(",", ""))
        except (TypeError, ValueError):
            return None
    return f if math.isfinite(f) and f > 0 else None


def extract(rows, item: dict, src_cfg: dict) -> tuple[float, str, list[str]]:
    """Pick the value for one item from API rows. Returns (value, as_of, notes).
    Raises FetchError('no data found (...)') when there is no usable value."""
    if not isinstance(rows, list):
        raise FetchError("no data found (unexpected response shape)")
    flt = item["row_filter"]
    match = [r for r in rows if isinstance(r, dict)
             and all(str(r.get(k) or "").strip() == str(v) for k, v in flt.items())]
    if not match:
        raise FetchError("no data found (no matching row in lookback window)")
    dated = [(_parse_mdy(r.get(src_cfg["date_field"])), r) for r in match]
    known = [d for d, _ in dated if d]
    latest = max(known) if known else None
    cur = [r for d, r in dated if d == latest]
    if len(cur) != 1:
        raise FetchError(f"no data found ({len(cur)} matching rows for the latest date; expected 1)")
    row = cur[0]
    unit = str(row.get(src_cfg.get("unit_field", "price_unit")) or "")
    want = src_cfg.get("expected_unit_contains")
    if want and want.lower() not in unit.lower():
        raise FetchError("no data found (unexpected unit in source)")
    value = _to_number(row.get(item["value_field"]))
    if value is None:
        raise FetchError(f"no data found ({item['value_field']} empty or not a number)")
    as_of = latest.isoformat() if latest else NOT_STATED
    return round(value, 4), as_of, []


def read_item(item: dict, src_cfg: dict, fetch_cfg: dict, today_et: date) -> Reading:
    retrieved = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rd = Reading(item["item_id"], item["item"], item["unit"], item["source_url"], retrieved)
    try:
        key = os.environ.get(src_cfg["api_key_env"])
        if not key:
            raise FetchError(f"blocked ({src_cfg['api_key_env']} is not set)")
        start = today_et - timedelta(days=int(src_cfg.get("lookback_days", 10)))
        q = f"{src_cfg['date_param']}={start:%m/%d/%Y}:{today_et:%m/%d/%Y}"
        data = _get_json(item["source_url"], {"q": q}, (key, ""), fetch_cfg, rd)
        rows = data.get("results") if isinstance(data, dict) else data
        rd.value, rd.as_of, notes = extract(rows, item, src_cfg)
        rd.notes.extend(notes)
    except FetchError as exc:
        rd.status, rd.reason, rd.value = "FAILED", exc.reason, None
    except Exception as exc:  # parser bug or unexpected data: fail this item only
        rd.status, rd.reason, rd.value = "FAILED", f"error ({type(exc).__name__} while parsing)", None
    return rd


def read_fixture_item(item: dict, fixture: dict, today: date | None = None) -> Reading:
    """Test mode: build a reading from fixtures/ instead of the live API.
    A fixture report date after today is refused (never a future date)."""
    retrieved = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rd = Reading(item["item_id"], item["item"], item["unit"], item["source_url"], retrieved, attempts=1)
    entry = (fixture.get("readings") or {}).get(item["item_id"])
    if entry is None:
        rd.status, rd.reason = "FAILED", "no data found (item not in fixture)"
    elif "fail" in entry:
        rd.status, rd.reason = "FAILED", str(entry["fail"])
    else:
        v = _to_number(entry.get("value"))
        if v is None:
            rd.status, rd.reason = "FAILED", "no data found (fixture value not a number)"
        else:
            as_of = str(entry.get("as_of") or NOT_STATED)
            try:
                future = today is not None and date.fromisoformat(as_of) > today
            except ValueError:
                future = False
            if future:
                rd.status, rd.reason = "FAILED", f"no data found (fixture report date {as_of} is in the future)"
            else:
                rd.value, rd.as_of = round(v, 4), as_of
    return rd
