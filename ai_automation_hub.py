"""
AI Side Hustle Automation Hub
Covers: Speed-to-Lead, Document Processing, Follow-up Sequences,
        Database Reactivation, and Internal Reporting
"""

import os
import json
import time
import smtplib
import logging
from datetime import datetime, timedelta
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from dataclasses import dataclass, field, asdict
from typing import Optional
import anthropic

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger(__name__)

client = anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY", ""))

# ---------------------------------------------------------------------------
# Shared data models
# ---------------------------------------------------------------------------

@dataclass
class Lead:
    id: str
    name: str
    email: str
    phone: str
    source: str                     # "website_form" | "facebook_ad" | "referral" | ...
    message: str = ""
    received_at: str = field(default_factory=lambda: datetime.utcnow().isoformat())
    responded_at: Optional[str] = None
    status: str = "new"             # new | contacted | qualified | closed | reactivated
    score: int = 0
    tags: list = field(default_factory=list)


@dataclass
class Document:
    id: str
    file_path: str
    doc_type: str                   # "contract" | "invoice" | "intake_form" | "proposal"
    raw_text: str = ""
    extracted: dict = field(default_factory=dict)
    summary: str = ""
    action_items: list = field(default_factory=list)
    processed_at: Optional[str] = None


@dataclass
class FollowUpSequence:
    lead_id: str
    sequence_name: str              # "new_lead" | "no_response" | "post_meeting"
    steps_sent: int = 0
    next_send_at: Optional[str] = None
    completed: bool = False


@dataclass
class Report:
    period: str                     # "daily" | "weekly"
    generated_at: str = field(default_factory=lambda: datetime.utcnow().isoformat())
    metrics: dict = field(default_factory=dict)
    insights: str = ""
    recommendations: list = field(default_factory=list)


# ---------------------------------------------------------------------------
# Utility: call Claude with prompt caching
# ---------------------------------------------------------------------------

def call_claude(system: str, user: str, max_tokens: int = 1024) -> str:
    response = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=max_tokens,
        system=[
            {
                "type": "text",
                "text": system,
                "cache_control": {"type": "ephemeral"},  # prompt caching
            }
        ],
        messages=[{"role": "user", "content": user}],
    )
    return response.content[0].text.strip()


# ---------------------------------------------------------------------------
# 1. SPEED-TO-LEAD
# ---------------------------------------------------------------------------
# Trigger  : New lead webhook (website form, FB Lead Ad, CRM event)
# Steps    : Parse lead → score with Claude → generate personalized reply
#            → send email/SMS → log response time → update CRM status
# Tools    : Anthropic API, SMTP / Twilio (SMS), CRM REST API
# Output   : Lead replied to within ~60 s; CRM record updated; log entry

SPEED_TO_LEAD_SYSTEM = """You are a warm, professional sales assistant.
Given a new inbound lead's info and message, do two things:
1. Score the lead 1-10 (10 = highest buying intent). Output as JSON key "score".
2. Write a short (<120 word), personalized first-touch reply that:
   - Addresses them by first name
   - References their specific need/question
   - Proposes a concrete next step (call, demo, free consult)
   - Ends with a friendly CTA
Output valid JSON: {"score": <int>, "reply": "<string>"}"""


def speed_to_lead(lead: Lead) -> Lead:
    log.info("Speed-to-lead triggered for %s (%s)", lead.name, lead.id)

    prompt = (
        f"Lead name: {lead.name}\n"
        f"Source: {lead.source}\n"
        f"Message: {lead.message or 'No message provided'}\n"
        "Return JSON only."
    )

    raw = call_claude(SPEED_TO_LEAD_SYSTEM, prompt, max_tokens=512)

    try:
        result = json.loads(raw)
        lead.score = result.get("score", 5)
        reply_body = result.get("reply", "Thanks for reaching out! We'll be in touch shortly.")
    except json.JSONDecodeError:
        log.warning("Claude returned non-JSON; using fallback reply.")
        lead.score = 5
        reply_body = "Thanks for reaching out! We'll be in touch very soon."

    _send_email(
        to=lead.email,
        subject="We got your message — let's connect",
        body=reply_body,
    )

    lead.responded_at = datetime.utcnow().isoformat()
    lead.status = "contacted"
    log.info("Lead %s scored %d and replied to in < 1 min.", lead.id, lead.score)
    return lead


