"""Run with:  pytest"""

import os
import sys
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent))
import main  # noqa: E402
import notify  # noqa: E402
import scheduler  # noqa: E402
import storage  # noqa: E402
from scheduler import BookingError  # noqa: E402

# Pretend it is Wednesday, November 18, 2026 at noon in Winnipeg.
NOW = datetime(2026, 11, 18, 12, 0, tzinfo=scheduler.SHOP_TZ)


@pytest.fixture(autouse=True)
def fresh_book(tmp_path, monkeypatch):
    """Each test gets its own copy of the sample appointment book (a temporary JSON file)."""
    monkeypatch.setattr(scheduler, "store", storage.JsonStore(tmp_path / "appointments.json"))
    monkeypatch.setattr(scheduler, "now_local", lambda: NOW)
    scheduler.reset_book(today=NOW.date())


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


def test_sample_data_lands_on_open_days():
    # From Wednesday Nov 18, the 2nd, 3rd and 4th open days are Fri 20, Sat 21 and Tue 24.
    dates = {a["date"] for a in scheduler.list_appointments()}
    assert dates == {"2026-11-20", "2026-11-21", "2026-11-24"}


@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"),
                    reason="set TEST_DATABASE_URL to run against a real Postgres database")
def test_postgres_store_round_trip(monkeypatch):
    """Same rules, real database: book, double-book, reschedule, cancel."""
    monkeypatch.setattr(scheduler, "store", storage.PostgresStore(os.environ["TEST_DATABASE_URL"]))
    scheduler.reset_book(today=NOW.date())
    assert len(scheduler.list_appointments()) == 7

    scheduler.book_appointment("Jane Doe", "2045550000", "haircut", "Damir", "2026-11-19", "14:00", now=NOW)
    with pytest.raises(BookingError, match="already booked"):
        scheduler.book_appointment("Bob Ray", "2045551111", "haircut", "Damir", "2026-11-19", "14:15", now=NOW)

    scheduler.reschedule_appointment("A1001", "John Smith", "2045551234", "2026-11-21", "11:00", now=NOW)
    assert "Saturday" in scheduler.find_appointment("John Smith", "2045551234", now=NOW)

    scheduler.cancel_appointment("A1001", "John Smith", "2045551234", now=NOW)
    assert len(scheduler.list_appointments()) == 7  # 7 + Jane - John
    scheduler.reset_book(today=NOW.date())


def test_tools_secret_is_required_when_set(monkeypatch):
    monkeypatch.setattr(main, "TOOLS_SECRET", "s3cret")
    client = TestClient(main.app)
    payload = {"message": {"toolCallList": []}}
    assert client.post("/vapi/tools", json=payload).status_code == 401
    assert client.post("/vapi/tools", json=payload, headers={"x-tools-secret": "wrong"}).status_code == 401
    assert client.post("/vapi/tools", json=payload, headers={"x-tools-secret": "s3cret"}).status_code == 200


def test_bookings_page_needs_password_when_set(monkeypatch):
    monkeypatch.setattr(main, "ADMIN_PASSWORD", "pw")
    client = TestClient(main.app)
    assert client.get("/appointments").status_code == 401
    assert client.get("/appointments", auth=("owner", "pw")).status_code == 200


def _cancel_payload(user_lines):
    return {"message": {
        "type": "tool-calls",
        "artifact": {"messages": [{"role": "user", "message": line} for line in user_lines]},
        "toolCallList": [{"id": "c1", "function": {"name": "cancel_appointment", "arguments": {
            "appointment_id": "A1001", "name": "John Smith", "phone": "2045551234"}}}],
    }}


def test_cancel_blocked_when_caller_never_asked():
    client = TestClient(main.app)
    r = client.post("/vapi/tools", json=_cancel_payload(["I'd like a haircut Friday", "Yes", "No."]))
    assert "Blocked" in r.json()["results"][0]["error"]
    assert "A1001" in scheduler.find_appointment("John Smith", "2045551234", now=NOW)  # still booked


def test_cancel_allowed_when_caller_asked():
    client = TestClient(main.app)
    r = client.post("/vapi/tools", json=_cancel_payload(["Hi, I need to cancel my appointment", "Yes"]))
    assert "Cancelled" in r.json()["results"][0]["result"]


