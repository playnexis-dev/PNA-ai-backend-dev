"""Persistent admin photo imports. ZIP contents go directly to private Storage."""
from collections import Counter
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import BytesIO
import json
import logging
from pathlib import PurePosixPath
import re
from uuid import UUID
import warnings

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from PIL import Image, ImageOps, UnidentifiedImageError
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app.admin.import_routes import active_admin, download, get_batch as get_arena_batch
from app.admin.media_workbook import media_template, read_images, safe_path
from app.core.auth_context import AuthContext
from app.core.config import settings
from app.core.supabase import get_supabase_admin_client

router = APIRouter(prefix='/admin/media-imports', tags=['Admin photo imports'])
STAGING = 'arena-import-staging'
MAX_IMAGE = 8 * 1024 * 1024
MAX_PIXELS = 40_000_000
logger = logging.getLogger(__name__)


def db():
    return get_supabase_admin_client()


def all_rows(table, columns):
    rows = []
    while True:
        page = db().table(table).select(columns).order('id').range(len(rows), len(rows) + 999).execute().data or []
        rows.extend(page)
        if len(page) < 1000:
            return rows


def batch_for(batch_id, context):
    response = db().table('media_imports').select('*').eq('id', str(batch_id)).eq('admin_user_id', str(context.user.id)).maybe_single().execute()
    if not response or not response.data:
        raise HTTPException(404, 'Photo import not found.')
    return response.data


def items_for(batch_id):
    return db().table('media_import_items').select('*').eq('batch_id', str(batch_id)).order('ordinal').execute().data or []


def item_for(batch_id, item_id, context):
    batch = batch_for(batch_id, context)
    result = db().table('media_import_items').select('*').eq('batch_id', str(batch_id)).eq('id', str(item_id)).maybe_single().execute()
    if not result or not result.data:
        raise HTTPException(404, 'Photo not found in this import.')
    return batch, result.data


def fresh(batch, signing=False):
    expiry = datetime.fromisoformat(batch['expires_at'].replace('Z', '+00:00'))
    # Supabase upload tokens last two hours; never issue one extending past the batch deadline.
    if datetime.now(timezone.utc) + (timedelta(hours=2) if signing else timedelta()) >= expiry:
        raise HTTPException(409, 'Upload authorization has expired. Download unfinished rows and create a new preview.')


def summary(batch):
    return batch | {'items': items_for(batch['id'])}


def resolve_target(batch, source, arenas, turfs, origin=None):
    values = source['values']
    ar, tr = values['Arena Reference'], values['Turf Reference']
    if origin is not None:
        matches = [g for g in origin['groups'] if g['reference'] == ar]
        if len(matches) != 1 or matches[0]['status'] == 'invalid':
            raise ValueError('Copy the exact arena reference from a valid arena row.')
        group = matches[0]
        if tr:
            matches = [t for t in group['turf_rows'] if t['values']['Turf Reference'] == tr]
            if len(matches) != 1:
                raise ValueError('Copy a turf reference belonging to this arena from the Turfs sheet.')
        aid = group.get('arena_id')
        tid = (group.get('turf_ids') or {}).get(tr) if tr else None
        if aid and tr and not tid:
            raise ValueError('This older import has no saved turf mapping. Use the photo-only template for existing venues.')
        if aid and aid not in arenas:
            raise ValueError('This arena no longer exists. Choose an existing venue.')
        if tid and (tid not in turfs or turfs[tid]['arena_id'] != aid):
            raise ValueError('This turf no longer belongs to the arena. Choose its current reference.')
        return aid, tid, group['arena_rows'][0]['values']['Arena Name']
    if ar not in arenas:
        raise ValueError('Copy the exact arena reference from Arenas Reference; names are not accepted as references.')
    if tr and (tr not in turfs or turfs[tr]['arena_id'] != ar):
        raise ValueError('Copy a turf reference that belongs to this arena from Turfs Reference.')
    return ar, tr or None, arenas[ar]['name']


