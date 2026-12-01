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
