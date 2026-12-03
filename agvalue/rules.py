"""Trigger rule (Part 4) and duplicate prevention (Part 8).

Escalate when BOTH:
  (a) the bid rose at least trigger.min_pct_rise % from the previous reading, AND
  (b) the bid is at or above the item's target in reference.csv.

Re-trigger: an item with an active notice escalates again only after its bid
falls below target and then meets the rule again (the fall marks the notice
"Trigger cleared"), or after it rises retrigger.additional_rise_pct % past the
bid that triggered the active notice. Otherwise the run logs "Duplicate
skipped" and nothing is drafted.

All thresholds come from config.json.
"""
from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

EMPTY_LOG = {"version": 1, "entries": []}
INITIAL_STATUS = None   # blank at handoff; Phase 2 sets Drafted, then Approved / Rejected / Reminder sent / Trigger cleared


def _cmp_target(value: float, target: float, mode: str) -> bool:
    if mode == "at_or_above":
        return value >= target
    raise ValueError(f"Unknown trigger.target_comparison: {mode}")


def evaluate(r, ref_row, trig_cfg: dict) -> dict:
    """Condition values for one OK reading (never for Failed)."""
    min_pct = float(trig_cfg["min_pct_rise"])
    target = (ref_row or {}).get("target")
    cond_a = r.pct is not None and r.pct >= min_pct
    cond_b = target is not None and _cmp_target(r.value, target, trig_cfg.get("target_comparison", "at_or_above"))
    return {
        "pct_change": r.pct, "min_pct_rise": min_pct, "cond_a_rise_met": bool(cond_a),
        "target": target, "target_comparison": trig_cfg.get("target_comparison", "at_or_above"),
        "cond_b_target_met": bool(cond_b), "both_met": bool(cond_a and cond_b),
    }


def next_notice_id(log, day_et: date, test_mode: bool = False, reserved_ids=()) -> str:
    """gierer-YYYY-MMDD-NN (live) or gierer-TEST-YYYY-MMDD-NN (test mode):
    Eastern date plus a per-day sequence number. `reserved_ids` (e.g. notice
    IDs in archived test logs) are never reused."""
    prefix = f"gierer-{'TEST-' if test_mode else ''}{day_et:%Y}-{day_et:%m%d}-"
    ids = [e["notice_id"] for e in log["entries"] if e.get("kind") == "notice"] + list(reserved_ids)
    seqs = [int(i[len(prefix):]) for i in ids if i.startswith(prefix) and i[len(prefix):].isdigit()]
    return f"{prefix}{max(seqs, default=0) + 1:02d}"


def _notices(log, item_id):
    return [e for e in log["entries"] if e.get("kind") == "notice" and e["item_id"] == item_id]


def active_notice(log, item_id):
    ns = [n for n in _notices(log, item_id) if not n.get("cleared")]
    return ns[-1] if ns else None


def process(readings, reference: dict, cfg: dict, log: dict, run_utc: str, test_mode: bool, reserved_ids=()):
    """Returns (escalations, conditions_by_item, events). Mutates `log` in
    memory; the caller saves it only when the run is delivered."""
    trig, retrig = cfg["trigger"], cfg["retrigger"]
    add_pct = float(retrig["additional_rise_pct"])
    escalations, conds, events = [], {}, []
    day_et = datetime.fromisoformat(run_utc).astimezone(ZoneInfo(cfg["report"]["timezone"])).date()
    items = {it["item_id"]: it for it in cfg["items"]}

    for r in readings:
        if r.status != "OK":
            continue
        ref = reference.get(r.item_id)
        c = evaluate(r, ref, trig)
        conds[r.item_id] = c
        act = active_notice(log, r.item_id)

        # Re-arm: bid fell back below target -> active notice's trigger is cleared.
        if act and retrig.get("rearm_after_fall_below_target", True) and c["target"] is not None \
                and not c["cond_b_target_met"]:
            act["cleared"] = True
            act.setdefault("timestamps", {})["trigger_cleared_utc"] = run_utc
            ev = {"kind": "event", "notice_id": act["notice_id"], "item_id": r.item_id, "item": r.item,
                  "trigger_values": {"current_value": r.value, "target": c["target"]},
                  "status": "Trigger cleared", "timestamps": {"logged_utc": run_utc}}
            log["entries"].append(ev)
            events.append(ev)
            act = None

        if act and c["cond_b_target_met"] and not c["both_met"]:
            # Still at/above target while a notice is active, without a new rise:
            # log a "Duplicate skipped" row ONLY. Never drafts, never sends, and
            # never changes the active notice's status or cleared flag.
            need = round(act["trigger_values"]["current_value"] * (1 + add_pct / 100), 4)
            ev = {"kind": "event", "notice_id": act["notice_id"], "item_id": r.item_id, "item": r.item,
                  "trigger_values": {"previous_value": r.previous, "current_value": r.value, **c,
                                     "original_trigger_value": act["trigger_values"]["current_value"],
                                     "retrigger_needs_at_least": need},
                  "status": "Duplicate skipped", "reason": "still at or above target with an active notice; no new rise",
                  "timestamps": {"logged_utc": run_utc}}
            log["entries"].append(ev)
            events.append(ev)
            continue

        if not c["both_met"]:
            continue

        trigger_values = {"previous_value": r.previous, "current_value": r.value, **c}
        if act:
            need = round(act["trigger_values"]["current_value"] * (1 + add_pct / 100), 4)
            if r.value < need:
                ev = {"kind": "event", "notice_id": act["notice_id"], "item_id": r.item_id, "item": r.item,
                      "trigger_values": {**trigger_values, "original_trigger_value": act["trigger_values"]["current_value"],
                                         "retrigger_needs_at_least": need},
                      "status": "Duplicate skipped", "reason": "met the rule again but below the re-trigger threshold",
                      "timestamps": {"logged_utc": run_utc}}
                log["entries"].append(ev)
                events.append(ev)
                continue
            act.setdefault("timestamps", {})["superseded_utc"] = run_utc
            act["cleared"] = True   # superseded by the new notice below

        notice_id = next_notice_id(log, day_et, test_mode, reserved_ids)
        notice = {"kind": "notice", "notice_id": notice_id, "item_id": r.item_id, "item": r.item,
                  "trigger_values": trigger_values, "status": INITIAL_STATUS, "cleared": False,
                  "status_history": [],
                  "timestamps": {"handed_off_utc": run_utc, "updated_utc": run_utc}}
        log["entries"].append(notice)
        events.append(notice)
        escalations.append({
            "notice_id": notice_id, "item_id": r.item_id, "item": r.item,
            "previous_value": r.previous, "current_value": r.value, "unit": r.unit,
            "previous_as_of": r.previous_as_of, "as_of": r.as_of,
            "conditions": {
                "pct_change": c["pct_change"], "min_pct_rise": c["min_pct_rise"], "rise_condition_met": c["cond_a_rise_met"],
                "target": c["target"], "target_comparison": c["target_comparison"], "target_condition_met": c["cond_b_target_met"],
            },
            "source_url": r.source_url, "date_retrieved": r.retrieved,
            # what the Phase 2 agent needs to re-fetch this one value without reading the item list
            "refetch": {k: items[r.item_id][k] for k in ("report", "slug_id", "source_url", "value_field", "row_filter")},
        })
    return escalations, conds, events
