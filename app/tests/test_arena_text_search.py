import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from postgrest.exceptions import APIError

from app.arena.service import _arena_matches_query, _encode_list_cursor, search_active_arenas
from app.main import app


def arena(index, name=None):
    return {
        "id": str(index), "name": name or f"Arena {index:04d}",
        "sport": "Badminton", "city": "Bhopal", "address": "Lake Road",
        "amenities": ["Parking"], "turfs": [], "metadata": {},
    }


def missing_rpc():
    return APIError({"code": "PGRST202", "message": "Search migration not applied", "details": None, "hint": None})


def fallback_client(batches):
    client = MagicMock()
    client.rpc.return_value.execute.side_effect = missing_rpc()
    query = MagicMock()
    query.select.return_value = query
    query.eq.return_value = query
    query.order.return_value = query
    query.range.return_value = query
    query.execute.side_effect = [SimpleNamespace(data=batch) for batch in batches]
    client.table.return_value = query
    return client, query


class ArenaTextSearchTests(unittest.TestCase):
    def test_route_forwards_text_filters_and_cursor(self):
        payload = {"items": [arena(30, "Seven Mangoes")], "total": 1, "next_cursor": None}
        with patch("app.arena.routes.search_active_arenas", return_value=payload) as search:
            response = TestClient(app).get("/arenas/search", params={
                "q": "Seven Mangoes", "city": "Bhopal", "sport": "Badminton",
                "limit": 25, "cursor": _encode_list_cursor(25),
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), payload)
        self.assertEqual(search.call_args.kwargs["q"], "Seven Mangoes")
        self.assertEqual(search.call_args.kwargs["city"], "Bhopal")
        self.assertEqual(search.call_args.kwargs["sport"], "Badminton")
        self.assertEqual(search.call_args.kwargs["cursor"], _encode_list_cursor(25))

    def test_route_limits_query_length(self):
        response = TestClient(app).get("/arenas/search", params={"q": "x" * 201})
        self.assertEqual(response.status_code, 422)

    def test_database_search_receives_query_before_pagination(self):
        client = MagicMock()
        client.rpc.return_value.execute.return_value.data = [
            {"arena": arena(30, "Seven Mangoes"), "total_count": 30},
        ]
        with patch("app.arena.service.get_supabase_client", return_value=client):
            result = search_active_arenas(q="  Seven Mangoes  ", cursor=_encode_list_cursor(25), limit=5)
        rpc_name, params = client.rpc.call_args.args
        self.assertEqual(rpc_name, "search_public_arenas_text")
        self.assertEqual(params["p_query"], "Seven Mangoes")
        self.assertEqual(params["p_offset"], 25)
        self.assertEqual(result["total"], 30)
        self.assertEqual(result["next_cursor"], _encode_list_cursor(26))

    def test_blank_query_keeps_existing_browse_rpc(self):
        client = MagicMock()
        client.rpc.return_value.execute.return_value.data = []
        with patch("app.arena.service.get_supabase_client", return_value=client):
            search_active_arenas(q="  ")
        self.assertEqual(client.rpc.call_args.args[0], "search_public_arenas")
        self.assertNotIn("p_query", client.rpc.call_args.args[1])

    def test_search_finds_arena_beyond_loaded_page_and_database_batch_limit(self):
        catalogue = [arena(index) for index in range(1100)]
        catalogue[-1]["name"] = "Seven Mangoes"
        client, query = fallback_client([catalogue[:500], catalogue[500:1000], catalogue[1000:]])
        with patch("app.arena.service.get_supabase_client", return_value=client):
            result = search_active_arenas(q="seven mangoes", city="Bhopal", sport="Badminton", limit=25)
        self.assertEqual([item["name"] for item in result["items"]], ["Seven Mangoes"])
        self.assertEqual(result["total"], 1)
        self.assertIsNone(result["next_cursor"])
        self.assertEqual(query.range.call_args_list[-1].args, (1000, 1499))

    def test_search_pagination_counts_only_matching_arenas(self):
        catalogue = [arena(index, f"Mangoes {index:02d}") for index in range(36)] + [arena(99)]
        for offset, expected_count in [(0, 25), (25, 11)]:
            with self.subTest(offset=offset):
                client, _ = fallback_client([catalogue])
                with patch("app.arena.service.get_supabase_client", return_value=client):
                    result = search_active_arenas(q="mangoes", limit=25, cursor=_encode_list_cursor(offset))
                self.assertEqual(len(result["items"]), expected_count)
                self.assertEqual(result["total"], 36)
                self.assertEqual(result["next_cursor"], _encode_list_cursor(25) if offset == 0 else None)

    def test_search_matches_fields_and_active_turf_sports(self):
        item = arena(1, "Seven Mangoes")
        item["turfs"] = [{"name": "Main Court", "sport": "Tennis", "metadata": {"sports": ["Pickleball"]}}]
        for term in ["seven mangoes", "BADMINTON", "bhopal", "lake road", "parking", "main court", "pickleball"]:
            with self.subTest(term=term):
                self.assertTrue(_arena_matches_query(item, term))
        item["turfs"][0]["is_active"] = False
        self.assertFalse(_arena_matches_query(item, "pickleball"))
        self.assertFalse(_arena_matches_query(item, "unrelated"))


if __name__ == "__main__":
    unittest.main()
