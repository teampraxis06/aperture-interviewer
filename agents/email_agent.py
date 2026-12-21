"""
agents/email_agent.py
Email Agent: sends the interview report to the candidate once the
interview and report generation are complete. Four providers:

  smtp    - any standard SMTP server (Gmail SMTP, SES, a company mail
        server). Needs SMTP_HOST/SMTP_USERNAME/SMTP_PASSWORD/EMAIL_FROM.
        NOTE: does not work on Render's free tier -- Render blocks all
        outbound traffic to SMTP ports 25/465/587 on free web services,
        regardless of host/port/credentials. Use brevo/resend/mailjet
        instead if deployed there.
  brevo   - Brevo's transactional email REST API. Free tier: 300 emails/
        day, no domain required (just verify your sender email), no
        credit card. Just BREVO_API_KEY.
  resend  - Resend's transactional email REST API. Free tier: 3,000
        emails/month (100/day), no credit card required, just
        RESEND_API_KEY. CAVEAT: without a verified domain, the sandbox
        sender (onboarding@resend.dev) can only send to the Resend
        account's own registered email, not arbitrary recipients.
  mailjet - Mailjet's transactional email REST API. Free tier: 6,000
        emails/month (200/day), no domain required (signup email is
        auto-validated as a sender), no credit card. Needs
        MAILJET_API_KEY and MAILJET_API_SECRET.
  emailjs - EmailJS's REST API, sending through the user's own Gmail
        account via OAuth. No domain, no sender verification, no SMTP
        App Password. Free tier: 200 emails/month (the trade-off for
        skipping domain setup entirely). Needs EMAILJS_SERVICE_ID,
        EMAILJS_TEMPLATE_ID, EMAILJS_PRIVATE_KEY. PDF attachment only
        goes out if EMAILJS_ATTACHMENT_PARAM is set to match an
        attachment-type variable configured on the EmailJS template;
        otherwise the email still sends, just without the PDF.

Selected via config.EMAIL_PROVIDER. If the selected provider isn't
configured, sending is skipped gracefully rather than crashing the
interview flow — this behavior is unchanged from before.
"""
import base64
import smtplib
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Optional

import requests

from config import config
from utils.logger import get_logger

logger = get_logger("interview")


class EmailSendError(Exception):
    """Raised when sending the report email fails."""


def _providers() -> "list[str]":
    """EMAIL_PROVIDER may be one provider or a comma-separated fallback
    chain, e.g. "mailjet,emailjs" (tried in order until one succeeds)."""
    names = [p.strip().lower() for p in (config.EMAIL_PROVIDER or "").split(",") if p.strip()]
    return names or ["smtp"]


def _provider_configured(name: str) -> bool:
    if name == "brevo":
        return bool(config.BREVO_API_KEY and config.EMAIL_FROM)
    if name == "resend":
        return bool(config.RESEND_API_KEY and config.EMAIL_FROM)
    if name == "mailjet":
        return bool(config.MAILJET_API_KEY and config.MAILJET_API_SECRET and config.EMAIL_FROM)
    if name == "emailjs":
        return bool(
            config.EMAILJS_SERVICE_ID
            and config.EMAILJS_TEMPLATE_ID
            and config.EMAILJS_PRIVATE_KEY
            and config.EMAIL_FROM
        )
    return bool(config.SMTP_HOST and config.SMTP_USERNAME and config.SMTP_PASSWORD and config.EMAIL_FROM)


def _missing_reason(name: str) -> str:
    return {
        "brevo": "BREVO_API_KEY/EMAIL_FROM missing",
        "resend": "RESEND_API_KEY/EMAIL_FROM missing",
        "mailjet": "MAILJET_API_KEY/MAILJET_API_SECRET/EMAIL_FROM missing",
        "emailjs": "EMAILJS_SERVICE_ID/EMAILJS_TEMPLATE_ID/EMAILJS_PRIVATE_KEY/EMAIL_FROM missing",
    }.get(name, "SMTP_HOST/SMTP_USERNAME/SMTP_PASSWORD/EMAIL_FROM missing")


