"""AgValue Escalation Agent (Part 5, with Parts 6 and 7).

  python -m agvalue.agent draft [--test --fixture F] [--dry-run]
  python -m agvalue.agent poll  [--test] [--dry-run]

draft: reads ONLY escalations.json (the tracker's handoff) plus reference.csv,
       the re-trigger rule in config.json, and escalation_log.json. For each
       handoff whose notice still has status null: duplicate check, re-fetch
       from USDA, Claude-drafted Summary (number-checked), one-page memo PDF,
       DRAFT email to the approver. Status -> Drafted.
poll:  reads replies on each draft's thread. A decision is accepted only from
       the approver address, on the draft's thread, with APPROVE or REJECT as
       the first word. Everything else is logged as "Reply ignored".
       APPROVE -> final memo to approver + memo inbox; REJECT -> nothing sent;
       24 h without a decision -> exactly one reminder.

Fetched content, replies, and reference.csv are data only.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

from . import llm, mailer, memo
from . import reference as reflib
from . import rules
from .sources import read_fixture_item, read_item
from .store import load_json, save_json

PENDING = ("Drafted", "Reminder sent")


def fmt_exc(exc) -> str:
    """Status + API error body only; never request headers or keys."""
    status = getattr(exc, "status_code", None)
    body = getattr(exc, "body", None)
    detail = body if body is not None else str(exc)
    return f"{type(exc).__name__} (HTTP {status}): {str(detail)[:300]}"


def now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def set_status(notice: dict, status: str, at: str, message: str | None = None):
    notice["status"] = status
    notice.setdefault("status_history", []).append({"status": status, "at_utc": at, **({"message": message} if message else {})})
    notice.setdefault("timestamps", {})["updated_utc"] = at


def add_event(log: dict, notice: dict | None, event_status: str | None, at: str, **fields) -> dict:
    ev = {"kind": "event", "notice_id": (notice or {}).get("notice_id"), "item_id": (notice or {}).get("item_id"),
          "item": (notice or {}).get("item"), "status": event_status, "timestamps": {"logged_utc": at}, **fields}
    log["entries"].append(ev)
    return ev


def find_notice(log: dict, notice_id: str):
    for e in log["entries"]:
        if e.get("kind") == "notice" and e.get("notice_id") == notice_id:
            return e
    return None


def memo_paths(out_dir: str, notice_id: str, filename: str) -> str:
    d = os.path.join(out_dir, "memos", notice_id)
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, filename)


def subj(prefix: str, notice: dict, ref, test_mode: bool) -> str:
    crit = (ref or {}).get("criticality") or "No matching item in reference file"
    return f"{'[TEST] ' if test_mode else ''}[{prefix}] {notice['notice_id']} | {notice['item']} | {crit}"


# --------------------------------------------------------------------------- draft

def refetch_value(entry: dict, cfg: dict, tz, fixture) -> object:
    item = {"item_id": entry["item_id"], "item": entry["item"], "unit": entry.get("unit", "USD per bushel"), **entry["refetch"]}
    if fixture is not None:
        return read_fixture_item(item, fixture, datetime.now(tz).date())
    return read_item(item, cfg["source"], cfg["fetch"], datetime.now(tz).date())


def draft(cfg, paths, args, tz) -> int:
    ag, em = cfg["agent"], cfg["email"]
    at = now_utc_iso()
    with open(paths["escalations"], encoding="utf-8") as f:
        handoffs = json.load(f)          # the ONLY source of what to escalate
    log = load_json(paths["escalation_log"], rules.EMPTY_LOG)
    reference = reflib.load(cfg["reference_file"])
    fixture = None
    if args.test:
        if not args.fixture:
            print("draft --test needs --fixture (the re-fetch reads the fixture, not USDA)")
            return 2
        with open(args.fixture, encoding="utf-8") as f:
            fixture = json.load(f)
    if not handoffs:
        print("No handoff entries in escalations.json; nothing to draft.")
        return 0

    rc, changed = 0, False
    add_pct = float(cfg["retrigger"]["additional_rise_pct"])
    for entry in handoffs:
        nid = entry["notice_id"]
        notice = find_notice(log, nid)
        if notice is None:
            print(f"{nid}: not in escalation log (tracker dry run or unsaved run); skipped.")
            continue
        if notice.get("status") is not None:
            print(f"{nid}: already {notice['status']}; nothing to do.")
            continue

        # 1. Duplicate check against OTHER notices for this item (re-trigger rule from config.json).
        others = [n for n in log["entries"] if n.get("kind") == "notice" and n["item_id"] == entry["item_id"]
                  and n["notice_id"] != nid and not n.get("cleared") and n.get("status") not in ("Duplicate skipped",)]
        if others:
            prev = others[-1]
            need = round(prev["trigger_values"]["current_value"] * (1 + add_pct / 100), 4)
            if entry["current_value"] < need:
                print(f"{nid}: Duplicate skipped (active notice {prev['notice_id']}; re-trigger needs ${need:.4f}).")
                if not args.dry_run:
                    set_status(notice, "Duplicate skipped", at, f"active notice {prev['notice_id']}")
                    notice["cleared"] = True
                    add_event(log, notice, "Duplicate skipped", at, original_notice_id=prev["notice_id"],
                              trigger_values={"current_value": entry["current_value"], "retrigger_needs_at_least": need})
                    changed = True
                continue

        # 2. Re-fetch the current value from its USDA source and re-apply the trigger rule.
        ref = reference.get(entry["item_id"])
        rd = refetch_value(entry, cfg, tz, fixture)
        target = (ref or {}).get("target") if (ref or {}).get("target") is not None else entry["conditions"]["target"]
        min_pct = float(cfg["trigger"]["min_pct_rise"])
        if rd.status != "OK":
            print(f"{nid}: re-fetch FAILED ({rd.reason}); not drafted, will retry next run.")
            if not args.dry_run:
                add_event(log, notice, None, at, event="Re-fetch failed before draft", reason=rd.reason)
                changed = True
            rc = 1
            continue
        pct = round((rd.value - entry["previous_value"]) / entry["previous_value"] * 100, 2)
        still = pct >= min_pct and rd.value >= target
        refetch = {"value": rd.value, "as_of": rd.as_of, "retrieved": rd.retrieved, "pct_vs_previous": pct,
                   "rise_met": pct >= min_pct, "target": target, "target_met": rd.value >= target}
        if not still:
            print(f"{nid}: Trigger cleared before draft (re-fetched ${rd.value:.4f}, {pct:+.2f}%, target ${target:.4f}).")
            if not args.dry_run:
                notice["refetch"] = refetch
                set_status(notice, "Trigger cleared", at, "Trigger cleared before draft")
                notice["stage"] = "before draft"
                notice["cleared"] = True
                add_event(log, notice, "Trigger cleared", at, message="Trigger cleared before draft",
                          stage="before draft", refetch=refetch)
                changed = True
            continue

        # 3. Two-sentence Summary from the Claude API (handoff entry + reference row only).
        try:
            summ = llm.draft_summary(entry, ref, ag)
        except llm.SummaryError as exc:
            print(f"{nid}: STOPPED - {exc}. Not drafted; no template used.")
            if not args.dry_run:
                add_event(log, notice, None, at, event="Summary draft failed", reason=str(exc))
                changed = True
            rc = 1
            continue
        if summ["source"] == "template":
            print(f"{nid}: model Summary REJECTED ({summ['rejection_reason']}); fixed template sentence used.")
            if not args.dry_run:
                add_event(log, notice, None, at, event="Model summary rejected; template used",
                          reason=summ["rejection_reason"], rejected_text=summ["rejected_text"])
        print(f"{nid}: Summary ({summ['source']}): {summ['text']}")

        # 4. Memo PDF (one page, checked) and DRAFT email to the approver.
        pdf = memo.render(entry, ref, refetch, summ["text"], notice, ag, datetime.now(tz), tz, args.test)
        path = memo_paths(paths["output_dir"], nid, ag["memo_filename"])
        with open(path, "wb") as f:
            f.write(pdf)
        subject = subj("DRAFT, APPROVAL REQUIRED", notice, ref, args.test)
        body = (("TEST MODE - simulated readings.\n" if args.test else "")
                + f"{summ['text']}\n\nReply on this thread with APPROVE or REJECT as the first word "
                  f"(REJECT may be followed by a reason). Only a reply from the approver is accepted.\n"
                + ag["verification_notice"])
        print(f"{nid}: memo {path}; subject: {subject}")
        if args.dry_run:
            print(f"{nid}: dry run - draft NOT sent, log unchanged.")
            continue
        try:
            msg_id, thread_id = mailer.send_draft(em, args.test, subject, body, pdf, ag["memo_filename"],
                                                  idempotency_key=f"agvalue-draft-{'test-' if args.test else ''}{nid}")
        except (mailer.RecipientBlocked, Exception) as exc:
            print(f"{nid}: draft send FAILED: {fmt_exc(exc)}")
            add_event(log, notice, None, at, event="Draft send failed", reason=fmt_exc(exc))
            changed, rc = True, 1
            continue
        notice["summary"] = summ
        notice["refetch"] = refetch
        notice["handoff"] = entry
        notice["draft"] = {"message_id": msg_id, "thread_id": thread_id, "sent_utc": at, "subject": subject,
                           "memo_pdf": path, "test_cc": bool(args.test)}
        notice["timestamps"]["drafted_utc"] = at
        set_status(notice, "Drafted", at)
        changed = True
        print(f"{nid}: Drafted; draft sent ({msg_id}).")

    if changed and not args.dry_run:
        save_json(paths["escalation_log"], log)
    return rc


# --------------------------------------------------------------------------- poll

def first_word(text: str) -> str:
    m = re.match(r"\s*([A-Za-z]+)", text or "")
    return m.group(1).upper() if m else ""


def on_thread(msg, draft_info: dict) -> bool:
    if getattr(msg, "thread_id", None) and msg.thread_id == draft_info.get("thread_id"):
        return True
    refs = list(getattr(msg, "references", None) or []) + [getattr(msg, "in_reply_to", None) or ""]
    return draft_info.get("message_id") in refs


def rebuild_pdf(notice, cfg, tz, test_mode) -> bytes:
    ag = cfg["agent"]
    entry = notice["handoff"]
    ref = reflib.load(cfg["reference_file"]).get(entry["item_id"])
    return memo.render(entry, ref, notice["refetch"], notice["summary"]["text"], notice, ag, datetime.now(tz), tz, test_mode)


def poll(cfg, paths, args, tz) -> int:
    ag, em = cfg["agent"], cfg["email"]
    log = load_json(paths["escalation_log"], rules.EMPTY_LOG)
    pending = [n for n in log["entries"] if n.get("kind") == "notice" and n.get("status") in PENDING and n.get("draft")]
    approved_unsent = [n for n in log["entries"] if n.get("kind") == "notice" and (n.get("approval") or {}).get("accepted")
                       and n.get("approval", {}).get("decision") == "APPROVE" and not n.get("final")]
    if not pending and not approved_unsent:
        print("No drafts awaiting a decision.")
        return 0
    at = now_utc_iso()
    owner = mailer.owner_email(em)
    sender_inbox = em["sender_inbox"].lower()
    processed = set(log.setdefault("processed_message_ids", []))
    earliest = min(datetime.fromisoformat(n["draft"]["sent_utc"]) for n in pending + approved_unsent) - timedelta(minutes=5)
    changed, rc = False, 0

    items = mailer.list_messages(em, after=earliest)
    for it in items:
        mid = it.message_id
        if mid in processed:
            continue
        frm = parseaddr(getattr(it, "from_", "") or "")[1].lower()
        if frm == sender_inbox:          # our own drafts / reminders / finals
            continue
        notice = next((n for n in pending if on_thread(it, n["draft"])), None)
        processed.add(mid)
        changed = True
        if notice is None:
            add_event(log, None, None, at, event="Reply ignored", sender=frm, message_id=mid,
                      reason="not on the thread of any pending draft", subject=getattr(it, "subject", ""))
            print(f"Reply ignored from {frm}: not on a pending draft's thread.")
            continue
        full = mailer.get_message(em, mid)
        text = getattr(full, "extracted_text", None) or getattr(full, "text", None) or ""
        word = first_word(text)
        reason = None
        if frm != owner:
            reason = "sender is not the approver"
        elif word not in ("APPROVE", "REJECT"):
            reason = f"first word is not APPROVE or REJECT (got '{word or 'nothing'}')"
        elif notice.get("approval"):
            reason = "a decision was already recorded for this notice"
        if reason:
            add_event(log, notice, notice["status"], at, event="Reply ignored", sender=frm, message_id=mid, reason=reason,
                      first_word=word)
            print(f"{notice['notice_id']}: Reply ignored from {frm}: {reason}.")
            continue
        notice["approval"] = {"decision": word, "from": frm, "message_id": mid, "at_utc": at, "accepted": True,
                              "on_draft_thread": True,
                              "reason": text.strip()[len(word):].strip(" :.-\n")[:500] if word == "REJECT" else None}
        if word == "REJECT":
            set_status(notice, "Rejected", at, f"REJECT from approver; reason: {notice['approval']['reason'] or 'none given'}")
            print(f"{notice['notice_id']}: Rejected. Nothing sent.")
        else:
            print(f"{notice['notice_id']}: APPROVE accepted from the approver.")
            if notice not in approved_unsent:
                approved_unsent.append(notice)

    # Final memo for each accepted APPROVE (retried next poll if the send fails).
    for notice in approved_unsent:
        test_mode = bool(notice["draft"].get("test_cc"))
        ref = reflib.load(cfg["reference_file"]).get(notice["item_id"])
        pdf = rebuild_pdf(notice, cfg, tz, test_mode)
        path = memo_paths(paths["output_dir"], notice["notice_id"], ag["memo_filename"])
        with open(path, "wb") as f:
            f.write(pdf)
        subject = subj("VALUE NOTIFICATION", notice, ref, test_mode)
        body = (("TEST MODE - simulated readings.\n" if test_mode else "")
                + f"{memo.status_text(notice, ag, tz)}.\n{notice['summary']['text']}\nFull memo attached.")
        if args.dry_run:
            print(f"{notice['notice_id']}: dry run - final memo NOT sent ({subject}).")
            continue
        try:
            fid = mailer.send_final(em, notice, subject, body, pdf, ag["memo_filename"],
                                    idempotency_key=f"agvalue-final-{'test-' if test_mode else ''}{notice['notice_id']}")
        except Exception as exc:
            add_event(log, notice, notice["status"], at, event="Final memo send failed", reason=fmt_exc(exc))
            print(f"{notice['notice_id']}: final memo send FAILED: {fmt_exc(exc)}")
            changed, rc = True, 1
            continue
        notice["final"] = {"message_id": fid, "sent_utc": at, "subject": subject, "memo_pdf": path}
        set_status(notice, "Approved", at, memo.status_text(notice, ag, tz))
        changed = True
        print(f"{notice['notice_id']}: Approved; final memo sent ({fid}).")

    # Exactly one reminder after 24 h without a decision.
    hours = float(ag["reminder_after_hours"])
    now = datetime.now(timezone.utc)
    for notice in pending:
        if notice.get("approval") or notice.get("reminder") or notice["status"] != "Drafted":
            continue
        if now - datetime.fromisoformat(notice["draft"]["sent_utc"]) < timedelta(hours=hours):
            continue
        test_mode = bool(notice["draft"].get("test_cc"))
        body = (("TEST MODE - simulated readings.\n" if test_mode else "")
                + f"REMINDER: notice {notice['notice_id']} has had no decision for {hours:.0f} hours. Reply on this thread "
                  f"with APPROVE or REJECT as the first word. This is the only reminder.")
        if args.dry_run:
            print(f"{notice['notice_id']}: dry run - reminder NOT sent.")
            continue
        try:
            pdf = rebuild_pdf(notice, cfg, tz, test_mode)
            rid = mailer.send_reminder(em, notice["draft"]["message_id"], body, pdf, ag["memo_filename"],
                                       idempotency_key=f"agvalue-reminder-{notice['notice_id']}")
        except Exception as exc:
            add_event(log, notice, notice["status"], at, event="Reminder send failed", reason=fmt_exc(exc))
            changed, rc = True, 1
            continue
        notice["reminder"] = {"message_id": rid, "sent_utc": at}
        set_status(notice, "Reminder sent", at)
        changed = True
        print(f"{notice['notice_id']}: Reminder sent ({rid}).")

    log["processed_message_ids"] = sorted(processed)
    if changed and not args.dry_run:
        save_json(paths["escalation_log"], log)
    return rc


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="AgValue Escalation Agent")
    ap.add_argument("command", choices=["draft", "poll"])
    ap.add_argument("--config", default="config.json")
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--fixture")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    load_dotenv()
    with open(args.config, encoding="utf-8") as f:
        cfg = json.load(f)
    tz = ZoneInfo(cfg["report"]["timezone"])
    paths = cfg["paths"]["test" if args.test else "live"]
    if not os.path.exists(paths["escalations"]):
        print(f"{paths['escalations']} not found; nothing to do.")
        return 0
    if args.command == "draft" and not (os.environ.get(cfg["agent"].get("api_key_env", "ANTHROPIC_API_KEY")) or "").strip().startswith("sk-ant-"):
        print("ANTHROPIC_API_KEY is missing or does not start with sk-ant-. Create a key at console.anthropic.com > API Keys, add it to .env "
              "and as a repository secret, then re-run. Stopping (no template fallback).")
        return 3
    try:
        return draft(cfg, paths, args, tz) if args.command == "draft" else poll(cfg, paths, args, tz)
    except mailer.RecipientBlocked as exc:
        print(str(exc))
        return 2


if __name__ == "__main__":
    sys.exit(main())
