"""
The appointment book and all the booking rules for The Weeknd Hair Salon.

This file knows nothing about Vapi or the web. It is plain Python:
functions take normal values in and return normal values out.
That keeps the business rules easy to read and easy to test.
"""

import json
import random
import shutil
import threading
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

# ---------------------------------------------------------------------------
# Shop settings
# ---------------------------------------------------------------------------

SHOP_TZ = ZoneInfo("America/Winnipeg")

BARBERS = ["Romeo", "Damir"]

# Service name -> length in minutes
SERVICES = {
    "haircut": 30,
    "haircut_and_beard": 45,
    "beard_trim": 15,
    "kids_cut": 20,
    "hot_towel_shave": 40,
}

# Python weekday numbers: Monday=0 ... Sunday=6
# Missing days (Monday, Sunday) mean the shop is closed.
OPENING_HOURS = {
    1: (time(10, 0), time(19, 0)),  # Tuesday
    2: (time(10, 0), time(19, 0)),  # Wednesday
    3: (time(10, 0), time(19, 0)),  # Thursday
    4: (time(10, 0), time(19, 0)),  # Friday
    5: (time(9, 0), time(17, 0)),   # Saturday
}

SLOT_STEP_MINUTES = 15          # appointments can start every 15 minutes
CANCELLATION_NOTICE_HOURS = 12  # shop policy

DATA_DIR = Path(__file__).parent / "data"
DATA_FILE = DATA_DIR / "appointments.json"
SEED_FILE = DATA_DIR / "appointments_seed.json"

# Only one request may change the file at a time.
_lock = threading.Lock()


class BookingError(Exception):
    """A problem the caller should hear about, e.g. 'that time is taken'."""


# ---------------------------------------------------------------------------
# Loading and saving the appointment book
# ---------------------------------------------------------------------------

def _load() -> list[dict]:
    if not DATA_FILE.exists():
        shutil.copy(SEED_FILE, DATA_FILE)
    with open(DATA_FILE) as f:
        return json.load(f)["appointments"]


def _save(appointments: list[dict]) -> None:
    with open(DATA_FILE, "w") as f:
        json.dump({"appointments": appointments}, f, indent=2)


def reset_book() -> None:
    """Put the appointment book back to the starting sample data."""
    with _lock:
        shutil.copy(SEED_FILE, DATA_FILE)


def list_appointments() -> list[dict]:
    with _lock:
        return _load()


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def now_local() -> datetime:
    return datetime.now(SHOP_TZ)


def normalize_phone(phone: str) -> str:
    """'(204) 555-1234' and '+1 204 555 1234' both become '2045551234'."""
    digits = "".join(ch for ch in str(phone) if ch.isdigit())
    return digits[-10:]


def normalize_name(name: str) -> str:
    return " ".join(str(name).lower().split())


def parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise BookingError(f"'{value}' is not a valid date. Use YYYY-MM-DD.")


def parse_time(value: str) -> time:
    try:
        return time.fromisoformat(value)
    except (TypeError, ValueError):
        raise BookingError(f"'{value}' is not a valid time. Use 24-hour HH:MM.")


def check_service(service: str) -> int:
    if service not in SERVICES:
        raise BookingError(
            f"Unknown service '{service}'. Choose one of: {', '.join(SERVICES)}."
        )
    return SERVICES[service]


def check_barber(barber: str | None) -> list[str]:
    """Return the barbers to look at. None or 'any' means both."""
    if not barber or barber.lower() in ("any", "either", "first_available"):
        return BARBERS
    for b in BARBERS:
        if b.lower() == barber.lower():
            return [b]
    raise BookingError(f"There is no barber named {barber}. The barbers are Romeo and Damir.")


def to_datetime(d: date, t: time) -> datetime:
    return datetime.combine(d, t, tzinfo=SHOP_TZ)


def spoken_time(t: time) -> str:
    """time(14, 30) -> '2:30 PM'. Easier for the AI to read out loud."""
    return datetime.combine(date.today(), t).strftime("%I:%M %p").lstrip("0")


