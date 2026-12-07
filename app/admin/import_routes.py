"""Admin import API: previews are immutable input, each arena is committed separately."""
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile, Response as FastAPIResponse
from fastapi.responses import Response
from postgrest.exceptions import APIError
from starlette.concurrency import run_in_threadpool

from app.admin.import_workbook import MAX_BYTES, read_rows, validate_rows, workbook_bytes
from app.admin.service import list_owners_for_admin
from app.core.auth_context import AuthContext, get_current_auth_context, require_role
from app.core.supabase import get_supabase_admin_client, get_supabase_client

router = APIRouter(prefix='/admin/arena-imports', tags=['Admin imports'])
MIME = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'


def active_admin(response: FastAPIResponse, context: AuthContext = Depends(get_current_auth_context)):
    response.headers['Cache-Control'] = 'no-store'
    require_role(context, 'admin')
    if context.profile.get('status') != 'active':
        raise HTTPException(403, 'Active admin access required')
    return context


def download(content, filename):
    return Response(content, media_type=MIME, headers={'Content-Disposition': f'attachment; filename="{filename}"', 'Cache-Control': 'no-store'})


def public_group(group, index):
    values = (group.get('arena_rows') or [{'values': {}}])[0]['values']
    return {key: group.get(key) for key in ['reference', 'status', 'errors', 'arena_id', 'message', 'owner_name']} | {
        'index': index, 'name': values.get('Arena Name', 'Unmatched turf'),
        'owner_email': values.get('Owner Email', ''), 'management_mode': values.get('Management Mode', ''),
        'turf_count': len(group.get('turf_rows', [])),
    }


def summary(batch):
    return {key: batch[key] for key in ['id', 'filename', 'created_at', 'expires_at']} | {
        'groups': [public_group(g, i) for i, g in enumerate(batch['groups'])],
        'image_count': len(batch.get('image_rows') or []),
    }


def get_batch(import_id, context):
    result = get_supabase_admin_client().table('arena_imports').select('*').eq('id', str(import_id)).eq('admin_user_id', str(context.user.id)).maybe_single().execute()
    if not result or not result.data:
        raise HTTPException(404, 'Import not found')
    return result.data


@router.get('/template')
def template(context: AuthContext = Depends(active_admin)):
    return download(workbook_bytes(list_owners_for_admin(context)), 'PLAYNEXIS_Arena_Import_Template.xlsx')


def create_preview(content, filename, context):
    rows = read_rows(content)
    owners = list_owners_for_admin(context)
    # Page through compact identity fields so duplicate checks are not truncated at 1,000 rows.
    client = get_supabase_client(context.access_token)
    existing = []
    offset = 0
    while True:
        page = client.table('arenas').select('owner_id,name,address,city').order('id').range(offset, offset + 999).execute().data or []
        existing.extend(page)
        if len(page) < 1000:
            break
        offset += 1000
    groups = validate_rows(rows, owners, existing)
    response = get_supabase_admin_client().table('arena_imports').insert({
        'admin_user_id': str(context.user.id), 'filename': filename, 'groups': groups, 'image_rows': rows.get('Images', []),
    }).execute()
    return summary(response.data[0])


@router.post('/preview')
async def preview(file: UploadFile = File(...), context: AuthContext = Depends(active_admin)):
    try:
        if Path(file.filename or '').suffix.lower() != '.xlsx':
            raise HTTPException(422, 'Upload an .xlsx file using the downloaded template.')
        content = await file.read(MAX_BYTES + 1)
        return await run_in_threadpool(create_preview, content, Path(file.filename).name[:200], context)
    finally:
        await file.close()


@router.get('')
def recent(context: AuthContext = Depends(active_admin)):
    batches = get_supabase_admin_client().table('arena_imports').select('*').eq('admin_user_id', str(context.user.id)).order('created_at', desc=True).limit(10).execute().data or []
    return [summary(b) for b in batches]


@router.get('/{import_id}')
def details(import_id: UUID, context: AuthContext = Depends(active_admin)):
    return summary(get_batch(import_id, context))


@router.post('/{import_id}/groups/{index}/commit')
def commit(import_id: UUID, index: int, context: AuthContext = Depends(active_admin)):
    batch = get_batch(import_id, context)
    if index < 0 or index >= len(batch['groups']):
        raise HTTPException(404, 'Import group not found')
    group = batch['groups'][index]
    if group['status'] == 'created':
        return public_group(group, index)
    if datetime.fromisoformat(batch['expires_at'].replace('Z', '+00:00')) <= datetime.now(timezone.utc):
        raise HTTPException(409, 'This preview has expired. Download corrections and upload them again.')
    if group['status'] not in ['ready', 'failed']:
        raise HTTPException(422, 'Correct the highlighted errors and upload this group again.')
    try:
        response = get_supabase_admin_client().rpc('commit_arena_import', {
            'p_import_id': str(import_id), 'p_group_index': index, 'p_admin_user_id': str(context.user.id),
        }).execute()
    except APIError as exc:
        raise HTTPException(409, 'The import could not finish. Refresh results before retrying; completed groups will not be duplicated.') from exc
    return public_group(response.data, index)


@router.get('/{import_id}/corrections')
def corrections(import_id: UUID, context: AuthContext = Depends(active_admin)):
    batch = get_batch(import_id, context)
    groups = [g for g in batch['groups'] if g['status'] != 'created']
    references = {g['reference'] for g in groups}
    photos = [r for r in batch.get('image_rows', []) if r['values']['Arena Reference'] in references]
    return download(workbook_bytes(list_owners_for_admin(context), groups, photos), 'PLAYNEXIS_Arena_Import_Corrections.xlsx')


@router.get('/{import_id}/results')
def results(import_id: UUID, context: AuthContext = Depends(active_admin)):
    from io import BytesIO
    from openpyxl import Workbook
    batch = get_batch(import_id, context)
    wb = Workbook()
    ws = wb.active
    ws.title = 'Results'
    ws.append(['Arena Reference', 'Arena Name', 'Owner Email', 'Status', 'Arena ID', 'Details'])
    for index, group in enumerate(batch['groups']):
        g = public_group(group, index)
        ws.append([g['reference'], g['name'], g['owner_email'], g['status'], g['arena_id'] or '', g['message'] or '; '.join(e['message'] for e in g['errors'])])
    for row in ws:
        for cell in row:
            if isinstance(cell.value, str):
                cell.data_type = 's'
    ws.freeze_panes = 'A2'
    output = BytesIO()
    wb.save(output)
    return download(output.getvalue(), 'PLAYNEXIS_Arena_Import_Results.xlsx')
