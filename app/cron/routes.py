from hmac import compare_digest

from fastapi import APIRouter, Header, HTTPException

from app.core.config import settings
from app.core.supabase import get_supabase_admin_client


router = APIRouter(prefix="/cron", tags=["Cron"])


@router.get('/media-imports/cleanup')
def cleanup_media_imports(authorization: str | None = Header(default=None)):
    expected = str(settings.CRON_SECRET or '')
    provided = str(authorization or '')
    if not expected or not provided.startswith('Bearer ') or not compare_digest(provided[7:], expected):
        raise HTTPException(status_code=401, detail='Invalid cron authorization')
    from app.admin.media_imports import cleanup_staging
    return cleanup_staging()


@router.get("/slots/roll-forward")
def roll_forward_slots(authorization: str | None = Header(default=None)):
    expected = str(settings.CRON_SECRET or "")
    provided = str(authorization or "")
    if not expected or not provided.startswith("Bearer ") or not compare_digest(provided[7:], expected):
        raise HTTPException(status_code=401, detail="Invalid cron authorization")

    response = get_supabase_admin_client().rpc(
        "roll_forward_arena_slots",
        {"p_arena_id": None},
    ).execute()
    inserted = int(response.data or 0)
    return {"status": "ok", "inserted_slots": inserted}