def describe(appt: dict) -> str:
    d = date.fromisoformat(appt["date"])
    return (
        f"{appt['service'].replace('_', ' ')} with {appt['barber']} on "
        f"{d.strftime('%A, %B')} {d.day} at {spoken_time(time.fromisoformat(appt['start']))} "
        f"(appointment ID {appt['id']})"
    )


def _overlaps(start_a: datetime, end_a: datetime, start_b: datetime, end_b: datetime) -> bool:
    return start_a < end_b and start_b < end_a


def _is_free(appointments, barber, d, start_t, minutes, ignore_id=None) -> bool:
    """True if `barber` has nothing booked that overlaps this time."""
    start = to_datetime(d, start_t)
    end = start + timedelta(minutes=minutes)
    for appt in appointments:
        if appt["id"] == ignore_id or appt["barber"] != barber or appt["date"] != d.isoformat():
            continue
        other_start = to_datetime(d, time.fromisoformat(appt["start"]))
        other_end = other_start + timedelta(minutes=SERVICES[appt["service"]])
        if _overlaps(start, end, other_start, other_end):
            return False
    return True


def _check_bookable(appointments, barber, d, start_t, minutes, now, ignore_id=None) -> None:
    """Raise BookingError with a clear reason if this slot cannot be booked."""
    hours = OPENING_HOURS.get(d.weekday())
    if hours is None:
        raise BookingError(f"The shop is closed on {d.strftime('%A')}s.")
    opens, closes = hours
    start = to_datetime(d, start_t)
    end = start + timedelta(minutes=minutes)
    if start < now:
        raise BookingError("That time has already passed.")
    if start_t < opens or end > to_datetime(d, closes):
        raise BookingError(
            f"That doesn't fit in opening hours. On {d.strftime('%A')}s the shop is open "
            f"{spoken_time(opens)} to {spoken_time(closes)}."
        )
    if start_t.minute % SLOT_STEP_MINUTES != 0:
        raise BookingError("Appointments start on the hour, quarter past, half past, or quarter to.")
    if not _is_free(appointments, barber, d, start_t, minutes, ignore_id):
        raise BookingError(f"{barber} is already booked at that time.")


# ---------------------------------------------------------------------------
# The five tools
# ---------------------------------------------------------------------------

def check_availability(day: str, service: str, barber: str | None = None,
                       preferred_time: str | None = None, now: datetime | None = None,
                       max_options: int = 3) -> str:
    now = now or now_local()
    d = parse_date(day)
    minutes = check_service(service)
    barbers = check_barber(barber)

    hours = OPENING_HOURS.get(d.weekday())
    if hours is None:
        return f"The shop is closed on {d.strftime('%A')}, {d.isoformat()}. Open Tuesday to Saturday."
    opens, closes = hours

    with _lock:
        appointments = _load()

    lines = []
    for b in barbers:
        free = []
        slot = to_datetime(d, opens)
        while slot + timedelta(minutes=minutes) <= to_datetime(d, closes):
            if slot > now and _is_free(appointments, b, d, slot.time(), minutes):
                free.append(slot.time())
            slot += timedelta(minutes=SLOT_STEP_MINUTES)

        if not free:
            lines.append(f"{b}: fully booked.")
            continue

        if preferred_time:
            wanted = parse_time(preferred_time)
            if wanted in free:
                # Tell the AI plainly that the exact time asked for is open,
                # so it offers that first instead of only nearby times.
                lines.append(f"{b}: the requested time {spoken_time(wanted)} IS available.")
                continue
            target = to_datetime(d, wanted)
            free.sort(key=lambda t: abs(to_datetime(d, t) - target))
            free = sorted(free[:max_options])
            lines.append(f"{b}: {spoken_time(wanted)} is taken. Closest open times: "
                         + ", ".join(spoken_time(t) for t in free) + ".")
        else:
            free = free[:max_options]
            lines.append(f"{b}: " + ", ".join(spoken_time(t) for t in free) + ".")

    return f"Open times on {d.strftime('%A')}, {d.isoformat()}: " + " ".join(lines)


