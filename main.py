"""
The web server Vapi talks to.

During a call, when Riley decides to use a tool, Vapi sends a POST request
to /vapi/tools. This file reads which tool was called, runs the matching
function from scheduler.py, and sends the answer back to Vapi.

Run it with:  uvicorn main:app --reload --port 8000
"""

import inspect
import json
import logging
import os
import re
import secrets

from datetime import date, datetime, time, timedelta
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials

import scheduler  # also loads settings from .env (see storage.py)

logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(message)s")
log = logging.getLogger("riley")

app = FastAPI(title="Riley - The Weeknd Hair Salon tools")

# Secrets come from environment variables (a local .env file, or Railway's settings).
# If they're not set, the checks are skipped: fine on your laptop, never in the cloud.
TOOLS_SECRET = os.environ.get("TOOLS_SECRET")      # Vapi sends this in a header
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD")  # protects the bookings pages

basic_auth = HTTPBasic(auto_error=False)


def require_admin(credentials: HTTPBasicCredentials | None = Depends(basic_auth)):
    """Ask for a password before showing customer data (username can be anything)."""
    if not ADMIN_PASSWORD:
        return
    if credentials is None or not secrets.compare_digest(credentials.password, ADMIN_PASSWORD):
        raise HTTPException(status_code=401, detail="Password required",
                            headers={"WWW-Authenticate": "Basic"})

# Tool name (as set up in Vapi) -> the Python function that does the work.
TOOLS = {
    "check_availability": scheduler.check_availability,
    "book_appointment": scheduler.book_appointment,
    "find_appointment": scheduler.find_appointment,
    "reschedule_appointment": scheduler.reschedule_appointment,
    "cancel_appointment": scheduler.cancel_appointment,
}

# Arguments the AI is never allowed to set (they exist for testing only).
INTERNAL_ARGS = {"now", "max_options"}


# ---------------------------------------------------------------------------
# Guardrail: the AI may only cancel or move a booking if the CALLER asked for it.
# Prompts are suggestions; this check is a rule. Vapi includes the conversation
# so far (message.artifact.messages) with each tool call, so we read what the
# caller actually said before allowing a cancel or reschedule.
# ---------------------------------------------------------------------------

CANCEL_WORDS = ("cancel", "can't make", "cannot make", "can not make", "won't make",
                "not going to make", "call off", "call it off")
RESCHEDULE_WORDS = ("reschedule", "move", "change", "switch", "different time", "different day",
                    "another time", "another day", "push it", "push my", "earlier", "later")
GUARDED_TOOLS = {"cancel_appointment": CANCEL_WORDS, "reschedule_appointment": RESCHEDULE_WORDS}


def caller_words(message: dict) -> str | None:
    """Everything the caller has said so far in this call, lowercased.
    Returns None if Vapi didn't include the conversation."""
    artifact = message.get("artifact") or {}
    lines = []
    for m in artifact.get("messages") or []:
        if m.get("role") == "user":
            lines.append(str(m.get("message") or m.get("content") or ""))
    if not lines:
        for m in artifact.get("messagesOpenAIFormatted") or message.get("messagesOpenAIFormatted") or []:
            if m.get("role") == "user":
                lines.append(str(m.get("content") or ""))
    if not lines:
        return None
    return " ".join(lines).lower().replace("’", "'")


def check_caller_asked(name: str, said: str | None) -> None:
    words = GUARDED_TOOLS.get(name)
    if words is None or said is None:
        return
    if not any(w in said for w in words):
        action = "cancel" if name == "cancel_appointment" else "reschedule"
        raise scheduler.BookingError(
            f"Blocked: the caller has not asked to {action} anything in this call, so nothing was changed. "
            "Do not try again. If the caller said they don't need anything else, end the call with end_call_tool.")


def run_tool(name: str, arguments: dict) -> str:
    """Run one tool and return its answer as a plain string."""
    func = TOOLS.get(name)
    if func is None:
        raise scheduler.BookingError(f"Unknown tool: {name}")

    # Keep only the arguments this function actually accepts.
    accepted = set(inspect.signature(func).parameters) - INTERNAL_ARGS
    clean_args = {k: v for k, v in arguments.items() if k in accepted and v not in (None, "")}

    try:
        return func(**clean_args)
    except TypeError:
        missing = [p for p, spec in inspect.signature(func).parameters.items()
                   if p in accepted and spec.default is inspect.Parameter.empty
                   and p not in clean_args]
        raise scheduler.BookingError(f"Missing information: {', '.join(missing)}.")


# ---------------------------------------------------------------------------
# Activity log: an append-only record of everything Riley did, so the owner can
# audit her work. Logging must never break a live call, so failures are swallowed.
# ---------------------------------------------------------------------------

CHANGE_TOOLS = {
    "book_appointment": "booked",
    "reschedule_appointment": "rescheduled",
    "cancel_appointment": "cancelled",
}


def record(kind: str, summary: str, appointment_id: str | None = None,
           call_id: str | None = None, details: dict | None = None) -> None:
    try:
        scheduler.store.log_event({"kind": kind, "summary": summary, "appointment_id": appointment_id,
                                   "call_id": call_id, "details": details or {}})
    except Exception:
        log.exception("Could not write to the activity log")


