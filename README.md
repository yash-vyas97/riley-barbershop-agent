# Riley: AI phone receptionist for a barbershop

Riley is a voice agent that answers the phone for a (fictional) barbershop in Winnipeg. Callers can ask about hours, prices and services, and book, reschedule or cancel appointments by talking normally. Riley checks a real appointment book while on the call.

Built with [Vapi](https://vapi.ai) (voice) and a Python / FastAPI server (the appointment book and booking rules).

## How it works

```
Caller ──voice──► Vapi: speech-to-text ─► LLM (Riley's system prompt) ─► text-to-speech ──voice──► Caller
                                              │            ▲
                                    tool call │            │ result
                                              ▼            │
                                   This server: POST /vapi/tools
                                   (check, book, find, reschedule, cancel)
                                              │
                                              ▼
                                   Supabase (Postgres) database
```

1. Vapi handles the voice parts: listening, transcribing, speaking, turn-taking and interruptions.
2. The LLM follows the instructions in `system_prompt.md`. When it needs real information ("is Friday at 3 free?"), it calls a tool.
3. Vapi sends that tool call to this server. The server runs the booking rules and replies with a short text answer that Riley reads back to the caller.

## The five tools

| Tool | What it does |
|---|---|
| `check_availability` | Open times for a day and service, per barber. Can centre results on a preferred time. |
| `book_appointment` | Books a slot after re-checking it's free (no double-booking). Supports "any barber". |
| `find_appointment` | Finds upcoming bookings. Name and phone must **both** match. |
| `reschedule_appointment` | Moves a booking, re-checking availability and ownership. |
| `cancel_appointment` | Cancels a booking and flags it if it's under the 12-hour notice policy. |

## Owner dashboard

`/dashboard` (password protected) shows a week calendar with one lane per barber, an upcoming-bookings table, and daily/weekly totals. It refreshes every 30 seconds, so bookings made by phone appear on their own.

## Activity log (audit trail)

Every booking change Riley makes is written to an append-only `activity` table, along with anything she tried that was **blocked** (for example, a cancel the caller never asked for) or **failed** (for example, a slot that was already taken). Each entry records the Vapi call it came from. The owner sees it on the dashboard's **Activity log** page. Look-ups that change nothing are not logged, and entries are never edited or deleted. Create the table with `data/activity_table.sql`.

## Rules the server enforces (not just the AI)

The AI can misunderstand, so important rules live in code, not only in the prompt:

- Closed Sunday and Monday. Open Tue–Fri 10–7 and Sat 9–5. Appointments must finish before closing.
- No double-booking. Each service's length (15–45 min) is checked against the barber's other bookings.
- No booking in the past.
- Bookings happen inside a locked database transaction, so two callers can't grab the same slot at the same moment.
- Only the person who made a booking (same name and phone) can see, move or cancel it. A "not found" reply never reveals whether the name or the phone was the wrong part.
- Riley can only cancel or reschedule if the caller actually asked to in this call. The server reads the conversation Vapi sends with each tool call and blocks the action otherwise.
- Every tool returns HTTP 200 with a plain-text `result` or `error`, which is the format Vapi expects.

## Project layout

```
main.py             Web server: receives Vapi tool calls, runs the right function
scheduler.py        Booking rules (plain Python, no web code)
static/dashboard.html   The shop owner's dashboard (calendar + bookings table), served at /dashboard
storage.py          Where bookings are saved: Supabase (Postgres) or a local JSON file
.env.example        The secret settings the server needs (copy to .env)
create_tools.py     One-time script that registers the 5 tools in your Vapi account
system_prompt.md    Riley's system prompt (paste into Vapi)
data/appointments_seed.json   Sample bookings, placed on the next few open days by /reset
tests/              Automated tests (pytest)
```

## Running it

You need Python 3.10+ and a free [ngrok](https://ngrok.com) account, so Vapi can reach the server on your computer.

**1. Install** (Windows PowerShell shown; on Mac/Linux use `source .venv/bin/activate`)
```
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

**2. Run the tests**
```
pytest
```

**3. Add your settings.** Copy `.env.example` to `.env` and fill in the Supabase connection string (Connect > Session pooler). Without `DATABASE_URL`, the server uses a local JSON file instead.

**4. Start the server**
```
uvicorn main:app --reload --port 8000
```
Open http://localhost:8000/appointments to see the appointment book.

**5. Make it public.** In a second terminal:
```
ngrok http 8000
```
Copy the `https://...` forwarding URL.

**6. Create the tools in Vapi** (once). Use your **private** API key from the Vapi dashboard:
```
$env:VAPI_API_KEY="your-private-key"
python create_tools.py https://YOUR-NGROK-URL
```

**7. Connect the assistant.** In the Vapi dashboard, open the assistant:
- Replace the system prompt with the contents of `system_prompt.md`.
- Add the five tools.
- Publish, then click **Talk** and try booking something.

Watch the uvicorn terminal during a call. Every tool call and result is logged.

**Reset before a demo:** `curl -X POST http://localhost:8000/reset` (or restart with `data/appointments.json` deleted).

## Example call

> **Caller:** Hi, can I get a haircut with Romeo this Friday around 3?
> **Riley:** Let me check that for you. Romeo's booked at three, but he has two thirty or three thirty. Would either work?
> **Caller:** Three thirty.
> **Riley:** Great. Can I get your full name?
> *...name and number, read back, confirmed...*
> **Riley:** You're all set: a haircut with Romeo on Friday at three thirty.

## Limitations and next steps

- Bookings are stored in Supabase. A real shop might connect these same functions to its existing booking software instead.
- Tool calls must include a shared secret header (`x-tools-secret`), and the bookings page is password-protected.
- Add SMS confirmations after booking.
- Rebuild the voice side in LiveKit to compare against a hosted platform.
