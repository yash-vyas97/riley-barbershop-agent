"""Text-message notifications (Twilio).

After Riley books, moves or cancels an appointment we text:
  * the customer, so they have the details in writing, and
  * the barber, so they know about the change without opening the dashboard.

Texts are sent AFTER Vapi gets its tool answer, so Riley never waits on Twilio.
If Twilio isn't set up (no keys in the environment) nothing is sent, and the
booking still works. Every text, sent or failed, goes in the activity log.
"""
import logging
import os
from datetime import date, time

import requests

import scheduler

log = logging.getLogger("riley")

TWILIO_URL = "https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json"
SHOP_NAME = "The Weeknd Hair Salon"


def settings() -> dict:
    """Read the Twilio settings each time, so tests and Railway variable changes just work."""
    return {
        "sid": os.getenv("TWILIO_ACCOUNT_SID", "").strip(),
        "token": os.getenv("TWILIO_AUTH_TOKEN", "").strip(),
        "from": os.getenv("TWILIO_FROM_NUMBER", "").strip(),
        "shop_phone": os.getenv("SHOP_PHONE", "").strip(),
    }


def enabled() -> bool:
    s = settings()
    return bool(s["sid"] and s["token"] and s["from"])


def barber_phone(barber: str) -> str | None:
    """BARBER_PHONE_ROMEO, BARBER_PHONE_DAMIR, ... in the environment."""
    return os.getenv(f"BARBER_PHONE_{barber.upper()}", "").strip() or None


def to_e164(phone: str) -> str:
    """Twilio wants +1XXXXXXXXXX. We store 10-digit North American numbers."""
    digits = "".join(ch for ch in str(phone) if ch.isdigit())
    return f"+{digits}" if len(digits) == 11 and digits.startswith("1") else f"+1{digits[-10:]}"


def pretty_phone(phone: str) -> str:
    d = "".join(ch for ch in str(phone) if ch.isdigit())[-10:]
    return f"({d[:3]}) {d[3:6]}-{d[6:]}" if len(d) == 10 else str(phone)


def when(appt: dict) -> str:
    d = date.fromisoformat(appt["date"])
    return f"{d.strftime('%a, %b')} {d.day} at {scheduler.spoken_time(time.fromisoformat(appt['start']))}"


def service(appt: dict) -> str:
    return scheduler.SERVICE_INFO.get(appt["service"], (appt["service"].replace("_", " "), 0))[0]


# ---------------------------------------------------------------------------
# What the texts say
# ---------------------------------------------------------------------------

def customer_text(action: str, appt: dict, old: dict | None = None) -> str:
    first = appt["name"].split()[0]
    shop_phone = settings()["shop_phone"]
    change = f" To change it, call {pretty_phone(shop_phone)}." if shop_phone else ""
    if action == "booked":
        return (f"Hi {first}, you're booked at {SHOP_NAME}: {service(appt)} with {appt['barber']}, "
                f"{when(appt)}. 86 Donald St. Please give 12 hours' notice to cancel.{change}")
    if action == "rescheduled":
        return (f"Hi {first}, your {service(appt)} at {SHOP_NAME} has moved to {when(appt)} "
                f"with {appt['barber']} (was {when(old) if old else 'earlier time'}).{change}")
    return (f"Hi {first}, your {service(appt)} with {appt['barber']} on {when(appt)} at "
            f"{SHOP_NAME} is cancelled. Hope to see you another time!")


def barber_text(action: str, appt: dict, old: dict | None = None) -> str:
    who = f"{appt['name']} {pretty_phone(appt['phone'])}"
    if action == "booked":
        return f"Riley: NEW booking. {service(appt)}, {when(appt)}. {who}."
    if action == "rescheduled":
        return f"Riley: MOVED. {service(appt)} for {who} is now {when(appt)} (was {when(old)})."
    return f"Riley: CANCELLED. {service(appt)}, {when(appt)}. {who}. That slot is free again."


def plan_texts(action: str, appt: dict, old: dict | None = None) -> list[dict]:
    """Work out who gets which text for one booking change."""
    texts = [{"to": to_e164(appt["phone"]), "who": "customer",
              "body": customer_text(action, appt, old)}]
    # Tell every barber involved: if a booking moves from Romeo to Damir, both need to know.
    barbers = [appt["barber"]] + ([old["barber"]] if old and old["barber"] != appt["barber"] else [])
    for b in barbers:
        phone = barber_phone(b)
        if phone:
            texts.append({"to": to_e164(phone), "who": f"barber {b}",
                          "body": barber_text(action, appt, old)})
    return texts


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------