def is_configured() -> bool:
    return any(_provider_configured(n) for n in _providers())


def _build_full_report_body(
    candidate_name: str, role: str, report_json: dict, session_id: Optional[str]
) -> str:
    """Full report as plain text, used when no PDF can be attached."""
    r = report_json or {}
    lines = [
        f"Hi {candidate_name},",
        "",
        f"Thanks for completing your interview{f' for {role}' if role else ''}. Here is your report.",
        "",
        f"OVERALL SCORE: {r.get('overall_score', 'N/A')}/10",
        f"  Technical: {r.get('technical_score', 'N/A')}/10",
        f"  Communication: {r.get('communication_score', 'N/A')}/10",
        f"  Confidence: {r.get('confidence_score', 'N/A')}/10",
        f"  Problem solving: {r.get('problem_solving_score', 'N/A')}/10",
        f"Questions asked: {r.get('questions_asked', 'N/A')}",
    ]
    if r.get("recommendation"):
        lines += ["", f"RECOMMENDATION: {r['recommendation']}"]
    if r.get("summary"):
        lines += ["", "SUMMARY", r["summary"]]
    for title, key in (("STRENGTHS", "strengths"), ("AREAS TO IMPROVE", "weaknesses"), ("RECOMMENDATIONS", "recommendations")):
        items = r.get(key) or []
        if items:
            lines += ["", title] + [f"  - {i}" for i in items]
    qa = r.get("qa_breakdown") or []
    if qa:
        lines += ["", "QUESTION-BY-QUESTION FEEDBACK"]
        for q in qa:
            lines += [
                "",
                f"Q{q.get('question_number')}. [{q.get('category')}] {q.get('question')}",
                f"  Score: {q.get('score')}/10",
                f"  Feedback: {q.get('feedback')}",
            ]
    base = (config.PUBLIC_BASE_URL or "").rstrip("/")
    if base and session_id:
        lines += ["", f"Download the PDF report: {base}/api/report/{session_id}?format=pdf"]
    lines += ["", f"— {config.EMAIL_FROM_NAME}"]
    return "\n".join(lines)


def send_report_email(
    to_email: str,
    candidate_name: str,
    role: str,
    overall_score: float,
    pdf_path: Optional[str] = None,
    report_json: Optional[dict] = None,
    session_id: Optional[str] = None,
) -> "tuple[bool, Optional[str]]":
    """
    Emails the interview report to the candidate. Returns (True, None) if
    sent, or (False, reason) if email isn't configured or every configured
    provider failed (never raises, so a failed email doesn't take down the
    rest of the interview completion). If EMAIL_PROVIDER is a
    comma-separated list, each provider is tried in order until one
    succeeds. `reason` is a short, user-facing explanation.
    """
    subject = f"Your interview report — {role or 'Interview'}"
    body = (
        f"Hi {candidate_name},\n\n"
        f"Thanks for completing your interview{f' for {role}' if role else ''}. "
        f"Your overall score was {overall_score}/10.\n\n"
        "Your full report, including question-by-question feedback, is attached as a PDF.\n\n"
        f"— {config.EMAIL_FROM_NAME}"
    )

    failures = []
    for name in _providers():
        if not _provider_configured(name):
            reason = f"{name}: not configured ({_missing_reason(name)})."
            logger.warning("%s Skipping for report email to %s.", reason, to_email)
            failures.append(reason)
            continue
        if name == "brevo":
            ok, err = _send_via_brevo(to_email, subject, body, pdf_path)
        elif name == "resend":
            ok, err = _send_via_resend(to_email, subject, body, pdf_path)
        elif name == "mailjet":
            ok, err = _send_via_mailjet(to_email, subject, body, pdf_path)
        elif name == "emailjs":
            ej_body = body
            if not config.EMAILJS_ATTACHMENT_PARAM and report_json:
                # EmailJS free plan can't attach the PDF, so put the whole report in the email body.
                ej_body = _build_full_report_body(candidate_name, role, report_json, session_id)
            ok, err = _send_via_emailjs(to_email, candidate_name, subject, ej_body, pdf_path)
        else:
            ok, err = _send_via_smtp(to_email, subject, body, pdf_path)
        if ok:
            return True, None
        logger.warning("Provider %s failed for %s (%s); trying next if any.", name, to_email, err)
        failures.append(f"{name}: {err}")

    return False, " | ".join(failures) if failures else "Email not configured."


