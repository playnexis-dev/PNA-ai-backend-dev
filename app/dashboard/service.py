from collections import Counter, defaultdict
from postgrest.exceptions import APIError

from app.core.auth_context import AuthContext, require_role
from app.core.supabase import get_supabase_client
from app.arena.service import OWNER_ARENA_LIST_SELECT, search_active_arenas
from app.booking.service import OWNER_BOOKING_LIST_SELECT, PLAYER_BOOKING_LIST_SELECT


def _client(context: AuthContext):
    return get_supabase_client(context.access_token)


def _rpc_object(client, function_name: str):
    try:
        data = client.rpc(function_name).execute().data
        return data if isinstance(data, dict) else None
    except APIError:
        # Allows rolling deployments before the matching migration is applied.
        return None


def get_player_dashboard(
    context: AuthContext,
    *,
    city: str | None = None,
    latitude: float | None = None,
    longitude: float | None = None,
    radius_km: float = 20,
):
    player = require_role(context, "player")
    client = _client(context)

    bookings = (
        client.table("bookings")
        .select(PLAYER_BOOKING_LIST_SELECT)
        .eq("player_id", player["id"])
        .order("booking_date", desc=True)
        .limit(25)
        .execute()
        .data
        or []
    )
    notifications = (
        client.table("notifications")
        .select("id,title,message,is_read,metadata,created_at")
        .eq("user_id", context.user.id)
        .eq("role", "player")
        .order("created_at", desc=True)
        .limit(10)
        .execute()
        .data
        or []
    )
    recommended_arenas = search_active_arenas(
        city=city,
        latitude=latitude,
        longitude=longitude,
        radius_km=radius_km,
        limit=20,
    )["items"]

    total_spent = sum(float(item.get("total_amount") or 0) for item in bookings)
    upcoming = [
        item for item in bookings if item.get("status") in ("pending", "confirmed")
    ]

    summary = _rpc_object(client, "player_dashboard_summary") or {
        "total_bookings": len(bookings),
        "upcoming_bookings": len(upcoming),
        "completed_bookings": len([item for item in bookings if item.get("status") == "completed"]),
        "total_spent": total_spent,
        "unread_notifications": len([item for item in notifications if not item.get("is_read")]),
    }

    return {
        "profile": player,
        "summary": summary,
        "bookings": bookings,
        "recommended_arenas": recommended_arenas,
        "notifications": notifications,
    }


def get_owner_dashboard(context: AuthContext):
    owner = require_role(context, "owner")
    client = _client(context)

    arenas = (
        client.table("arenas")
        .select(OWNER_ARENA_LIST_SELECT)
        .eq("owner_id", owner["id"])
        .order("created_at", desc=True)
        .execute()
        .data
        or []
    )
    bookings = (
        client.table("bookings")
        .select(OWNER_BOOKING_LIST_SELECT)
        .eq("owner_id", owner["id"])
        .order("booking_date", desc=True)
        .limit(25)
        .execute()
        .data
        or []
    )
    payments = []
    if bookings:
        booking_ids = [item["id"] for item in bookings]
        payments = (
            client.table("payments")
            .select("id,booking_id,amount,status,provider,created_at")
            .in_("booking_id", booking_ids)
            .execute()
            .data
            or []
        )

    notifications = (
        client.table("notifications")
        .select("id,title,message,is_read,metadata,created_at")
        .eq("user_id", context.user.id)
        .eq("role", "owner")
        .order("created_at", desc=True)
        .limit(10)
        .execute()
        .data
        or []
    )

    revenue = sum(float(item.get("amount") or 0) for item in payments if item.get("status") == "success")
    status_counts = Counter(item.get("status") for item in bookings)
    arena_revenue = defaultdict(float)
    booking_lookup = {item["id"]: item for item in bookings}
    for payment in payments:
        booking = booking_lookup.get(payment.get("booking_id"))
        if booking:
            arena_revenue[booking.get("arena_id")] += float(payment.get("amount") or 0)

    performance_rows = []
    try:
        performance_rows = client.rpc("owner_arena_performance").execute().data or []
    except APIError:
        pass
    performance_map = {str(item.get("arena_id")): item for item in performance_rows}
    arena_performance = [
        {
            **arena,
            "booking_count": int(
                performance_map.get(str(arena["id"]), {}).get("booking_count")
                or len([item for item in bookings if item.get("arena_id") == arena["id"]])
            ),
            "revenue": float(
                performance_map.get(str(arena["id"]), {}).get("revenue")
                or arena_revenue.get(arena["id"], 0)
            ),
        }
        for arena in arenas
    ]

    summary = _rpc_object(client, "owner_dashboard_summary") or {
        "total_arenas": len(arenas),
        "active_arenas": len([item for item in arenas if item.get("is_active")]),
        "total_bookings": len(bookings),
        "pending_bookings": status_counts.get("pending", 0),
        "confirmed_bookings": status_counts.get("confirmed", 0),
        "completed_bookings": status_counts.get("completed", 0),
        "total_revenue": revenue,
        "unread_notifications": len([item for item in notifications if not item.get("is_read")]),
    }

    return {
        "profile": owner,
        "summary": summary,
        "arenas": arenas,
        "bookings": bookings,
        "payments": payments,
        "arena_performance": arena_performance,
        "notifications": notifications,
    }
