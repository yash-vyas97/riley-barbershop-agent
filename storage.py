"""
Where appointments are saved.

Two interchangeable "stores" with the same interface:
  - PostgresStore: a real database (Supabase). Used when DATABASE_URL is set.
  - JsonStore:     a local JSON file. Used for tests and offline development.

scheduler.py never knows which one it is talking to. It only does:

    with store.transaction() as book:
        book.appointments          # list of appointment dicts
        book.add(appt)
        book.update(appt_id, barber=..., date=..., start=...)
        book.remove(appt_id)

Everything inside one `with` block happens as a single locked transaction,
so two callers can never book the same slot at the same moment.

Each store also keeps an append-only activity log (log_event / list_events):
a record of everything Riley did, for the shop owner to audit.
"""

import json
import os
import threading
from contextlib import contextmanager
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()  # reads a local .env file if there is one (never commit .env!)

DATA_DIR = Path(__file__).parent / "data"


def _now_iso():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


class _Book:
    """The appointment book as seen inside one transaction."""

    def __init__(self, appointments):
        self.appointments = appointments
        self.changes = []  # list of (action, data) to apply on commit

    def add(self, appt: dict):
        self.appointments.append(appt)
        self.changes.append(("add", appt))

    def update(self, appt_id: str, **fields):
        for appt in self.appointments:
            if appt["id"] == appt_id:
                appt.update(fields)
                self.changes.append(("update", appt))
                return

    def remove(self, appt_id: str):
        self.appointments[:] = [a for a in self.appointments if a["id"] != appt_id]
        self.changes.append(("remove", appt_id))


# ---------------------------------------------------------------------------
# JSON file (tests / offline)
# ---------------------------------------------------------------------------

class JsonStore:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()

    def _read(self):
        if not self.path.exists():
            return []
        with open(self.path) as f:
            return json.load(f)["appointments"]

    def _write(self, appointments):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "w") as f:
            json.dump({"appointments": appointments}, f, indent=2)

    @contextmanager
    def transaction(self):
        with self._lock:
            book = _Book(self._read())
            yield book
            if book.changes:
                self._write(book.appointments)

    def replace_all(self, appointments):
        with self._lock:
            self._write(appointments)

    # ----- activity log (append-only) -----
    def _activity_path(self):
        return self.path.with_name("activity.json")

    def log_event(self, event: dict):
        with self._lock:
            path = self._activity_path()
            events = json.loads(path.read_text()) if path.exists() else []
            events.append({"id": len(events) + 1, "created_at": _now_iso(), **event})
            path.write_text(json.dumps(events, indent=2))

    def list_events(self, limit: int = 200):
        path = self._activity_path()
        events = json.loads(path.read_text()) if path.exists() else []
        return list(reversed(events))[:limit]

    # ----- calls (one row per phone call, from Vapi's end-of-call report) -----
    def _calls_path(self):
        return self.path.with_name("calls.json")

    def _read_calls(self):
        path = self._calls_path()
        return json.loads(path.read_text()) if path.exists() else {}

    def save_call(self, call: dict) -> bool:
        """Save a call report. Returns True if this call is new, False if it was a repeat."""
        with self._lock:
            calls = self._read_calls()
            is_new = call["id"] not in calls
            calls[call["id"]] = {**calls.get(call["id"], {}), **call, "received_at": _now_iso()}
            self._calls_path().write_text(json.dumps(calls, indent=2))
            return is_new

    def list_calls(self, limit: int = 100):
        calls = sorted(self._read_calls().values(), key=lambda c: c.get("started_at") or "", reverse=True)
        return [{k: v for k, v in c.items() if k not in ("messages", "transcript")} for c in calls[:limit]]

    def get_call(self, call_id: str):
        return self._read_calls().get(call_id)


# ---------------------------------------------------------------------------
# PostgreSQL (Supabase)
# ---------------------------------------------------------------------------