def test_dashboard_and_api_need_password(monkeypatch):
    monkeypatch.setattr(main, "ADMIN_PASSWORD", "pw")
    client = TestClient(main.app)
    assert client.get("/dashboard").status_code == 401
    assert client.get("/api/bookings").status_code == 401
    assert "Calendar" in client.get("/dashboard", auth=("owner", "pw")).text
    data = client.get("/api/bookings", auth=("owner", "pw")).json()
    assert len(data["bookings"]) == 7
    first = data["bookings"][0]
    assert {"service_label", "price", "minutes", "end"} <= first.keys()


def _tool_call(name, arguments, user_lines=("yes",)):
    return {"message": {
        "type": "tool-calls", "call": {"id": "call-123"},
        "artifact": {"messages": [{"role": "user", "message": line} for line in user_lines]},
        "toolCallList": [{"id": "t1", "function": {"name": name, "arguments": arguments}}],
    }}


def test_activity_log_records_bookings_blocks_and_failures():
    client = TestClient(main.app)
    client.post("/vapi/tools", json=_tool_call("book_appointment", {
        "name": "Jane Doe", "phone": "2045550000", "service": "haircut", "barber": "Damir",
        "day": "2026-11-19", "start_time": "14:00"}))
    client.post("/vapi/tools", json=_tool_call("book_appointment", {
        "name": "Bob Ray", "phone": "2045551111", "service": "haircut", "barber": "Damir",
        "day": "2026-11-19", "start_time": "14:15"}))
    client.post("/vapi/tools", json=_tool_call("cancel_appointment", {
        "appointment_id": "A1001", "name": "John Smith", "phone": "2045551234"}, ["No."]))
    client.post("/vapi/tools", json=_tool_call("check_availability", {"day": "2026-11-20", "service": "haircut"}))

    events = client.get("/api/activity").json()["events"]
    assert [e["kind"] for e in events] == ["blocked", "failed", "booked"]  # newest first; look-ups not logged
    assert all(e["call_id"] == "call-123" for e in events)
    assert events[0]["appointment_id"] == "A1001"
    assert events[2]["appointment_id"].startswith("A")


def test_reset_is_logged_and_never_erases_the_log():
    client = TestClient(main.app)
    client.post("/vapi/tools", json=_tool_call("book_appointment", {
        "name": "Jane Doe", "phone": "2045550000", "service": "haircut", "barber": "Damir",
        "day": "2026-11-19", "start_time": "14:00"}))
    client.post("/reset")
    kinds = [e["kind"] for e in client.get("/api/activity").json()["events"]]
    assert kinds == ["reset", "booked"]


# ----- Calls (Vapi end-of-call reports) -----

def end_of_call_report(call_id="call-777", kind="end-of-call-report"):
    return {"message": {
        "type": kind, "endedReason": "customer-ended-call",
        "startedAt": "2026-11-18T18:00:00Z", "endedAt": "2026-11-18T18:01:30Z",
        "call": {"id": call_id, "customer": {"number": "+12045550101"}},
        "analysis": {"summary": "Caller asked about prices."},
        "artifact": {"recordingUrl": "https://example.com/r.wav", "transcript": "AI: Hi\nUser: Hello",
                     "messages": [{"role": "system", "message": "prompt"},
                                  {"role": "bot", "message": "Hi", "secondsFromStart": 1},
                                  {"role": "user", "message": "Hello", "secondsFromStart": 3},
                                  {"role": "tool_calls", "toolCalls": [{"function": {"name": "check_availability"}}]}]},
    }}


def test_call_report_is_saved_and_shown(monkeypatch):
    monkeypatch.setattr(main, "TOOLS_SECRET", "s3cret")
    monkeypatch.setattr(main, "ADMIN_PASSWORD", "pw")
    client = TestClient(main.app)
    assert client.post("/vapi/events", json=end_of_call_report()).status_code == 401
    headers = {"x-tools-secret": "s3cret"}
    assert client.post("/vapi/events", json=end_of_call_report(), headers=headers).status_code == 200
    client.post("/vapi/events", json=end_of_call_report(), headers=headers)            # Vapi retry
    client.post("/vapi/events", json=end_of_call_report("other", "status-update"), headers=headers)  # ignored

    assert client.get("/api/calls").status_code == 401
    calls = client.get("/api/calls", auth=("owner", "pw")).json()["calls"]
    assert [c["id"] for c in calls] == ["call-777"]
    assert calls[0]["duration_seconds"] == 90 and calls[0]["caller_number"] == "+12045550101"
    call = client.get("/api/calls/call-777", auth=("owner", "pw")).json()
    assert call["recording_url"] == "https://example.com/r.wav"
    assert [m["role"] for m in call["messages"]] == ["riley", "caller", "tool"]
    assert [e["kind"] for e in call["events"]] == ["call_ended"]                         # logged once
    assert client.get("/api/calls/nope", auth=("owner", "pw")).status_code == 404


