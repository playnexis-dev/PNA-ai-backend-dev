import json
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.arena.service import ARENA_LIST_SELECT, _decode_list_cursor, _encode_list_cursor
from app.main import app


class PerformanceContractTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def test_paginated_arena_search_has_cache_headers_and_small_contract(self):
        items = [
            {
                "id": str(index),
                "name": f"Arena {index}",
                "city": "Bhopal",
                "images": [f"https://example.test/{index}.webp"],
                "turfs": [{"id": f"turf-{index}", "name": "Court", "sport": "Badminton"}],
            }
            for index in range(12)
        ]
        payload = {"items": items, "next_cursor": "MTI", "total": 24}

        with patch("app.arena.routes.search_active_arenas", return_value=payload):
            response = self.client.get("/arenas/search?city=Bhopal&limit=12")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), payload)
        self.assertIn("stale-while-revalidate", response.headers["vercel-cdn-cache-control"])
        self.assertLess(len(json.dumps(response.json()).encode("utf-8")), 150_000)

    def test_list_projection_excludes_heavy_nested_records(self):
        self.assertNotIn("arena_slots", ARENA_LIST_SELECT)
        self.assertNotIn("reviews", ARENA_LIST_SELECT)
        self.assertNotIn("media", ARENA_LIST_SELECT)

    def test_cursor_round_trip_and_invalid_cursor(self):
        self.assertEqual(_decode_list_cursor(_encode_list_cursor(36)), 36)
        with self.assertRaises(Exception):
            _decode_list_cursor("not-a-valid-offset")

    def test_cron_endpoint_is_closed_without_secret(self):
        response = self.client.get("/cron/slots/roll-forward")
        self.assertEqual(response.status_code, 401)


if __name__ == "__main__":
    unittest.main()