def validate_manifest_rows(rows, manifest, arenas, turfs, origin=None):
    if not 1 <= len(rows) <= 500 or len(manifest) > 500:
        raise HTTPException(422, 'Include 1–500 image rows and at most 500 photo files.')
    if sum(int(f.get('size', 0)) for f in manifest) > 500 * 1024 * 1024:
        raise HTTPException(422, 'The expanded photos exceed 500 MB.')
    paths = [f.get('path', '') for f in manifest]
    if len(set(paths)) != len(paths) or any(not safe_path(p) for p in paths):
        raise HTTPException(422, 'The ZIP contains duplicate or unsafe paths. Rebuild it with unique relative filenames.')
    files = {f['path']: f for f in manifest}
    used = set()
    items = []
    for ordinal, source in enumerate(rows):
        v = source['values']
        name = v['Image Filename']
        used.add(name)
        file = files.get(name)
        messages = []
        aid = tid = None
        destination = v['Arena Reference']
        try:
            aid, tid, destination = resolve_target(None, source, arenas, turfs, origin)
        except ValueError as exc:
            messages.append(str(exc))
        if source.get('formula'):
            messages.append('Replace formulas with their actual values.')
        if not safe_path(name):
            messages.append('Use an exact relative ZIP path, such as sunrise/entrance.jpg.')
        if PurePosixPath(name).suffix.lower() not in ['.jpg', '.jpeg', '.png', '.webp']:
            messages.append('Use JPG, JPEG, PNG or WebP photos only.')
        if not file:
            messages.append('This file is missing from the ZIP. Correct Image Filename or include the file.')
        elif file.get('error'):
            messages.append(file['error'])
        elif not 0 < int(file.get('size', 0)) <= MAX_IMAGE or not re.fullmatch('[a-f0-9]{64}', file.get('sha256', '')):
            messages.append('Use a nonempty photo at most 8 MB and reselect the ZIP to verify it.')
        order = None
        try:
            order = int(v['Display Order'])
            if order < 1 or order > 1000000:
                raise ValueError()
        except ValueError:
            messages.append('Display Order must be a positive whole number, such as 1 or 2.')
        items.append({'ordinal': ordinal, 'source': source | {'destination': destination}, 'arena_id': aid, 'turf_id': tid,
                      'fingerprint': file.get('sha256') if file else None, 'byte_size': file.get('size') if file else None,
                      'display_order': order, 'target_key': json.dumps([v['Arena Reference'], v['Turf Reference']]),
                      'status': 'invalid' if messages else 'ready', 'message': ' '.join(messages)})
    duplicates = Counter((i['target_key'], i['source']['values']['Image Filename']) for i in items)
    orders = Counter((i['target_key'], i['display_order']) for i in items)
    counts = {}
    for item in sorted(items, key=lambda i: (i['display_order'] or 0, i['ordinal'])):
        if duplicates[item['target_key'], item['source']['values']['Image Filename']] > 1 or orders[item['target_key'], item['display_order']] > 1:
            item.update(status='invalid', message='Use each photo once per gallery and give each new photo a different Display Order.')
        if item['status'] == 'ready' and item['source']['values']['Turf Reference']:
            key = item['target_key']
            existing = turfs.get(item['turf_id'], {}).get('media') or []
            counts.setdefault(key, sum(1 for url in existing if not re.search(r'\.(mp4|mov|webm|m4v)(\?|$)', url, re.I)))
            counts[key] += 1
            if counts[key] > 5:
                item.update(status='invalid', message='This turf can have up to five photos. Remove extra rows or remove an existing photo first.')
    unused = sorted(set(files) - used)
    return items, [f'{len(unused)} unused ZIP file(s) will be ignored: ' + ', '.join(unused[:10])] if unused else []


@router.get('/template')
def template(context: AuthContext = Depends(active_admin)):
    return download(media_template(all_rows('arenas', 'id,name,owner_id'), all_rows('turfs', 'id,arena_id,name'), all_rows('owners', 'id,email,full_name')), 'PLAYNEXIS_Photo_Import_Template.xlsx')