def send_sms(to: str, body: str) -> str:
    """Send one text. Returns Twilio's message ID, or raises with Twilio's reason."""
    s = settings()
    response = requests.post(TWILIO_URL.format(sid=s["sid"]), auth=(s["sid"], s["token"]),
                             data={"To": to, "From": s["from"], "Body": body}, timeout=10)
    if response.status_code >= 400:
        try:
            reason = response.json().get("message", response.text)
        except ValueError:
            reason = response.text
        raise RuntimeError(f"Twilio said: {reason}")
    return response.json().get("sid", "")


def masked(phone: str) -> str:
    """Show only the last 4 digits in the log, so the activity page isn't a phone book."""
    return f"…{phone[-4:]}"


def send_texts(texts: list[dict], appointment_id: str, call_id: str | None, record) -> None:
    """Runs in the background after Vapi has its answer. `record` writes to the activity log."""
    for t in texts:
        try:
            message_id = send_sms(t["to"], t["body"])
            record("text_sent", f"Texted the {t['who']} ({masked(t['to'])}): {t['body']}",
                   appointment_id, call_id, {"to": t["to"], "twilio_id": message_id})
        except Exception as e:  # a failed text must never break anything else
            log.warning("TEXT FAILED to %s: %s", t["who"], e)
            record("text_failed", f"Couldn't text the {t['who']} ({masked(t['to'])}). {e}",
                   appointment_id, call_id, {"to": t["to"]})


# ---------------------------------------------------------------------------
# Owner email after every call (Resend)
# ---------------------------------------------------------------------------
# Texts are for the moment; the email is the owner's record of each call: what
# Riley did, the call summary, and a link to the recording on the dashboard.

RESEND_URL = "https://api.resend.com/emails"

EVENT_WORDS = {"booked": "Booked", "rescheduled": "Moved", "cancelled": "Cancelled",
               "blocked": "Blocked", "failed": "Failed", "error": "Error",
               "text_sent": "Text sent", "text_failed": "Text failed"}


def email_settings() -> dict:
    return {
        "key": os.getenv("RESEND_API_KEY", "").strip(),
        "to": os.getenv("OWNER_EMAIL", "").strip(),
        "from": os.getenv("EMAIL_FROM", "").strip() or "Riley <onboarding@resend.dev>",
        "dashboard": os.getenv("DASHBOARD_URL", "").strip().rstrip("/"),
    }


def email_enabled() -> bool:
    """Owner call emails: need a Resend key AND an owner address."""
    s = email_settings()
    return bool(s["key"] and s["to"])


def customer_email_enabled() -> bool:
    """Customer confirmations only need the Resend key; the address comes from the booking."""
    return bool(email_settings()["key"])


def call_email(call: dict, events: list[dict]) -> dict:
    """Build the subject and body (HTML + plain text) for one call."""
    from html import escape

    changes = [e for e in events if e["kind"] in ("booked", "rescheduled", "cancelled")]
    problems = [e for e in events if e["kind"] in ("blocked", "failed", "error", "text_failed")]
    caller = pretty_phone(call["caller_number"]) if call.get("caller_number") else "a web call"
    if changes:
        headline = ", ".join(EVENT_WORDS[e["kind"]].lower() for e in changes)
        subject = f"Riley: {headline[0].upper() + headline[1:]} - call from {caller}"
    else:
        subject = f"Riley: Call from {caller} - no booking changes"
    if problems:
        subject += " (needs a look)"

    seconds = call.get("duration_seconds")
    length = f"{seconds // 60}m {seconds % 60:02d}s" if isinstance(seconds, int) else "unknown length"
    s = email_settings()
    link = f"{s['dashboard']}/dashboard#calls/{call['id']}" if s["dashboard"] else None

    lines = [e["summary"] for e in events] \
        or ["No bookings were changed on this call."]
    text = "\n".join([f"Call from {caller}, {length}.", "", "What Riley did:", *[f"- {l}" for l in lines],
                      "", "Summary:", call.get("summary") or "No summary.",
                      *(["", f"Listen and read the transcript: {link}"] if link else [])])

    items = "".join(f"<li style='margin:4px 0'>{escape(l)}</li>" for l in lines)
    button = (f"<p><a href='{escape(link)}' style='display:inline-block;background:#1f1e1c;color:#fff;"
              f"padding:10px 16px;border-radius:8px;text-decoration:none'>Listen to the call</a></p>"
              if link else "")
    html = (f"<div style='font-family:Arial,sans-serif;font-size:15px;color:#1f1e1c;max-width:560px'>"
            f"<p style='color:#6b6a66'>Call from {escape(caller)} &middot; {escape(length)}</p>"
            f"<h3 style='margin:16px 0 6px'>What Riley did</h3><ul style='padding-left:18px'>{items}</ul>"
            f"<h3 style='margin:16px 0 6px'>Summary</h3><p>{escape(call.get('summary') or 'No summary.')}</p>"
            f"{button}<p style='color:#6b6a66;font-size:12px'>Sent by Riley, the AI receptionist "
            f"for {SHOP_NAME}.</p></div>")
    return {"subject": subject, "text": text, "html": html}