def record_tool_outcome(name, arguments, call_id, answer=None, error=None):
    """Log what a booking-changing tool did (or why it didn't)."""
    if name not in CHANGE_TOOLS:
        return  # look-ups (check_availability, find_appointment) don't change anything
    appt_id = arguments.get("appointment_id")
    if answer:
        found = re.search(r"appointment ID (A\d+)", answer)
        record(CHANGE_TOOLS[name], answer, found.group(1) if found else appt_id, call_id,
               {"tool": name, "arguments": arguments})
    elif error and error.startswith("Blocked"):
        action = "cancel" if name == "cancel_appointment" else "reschedule"
        record("blocked", f"Blocked a {action} the caller didn't ask for.", appt_id, call_id,
               {"tool": name, "arguments": arguments, "reason": error})
    elif error:
        record("failed", f"{name.replace('_', ' ').capitalize()} failed: {error}", appt_id, call_id,
               {"tool": name, "arguments": arguments})


@app.post("/vapi/tools")
async def vapi_tools(request: Request):
    # Only Vapi knows the secret, so random visitors can't book or cancel appointments.
    if TOOLS_SECRET and not secrets.compare_digest(
            request.headers.get("x-tools-secret", ""), TOOLS_SECRET):
        raise HTTPException(status_code=401, detail="Unauthorized")

    body = await request.json()
    message = body.get("message", {})
    said = caller_words(message)
    vapi_call_id = (message.get("call") or {}).get("id")
    results = []

    for call in message.get("toolCallList", []):
        call_id = call.get("id")
        name = call.get("function", {}).get("name")
        arguments = call.get("function", {}).get("arguments") or {}
        if isinstance(arguments, str):  # sometimes arguments arrive as a JSON string
            arguments = json.loads(arguments or "{}")

        log.info("TOOL CALL  %s %s", name, arguments)
        try:
            check_caller_asked(name, said)
            answer = run_tool(name, arguments)
            results.append({"toolCallId": call_id, "result": " ".join(answer.split())})
            log.info("RESULT     %s", answer)
            record_tool_outcome(name, arguments, vapi_call_id, answer=answer)
        except scheduler.BookingError as e:
            results.append({"toolCallId": call_id, "error": str(e)})
            log.info("ERROR      %s", e)
            record_tool_outcome(name, arguments, vapi_call_id, error=str(e))
        except Exception as e:  # never crash the call; tell the AI something went wrong
            log.exception("Unexpected error")
            record("error", f"System error during {name}: {e}", arguments.get("appointment_id"),
                   vapi_call_id, {"tool": name, "arguments": arguments})
            results.append({"toolCallId": call_id,
                            "error": "The booking system had a problem. Offer to have a barber call back."})

    # Vapi expects HTTP 200 even when a tool fails.
    return {"results": results}


@app.get("/")
def health():
    return {"status": "ok", "service": "Riley tools server"}


@app.get("/appointments", dependencies=[Depends(require_admin)])
def appointments():
    """Open this in a browser to watch bookings change during a demo call."""
    book = sorted(scheduler.list_appointments(), key=lambda a: (a["date"], a["start"]))
    return {"count": len(book), "appointments": book}


@app.post("/reset", dependencies=[Depends(require_admin)])
def reset():
    """Put the appointment book back to the sample data before a new demo."""
    scheduler.reset_book()
    record("reset", "Appointment book reset to the sample data.")
    return {"status": "reset"}


# ---------------------------------------------------------------------------
# Dashboard for the shop owner (password protected)
# ---------------------------------------------------------------------------

DASHBOARD_FILE = Path(__file__).parent / "static" / "dashboard.html"


@app.get("/dashboard", response_class=HTMLResponse, dependencies=[Depends(require_admin)])
def dashboard():
    return DASHBOARD_FILE.read_text(encoding="utf-8")


@app.get("/api/bookings", dependencies=[Depends(require_admin)])
def api_bookings():
    """All bookings plus the shop details the dashboard needs to draw its calendar."""
    now = scheduler.now_local()
    bookings = []
    for a in scheduler.list_appointments():
        minutes = scheduler.SERVICES.get(a["service"], 30)
        label, price = scheduler.SERVICE_INFO.get(a["service"], (a["service"], 0))
        start = datetime.combine(date.fromisoformat(a["date"]), time.fromisoformat(a["start"]))
        bookings.append({**a, "service_label": label, "price": price, "minutes": minutes,
                         "end": (start + timedelta(minutes=minutes)).strftime("%H:%M")})
    bookings.sort(key=lambda b: (b["date"], b["start"]))
    return {
        "shop": "The Weeknd Hair Salon",
        "today": now.date().isoformat(),
        "now": now.strftime("%H:%M"),
        "barbers": scheduler.BARBERS,
        # weekday (Mon=0) -> [opens, closes]
        "hours": {str(d): [o.strftime("%H:%M"), c.strftime("%H:%M")]
                  for d, (o, c) in scheduler.OPENING_HOURS.items()},
        "bookings": bookings,
    }


@app.get("/api/activity", dependencies=[Depends(require_admin)])
def api_activity(limit: int = 200):
    """The activity log, newest first, with times converted to the shop's time zone."""
    events = scheduler.store.list_events(min(limit, 1000))
    for e in events:
        when = datetime.fromisoformat(e["created_at"]).astimezone(scheduler.SHOP_TZ)
        e["local_date"] = when.date().isoformat()
        e["local_time"] = when.strftime("%I:%M %p").lstrip("0")
    return {"events": events}