class PostgresStore:
    # Any fixed number works: everyone who changes bookings waits for this lock,
    # so "check the slot is free" and "save the booking" can't interleave.
    LOCK_KEY = 4242

    def __init__(self, url: str):
        self.url = url

    def _connect(self):
        import psycopg  # imported here so tests without a database don't need it
        # prepare_threshold=None: Supabase's pooler can't always reuse prepared statements.
        return psycopg.connect(self.url, prepare_threshold=None, connect_timeout=10)

    @staticmethod
    def _row_to_dict(row):
        appt_id, name, phone, service, barber, day, start, email = row
        appt = {"id": appt_id, "name": name, "phone": phone, "service": service,
                "barber": barber, "date": day.isoformat(), "start": start.strftime("%H:%M")}
        if email:
            appt["email"] = email
        return appt

    @contextmanager
    def transaction(self):
        with self._connect() as conn:          # commits on success, rolls back on error
            with conn.cursor() as cur:
                cur.execute("select pg_advisory_xact_lock(%s)", (self.LOCK_KEY,))
                cur.execute("select id, name, phone, service, barber, date, start_time, email "
                            "from appointments")
                book = _Book([self._row_to_dict(r) for r in cur.fetchall()])
                yield book
                for action, data in book.changes:
                    if action == "add":
                        cur.execute(
                            "insert into appointments (id, name, phone, service, barber, date, start_time, email) "
                            "values (%s, %s, %s, %s, %s, %s, %s, %s)",
                            (data["id"], data["name"], data["phone"], data["service"],
                             data["barber"], data["date"], data["start"], data.get("email")))
                    elif action == "update":
                        cur.execute(
                            "update appointments set barber = %s, date = %s, start_time = %s where id = %s",
                            (data["barber"], data["date"], data["start"], data["id"]))
                    elif action == "remove":
                        cur.execute("delete from appointments where id = %s", (data,))

    # ----- activity log (append-only) -----
    def log_event(self, event: dict):
        with self._connect() as conn:
            conn.execute(
                "insert into activity (kind, summary, appointment_id, call_id, details) "
                "values (%s, %s, %s, %s, %s)",
                (event["kind"], event["summary"], event.get("appointment_id"),
                 event.get("call_id"), json.dumps(event.get("details") or {})))

    def list_events(self, limit: int = 200):
        with self._connect() as conn:
            rows = conn.execute(
                "select id, created_at, kind, summary, appointment_id, call_id, details "
                "from activity order by created_at desc, id desc limit %s", (limit,)).fetchall()
        return [{"id": r[0], "created_at": r[1].isoformat(), "kind": r[2], "summary": r[3],
                 "appointment_id": r[4], "call_id": r[5], "details": r[6] or {}} for r in rows]

    # ----- calls (one row per phone call, from Vapi's end-of-call report) -----
    CALL_COLUMNS = ("id", "started_at", "ended_at", "duration_seconds", "ended_reason", "caller_number",
                    "summary", "transcript", "messages", "recording_url", "cost")

    def save_call(self, call: dict) -> bool:
        """Save a call report. Returns True if this call is new, False if it was a repeat."""
        values = [json.dumps(call.get(c) or []) if c == "messages" else call.get(c) for c in self.CALL_COLUMNS]
        cols = ", ".join(self.CALL_COLUMNS)
        updates = ", ".join(f"{c} = excluded.{c}" for c in self.CALL_COLUMNS if c != "id")
        with self._connect() as conn:
            # Vapi may retry a report: insert it, or update the row if we already have this call.
            # "xmax = 0" is Postgres's way of telling us the row was inserted rather than updated.
            row = conn.execute(f"insert into calls ({cols}) values ({', '.join(['%s'] * len(values))}) "
                               f"on conflict (id) do update set {updates}, received_at = now() "
                               "returning (xmax = 0)", values).fetchone()
            return bool(row[0])

    @staticmethod
    def _call_row(row, columns):
        call = dict(zip(columns, row))
        for key in ("started_at", "ended_at"):
            if call.get(key):
                call[key] = call[key].isoformat()
        if call.get("cost") is not None:
            call["cost"] = float(call["cost"])
        return call

    def list_calls(self, limit: int = 100):
        cols = ["id", "started_at", "ended_at", "duration_seconds", "ended_reason", "caller_number",
                "summary", "recording_url", "cost"]
        with self._connect() as conn:
            rows = conn.execute(f"select {', '.join(cols)} from calls "
                                "order by started_at desc nulls last limit %s", (limit,)).fetchall()
        return [self._call_row(r, cols) for r in rows]

    def get_call(self, call_id: str):
        cols = list(self.CALL_COLUMNS)
        with self._connect() as conn:
            row = conn.execute(f"select {', '.join(cols)} from calls where id = %s", (call_id,)).fetchone()
        return self._call_row(row, cols) if row else None

    def replace_all(self, appointments):
        with self.transaction() as book:
            for a in list(book.appointments):
                book.remove(a["id"])
            for a in appointments:
                book.add(dict(a))


def get_store():
    url = os.environ.get("DATABASE_URL")
    if url:
        return PostgresStore(url)
    return JsonStore(DATA_DIR / "appointments.json")
