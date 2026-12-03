"""AgentMail delivery with recipient rules enforced in code.

- Any address on jmu.edu or dukes.jmu.edu (or a subdomain) is refused. This
  list is hard-coded here and merged with config; config can add domains but
  can never remove these.
- The daily summary goes ONLY to the owner address (environment variable
  named in config, default OWNER_EMAIL). Any other recipient, including the
  memo inbox, refuses the whole send.
- Memos (Phase 2) go only to the owner plus the configured memo inbox(es);
  the tester CC is allowed only in test mode.

API keys and the owner address are read from the environment and are never
printed or logged.
"""
from __future__ import annotations

import base64
import os

HARD_BLOCKED_DOMAINS = ("jmu.edu", "dukes.jmu.edu")


class RecipientBlocked(Exception):
    pass


def _norm(addr: str) -> str:
    return (addr or "").strip().lower()


def is_blocked(addr: str, extra_domains=()) -> bool:
    domain = _norm(addr).rsplit("@", 1)[-1]
    blocked = {d.lower() for d in (*HARD_BLOCKED_DOMAINS, *extra_domains)}
    return any(domain == b or domain.endswith("." + b) for b in blocked)


def owner_email(email_cfg: dict) -> str:
    addr = _norm(os.environ.get(email_cfg.get("owner_email_env", "OWNER_EMAIL"), ""))
    if not addr or "@" not in addr:
        raise RecipientBlocked(f"Refusing to send: {email_cfg.get('owner_email_env', 'OWNER_EMAIL')} is not set")
    if is_blocked(addr, email_cfg.get("blocked_domains", [])):
        raise RecipientBlocked("Refusing to send: owner address is on a blocked domain")
    return addr


def check_all(addrs, email_cfg: dict):
    if not addrs:
        raise RecipientBlocked("Refusing to send: recipient list is empty")
    bad = [a for a in addrs if is_blocked(a, email_cfg.get("blocked_domains", []))]
    if bad:
        raise RecipientBlocked(f"Refusing to send: blocked recipient domain ({len(bad)} address(es))")


def summary_recipients(email_cfg: dict, requested=None) -> list[str]:
    """The daily summary may go to the owner and nobody else."""
    owner = owner_email(email_cfg)
    to = [owner] if requested is None else [_norm(a) for a in requested]
    check_all(to, email_cfg)
    if to != [owner]:
        raise RecipientBlocked("Refusing to send: the daily summary may only go to the owner address")
    return to


def memo_recipients(email_cfg: dict, test_mode: bool) -> tuple[list[str], list[str]]:
    """(to, cc) for an escalation memo (used in Phase 2)."""
    owner = owner_email(email_cfg)
    to = [owner] + [_norm(a) for a in email_cfg.get("memo_extra_recipients", [])]
    cc = [_norm(a) for a in email_cfg.get("test_cc", [])] if test_mode else []
    check_all(to + cc, email_cfg)
    return to, cc


def _client():
    from agentmail import AgentMail
    api_key = os.environ.get("AGENTMAIL_API_KEY")
    if not api_key:
        raise RuntimeError("AGENTMAIL_API_KEY is not set")
    return AgentMail(api_key=api_key)


def send_summary(email_cfg: dict, subject: str, body: str, pdf: bytes, filename: str, idempotency_key: str) -> str:
    to = summary_recipients(email_cfg)   # re-checked at send time, never from fetched data
    resp = _client().inboxes.messages.send(
        email_cfg["sender_inbox"],
        to=to,
        subject=subject,
        text=body,
        attachments=[{"content": base64.b64encode(pdf).decode("ascii"),
                      "filename": filename, "content_type": "application/pdf"}],
        idempotency_key=idempotency_key,
    )
    return getattr(resp, "message_id", "") or "sent"


# --------------------------------------------------------------------------- Phase 2: memos

class ApprovalRequired(Exception):
    pass


def draft_recipients(email_cfg: dict, test_mode: bool) -> tuple[list[str], list[str]]:
    """(to, cc) for a DRAFT memo or reminder: the approver (owner) only; in test
    mode the tester CC is added so a non-approver reply can be tested. The
    memo inbox never receives a draft."""
    owner = owner_email(email_cfg)
    cc = [_norm(a) for a in email_cfg.get("test_cc", [])] if test_mode else []
    memo_inboxes = {_norm(a) for a in email_cfg.get("memo_extra_recipients", [])}
    if memo_inboxes & set(cc):
        raise RecipientBlocked("Refusing to send: a draft may not go to the memo inbox")
    check_all([owner] + cc, email_cfg)
    return [owner], cc