# ---------------------------------------------------------------------------
# 2. DOCUMENT PROCESSING
# ---------------------------------------------------------------------------
# Trigger  : New file dropped into a watched folder / uploaded via API
# Steps    : Extract text (PyMuPDF / Textract) → classify doc type
#            → extract key fields → summarize → flag action items
# Tools    : Anthropic API, file system watcher (watchdog), optional OCR
# Output   : Structured JSON with fields, summary, action items; filed in DB

DOCUMENT_SYSTEM = """You are an expert document analyst.
Given document text, return ONLY valid JSON with these keys:
- "doc_type": one of contract|invoice|intake_form|proposal|other
- "key_fields": dict of important extracted fields (dates, amounts, parties, deadlines)
- "summary": 2-3 sentence plain-English summary
- "action_items": list of strings — tasks someone must complete"""


def process_document(doc: Document) -> Document:
    log.info("Processing document %s (%s)", doc.id, doc.file_path)

    # In production replace with PyMuPDF / AWS Textract extraction
    text_to_analyze = doc.raw_text or f"[Simulated text from {doc.file_path}]"

    raw = call_claude(
        DOCUMENT_SYSTEM,
        f"Document text:\n\n{text_to_analyze[:8000]}",  # stay within token budget
        max_tokens=1024,
    )

    try:
        result = json.loads(raw)
        doc.doc_type = result.get("doc_type", "other")
        doc.extracted = result.get("key_fields", {})
        doc.summary = result.get("summary", "")
        doc.action_items = result.get("action_items", [])
    except json.JSONDecodeError:
        log.warning("Document parse failed for %s; storing raw output.", doc.id)
        doc.summary = raw

    doc.processed_at = datetime.utcnow().isoformat()
    log.info("Document %s → type=%s, %d action items.", doc.id, doc.doc_type, len(doc.action_items))
    return doc


# ---------------------------------------------------------------------------
# 3. FOLLOW-UP SEQUENCES
# ---------------------------------------------------------------------------
# Trigger  : Lead status change OR scheduled job (daily cron)
# Steps    : Determine sequence + step → generate context-aware message
#            → send via email/SMS → schedule next step → mark complete
# Tools    : Anthropic API, SMTP, scheduler (APScheduler / cron)
# Output   : Drip email/SMS sent; sequence progress updated in DB

FOLLOWUP_SEQUENCES = {
    "new_lead": [
        ("Day 1",  "You just reached out — here's what happens next"),
        ("Day 3",  "Quick question about your goals"),
        ("Day 7",  "One last resource before I go quiet"),
    ],
    "no_response": [
        ("Day 2",  "Did my last email land in spam?"),
        ("Day 5",  "Checking in one more time"),
        ("Day 10", "Closing your file — unless you want to reconnect"),
    ],
    "post_meeting": [
        ("Same day", "Great talking with you — here's your recap"),
        ("Day 2",   "Proposal attached"),
        ("Day 5",   "Any questions on the proposal?"),
    ],
}

FOLLOWUP_SYSTEM = """You are a concise, human-sounding sales writer.
Write a short follow-up email (under 100 words) for the given step and context.
Be direct, conversational, and include ONE clear call-to-action.
Output only the email body — no subject line, no sign-off block."""


def send_followup_step(lead: Lead, sequence: FollowUpSequence) -> FollowUpSequence:
    steps = FOLLOWUP_SEQUENCES.get(sequence.sequence_name, [])
    idx = sequence.steps_sent

    if idx >= len(steps):
        sequence.completed = True
        log.info("Sequence '%s' completed for lead %s.", sequence.sequence_name, lead.id)
        return sequence

    timing, context_hint = steps[idx]
    prompt = (
        f"Lead name: {lead.name}\n"
        f"Sequence: {sequence.sequence_name}\n"
        f"Step timing: {timing}\n"
        f"Email purpose: {context_hint}\n"
        f"Lead score: {lead.score}/10"
    )

    body = call_claude(FOLLOWUP_SYSTEM, prompt, max_tokens=300)

    _send_email(to=lead.email, subject=context_hint, body=body)

    sequence.steps_sent += 1
    if sequence.steps_sent < len(steps):
        days_until_next = [1, 2, 4][min(idx, 2)]
        sequence.next_send_at = (
            datetime.utcnow() + timedelta(days=days_until_next)
        ).isoformat()
    else:
        sequence.completed = True

    log.info(
        "Follow-up step %d/%d sent to %s (seq=%s).",
        sequence.steps_sent, len(steps), lead.email, sequence.sequence_name,
    )
    return sequence


