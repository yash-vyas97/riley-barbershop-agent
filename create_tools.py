"""
Creates Riley's five tools in your Vapi account, so you don't have to type
them into the dashboard by hand.

Usage (after your server is reachable at a public URL, e.g. from ngrok):
    Windows PowerShell:
        $env:VAPI_API_KEY="your-private-key"
        python create_tools.py https://YOUR-NGROK-URL
    Mac / Linux:
        VAPI_API_KEY=your-private-key python create_tools.py https://YOUR-NGROK-URL

Run it ONCE. If your ngrok URL changes later, update each tool's Server URL in
the dashboard instead of running this again (running again makes duplicates).
"""

import os
import sys

import requests

SERVICE_ENUM = ["haircut", "haircut_and_beard", "beard_trim", "kids_cut", "hot_towel_shave"]
NAME = {"type": "string", "description": "Caller's full name, e.g. John Smith."}
PHONE = {"type": "string", "description": "Caller's 10-digit phone number, digits only, e.g. 2045551234."}
DAY = {"type": "string", "description": "Date in YYYY-MM-DD format."}
TIME = {"type": "string", "description": "Start time in 24-hour HH:MM format, e.g. 14:30."}
APPT_ID = {"type": "string", "description": "Appointment ID from find_appointment, e.g. A1001."}

TOOLS = [
    {
        "name": "check_availability",
        "description": "Get open appointment times for a given day and service. "
                       "Always use this before offering any time to the caller.",
        "parameters": {
            "type": "object",
            "properties": {
                "day": DAY,
                "service": {"type": "string", "enum": SERVICE_ENUM},
                "barber": {"type": "string", "enum": ["Romeo", "Damir", "any"],
                           "description": "Use 'any' if the caller has no preference."},
                "preferred_time": {**TIME, "description": "Optional. The time the caller would like, "
                                                          "in 24-hour HH:MM, to get nearby options."},
            },
            "required": ["day", "service"],
        },
    },
    {
        "name": "book_appointment",
        "description": "Book a new appointment. Only use after check_availability and after "
                       "the caller has confirmed all details.",
        "parameters": {
            "type": "object",
            "properties": {
                "name": NAME, "phone": PHONE,
                "service": {"type": "string", "enum": SERVICE_ENUM},
                "barber": {"type": "string", "enum": ["Romeo", "Damir", "any"]},
                "day": DAY, "start_time": TIME,
            },
            "required": ["name", "phone", "service", "barber", "day", "start_time"],
        },
    },
    {
        "name": "find_appointment",
        "description": "Look up a caller's upcoming appointments. Requires their full name and "
                       "phone number. Use before rescheduling or cancelling.",
        "parameters": {
            "type": "object",
            "properties": {"name": NAME, "phone": PHONE},
            "required": ["name", "phone"],
        },
    },
    {
        "name": "reschedule_appointment",
        "description": "Move an existing appointment to a new day and time. Use find_appointment "
                       "first to get the appointment ID, and check_availability for the new time.",
        "parameters": {
            "type": "object",
            "properties": {
                "appointment_id": APPT_ID, "name": NAME, "phone": PHONE,
                "new_day": DAY, "new_start_time": TIME,
                "barber": {"type": "string", "enum": ["Romeo", "Damir", "any"],
                           "description": "Optional. Only if the caller wants to change barber."},
            },
            "required": ["appointment_id", "name", "phone", "new_day", "new_start_time"],
        },
    },
    {
        "name": "cancel_appointment",
        "description": "Cancel an existing appointment. Use find_appointment first to get the "
                       "appointment ID, and confirm with the caller before cancelling.",
        "parameters": {
            "type": "object",
            "properties": {"appointment_id": APPT_ID, "name": NAME, "phone": PHONE},
            "required": ["appointment_id", "name", "phone"],
        },
    },
]


def main():
    api_key = os.environ.get("VAPI_API_KEY")
    if not api_key or len(sys.argv) != 2:
        sys.exit("Usage: set VAPI_API_KEY, then run: python create_tools.py https://YOUR-PUBLIC-URL")

    server_url = sys.argv[1].rstrip("/") + "/vapi/tools"
    for tool in TOOLS:
        response = requests.post(
            "https://api.vapi.ai/tool",
            headers={"Authorization": f"Bearer {api_key}"},
            json={"type": "function", "function": tool, "server": {"url": server_url}},
            timeout=30,
        )
        if response.ok:
            print(f"Created {tool['name']:<24} id={response.json().get('id')}")
        else:
            print(f"FAILED  {tool['name']}: {response.status_code} {response.text}")

    print("\nNext: open your assistant in the Vapi dashboard, add these 5 tools, and Publish.")


if __name__ == "__main__":
    main()