def _send_via_mailjet(
    to_email: str, subject: str, body: str, pdf_path: Optional[str]
) -> "tuple[bool, Optional[str]]":
    message = {
        "From": {"Email": config.EMAIL_FROM, "Name": config.EMAIL_FROM_NAME},
        "To": [{"Email": to_email}],
        "Subject": subject,
        "TextPart": body,
    }
    if pdf_path:
        with open(pdf_path, "rb") as f:
            encoded = base64.b64encode(f.read()).decode("ascii")
        message["Attachments"] = [{
            "ContentType": "application/pdf",
            "Filename": "interview_report.pdf",
            "Base64Content": encoded,
        }]

    try:
        response = requests.post(
            "https://api.mailjet.com/v3.1/send",
            auth=(config.MAILJET_API_KEY, config.MAILJET_API_SECRET),
            json={"Messages": [message]},
            timeout=30,
        )
        if response.status_code in (200, 201):
            logger.info("Report email sent to %s via Mailjet", to_email)
            return True, None
        logger.error("Mailjet send failed for %s: %s %s", to_email, response.status_code, response.text)
        return False, f"Mailjet API returned {response.status_code}: {response.text[:200]}"
    except requests.RequestException as exc:
        logger.error("Failed to send report email to %s via Mailjet: %s", to_email, exc)
        return False, f"Failed to reach Mailjet: {exc}"