# ---------------------------------------------------------------------------
# 4. DATABASE REACTIVATION
# ---------------------------------------------------------------------------
# Trigger  : Scheduled weekly job OR manual "run reactivation" command
# Steps    : Pull dormant leads (no contact > N days) → segment by last
#            interaction → generate personalized re-engagement message
#            → send → tag outcome
# Tools    : Anthropic API, CRM/DB query, SMTP
# Output   : Re-engagement emails sent; leads re-tagged; response rate tracked

REACTIVATION_SYSTEM = """You are a master re-engagement copywriter.
Write a short (under 120 words), warm reactivation email that:
- Acknowledges time has passed without pressure
- Delivers one piece of genuine value (insight, resource, or relevant news)
- Ends with a soft, low-friction CTA (reply, one-click link, quick question)
Output only the email body."""


def reactivate_dormant_leads(leads: list[Lead], dormant_days: int = 60) -> list[Lead]:
    cutoff = datetime.utcnow() - timedelta(days=dormant_days)
    dormant = [
        l for l in leads
        if l.status not in ("closed",)
        and (l.responded_at is None or datetime.fromisoformat(l.responded_at) < cutoff)
    ]

    log.info("Reactivating %d dormant leads (inactive > %d days).", len(dormant), dormant_days)

    for lead in dormant:
        prompt = (
            f"Lead name: {lead.name}\n"
            f"Original source: {lead.source}\n"
            f"Original message: {lead.message or 'none'}\n"
            f"Days since last contact: {dormant_days}+"
        )
        body = call_claude(REACTIVATION_SYSTEM, prompt, max_tokens=400)
        _send_email(
            to=lead.email,
            subject="Checking in — still relevant for you?",
            body=body,
        )
        lead.status = "reactivated"
        lead.tags.append("reactivation_sent")
        log.info("Reactivation email sent to %s (%s).", lead.name, lead.email)

    return dormant


# ---------------------------------------------------------------------------
# 5. INTERNAL REPORTING
# ---------------------------------------------------------------------------
# Trigger  : Daily/weekly cron OR on-demand slash command
# Steps    : Aggregate metrics from DB → feed to Claude → generate
#            narrative insights + recommendations → distribute report
# Tools    : Anthropic API, DB queries, email/Slack webhook
# Output   : Plain-English report with KPIs, trends, and action items

REPORTING_SYSTEM = """You are a sharp business analyst.
Given a JSON metrics snapshot, write a concise internal report with:
1. "insights": 3-5 key observations in plain English (what the numbers mean)
2. "recommendations": 3 concrete, prioritized action items for next period
Output valid JSON: {"insights": "<string>", "recommendations": ["<str>", ...]}"""


def generate_report(period: str, raw_metrics: dict) -> Report:
    log.info("Generating %s report.", period)

    prompt = f"Period: {period}\nMetrics:\n{json.dumps(raw_metrics, indent=2)}"
    raw = call_claude(REPORTING_SYSTEM, prompt, max_tokens=800)

    report = Report(period=period, metrics=raw_metrics)
    try:
        result = json.loads(raw)
        report.insights = result.get("insights", "")
        report.recommendations = result.get("recommendations", [])
    except json.JSONDecodeError:
        report.insights = raw

    _distribute_report(report)
    log.info("Report generated and distributed for period: %s.", period)
    return report


def _distribute_report(report: Report) -> None:
    body = (
        f"=== {report.period.upper()} REPORT — {report.generated_at[:10]} ===\n\n"
        f"INSIGHTS\n{report.insights}\n\n"
        "RECOMMENDATIONS\n"
        + "\n".join(f"  {i+1}. {r}" for i, r in enumerate(report.recommendations))
        + "\n\nMETRICS SNAPSHOT\n"
        + json.dumps(report.metrics, indent=2)
    )
    _send_email(
        to=os.environ.get("REPORT_EMAIL", "owner@example.com"),
        subject=f"[Auto-Report] {report.period.capitalize()} — {report.generated_at[:10]}",
        body=body,
    )


# ---------------------------------------------------------------------------
# Shared email sender (swap for Twilio for SMS, Slack for internal)
# ---------------------------------------------------------------------------