def book_appointment(name: str, phone: str, service: str, barber: str,
                     day: str, start_time: str, now: datetime | None = None) -> str:
    now = now or now_local()
    if not name or not normalize_phone(phone) or len(normalize_phone(phone)) != 10:
        raise BookingError("A full name and a 10-digit phone number are needed to book.")
    d = parse_date(day)
    t = parse_time(start_time)
    minutes = check_service(service)
    barbers = check_barber(barber)

    with _lock:
        appointments = _load()
        # If the caller said "whoever is free", pick the first barber who is free.
        chosen, last_error = None, None
        for b in barbers:
            try:
                _check_bookable(appointments, b, d, t, minutes, now)
                chosen = b
                break
            except BookingError as e:
                last_error = e
        if chosen is None:
            raise last_error

        appt = {
            "id": f"A{random.randint(1000, 9999)}",
            "name": " ".join(name.split()).title(),
            "phone": normalize_phone(phone),
            "service": service,
            "barber": chosen,
            "date": d.isoformat(),
            "start": t.strftime("%H:%M"),
        }
        appointments.append(appt)
        _save(appointments)

    return f"Booked: {describe(appt)} for {appt['name']}."


def find_appointment(name: str, phone: str, now: datetime | None = None) -> str:
    now = now or now_local()
    want_name, want_phone = normalize_name(name), normalize_phone(phone)
    with _lock:
        appointments = _load()

    matches = [
        a for a in appointments
        if normalize_name(a["name"]) == want_name
        and a["phone"] == want_phone
        and to_datetime(date.fromisoformat(a["date"]), time.fromisoformat(a["start"])) > now
    ]
    if not matches:
        # Deliberately vague: never reveal whether the name OR the phone matched.
        return "No upcoming appointment found for that name and phone number."
    matches.sort(key=lambda a: (a["date"], a["start"]))
    return "Upcoming appointments: " + "; ".join(describe(a) for a in matches) + "."


def _get_owned(appointments, appointment_id, name, phone) -> dict:
    """Find the appointment, and make sure the caller is the person who booked it."""
    for appt in appointments:
        if (appt["id"] == appointment_id
                and normalize_name(appt["name"]) == normalize_name(name)
                and appt["phone"] == normalize_phone(phone)):
            return appt
    raise BookingError("No appointment matches that ID, name, and phone number.")


def reschedule_appointment(appointment_id: str, name: str, phone: str, new_day: str,
                           new_start_time: str, barber: str | None = None,
                           now: datetime | None = None) -> str:
    now = now or now_local()
    d = parse_date(new_day)
    t = parse_time(new_start_time)

    with _lock:
        appointments = _load()
        appt = _get_owned(appointments, appointment_id, name, phone)
        minutes = SERVICES[appt["service"]]
        barbers = check_barber(barber) if barber else [appt["barber"]]

        chosen, last_error = None, None
        for b in barbers:
            try:
                _check_bookable(appointments, b, d, t, minutes, now, ignore_id=appt["id"])
                chosen = b
                break
            except BookingError as e:
                last_error = e
        if chosen is None:
            raise last_error

        old = describe(appt)
        appt.update(barber=chosen, date=d.isoformat(), start=t.strftime("%H:%M"))
        _save(appointments)

    return f"Rescheduled. Old: {old}. New: {describe(appt)}."


def cancel_appointment(appointment_id: str, name: str, phone: str,
                       now: datetime | None = None) -> str:
    now = now or now_local()
    with _lock:
        appointments = _load()
        appt = _get_owned(appointments, appointment_id, name, phone)
        starts = to_datetime(date.fromisoformat(appt["date"]), time.fromisoformat(appt["start"]))
        appointments.remove(appt)
        _save(appointments)

    message = f"Cancelled: {describe(appt)}."
    if starts - now < timedelta(hours=CANCELLATION_NOTICE_HOURS):
        message += (" Note: this was less than 12 hours' notice. Politely mention the "
                    "shop's 12-hour policy, but do not mention any fee.")
    return message