def send_email(subject: str, text: str, html: str, to: str | None = None) -> str:
    """Send one email through Resend. Goes to the owner unless `to` is given."""
    s = email_settings()
    response = requests.post(RESEND_URL, headers={"Authorization": f"Bearer {s['key']}"},
                             json={"from": s["from"], "to": [to or s["to"]], "subject": subject,
                                   "text": text, "html": html}, timeout=10)
    if response.status_code >= 400:
        try:
            reason = response.json().get("message", response.text)
        except ValueError:
            reason = response.text
        raise RuntimeError(f"Resend said: {reason}")
    return response.json().get("id", "")


def email_owner_about_call(call: dict, events: list[dict], record) -> None:
    """Runs in the background after Vapi's end-of-call report has been saved."""
    email = call_email(call, events)
    try:
        email_id = send_email(**email)
        record("email_sent", f"Emailed the owner: {email['subject']}", None, call["id"],
               {"resend_id": email_id})
    except Exception as e:
        log.warning("EMAIL FAILED: %s", e)
        record("email_failed", f"Couldn't email the owner. {e}", None, call["id"], {})


# ---------------------------------------------------------------------------
# Customer confirmation email (only if the caller asked for one)
# ---------------------------------------------------------------------------

def customer_email(action: str, appt: dict, old: dict | None = None) -> dict:
    from html import escape

    first = appt["name"].split()[0]
    shop_phone = settings()["shop_phone"]
    titles = {"booked": "You're booked", "rescheduled": "Your appointment has moved",
              "cancelled": "Your appointment is cancelled"}
    subject = f"{titles[action]}: {service(appt)} with {appt['barber']}, {when(appt)}"
    intro = {"booked": f"Hi {first}, thanks for booking with {SHOP_NAME}. Here are your details.",
             "rescheduled": f"Hi {first}, your appointment has been moved. Here are the new details.",
             "cancelled": f"Hi {first}, your appointment below has been cancelled. "
                          f"We hope to see you another time."}[action]
    rows = [("Service", service(appt)), ("Barber", appt["barber"]), ("When", when(appt))]
    if old:
        rows.append(("Was", when(old)))
    if action != "cancelled":
        rows.append(("Where", "86 Donald Street, Winnipeg, MB R3C 1L6"))
    if action != "cancelled":
        footer = "Need to change or cancel? Please give at least 12 hours' notice" + \
                 (f" by calling {pretty_phone(shop_phone)}." if shop_phone else ".")
    else:
        footer = f"To book again, call {pretty_phone(shop_phone)}." if shop_phone else ""

    text = "\n".join([intro, "", *[f"{k}: {v}" for k, v in rows], "", footer, "", SHOP_NAME])
    table = "".join(f"<tr><td style='padding:6px 16px 6px 0;color:#6b6a66'>{escape(k)}</td>"
                    f"<td style='padding:6px 0;font-weight:600'>{escape(v)}</td></tr>" for k, v in rows)
    html = (f"<div style='font-family:Arial,sans-serif;font-size:15px;color:#1f1e1c;max-width:520px'>"
            f"<h2 style='margin:0 0 12px;font-size:20px'>{escape(titles[action])}</h2>"
            f"<p>{escape(intro)}</p><table style='border-collapse:collapse;margin:12px 0'>{table}</table>"
            f"<p style='color:#6b6a66'>{escape(footer)}</p>"
            f"<p style='font-weight:600'>{SHOP_NAME}</p></div>")
    return {"subject": subject, "text": text, "html": html}


def send_customer_email(action: str, appt: dict, old: dict | None, call_id: str | None, record) -> None:
    """Runs in the background after a booking change, like the texts."""
    to = appt.get("email")
    try:
        email_id = send_email(**customer_email(action, appt, old), to=to)
        record("email_sent", f"Emailed the customer ({to}) a {action} confirmation.",
               appt["id"], call_id, {"resend_id": email_id})
    except Exception as e:
        log.warning("CUSTOMER EMAIL FAILED: %s", e)
        record("email_failed", f"Couldn't email the customer ({to}). {e}", appt["id"], call_id, {})
