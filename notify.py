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
