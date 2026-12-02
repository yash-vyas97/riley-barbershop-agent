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
"""

import json
import os
import threading
from contextlib import contextmanager
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()  # reads a local .env file if there is one (never commit .env!)

DATA_DIR = Path(__file__).parent / "data"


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
        appt_id, name, phone, service, barber, day, start = row
        return {"id": appt_id, "name": name, "phone": phone, "service": service,
                "barber": barber, "date": day.isoformat(), "start": start.strftime("%H:%M")}

    @contextmanager
    def transaction(self):
        with self._connect() as conn:          # commits on success, rolls back on error
            with conn.cursor() as cur:
                cur.execute("select pg_advisory_xact_lock(%s)", (self.LOCK_KEY,))
                cur.execute("select id, name, phone, service, barber, date, start_time "
                            "from appointments")
                book = _Book([self._row_to_dict(r) for r in cur.fetchall()])
                yield book
                for action, data in book.changes:
                    if action == "add":
                        cur.execute(
                            "insert into appointments (id, name, phone, service, barber, date, start_time) "
                            "values (%s, %s, %s, %s, %s, %s, %s)",
                            (data["id"], data["name"], data["phone"], data["service"],
                             data["barber"], data["date"], data["start"]))
                    elif action == "update":
                        cur.execute(
                            "update appointments set barber = %s, date = %s, start_time = %s where id = %s",
                            (data["barber"], data["date"], data["start"], data["id"]))
                    elif action == "remove":
                        cur.execute("delete from appointments where id = %s", (data,))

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