def preview_sync(content, filename, manifest, origin_id, context):
    supplied_rows = None
    if content:
        supplied_rows, workbook_origin = read_images(content, with_origin=True)
        if workbook_origin:
            try:
                workbook_origin = UUID(workbook_origin)
            except ValueError as exc:
                raise HTTPException(422, 'The correction workbook has an invalid import reference. Download it again.') from exc
            if origin_id and str(origin_id) != str(workbook_origin):
                raise HTTPException(422, 'This correction workbook belongs to a different arena import.')
            origin_id = workbook_origin
    origin = get_arena_batch(origin_id, context) if origin_id else None
    rows = supplied_rows if supplied_rows is not None else origin.get('image_rows', []) if origin else []
    arenas = {a['id']: a for a in all_rows('arenas', 'id,name')}
    turfs = {t['id']: t for t in all_rows('turfs', 'id,arena_id,name,media')}
    items, notices = validate_manifest_rows(rows, manifest, arenas, turfs, origin)
    batch = db().table('media_imports').insert({'admin_user_id': str(context.user.id), 'arena_import_id': str(origin_id) if origin_id else None, 'filename': filename, 'warnings': notices}).execute().data[0]
    try:
        db().table('media_import_items').insert([i | {'batch_id': batch['id']} for i in items]).execute()
    except Exception:
        db().table('media_imports').delete().eq('id', batch['id']).execute()
        raise
    return summary(batch)


class ManifestEntry(BaseModel):
    path: str = Field(max_length=500)
    size: int = Field(ge=0, le=500 * 1024 * 1024)
    sha256: str = Field(default='', max_length=64)
    error: str = Field(default='', max_length=300)


@router.post('/preview')
async def preview(manifest: str = Form(..., max_length=500000), arena_import_id: UUID | None = Form(default=None), file: UploadFile | None = File(default=None), context: AuthContext = Depends(active_admin)):
    try:
        try:
            raw = json.loads(manifest)
            if not isinstance(raw, list) or len(raw) > 500:
                raise ValueError()
            entries = [ManifestEntry.model_validate(e).model_dump() for e in raw]
        except (ValueError, TypeError) as exc:
            raise HTTPException(422, 'Reselect a ZIP containing at most 500 photos.') from exc
        if not arena_import_id and (not file or not (file.filename or '').lower().endswith('.xlsx')):
            raise HTTPException(422, 'Select the photo .xlsx workbook.')
        content = await file.read(5 * 1024 * 1024 + 1) if file else b''
        return await run_in_threadpool(preview_sync, content, (file.filename or 'Photos')[:200] if file else 'Arena import photos', entries, arena_import_id, context)
    finally:
        if file:
            await file.close()


@router.get('')
def recent(context: AuthContext = Depends(active_admin)):
    return db().table('media_imports').select('id,filename,created_at,expires_at,arena_import_id').eq('admin_user_id', str(context.user.id)).order('created_at', desc=True).limit(10).execute().data or []


@router.get('/{batch_id}')
def details(batch_id: UUID, context: AuthContext = Depends(active_admin)):
    return summary(batch_for(batch_id, context))


def ensure_destination(batch, item, context):
    origin = get_arena_batch(batch['arena_import_id'], context) if batch.get('arena_import_id') else None
    values = item['source']['values']
    aid, tid = values['Arena Reference'], values['Turf Reference']
    if origin:
        group = next((g for g in origin['groups'] if g['reference'] == aid), {})
        aid, tid = group.get('arena_id'), (group.get('turf_ids') or {}).get(tid) if tid else None
    arena_response = db().table('arenas').select('id,name').eq('id', aid).maybe_single().execute() if aid else None
    turf_response = db().table('turfs').select('id,arena_id,name,media').eq('id', tid).maybe_single().execute() if tid else None
    arenas = {aid: arena_response.data} if arena_response and arena_response.data else {}
    turfs = {tid: turf_response.data} if turf_response and turf_response.data else {}
    try:
        aid, tid, _ = resolve_target(batch, item['source'], arenas, turfs, origin)
        if not aid:
            raise ValueError('Create this arena successfully before uploading its photos.')
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    db().table('media_import_items').update({'arena_id': aid, 'turf_id': tid}).eq('id', item['id']).execute()
    return item | {'arena_id': aid, 'turf_id': tid}


