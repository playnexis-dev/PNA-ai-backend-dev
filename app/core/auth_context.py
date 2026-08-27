from dataclasses import dataclass
import logging
from types import SimpleNamespace
from typing import Any, Literal

from fastapi import Header, HTTPException
from postgrest.exceptions import APIError

from app.core.supabase import get_supabase_admin_client, get_supabase_client, supabase

UserRole = Literal["player", "owner", "admin"]
logger = logging.getLogger(__name__)
_auth_context_rpc_fallback_logged = False


@dataclass
class AuthContext:
    access_token: str
    user: Any
    role: UserRole
    profile: dict | None
    email_verified: bool = True


def get_bearer_token(authorization: str | None):
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Missing authorization token")

    token = authorization.split(" ", 1)[1].strip()
    if not token:
        raise HTTPException(status_code=401, detail="Missing authorization token")

    return token


def normalize_phone(phone: str | None):
    if phone is None:
        return None

    digits = "".join(ch for ch in phone.strip() if ch.isdigit())
    return digits or None


def get_current_auth_context(
    authorization: str | None = Header(default=None),
):
    token = get_bearer_token(authorization)
    client = get_supabase_client(token)

    try:
        response = client.rpc("get_my_auth_context").execute()
        data = response.data if response else None
        if isinstance(data, list):
            data = data[0] if data else None
        if data:
            role = data.get("role")
            profile = data.get("profile")
            if role not in ("player", "owner", "admin"):
                raise HTTPException(status_code=403, detail="Invalid user role")
            if role == "admin" and (not profile or profile.get("status") != "active"):
                raise HTTPException(status_code=403, detail="Admin account is not active")
            user = SimpleNamespace(
                id=data.get("user_id"),
                email=data.get("email"),
                user_metadata=data.get("user_metadata") or {},
                email_confirmed_at=data.get("email_confirmed_at"),
            )
            return AuthContext(
                access_token=token,
                user=user,
                role=role,
                profile=profile,
                email_verified=bool(data.get("email_verified")),
            )
    except APIError as exc:
        # Preview deployments remain usable before the performance migration is
        # applied. Other auth failures are still validated by the legacy path.
        global _auth_context_rpc_fallback_logged
        if not _auth_context_rpc_fallback_logged:
            logger.warning("Auth context RPC unavailable; using compatibility lookup: %s", exc)
            _auth_context_rpc_fallback_logged = True

    user_response = supabase.auth.get_user(token)

    if not user_response.user:
        raise HTTPException(status_code=401, detail="Invalid authorization token")

    role_response = (
        client.table("user_roles")
        .select("role")
        .eq("user_id", user_response.user.id)
        .maybe_single()
        .execute()
    )

    if not role_response or not role_response.data:
        raise HTTPException(status_code=403, detail="User role not found")

    role = role_response.data.get("role")
    if role not in ("player", "owner", "admin"):
        raise HTTPException(status_code=403, detail="Invalid user role")

    table = {
        "player": "players",
        "owner": "owners",
        "admin": "admins",
    }[role]
    profile_response = (
        client.table(table)
        .select("*")
        .eq("user_id", user_response.user.id)
        .maybe_single()
        .execute()
    )

    profile = profile_response.data if profile_response else None
    if role == "admin" and (not profile or profile.get("status") != "active"):
        raise HTTPException(status_code=403, detail="Admin account is not active")

    verification_response = (
        get_supabase_admin_client()
        .table("email_verifications")
        .select("verified_at")
        .eq("user_id", user_response.user.id)
        .maybe_single()
        .execute()
    )
    email_verified = (
        bool(verification_response.data.get("verified_at"))
        if verification_response and verification_response.data
        else bool(getattr(user_response.user, "email_confirmed_at", None))
    )

    return AuthContext(
        access_token=token,
        user=user_response.user,
        role=role,
        profile=profile,
        email_verified=email_verified,
    )


def get_optional_auth_context(
    authorization: str | None = Header(default=None),
):
    if not authorization:
        return None
    return get_current_auth_context(authorization)


def require_role(context: AuthContext, role: UserRole):
    if context.role != role:
        raise HTTPException(status_code=403, detail=f"{role.title()} access required")

    if not context.profile:
        raise HTTPException(
            status_code=403,
            detail=f"{role.title()} profile is incomplete",
        )

    return context.profile


def require_any_role(context: AuthContext, *roles: UserRole):
    if context.role not in roles:
        allowed = " or ".join(role.title() for role in roles)
        raise HTTPException(status_code=403, detail=f"{allowed} access required")

    if not context.profile:
        raise HTTPException(status_code=403, detail="Account profile is incomplete")

    return context.profile


def require_verified_email(context: AuthContext):
    if not context.email_verified:
        raise HTTPException(
            status_code=403,
            detail="Verify your email to continue with this action.",
        )
    return context
