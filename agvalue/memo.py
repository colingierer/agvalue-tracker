"""One-page VALUE NOTIFICATION MEMO PDF (Part 6).

Every number in the table and header comes from code (handoff entry, re-fetch,
reference row). Only the two-sentence Summary comes from the model, and it is
number-checked before it gets here.
"""
from __future__ import annotations

import io
from datetime import datetime
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import inch
from reportlab.platypus import Paragraph, SimpleDocTemplate, Table, TableStyle

from .summary import fmt_et, page_count

NOT_STATED = "Not stated by source"


def _styles():
    base = dict(fontName="Helvetica", fontSize=9, leading=11.5)
    return {
        "title": ParagraphStyle("t", fontName="Helvetica-Bold", fontSize=16, leading=19, spaceAfter=4),
        "test": ParagraphStyle("x", fontName="Helvetica-Bold", fontSize=9, leading=11.5, textColor=colors.HexColor("#8a1c1c")),
        "hdr": ParagraphStyle("h", **base),
        "notice": ParagraphStyle("n", fontName="Helvetica-Oblique", fontSize=8.5, leading=11, textColor=colors.HexColor("#8a1c1c")),
        "h2": ParagraphStyle("h2", fontName="Helvetica-Bold", fontSize=10.5, leading=13, spaceBefore=8, spaceAfter=3),
        "body": ParagraphStyle("b", **base),
        "cell": ParagraphStyle("c", fontName="Helvetica", fontSize=8.5, leading=10.5),
        "cellb": ParagraphStyle("cb", fontName="Helvetica-Bold", fontSize=8.5, leading=10.5),
    }


def status_text(notice: dict, agent_cfg: dict, tz) -> str:
    ap = notice.get("approval") or {}
    if ap.get("accepted") and ap.get("decision") == "APPROVE":
        at = datetime.fromisoformat(ap["at_utc"]).astimezone(tz)
        return f"APPROVED by {agent_cfg['approver_name']}, {fmt_et(at)}"
    return "DRAFT, pending approval"


def item_line(entry: dict, ref: dict | None) -> str:
    crit = (ref or {}).get("criticality") or "No matching item in reference file"
    return f"{entry['item']} cash bid | {crit}"


def trigger_line(entry: dict) -> str:
    c = entry["conditions"]
    return (f"Bid rose {c['pct_change']:+.2f}% (from ${entry['previous_value']:.4f} to ${entry['current_value']:.4f} "
            f"per bushel), which is at least the {c['min_pct_rise']:.1f}% minimum rise, AND ${entry['current_value']:.4f} "
            f"is at or above the ${c['target']:.4f} target sell price. Both conditions met.")


def deadline_line(ref: dict | None, agent_cfg: dict) -> str:
    if ref and ref.get("decision_deadline"):
        return f"{ref['decision_deadline']} (from reference file, decision_deadline). Source states no deadline."
    return f"{agent_cfg['policy_deadline']} (from policy; not stated by source or reference file)"


def render(entry: dict, ref: dict | None, refetch: dict, summary_text: str, notice: dict, agent_cfg: dict,
           generated_et: datetime, tz, test_mode: bool) -> bytes:
    st = _styles()
    E = lambda t: escape(str(t))
    link = lambda url, text: f'<link href="{E(url)}" color="blue">{E(text)}</link>'
    title = ("TEST — " if test_mode else "") + "VALUE NOTIFICATION MEMO"
    c = entry["conditions"]
    flow = [Paragraph(E(title), st["title"])]
    if test_mode:
        flow.append(Paragraph("TEST MODE — simulated readings from fixtures/, not live USDA data.", st["test"]))
    rows = [
        ("Notice ID", notice["notice_id"]),
        ("Status", status_text(notice, agent_cfg, tz)),
        ("Generated", fmt_et(generated_et)),
        ("To", agent_cfg["memo_to"]),
        ("From", agent_cfg["memo_from"]),
        ("Approver", agent_cfg["approver_name"]),
        ("Item and criticality", item_line(entry, ref)),
        ("Trigger rule fired", trigger_line(entry)),
        ("Response deadline", deadline_line(ref, agent_cfg)),
    ]
    for k, v in rows:
        flow.append(Paragraph(f"<b>{E(k)}:</b> {E(v)}", st["hdr"]))
    flow.append(Paragraph(E(agent_cfg["verification_notice"]), st["notice"]))

    flow.append(Paragraph("Summary", st["h2"]))
    flow.append(Paragraph(E(summary_text), st["body"]))
    if ref:
        flow.append(Paragraph(f"<b>Business use:</b> {E(ref.get('business_use') or NOT_STATED)} &nbsp; "
                              f"<b>Target sell price:</b> ${ref['target']:.4f} &nbsp; <b>Owner:</b> {E(ref.get('owner') or NOT_STATED)} "
                              f"&nbsp; <b>Decision deadline:</b> {E(ref.get('decision_deadline') or NOT_STATED)}", st["body"]))
    else:
        flow.append(Paragraph("No matching item in reference file.", st["body"]))

    flow.append(Paragraph("Triggered items", st["h2"]))
    head = ["Item", "Previous value", "Current value", "Change", "Threshold crossed"]
    change = round(entry["current_value"] - entry["previous_value"], 4)
    t = Table([[Paragraph(h, st["cellb"]) for h in head], [
        Paragraph(E(entry["item"]), st["cell"]),
        Paragraph(f"${entry['previous_value']:.4f}<br/>({E(entry.get('previous_as_of') or NOT_STATED)})", st["cell"]),
        Paragraph(f"{link(entry['source_url'], '$%.4f' % entry['current_value'])}<br/>({E(entry.get('as_of') or NOT_STATED)})", st["cell"]),
        Paragraph(f"{change:+.4f}<br/>({c['pct_change']:+.2f}%)", st["cell"]),
        Paragraph(f"Rise ≥ {c['min_pct_rise']:.1f}%: met; at or above target ${c['target']:.4f}: met", st["cell"]),
    ]], colWidths=[w * inch for w in (1.9, 1.15, 1.15, 0.95, 2.35)])
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e6ebf0")),
        ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#b0b8c0")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]))
    flow.append(t)
    flow.append(Paragraph(f"Unit: {E(entry.get('unit', 'USD per bushel'))}. Values link to the USDA AMS source.", st["body"]))

    flow.append(Paragraph("Time sensitivity", st["h2"]))
    flow.append(Paragraph(f"Offer expiration: {NOT_STATED}. USDA cash bids are daily reports; this bid is as of report date "
                          f"{E(entry.get('as_of') or NOT_STATED)}. Re-checked at draft time: "
                          f"${refetch['value']:.4f} (report date {E(refetch['as_of'])}, retrieved {E(refetch['retrieved'])}).",
                          st["body"]))

    flow.append(Paragraph("Sources", st["h2"]))
    flow.append(Paragraph(f"{E(entry['item'])} ({E(entry['refetch']['report'])}): {link(entry['source_url'], entry['source_url'])}",
                          st["body"]))
    flow.append(Paragraph(f"Reference row: reference.csv, item_id {E(entry['item_id'])}"
                          + ("" if ref else " (no matching item in reference file)"), st["body"]))

    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=letter, leftMargin=0.6 * inch, rightMargin=0.6 * inch, topMargin=0.5 * inch,
                      bottomMargin=0.5 * inch, title=title, author=agent_cfg["memo_from"]).build(flow)
    pdf = buf.getvalue()
    if page_count(pdf) != 1:
        raise RuntimeError(f"Memo for {notice['notice_id']} is {page_count(pdf)} pages; refusing to send")
    return pdf
