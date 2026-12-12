"""Smoke-test the public booking flow against the seeded test catalog."""

import json
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode
from urllib.request import Request, urlopen


API = "https://pna-ai-backend-test.vercel.app"
ORIGIN = "https://pna-frontend-test.vercel.app"


def get(path, **params):
    url = f"{API}{path}"
    if params:
        url += "?" + urlencode(params)
    with urlopen(Request(url, headers={"Origin": ORIGIN}), timeout=75) as response:
        if response.headers.get("Access-Control-Allow-Origin") != ORIGIN:
            raise RuntimeError(f"Missing test frontend CORS permission on {path}")
        return json.load(response)


def main():
    name = "7 Mangoes Sports Arena"
    results = get("/arenas/search", q=name, limit=12)
    arena = next((row for row in results["items"] if row["name"] == name), None)
    if not arena or not arena["booking_enabled"]:
        raise RuntimeError(f"Expected a bookable test fixture named {name}")
    path = f"/arenas/{arena['id']}"
    if get(path)["id"] != arena["id"]:
        raise RuntimeError("Arena detail does not match the search result")
    turfs = get(path + "/turfs")
    if not turfs or any(turf["arena_id"] != arena["id"] for turf in turfs):
        raise RuntimeError("Invalid public turf list")
    turf = turfs[0]
    day = (datetime.now(timezone.utc).date() + timedelta(days=1)).isoformat()
    slots = get(path + "/slots", turf_id=turf["id"], slot_date=day)
    if not slots or any(
        slot["arena_id"] != arena["id"] or slot["turf_id"] != turf["id"]
        or slot["slot_date"] != day or slot["booked_count"] >= slot["capacity"]
        for slot in slots
    ):
        raise RuntimeError("Expected available slots for the selected test turf and date")
    print(f"{name}: arena detail OK, {len(turfs)} turfs, {len(slots)} available slots for {day}")


if __name__ == "__main__":
    main()
