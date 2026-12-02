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
import secrets

from fastapi import Depends, FastAPI, HTTPException, Request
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


@app.post("/vapi/tools")
async def vapi_tools(request: Request):
    # Only Vapi knows the secret, so random visitors can't book or cancel appointments.
    if TOOLS_SECRET and not secrets.compare_digest(
            request.headers.get("x-tools-secret", ""), TOOLS_SECRET):
        raise HTTPException(status_code=401, detail="Unauthorized")

    body = await request.json()
    message = body.get("message", {})
    results = []

    for call in message.get("toolCallList", []):
        call_id = call.get("id")
        name = call.get("function", {}).get("name")
        arguments = call.get("function", {}).get("arguments") or {}
        if isinstance(arguments, str):  # sometimes arguments arrive as a JSON string
            arguments = json.loads(arguments or "{}")

        log.info("TOOL CALL  %s %s", name, arguments)
        try:
            answer = run_tool(name, arguments)
            results.append({"toolCallId": call_id, "result": " ".join(answer.split())})
            log.info("RESULT     %s", answer)
        except scheduler.BookingError as e:
            results.append({"toolCallId": call_id, "error": str(e)})
            log.info("ERROR      %s", e)
        except Exception as e:  # never crash the call; tell the AI something went wrong
            log.exception("Unexpected error")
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
    return {"status": "reset"}