def _send_email(to: str, subject: str, body: str) -> None:
    smtp_host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    smtp_port = int(os.environ.get("SMTP_PORT", "587"))
    smtp_user = os.environ.get("SMTP_USER", "")
    smtp_pass = os.environ.get("SMTP_PASS", "")
    from_addr = os.environ.get("FROM_EMAIL", smtp_user)

    if not smtp_user:
        log.warning("[MOCK EMAIL] To: %s | Subject: %s\n%s", to, subject, body)
        return

    msg = MIMEMultipart()
    msg["From"] = from_addr
    msg["To"] = to
    msg["Subject"] = subject
    msg.attach(MIMEText(body, "plain"))

    try:
        with smtplib.SMTP(smtp_host, smtp_port) as server:
            server.starttls()
            server.login(smtp_user, smtp_pass)
            server.sendmail(from_addr, to, msg.as_string())
        log.info("Email sent → %s", to)
    except Exception as exc:
        log.error("Email failed for %s: %s", to, exc)


# ---------------------------------------------------------------------------
# Demo runner — shows all 5 automations end-to-end
# ---------------------------------------------------------------------------

def run_demo():
    print("\n" + "=" * 60)
    print("  AI AUTOMATION HUB — FULL DEMO")
    print("=" * 60)

    # --- 1. Speed-to-Lead ---
    print("\n[1] SPEED-TO-LEAD")
    lead = Lead(
        id="lead_001",
        name="Sarah Johnson",
        email="sarah@example.com",
        phone="+15551234567",
        source="website_form",
        message="Hi, I'm interested in your social media management service. "
                "I run a small e-commerce brand and need help scaling our Instagram.",
    )
    lead = speed_to_lead(lead)
    print(f"    Score: {lead.score}/10 | Status: {lead.status} | Replied: {lead.responded_at}")

    # --- 2. Document Processing ---
    print("\n[2] DOCUMENT PROCESSING")
    doc = Document(
        id="doc_001",
        file_path="/uploads/contract_sarahjohnson.pdf",
        doc_type="unknown",
        raw_text=(
            "SERVICE AGREEMENT dated June 1, 2026 between Acme Agency LLC ('Agency') "
            "and Sarah Johnson ('Client'). Services: Instagram content creation, 3 posts/week. "
            "Term: 3 months. Fee: $1,500/month due on the 1st. "
            "Client must provide brand assets by June 5. "
            "Either party may cancel with 14 days written notice."
        ),
    )
    doc = process_document(doc)
    print(f"    Type: {doc.doc_type} | Fields: {list(doc.extracted.keys())} | Actions: {len(doc.action_items)}")

    # --- 3. Follow-up Sequence ---
    print("\n[3] FOLLOW-UP SEQUENCE")
    seq = FollowUpSequence(lead_id=lead.id, sequence_name="new_lead")
    seq = send_followup_step(lead, seq)
    print(f"    Steps sent: {seq.steps_sent} | Next send: {seq.next_send_at} | Done: {seq.completed}")

    # --- 4. Database Reactivation ---
    print("\n[4] DATABASE REACTIVATION")
    old_lead = Lead(
        id="lead_099",
        name="Marcus Webb",
        email="marcus@example.com",
        phone="+15559876543",
        source="referral",
        message="Wanted info on your consulting packages.",
        received_at=(datetime.utcnow() - timedelta(days=75)).isoformat(),
        responded_at=(datetime.utcnow() - timedelta(days=75)).isoformat(),
        status="contacted",
    )
    reactivated = reactivate_dormant_leads([lead, old_lead], dormant_days=60)
    print(f"    Reactivated: {len(reactivated)} lead(s) → {[l.name for l in reactivated]}")

    # --- 5. Internal Reporting ---
    print("\n[5] INTERNAL REPORTING")
    metrics = {
        "period": "weekly",
        "new_leads": 14,
        "leads_contacted_within_5min": 12,
        "avg_response_time_minutes": 3.2,
        "documents_processed": 7,
        "follow_up_emails_sent": 31,
        "reactivation_emails_sent": 8,
        "reactivation_reply_rate_pct": 25,
        "deals_closed": 2,
        "revenue_this_week_usd": 3000,
        "open_action_items": 5,
    }
    report = generate_report("weekly", metrics)
    print(f"    Insights preview: {report.insights[:120]}...")
    print(f"    Top recommendation: {report.recommendations[0] if report.recommendations else 'N/A'}")

    print("\n" + "=" * 60)
    print("  DEMO COMPLETE")
    print("=" * 60 + "\n")


if __name__ == "__main__":
    run_demo()