# ----- Text messages (Twilio is replaced with a fake that just remembers what was sent) -----

@pytest.fixture
def texts(monkeypatch):
    for key, value in {"TWILIO_ACCOUNT_SID": "AC123", "TWILIO_AUTH_TOKEN": "tok",
                       "TWILIO_FROM_NUMBER": "+12045550000", "BARBER_PHONE_ROMEO": "+12045551111",
                       "BARBER_PHONE_DAMIR": "+12045552222", "SHOP_PHONE": "+18622862012"}.items():
        monkeypatch.setenv(key, value)
    sent = []

    def fake_send(to, body):
        if to.endswith("9999"):
            raise RuntimeError("Twilio said: The number is unverified.")
        sent.append((to, body))
        return "SM1"
    monkeypatch.setattr(notify, "send_sms", fake_send)
    return sent


def tool_call(client, name, args, said):
    return client.post("/vapi/tools", json={"message": {
        "type": "tool-calls", "call": {"id": "call-9"},
        "artifact": {"messages": [{"role": "user", "message": said}]},
        "toolCallList": [{"id": "t1", "function": {"name": name, "arguments": args}}]}}).json()


def test_booking_texts_customer_and_barber(texts):
    client = TestClient(main.app)
    answer = tool_call(client, "book_appointment", {"name": "Jay Paul", "phone": "431-338-7322",
                       "service": "kids_cut", "barber": "Damir", "day": "2026-11-20",
                       "start_time": "16:00"}, "book a kids cut please")
    assert "Booked" in answer["results"][0]["result"]
    assert [to for to, _ in texts] == ["+14313387322", "+12045552222"]
    assert "Hi Jay, you're booked" in texts[0][1] and "Fri, Nov 20 at 4:00 PM" in texts[0][1]
    assert "(862) 286-2012" in texts[0][1]
    assert texts[1][1].startswith("Riley: NEW booking. Kids' cut")
    kinds = [e["kind"] for e in scheduler.store.list_events(50)]
    assert kinds.count("text_sent") == 2


def test_reschedule_to_other_barber_tells_both(texts):
    client = TestClient(main.app)
    tool_call(client, "book_appointment", {"name": "Jay Paul", "phone": "4313387322", "service": "kids_cut",
              "barber": "Damir", "day": "2026-11-20", "start_time": "16:00"}, "book it")
    appt_id = [a for a in scheduler.list_appointments() if a["name"] == "Jay Paul"][0]["id"]
    texts.clear()
    tool_call(client, "reschedule_appointment", {"appointment_id": appt_id, "name": "Jay Paul",
              "phone": "4313387322", "new_day": "2026-11-21", "new_start_time": "11:00",
              "barber": "Romeo"}, "can I reschedule to Saturday")
    assert [to for to, _ in texts] == ["+14313387322", "+12045551111", "+12045552222"]
    assert "(was Fri, Nov 20 at 4:00 PM)" in texts[0][1]


def test_cancel_texts_and_failed_text_is_logged(texts):
    client = TestClient(main.app)
    tool_call(client, "book_appointment", {"name": "Jay Paul", "phone": "2045559999", "service": "kids_cut",
              "barber": "Damir", "day": "2026-11-20", "start_time": "16:00"}, "book it")
    appt_id = [a for a in scheduler.list_appointments() if a["name"] == "Jay Paul"][0]["id"]
    texts.clear()
    answer = tool_call(client, "cancel_appointment", {"appointment_id": appt_id, "name": "Jay Paul",
                       "phone": "2045559999"}, "I need to cancel")
    assert "Cancelled" in answer["results"][0]["result"]          # the cancel still worked
    assert texts == [("+12045552222", texts[0][1])] and "CANCELLED" in texts[0][1]
    failed = [e for e in scheduler.store.list_events(50) if e["kind"] == "text_failed"]
    assert failed and "…9999" in failed[0]["summary"] and "unverified" in failed[0]["summary"]