def require_approval(notice: dict, email_cfg: dict):
    """The final memo may go out only after an accepted APPROVE from the owner
    address on the draft's thread, recorded in the escalation log."""
    ap = notice.get("approval") or {}
    if ap.get("decision") != "APPROVE" or not ap.get("accepted") or not ap.get("on_draft_thread"):
        raise ApprovalRequired(f"Refusing to send final memo for {notice.get('notice_id')}: no accepted APPROVE")
    if _norm(ap.get("from")) != owner_email(email_cfg):
        raise ApprovalRequired(f"Refusing to send final memo for {notice.get('notice_id')}: approval not from the approver")


def _attachment(pdf: bytes, filename: str) -> dict:
    return {"content": base64.b64encode(pdf).decode("ascii"), "filename": filename, "content_type": "application/pdf"}


def send_draft(email_cfg: dict, test_mode: bool, subject: str, body: str, pdf: bytes, filename: str,
               idempotency_key: str) -> tuple[str, str]:
    to, cc = draft_recipients(email_cfg, test_mode)
    kwargs = dict(to=to, subject=subject, text=body, attachments=[_attachment(pdf, filename)],
                  idempotency_key=idempotency_key)
    if cc:
        kwargs["cc"] = cc
    resp = _client().inboxes.messages.send(email_cfg["sender_inbox"], **kwargs)
    return getattr(resp, "message_id", ""), getattr(resp, "thread_id", "")


def send_reminder(email_cfg: dict, draft_message_id: str, body: str, pdf: bytes, filename: str,
                  idempotency_key: str) -> str:
    """One reminder, as a reply on the draft's thread, to the approver only."""
    owner = owner_email(email_cfg)
    check_all([owner], email_cfg)
    resp = _client().inboxes.messages.reply(email_cfg["sender_inbox"], draft_message_id, to=[owner], text=body,
                                            attachments=[_attachment(pdf, filename)], idempotency_key=idempotency_key)
    return getattr(resp, "message_id", "")


def send_final(email_cfg: dict, notice: dict, subject: str, body: str, pdf: bytes, filename: str,
               idempotency_key: str) -> str:
    require_approval(notice, email_cfg)
    to = memo_recipients(email_cfg, test_mode=False)[0]
    resp = _client().inboxes.messages.send(email_cfg["sender_inbox"], to=to, subject=subject, text=body,
                                           attachments=[_attachment(pdf, filename)], idempotency_key=idempotency_key)
    return getattr(resp, "message_id", "")


def list_messages(email_cfg: dict, after=None):
    """All messages in the sender inbox (metadata), oldest first."""
    from datetime import timezone
    if after is not None and after.tzinfo is not None:
        after = after.astimezone(timezone.utc)   # AgentMail requires UTC ('...Z')
    client, out, token = _client(), [], None
    while True:
        resp = client.inboxes.messages.list(email_cfg["sender_inbox"], limit=100, page_token=token,
                                            after=after, ascending=True)
        out.extend(getattr(resp, "messages", None) or [])
        token = getattr(resp, "next_page_token", None)
        if not token:
            return out


def get_message(email_cfg: dict, message_id: str):
    return _client().inboxes.messages.get(email_cfg["sender_inbox"], message_id)


def summary_already_sent(email_cfg: dict, date_et: str, after=None, timeout_s: int = 20) -> str | None:
    """Read-only duplicate check against AgentMail itself: return the message id
    of a live '[Value Summary] <date_et>' already sent from the sender inbox,
    else None. Raises on any API error/timeout (the caller logs it and still
    sends; the history.json guard still applies)."""
    from datetime import timezone
    inbox = email_cfg["sender_inbox"].lower()
    want = f"[Value Summary] {date_et}"
    if after is not None and after.tzinfo is not None:
        after = after.astimezone(timezone.utc)   # AgentMail requires UTC ('...Z')
    resp = _client().inboxes.messages.list(email_cfg["sender_inbox"], limit=50, subject=[want], after=after,
                                           request_options={"timeout_in_seconds": timeout_s, "max_retries": 1})
    for m in getattr(resp, "messages", None) or []:
        frm = (getattr(m, "from_", "") or "").lower()
        subj = getattr(m, "subject", "") or ""
        if inbox in frm and subj.startswith(want):
            return getattr(m, "message_id", "") or "found"
    return None
