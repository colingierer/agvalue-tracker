"""AgValue Tracker v1.0 - daily USDA cash grain bid tracker with escalation.

Usage:
  python main.py --check                 fetch live bids and print them (no files written, nothing sent)
  python main.py --dry-run               build the PDF; no send; history and escalation log untouched
  python main.py                         fetch, label, escalate, build PDF, send, save
  python main.py --scheduled             as above, but only sends if it is >= 7:00 a.m. ET and
                                         nothing has been sent this Eastern date (used by Actions)
  python main.py --test --fixture fixtures/case1_meets_rule.json [--dry-run]
                                         simulated readings; TEST in subject/header; test_data/ files
  python main.py --test --reset          delete test_data/ history, logs, and handoff files
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

from agvalue import reference as reflib
from agvalue import rules, runlog
from agvalue.mailer import RecipientBlocked, send_summary, summary_already_sent, summary_recipients
from agvalue.sources import read_fixture_item, read_item
from agvalue.store import History, load_json, save_json
from agvalue.summary import Summary, page_count, render_one_page


def say(msg: str):
    """Print to stdout and, inside GitHub Actions, to the job summary."""
    print(msg)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(msg + "\n\n")


def idempotency_key(today_et: str, run_utc: str, test_mode: bool) -> str:
    """AgentMail allows only A-Z a-z 0-9 - . _ ~ in Idempotency-Key. Live: one
    key per ET date; test: one per run."""
    raw = f"agvalue-test-{run_utc}" if test_mode else f"agvalue-{today_et}"
    return re.sub(r"[^A-Za-z0-9._~-]", "-", raw)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="AgValue Tracker v1.0")
    ap.add_argument("--config", default="config.json")
    ap.add_argument("--check", action="store_true", help="fetch and print readings only")
    ap.add_argument("--dry-run", action="store_true", help="build the PDF without sending")
    ap.add_argument("--save", action="store_true", help="with --dry-run: still save history and escalation log")
    ap.add_argument("--scheduled", action="store_true", help="apply the 7 a.m. ET / once-per-date send gate")
    ap.add_argument("--test", action="store_true", help="read fixtures/ instead of the live API")
    ap.add_argument("--fixture", help="fixture file for --test")
    ap.add_argument("--reset", action="store_true", help="with --test: delete test_data/ state files")
    args = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    load_dotenv()  # local .env; in GitHub Actions values come from repository secrets
    with open(args.config, encoding="utf-8") as f:
        cfg = json.load(f)
    rep = cfg["report"]
    tz = ZoneInfo(rep["timezone"])
    mode = "test" if args.test else "live"
    paths = cfg["paths"][mode]

    if args.reset:
        if not args.test:
            print("--reset only applies to test mode (--test --reset).")
            return 2
        for key in ("history", "escalation_log", "escalations", "run_log"):
            if os.path.exists(paths[key]):
                os.remove(paths[key])
        print("Test state cleared.")
        return 0

    now_utc = datetime.now(timezone.utc)
    now_et = now_utc.astimezone(tz)
    run_utc = now_utc.isoformat(timespec="seconds")
    today_et = now_et.strftime("%Y-%m-%d")
    for k in ("history", "escalation_log", "escalations", "run_log"):
        if os.path.dirname(paths[k]):
            os.makedirs(os.path.dirname(paths[k]), exist_ok=True)
    os.makedirs(paths["output_dir"], exist_ok=True)

    base_log = {"run_utc": run_utc, "run_et": now_et.isoformat(timespec="seconds"), "mode": mode,
                "dry_run": args.dry_run, "scheduled": args.scheduled}
    history = History(paths["history"])

    # ---- send gate (Lab 6 lesson: never skip only because the run started late)
    skip = None
    if args.scheduled and now_et.hour < int(rep["earliest_send_hour"]):
        skip = f"before {rep['earliest_send_hour']}:00 a.m. ET (now {now_et:%H:%M} ET)"
    elif not args.test and not args.dry_run and not args.check and history.last_send_date == today_et:
        skip = f"already sent for {today_et} ET"
    if skip:
        say(f"SKIPPED: {skip}. Nothing fetched or sent.")
        runlog.append(paths["run_log"], {**base_log, "result": "skipped", "skip_reasons": [skip], "send_result": "skipped"})
        return 0

    if not args.dry_run and not args.check:
        try:
            summary_recipients(cfg["email"])
        except RecipientBlocked as exc:
            say(str(exc))
            runlog.append(paths["run_log"], {**base_log, "result": "refused", "send_result": str(exc)})
            return 2

    # ---- readings
    fixture = None
    if args.test:
        if not args.fixture:
            print("--test needs --fixture fixtures/<case>.json")
            return 2
        with open(args.fixture, encoding="utf-8") as f:
            fixture = json.load(f)   # simulated data only
        readings = [read_fixture_item(item, fixture, now_et.date()) for item in cfg["items"]]
    else:
        readings = [read_item(item, cfg["source"], cfg["fetch"], now_et.date()) for item in cfg["items"]]
    history.label(readings)

    for r in readings:
        extra = f" ({r.reason})" if r.reason else ""
        val = f"${r.value:.4f}" if r.value is not None else "—"
        pct = f" {r.pct:+.2f}%" if r.pct is not None else ""
        print(f"  {r.item_id:<10} {r.label:<9} {val:>10}{pct} as of {r.as_of}{extra}")
    if args.check:
        return 0

    # ---- trigger rule + duplicate prevention
    reference = reflib.load(cfg["reference_file"])
    esc_log = load_json(paths["escalation_log"], rules.EMPTY_LOG)
    reserved = []
    if args.test:   # keep test notice IDs unique across archived test logs (test_data/archive*/)
        import glob
        for p in glob.glob(os.path.join(os.path.dirname(paths["escalation_log"]) or ".", "archive*", "escalation_log.json")):
            with open(p, encoding="utf-8") as f:
                reserved += [e["notice_id"] for e in json.load(f).get("entries", []) if e.get("kind") == "notice"]
    escalations, conds, events = rules.process(readings, reference, cfg, esc_log, run_utc, args.test, reserved)
    save_json(paths["escalations"], escalations)
    with open(paths["escalations"], encoding="utf-8") as f:
        n_escalations_file = len(json.load(f))

    since = datetime.fromisoformat(history.last_run_utc).astimezone(tz) if history.last_run_utc else None
    extra_notes = []
    if fixture is not None:
        extra_notes.append(f"TEST fixture: {os.path.basename(args.fixture)} — {fixture.get('description', '')}")
    missing_ref = [r.item for r in readings if r.status == "OK" and (reference.get(r.item_id) or {}).get("target") is None]
    if missing_ref:
        extra_notes.append("No target in reference.csv (cannot escalate): " + ", ".join(missing_ref))
    summary = Summary(readings, escalations,
                      [e for e in events if e.get("status") == "Duplicate skipped"],
                      [e for e in events if e.get("status") == "Trigger cleared"],
                      reference, now_et, since, args.test, extra_notes)
    n_escalated = int(summary.counts_line.split("|")[1].split()[0])
    assert n_escalated == n_escalations_file == len(escalations), \
        f"escalated count mismatch: summary {n_escalated}, escalations.json {n_escalations_file}"

    pdf, omitted = render_one_page(summary, cfg)
    pages = page_count(pdf)
    prefix = "TEST-" if args.test else ""
    pdf_path = os.path.join(paths["output_dir"], f"{prefix}value-summary-{today_et}.pdf")
    with open(pdf_path, "wb") as f:
        f.write(pdf)

    subject = f"{'[TEST] ' if args.test else ''}[Value Summary] {today_et} | {len(summary.changed)} changed | {n_escalated} escalated"
    body_lines = [("TEST MODE - simulated readings, not live USDA data.\n" if args.test else "") + summary.counts_line]
    for e in escalations:
        c = e["conditions"]
        body_lines.append(f"ESCALATED: {e['item']} ${e['previous_value']:.4f} -> ${e['current_value']:.4f} "
                          f"({c['pct_change']:+.2f}%), target ${c['target']:.4f}")
    for r in summary.failed:
        body_lines.append(f"FAILED: {r.item} ({r.reason})")
    body_lines.append(f"Full summary is the attached PDF. {rep['verification_notice']}")
    body = "\n".join(body_lines)
    print(f"PDF: {pdf_path} ({pages} page, {omitted} items omitted)")
    print(f"Subject: {subject}")

    sent_date, dup_check, already = None, None, None
    if not args.dry_run and not args.test and pages == 1:
        # Second guard, independent of git timing: ask AgentMail whether today's
        # live summary already went out. If this check fails, log it and send
        # anyway (a check failure must never cause a missed day); the
        # history.json guard above still applied.
        try:
            day_start = now_et.replace(hour=0, minute=0, second=0, microsecond=0)
            already = summary_already_sent(cfg["email"], today_et, after=day_start)
            dup_check = f"AgentMail check: {'already sent (' + already + ')' if already else 'no summary sent yet today'}"
        except Exception as exc:
            dup_check = (f"AgentMail duplicate check FAILED ({type(exc).__name__}, HTTP {getattr(exc, 'status_code', None)}); "
                         f"sending anyway - history.json guard still applied")
        say(dup_check)
    if pages != 1:
        send_result = f"NOT SENT: PDF is {pages} pages"
    elif args.dry_run:
        send_result = "dry run (not sent)"
    elif already:
        send_result = "skipped"
    else:
        try:
            key = idempotency_key(today_et, run_utc, args.test)
            msg_id = send_summary(cfg["email"], subject, body, pdf, os.path.basename(pdf_path), idempotency_key=key)
            send_result, sent_date = f"sent ({msg_id})", today_et
        except RecipientBlocked as exc:
            send_result = f"refused: {exc}"
        except Exception as exc:  # status + API error body only; never headers or keys
            status = getattr(exc, "status_code", None)
            detail = getattr(exc, "body", None) or str(exc)
            send_result = f"send failed: {type(exc).__name__} (HTTP {status}): {str(detail)[:400]}"
    say(f"Send: {send_result}")

    skip_reasons = []
    if already:
        skip_reasons.append(f"already sent for {today_et} ET (found in AgentMail: {already})")
        say(f"SKIPPED: {skip_reasons[0]}. No second summary sent.")
    delivered = sent_date is not None or (args.dry_run and args.save)
    entry = {**base_log,
             "items": [{"item_id": r.item_id, "label": r.label, "status": r.status, "reason": r.reason,
                        "value": r.value, "as_of": r.as_of, "previous": r.previous, "pct": r.pct,
                        "attempts": r.attempts} for r in readings],
             "changed": len(summary.changed), "escalated": [e["notice_id"] for e in escalations],
             "duplicates_skipped": [e["item_id"] for e in summary.duplicate_events],
             "triggers_cleared": [e["item_id"] for e in summary.clear_events],
             "pages": pages, "omitted": omitted, "pdf": pdf_path, "send_result": send_result,
             "delivered": delivered, "skip_reasons": skip_reasons, "dup_check": dup_check}
    if not args.dry_run or args.save:
        history.record_run(entry, readings, delivered, sent_date)
        if already:
            history.data["last_send_date_et"] = today_et   # later runs today skip at the cheap history guard
        history.save()
        if delivered:
            save_json(paths["escalation_log"], esc_log)
    ok = send_result.startswith(("sent", "dry run", "skipped"))
    runlog.append(paths["run_log"], {**entry, "result": ("skipped" if already else "ok") if ok else "error"})
    if send_result.startswith("refused"):
        return 2
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