def test_no_texts_without_twilio_keys(monkeypatch):
    monkeypatch.delenv("TWILIO_ACCOUNT_SID", raising=False)
    monkeypatch.setattr(notify, "send_sms", lambda *a: pytest.fail("should not send"))
    client = TestClient(main.app)
    answer = tool_call(client, "book_appointment", {"name": "Jay Paul", "phone": "4313387322",
                       "service": "kids_cut", "barber": "Damir", "day": "2026-11-20",
                       "start_time": "16:00"}, "book it")
    assert "Booked" in answer["results"][0]["result"]


def test_owner_gets_one_email_per_call(texts, monkeypatch):
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    monkeypatch.setenv("OWNER_EMAIL", "owner@example.com")
    monkeypatch.setenv("DASHBOARD_URL", "https://riley.example.com/")
    emails = []
    monkeypatch.setattr(notify, "send_email", lambda **e: emails.append(e) or "em_1")
    client = TestClient(main.app)
    tool_call(client, "book_appointment", {"name": "Jay <b>Paul</b>", "phone": "4313387322",
              "service": "kids_cut", "barber": "Damir", "day": "2026-11-20", "start_time": "16:00"}, "book it")
    report = end_of_call_report("call-9")
    client.post("/vapi/events", json=report)
    client.post("/vapi/events", json=report)                       # a repeat doesn't email twice
    assert len(emails) == 1
    email = emails[0]
    assert email["subject"] == "Riley: Booked - call from (204) 555-0101"
    assert "https://riley.example.com/dashboard#calls/call-9" in email["html"]
    assert "Jay &lt;B&gt;Paul&lt;/B&gt;" in email["html"]              # caller words can't inject HTML
    assert "- Booked: kids cut with Damir" in email["text"] and "Texted the customer" in email["text"] and "Caller asked about prices." in email["text"]
    assert any(e["kind"] == "email_sent" for e in scheduler.store.list_events(50))


def test_customer_who_asks_gets_an_email(texts, monkeypatch):
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    monkeypatch.delenv("OWNER_EMAIL", raising=False)
    emails = []
    monkeypatch.setattr(notify, "send_email", lambda **e: emails.append(e) or "em_1")
    client = TestClient(main.app)
    answer = tool_call(client, "book_appointment", {"name": "Jay Paul", "phone": "4313387322",
                       "service": "kids_cut", "barber": "Damir", "day": "2026-11-20", "start_time": "16:00",
                       "email": " Jay.Paul@Gmail.com "}, "book it")
    assert "A confirmation email will go to jay.paul@gmail.com" in answer["results"][0]["result"]
    assert emails[0]["to"] == "jay.paul@gmail.com"
    assert emails[0]["subject"] == "You're booked: Kids' cut with Damir, Fri, Nov 20 at 4:00 PM"
    assert "86 Donald Street" in emails[0]["html"]

    appt_id = [a for a in scheduler.list_appointments() if a["name"] == "Jay Paul"][0]["id"]
    tool_call(client, "cancel_appointment", {"appointment_id": appt_id, "name": "Jay Paul",
              "phone": "4313387322"}, "please cancel it")
    assert emails[1]["subject"].startswith("Your appointment is cancelled")
    client.post("/vapi/events", json=end_of_call_report("call-9"))
    assert len(emails) == 2                                   # no OWNER_EMAIL, so no owner email


def test_no_email_when_not_asked_and_bad_email_is_refused(texts, monkeypatch):
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    emails = []
    monkeypatch.setattr(notify, "send_email", lambda **e: emails.append(e) or "em_1")
    client = TestClient(main.app)
    tool_call(client, "book_appointment", {"name": "Al Bo", "phone": "4313387322", "service": "haircut",
              "barber": "Romeo", "day": "2026-11-20", "start_time": "16:00", "email": ""}, "book it")
    assert emails == []
    answer = tool_call(client, "book_appointment", {"name": "Cy Do", "phone": "4313387323",
                       "service": "haircut", "barber": "Damir", "day": "2026-11-20", "start_time": "16:00",
                       "email": "jay paul at gmail"}, "book it")
    assert "doesn't look like a complete email" in answer["results"][0]["error"]
    assert not [a for a in scheduler.list_appointments() if a["name"] == "Cy Do"]