def _send_via_resend(
    to_email: str, subject: str, body: str, pdf_path: Optional[str]
) -> "tuple[bool, Optional[str]]":
    payload = {
        "from": f"{config.EMAIL_FROM_NAME} <{config.EMAIL_FROM}>",
        "to": [to_email],
        "subject": subject,
        "text": body,
    }
    if pdf_path:
        with open(pdf_path, "rb") as f:
            encoded = base64.b64encode(f.read()).decode("ascii")
        payload["attachments"] = [{"filename": "interview_report.pdf", "content": encoded}]

    try:
        response = requests.post(
            "https://api.resend.com/emails",
            headers={
                "Authorization": f"Bearer {config.RESEND_API_KEY}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=30,
        )
        if response.status_code in (200, 201):
            logger.info("Report email sent to %s via Resend", to_email)
            return True, None
        logger.error("Resend send failed for %s: %s %s", to_email, response.status_code, response.text)
        return False, f"Resend API returned {response.status_code}: {response.text[:200]}"
    except requests.RequestException as exc:
        logger.error("Failed to send report email to %s via Resend: %s", to_email, exc)
        return False, f"Failed to reach Resend: {exc}"


def _send_via_brevo(
    to_email: str, subject: str, body: str, pdf_path: Optional[str]
) -> "tuple[bool, Optional[str]]":
    payload = {
        "sender": {"name": config.EMAIL_FROM_NAME, "email": config.EMAIL_FROM},
        "to": [{"email": to_email}],
        "subject": subject,
        "textContent": body,
    }
    if pdf_path:
        with open(pdf_path, "rb") as f:
            encoded = base64.b64encode(f.read()).decode("ascii")
        payload["attachment"] = [{"content": encoded, "name": "interview_report.pdf"}]

    try:
        response = requests.post(
            "https://api.brevo.com/v3/smtp/email",
            headers={
                "api-key": config.BREVO_API_KEY,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            json=payload,
            timeout=30,
        )
        if response.status_code in (200, 201):
            logger.info("Report email sent to %s via Brevo", to_email)
            return True, None
        logger.error("Brevo send failed for %s: %s %s", to_email, response.status_code, response.text)
        return False, f"Brevo API returned {response.status_code}: {response.text[:200]}"
    except requests.RequestException as exc:
        logger.error("Failed to send report email to %s via Brevo: %s", to_email, exc)
        return False, f"Failed to reach Brevo: {exc}"


def _send_via_emailjs(
    to_email: str, candidate_name: str, subject: str, body: str, pdf_path: Optional[str]
) -> "tuple[bool, Optional[str]]":
    template_params = {
        "to_email": to_email,
        "to_name": candidate_name,
        "from_name": config.EMAIL_FROM_NAME,
        "reply_to": config.EMAIL_FROM,
        "subject": subject,
        "message": body,
    }
    if pdf_path and config.EMAILJS_ATTACHMENT_PARAM:
        with open(pdf_path, "rb") as f:
            encoded = base64.b64encode(f.read()).decode("ascii")
        template_params[config.EMAILJS_ATTACHMENT_PARAM] = (
            f"data:application/pdf;base64,{encoded}"
        )
    elif pdf_path:
        logger.warning(
            "EMAILJS_ATTACHMENT_PARAM not set — sending report to %s without the PDF attached.",
            to_email,
        )

    payload = {
        "service_id": config.EMAILJS_SERVICE_ID,
        "template_id": config.EMAILJS_TEMPLATE_ID,
        "user_id": config.EMAILJS_PUBLIC_KEY,
        "accessToken": config.EMAILJS_PRIVATE_KEY,
        "template_params": template_params,
    }

    try:
        response = requests.post(
            "https://api.emailjs.com/api/v1.0/email/send",
            headers={"Content-Type": "application/json"},
            json=payload,
            timeout=30,
        )
        if response.status_code == 200:
            logger.info("Report email sent to %s via EmailJS", to_email)
            return True, None
        logger.error("EmailJS send failed for %s: %s %s", to_email, response.status_code, response.text)
        return False, f"EmailJS API returned {response.status_code}: {response.text[:200]}"
    except requests.RequestException as exc:
        logger.error("Failed to send report email to %s via EmailJS: %s", to_email, exc)
        return False, f"Failed to reach EmailJS: {exc}"


def _send_via_smtp(
    to_email: str, subject: str, body: str, pdf_path: Optional[str]
) -> "tuple[bool, Optional[str]]":
    try:
        msg = MIMEMultipart()
        msg["Subject"] = subject
        msg["From"] = f"{config.EMAIL_FROM_NAME} <{config.EMAIL_FROM}>"
        msg["To"] = to_email
        msg.attach(MIMEText(body, "plain"))

        if pdf_path:
            with open(pdf_path, "rb") as f:
                attachment = MIMEApplication(f.read(), _subtype="pdf")
                attachment.add_header(
                    "Content-Disposition", "attachment", filename="interview_report.pdf"
                )
                msg.attach(attachment)

        with smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=30) as server:
            if config.SMTP_USE_TLS:
                server.starttls()
            server.login(config.SMTP_USERNAME, config.SMTP_PASSWORD)
            server.send_message(msg)

        logger.info("Report email sent to %s via SMTP", to_email)
        return True, None

    except smtplib.SMTPAuthenticationError as exc:
        hint = ""
        if "gmail" in (config.SMTP_HOST or "").lower():
            hint = (
                " Gmail rejects your regular account password for SMTP — generate a 16-character "
                "App Password (Google Account > Security > 2-Step Verification > App passwords) "
                "and put that in SMTP_PASSWORD instead."
            )
        logger.error("SMTP authentication failed sending report to %s: %s.%s", to_email, exc, hint)
        return False, "SMTP authentication failed — check SMTP_USERNAME/SMTP_PASSWORD." + hint

    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to send report email to %s via SMTP: %s", to_email, exc)
        return False, f"Failed to send email: {exc}"