@router.post('/{batch_id}/items/{item_id}/authorize')
def authorize(batch_id: UUID, item_id: UUID, context: AuthContext = Depends(active_admin)):
    batch, item = item_for(batch_id, item_id, context)
    if item['status'] == 'complete':
        return {'complete': True, 'item': item}
    fresh(batch, signing=True)
    if item['status'] == 'invalid':
        raise HTTPException(422, 'Correct this image row and create a new preview.')
    ensure_destination(batch, item, context)
    path = f'{batch_id}/{item_id}/source'
    # A previous lost response may already have uploaded this immutable object.
    try:
        existing = db().storage.from_(STAGING).download(path)
        if sha256(existing).hexdigest() == item['fingerprint']:
            return {'staged': True}
        db().storage.from_(STAGING).remove([path])
    except Exception:
        pass
    signed = db().storage.from_(STAGING).create_signed_upload_url(path)
    return {'signed_url': signed['signed_url']}


def processed_images(content):
    if not content or len(content) > MAX_IMAGE:
        raise ValueError('Use a photo between 1 byte and 8 MB.')
    with warnings.catch_warnings():
        warnings.simplefilter('error', Image.DecompressionBombWarning)
        try:
            with Image.open(BytesIO(content)) as check:
                if check.format not in ['JPEG', 'PNG', 'WEBP'] or check.width * check.height > MAX_PIXELS:
                    raise ValueError('Use JPG, PNG or WebP images of at most 40 megapixels.')
                check.verify()
            with Image.open(BytesIO(content)) as source:
                oriented = ImageOps.exif_transpose(source)
                width, height = oriented.size
                oriented.thumbnail((2560, 2560))
                im = oriented.convert('RGB')
                oriented.close()
                source.close()
                outputs = {}
                for label, limit, quality in [('original', 2560, 88), ('display', 1280, 82), ('thumbnail', 480, 76)]:
                    resized = im.copy()
                    resized.thumbnail((limit, limit))
                    output = BytesIO()
                    resized.save(output, format='WEBP', quality=quality)
                    outputs[label] = output.getvalue()
                    resized.close()
                im.close()
                return outputs, width, height
        except (UnidentifiedImageError, OSError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
            raise ValueError('This photo is corrupt or too large to decode. Export it again as JPG, PNG or WebP.') from exc


@router.post('/{batch_id}/items/{item_id}/finalize')
def finalize(batch_id: UUID, item_id: UUID, context: AuthContext = Depends(active_admin)):
    batch, item = item_for(batch_id, item_id, context)
    if item['status'] == 'complete':
        return item
    fresh(batch)
    if item['status'] == 'invalid':
        raise HTTPException(422, 'Correct this image row first.')
    item = ensure_destination(batch, item, context)
    try:
        content = db().storage.from_(STAGING).download(f'{batch_id}/{item_id}/source')
        if len(content) != item['byte_size'] or sha256(content).hexdigest() != item['fingerprint']:
            raise ValueError('This file differs from the preview. Reselect the original ZIP or create a new preview.')
        outputs, width, height = processed_images(content)
        bucket = db().storage.from_(settings.ARENA_MEDIA_BUCKET)
        urls = {}
        for name, value in outputs.items():
            path = f'bulk-imports/{batch_id}/{item_id}/{name}.webp'
            bucket.upload(path, value, file_options={'content-type': 'image/webp', 'upsert': 'true', 'cache-control': '31536000'})
            urls[name] = bucket.get_public_url(path)
        variant = {'thumbnail_url': urls['thumbnail'], 'display_url': urls['display'], 'width': width, 'height': height}
        result = db().rpc('finalize_media_import', {'p_item_id': str(item_id), 'p_admin_id': str(context.user.id), 'p_url': urls['original'], 'p_variant': variant}).execute().data
        try:
            db().storage.from_(STAGING).remove([f'{batch_id}/{item_id}/source'])
        except Exception:
            logger.warning('Deferred staging cleanup for photo %s', item_id)
        return result
    except Exception as exc:
        # Never overwrite a receipt if a concurrent finalizer succeeded or a response was lost.
        current = item_for(batch_id, item_id, context)[1]
        if current['status'] == 'complete':
            return current
        message = str(exc) if isinstance(exc, ValueError) else 'Photo could not be attached. Retry it; if the gallery is full or the destination changed, correct the row and upload again.'
        db().table('media_import_items').update({'status': 'failed', 'message': message}).eq('id', str(item_id)).neq('status', 'complete').execute()
        return item_for(batch_id, item_id, context)[1]


@router.post('/{batch_id}/items/{item_id}/skip')
def skip(batch_id: UUID, item_id: UUID, context: AuthContext = Depends(active_admin)):
    batch, item = item_for(batch_id, item_id, context)
    fresh(batch)
    if item['status'] in ['ready', 'failed']:
        db().table('media_import_items').update({'status': 'skipped', 'message': 'Skipped by uploader; available to retry.'}).eq('id', str(item_id)).neq('status', 'complete').execute()
    return item_for(batch_id, item_id, context)[1]


@router.post('/{batch_id}/items/{item_id}/failure')
def transport_failure(batch_id: UUID, item_id: UUID, context: AuthContext = Depends(active_admin)):
    batch, item = item_for(batch_id, item_id, context)
    fresh(batch)
    if item['status'] in ['ready', 'skipped']:
        db().table('media_import_items').update({'status': 'failed', 'message': 'Upload interrupted. Retry this photo or continue with remaining photos.'}).eq('id', str(item_id)).in_('status', ['ready', 'skipped']).execute()
    return item_for(batch_id, item_id, context)[1]


@router.get('/{batch_id}/report')
def report(batch_id: UUID, corrections: bool = False, context: AuthContext = Depends(active_admin)):
    batch = batch_for(batch_id, context)
    items = [i for i in items_for(batch_id) if not corrections or i['status'] != 'complete']
    if batch.get('arena_import_id'):
        origin = get_arena_batch(batch['arena_import_id'], context)
        arenas, turfs = [], []
        for group in origin['groups']:
            if not group.get('arena_rows'):
                continue
            aid = group.get('arena_id') or group['reference']
            arenas.append({'id': aid, 'reference': group['reference'], 'name': group['arena_rows'][0]['values']['Arena Name'],
                           'owner_id': ((group.get('payload') or {}).get('arena') or {}).get('owner_id')})
            for turf in group.get('turf_rows', []):
                ref = turf['values']['Turf Reference']
                turfs.append({'id': (group.get('turf_ids') or {}).get(ref, ref), 'arena_id': aid,
                              'reference': ref, 'arena_reference': group['reference'], 'name': turf['values']['Turf Name']})
    else:
        arenas, turfs = all_rows('arenas', 'id,name,owner_id'), all_rows('turfs', 'id,arena_id,name')
    return download(media_template(
        arenas=arenas, turfs=turfs, owners=all_rows('owners', 'id,email,full_name'),
        items=items, results=not corrections, origin_id=batch.get('arena_import_id'),
    ), 'PLAYNEXIS_Photo_Corrections.xlsx' if corrections else 'PLAYNEXIS_Photo_Results.xlsx')


def cleanup_staging():
    # Grace period protects uploads/finalizers already in flight at the deadline.
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    batches = db().table('media_imports').select('id').lt('expires_at', cutoff).is_('cleaned_at', 'null').limit(20).execute().data or []
    cleaned = 0
    for batch in batches:
        items = items_for(batch['id'])
        stage_paths = [f'{batch["id"]}/{i["id"]}/source' for i in items]
        public_paths = [f'bulk-imports/{batch["id"]}/{i["id"]}/{name}.webp' for i in items if i['status'] != 'complete' for name in ['original', 'display', 'thumbnail']]
        for bucket, paths in [(STAGING, stage_paths), (settings.ARENA_MEDIA_BUCKET, public_paths)]:
            for offset in range(0, len(paths), 100):
                db().storage.from_(bucket).remove(paths[offset:offset + 100])
        db().table('media_imports').update({'cleaned_at': datetime.now(timezone.utc).isoformat()}).eq('id', batch['id']).execute()
        cleaned += 1
    return {'cleaned_batches': cleaned}
