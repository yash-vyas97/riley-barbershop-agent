"""Run with:  pytest"""

import shutil
import sys
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent))
import main  # noqa: E402
import scheduler  # noqa: E402
from scheduler import BookingError  # noqa: E402

# Pretend it is Wednesday, November 18, 2026 at noon in Winnipeg.
NOW = datetime(2026, 11, 18, 12, 0, tzinfo=scheduler.SHOP_TZ)


@pytest.fixture(autouse=True)
def fresh_book(tmp_path, monkeypatch):
    """Each test gets its own copy of the sample appointment book."""
    data_file = tmp_path / "appointments.json"
    shutil.copy(scheduler.SEED_FILE, data_file)
    monkeypatch.setattr(scheduler, "DATA_FILE", data_file)
    monkeypatch.setattr(scheduler, "now_local", lambda: NOW)


def test_closed_on_monday():
    result = scheduler.check_availability("2026-11-23", "haircut", now=NOW)
    assert "closed" in result


def test_booked_times_are_not_offered():
    # Romeo is booked Friday 10:00-10:30 and 10:30-11:15, so his first free slot is 11:15.
    result = scheduler.check_availability("2026-11-20", "haircut", barber="Romeo", now=NOW)
    assert "Romeo: 11:15 AM" in result
    assert "10:00 AM" not in result


def test_preferred_time_returns_nearby_slots():
    result = scheduler.check_availability("2026-11-20", "haircut", barber="Romeo",
                                          preferred_time="15:00", now=NOW)
    assert "3:00 PM is taken" in result  # John Smith has that slot
    assert "3:30 PM" in result


def test_requested_time_is_reported_when_free():
    # Romeo is free Tuesday Nov 24 at 3 PM (his only booking that day is at 4).
    result = scheduler.check_availability("2026-11-24", "haircut", barber="Romeo",
                                          preferred_time="15:00", now=NOW)
    assert "3:00 PM IS available" in result


def test_book_then_double_book_fails():
    scheduler.book_appointment("Jane Doe", "204-555-0000", "haircut", "Damir",
                               "2026-11-19", "14:00", now=NOW)
    with pytest.raises(BookingError, match="already booked"):
        scheduler.book_appointment("Bob Ray", "2045551111", "haircut", "Damir",
                                   "2026-11-19", "14:15", now=NOW)


def test_any_barber_picks_whoever_is_free():
    # Romeo is busy Friday at 10:00, so "any" should give it to Damir.
    result = scheduler.book_appointment("Jane Doe", "2045550000", "haircut", "any",
                                        "2026-11-20", "10:00", now=NOW)
    assert "Damir" in result


def test_cannot_book_past_closing():
    with pytest.raises(BookingError, match="opening hours"):
        scheduler.book_appointment("Jane Doe", "2045550000", "haircut_and_beard", "Romeo",
                                   "2026-11-21", "16:30", now=NOW)  # Saturday closes at 5


def test_find_needs_name_and_phone_to_match():
    assert "A1001" in scheduler.find_appointment("john smith", "(204) 555-1234", now=NOW)
    assert "No upcoming" in scheduler.find_appointment("John Smith", "2045550000", now=NOW)
    assert "No upcoming" in scheduler.find_appointment("Someone Else", "2045551234", now=NOW)


def test_reschedule_moves_the_appointment():
    result = scheduler.reschedule_appointment("A1001", "John Smith", "2045551234",
                                              "2026-11-21", "11:00", now=NOW)
    assert "Saturday" in result
    assert "A1001" in scheduler.find_appointment("John Smith", "2045551234", now=NOW)


def test_reschedule_into_taken_slot_fails():
    with pytest.raises(BookingError, match="already booked"):
        scheduler.reschedule_appointment("A1001", "John Smith", "2045551234",
                                         "2026-11-20", "10:00", now=NOW)


def test_wrong_person_cannot_cancel():
    with pytest.raises(BookingError):
        scheduler.cancel_appointment("A1001", "Not John", "2045551234", now=NOW)


def test_late_cancellation_adds_policy_note():
    late_now = datetime(2026, 11, 20, 8, 0, tzinfo=scheduler.SHOP_TZ)  # 7 hours before
    result = scheduler.cancel_appointment("A1001", "John Smith", "2045551234", now=late_now)
    assert "less than 12 hours" in result


def test_vapi_webhook_round_trip():
    client = TestClient(main.app)
    payload = {"message": {"type": "tool-calls", "toolCallList": [
        {"id": "call_1", "type": "function",
         "function": {"name": "check_availability",
                      "arguments": {"day": "2026-11-20", "service": "haircut", "barber": "Romeo"}}},
        {"id": "call_2", "type": "function",
         "function": {"name": "book_appointment",
                      "arguments": '{"name": "Jane Doe", "phone": "2045550000", "service": "haircut",'
                                   ' "barber": "Romeo", "day": "2026-11-20", "start_time": "10:00"}'}},
    ]}}
    response = client.post("/vapi/tools", json=payload)
    assert response.status_code == 200
    results = response.json()["results"]
    assert results[0]["toolCallId"] == "call_1" and "Romeo" in results[0]["result"]
    assert results[1]["toolCallId"] == "call_2" and "already booked" in results[1]["error"]
