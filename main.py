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

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials

import notify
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


def appointment_by_id(appointment_id) -> dict | None:
    if not appointment_id:
        return None
    return next((dict(a) for a in scheduler.list_appointments() if a["id"] == appointment_id), None)


def queue_texts(background: BackgroundTasks, name, before, answer, call_id):
    """After a booking change, line up the confirmation texts (sent once Vapi has its answer)."""
    if name not in CHANGE_TOOLS:
        return
    action = CHANGE_TOOLS[name]
    if action == "cancelled":
        appt, old = before, None          # it's gone from the book, so use the copy from before
    else:
        found = re.search(r"appointment ID (A\d+)", answer)
        appt, old = appointment_by_id(found.group(1) if found else None), before
    if not appt:
        return
    if notify.enabled():
        background.add_task(notify.send_texts, notify.plan_texts(action, appt, old),
                            appt["id"], call_id, record)
    if appt.get("email") and notify.customer_email_enabled():
        background.add_task(notify.send_customer_email, action, appt, old, call_id, record)


@app.post("/vapi/tools")
async def vapi_tools(request: Request, background: BackgroundTasks):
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
            before = appointment_by_id(arguments.get("appointment_id"))  # for cancel/reschedule texts
            answer = run_tool(name, arguments)
            results.append({"toolCallId": call_id, "result": " ".join(answer.split())})
            log.info("RESULT     %s", answer)
            record_tool_outcome(name, arguments, vapi_call_id, answer=answer)
            queue_texts(background, name, before, answer, vapi_call_id)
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


# ---------------------------------------------------------------------------
# Calls: Vapi sends an end-of-call report (transcript, recording, summary) to the
# assistant's Server URL when each call ends. We save it so the owner can review
# every conversation, and link it to the bookings Riley made during that call.
# ---------------------------------------------------------------------------

def _seconds_between(start: str | None, end: str | None) -> int | None:
    try:
        a = datetime.fromisoformat(start.replace("Z", "+00:00"))
        b = datetime.fromisoformat(end.replace("Z", "+00:00"))
        return max(0, round((b - a).total_seconds()))
    except (AttributeError, ValueError):
        return None


def _conversation(messages: list) -> list[dict]:
    """Keep what the owner cares about: who said what, and which tools Riley used."""
    lines = []
    for m in messages or []:
        role = m.get("role")
        seconds = m.get("secondsFromStart")
        if role in ("user", "bot", "assistant") and (m.get("message") or m.get("content")):
            lines.append({"role": "caller" if role == "user" else "riley",
                          "text": m.get("message") or m.get("content"), "seconds": seconds})
        elif role == "tool_calls":
            for tc in m.get("toolCalls") or []:
                name = (tc.get("function") or {}).get("name")
                if name:
                    lines.append({"role": "tool", "text": f"Used {name}", "seconds": seconds})
    return lines


def parse_end_of_call_report(message: dict) -> dict:
    call = message.get("call") or {}
    artifact = message.get("artifact") or {}
    recording = artifact.get("recording") or {}
    started = message.get("startedAt") or call.get("startedAt")
    ended = message.get("endedAt") or call.get("endedAt")
    duration = message.get("durationSeconds")
    return {
        "id": call.get("id"),
        "started_at": started,
        "ended_at": ended,
        "duration_seconds": round(duration) if isinstance(duration, (int, float)) else _seconds_between(started, ended),
        "ended_reason": message.get("endedReason") or call.get("endedReason"),
        "caller_number": (call.get("customer") or message.get("customer") or {}).get("number"),
        "summary": (message.get("analysis") or {}).get("summary") or message.get("summary"),
        "transcript": artifact.get("transcript") or message.get("transcript"),
        "messages": _conversation(artifact.get("messages") or message.get("messages")),
        "recording_url": (artifact.get("recordingUrl") or message.get("recordingUrl")
                          or recording.get("url") or (recording.get("mono") or {}).get("combinedUrl")
                          or recording.get("stereoUrl")),
        "cost": message.get("cost") or call.get("cost"),
    }


@app.post("/vapi/events")
async def vapi_events(request: Request, background: BackgroundTasks):
    """Receives Vapi's server messages for the assistant. Only end-of-call reports are stored."""
    if TOOLS_SECRET and not secrets.compare_digest(
            request.headers.get("x-tools-secret", ""), TOOLS_SECRET):
        raise HTTPException(status_code=401, detail="Unauthorized")
    message = (await request.json()).get("message", {})
    if message.get("type") != "end-of-call-report":
        return {"ok": True}
    call = parse_end_of_call_report(message)
    if not call["id"]:
        return {"ok": True}
    try:
        is_new = scheduler.store.save_call(call)
    except Exception:
        log.exception("Could not save the call report")
        raise HTTPException(status_code=500, detail="Could not save call")  # Vapi will retry
    if not is_new:  # Vapi retried a report we already have: don't log the call twice
        return {"ok": True}
    length = call["duration_seconds"]
    when = f"{length // 60}m {length % 60:02d}s" if isinstance(length, int) else "unknown length"
    record("call_ended", f"Call ended after {when} ({call['ended_reason'] or 'no reason given'}).",
           call_id=call["id"], details={"caller_number": call["caller_number"]})
    log.info("CALL SAVED %s (%s)", call["id"], when)
    if notify.email_enabled():
        events = [e for e in reversed(scheduler.store.list_events(1000))  # oldest first
                  if e.get("call_id") == call["id"] and e["kind"] != "call_ended"]
        background.add_task(notify.email_owner_about_call, call, events, record)
    return {"ok": True}


def _local(iso: str | None) -> dict:
    if not iso:
        return {"local_date": None, "local_time": None}
    when = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(scheduler.SHOP_TZ)
    return {"local_date": when.date().isoformat(), "local_time": when.strftime("%I:%M %p").lstrip("0")}


@app.get("/api/calls", dependencies=[Depends(require_admin)])
def api_calls(limit: int = 100):
    """Recent calls, newest first, with what Riley did on each one."""
    outcomes: dict[str, list[str]] = {}
    for e in scheduler.store.list_events(1000):
        if e.get("call_id") and e["kind"] not in ("call_ended",):
            outcomes.setdefault(e["call_id"], []).append(e["kind"])
    calls = scheduler.store.list_calls(min(limit, 500))
    for c in calls:
        c.update(_local(c.get("started_at")))
        c["outcomes"] = list(reversed(outcomes.get(c["id"], [])))
    return {"calls": calls}


@app.get("/api/calls/{call_id}", dependencies=[Depends(require_admin)])
def api_call(call_id: str):
    """One call: full transcript, recording and the activity it caused."""
    call = scheduler.store.get_call(call_id)
    if call is None:
        raise HTTPException(status_code=404, detail="Call not found")
    call.update(_local(call.get("started_at")))
    events = [e for e in scheduler.store.list_events(1000) if e.get("call_id") == call_id]
    for e in events:
        e.update(_local(e["created_at"]))
    call["events"] = list(reversed(events))
    return call
