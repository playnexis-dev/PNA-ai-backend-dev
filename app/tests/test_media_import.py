from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from PIL import Image

from app.admin.media_imports import processed_images, validate_manifest_rows, fresh, finalize, authorize, STAGING
from app.admin.media_workbook import media_template, read_images, safe_path
from app.core.auth_context import AuthContext, get_current_auth_context
from app.main import app

AID, TID, ADMIN = str(uuid4()), str(uuid4()), str(uuid4())
ARENAS = {AID: {'id': AID, 'name': 'Arena A'}}
TURFS = {TID: {'id': TID, 'name': 'Court A', 'arena_id': AID, 'media': []}}


def row(arena=AID, turf='', path='photos/entrance.jpg', order='1', **extra):
    return {'row': 2, 'values': {'Arena Reference': arena, 'Turf Reference': turf, 'Image Filename': path, 'Display Order': order}, **extra}


def manifest(path='photos/entrance.jpg', **extra):
    return {'path': path, 'size': 100, 'sha256': 'a' * 64, 'error': '', **extra}


def context(role='admin', status='active'):
    return AuthContext('token', SimpleNamespace(id=ADMIN), role, {'id': str(uuid4()), 'status': status})


def test_thirty_arenas_and_sixty_turfs_have_exact_destinations():
    arenas, turfs, rows, files = {}, {}, [], []
    for n in range(30):
        a = str(uuid4()); arenas[a] = {'id': a, 'name': f'Arena {n}'}
        rows.append(row(a, path=f'{n}/arena.jpg')); files.append(manifest(f'{n}/arena.jpg'))
        for t in range(2):
            tid = str(uuid4()); turfs[tid] = {'id': tid, 'arena_id': a, 'media': []}
            rows.append(row(a, tid, f'{n}/turf-{t}.jpg')); files.append(manifest(f'{n}/turf-{t}.jpg'))
    items, warnings = validate_manifest_rows(rows, files, arenas, turfs)
    assert len(items) == 90 and not warnings
    assert all(i['status'] == 'ready' for i in items)
    assert sum(bool(i['turf_id']) for i in items) == 60


@pytest.mark.parametrize('path', ['../a.jpg', '/a.jpg', 'a\\b.jpg', 'a//b.jpg', 'C:a.jpg', 'a/./b.jpg', 'a\x00.jpg'])
def test_unsafe_paths(path):
    assert not safe_path(path)
    with pytest.raises(HTTPException):
        validate_manifest_rows([row(path=path)], [manifest(path)], ARENAS, TURFS)


@pytest.mark.parametrize('change', [
    {'path': 'video.mp4'}, {'order': '-1'}, {'order': '1.5'}, {'arena': 'Arena A'}, {'turf': str(uuid4())},
])
def test_bad_rows_rejected_without_affecting_valid_rows(change):
    invalid = row(**change)
    items, _ = validate_manifest_rows([invalid, row(path='valid.jpg', order='2')], [manifest('valid.jpg'), manifest()], ARENAS, TURFS)
    assert items[0]['status'] == 'invalid'
    assert items[1]['status'] == 'ready'


def test_duplicates_and_missing_files_have_guidance():
    items, _ = validate_manifest_rows([row(), row()], [manifest()], ARENAS, TURFS)
    assert all(i['status'] == 'invalid' and 'different Display Order' in i['message'] for i in items)
    items, notices = validate_manifest_rows([row()], [manifest('unused.jpg')], ARENAS, TURFS)
    assert 'missing from the ZIP' in items[0]['message'] and notices


def test_turf_photo_limit_preserves_existing_photos():
    turfs = {TID: TURFS[TID] | {'media': ['1.jpg', '2.jpg', '3.jpg', '4.jpg', 'movie.mp4']}}
    items, _ = validate_manifest_rows([row(turf=TID), row(turf=TID, path='second.jpg', order='2')], [manifest(), manifest('second.jpg')], ARENAS, turfs)
    assert items[0]['status'] == 'ready'
    assert items[1]['status'] == 'invalid' and 'five photos' in items[1]['message']


def test_source_references_use_saved_ids_never_name_guessing():
    origin = {'groups': [{'reference': 'ARENA-1', 'status': 'created', 'arena_id': AID, 'turf_ids': {'TURF-1': TID},
                         'arena_rows': [{'values': {'Arena Name': 'Arena A'}}], 'turf_rows': [{'values': {'Turf Reference': 'TURF-1'}}]}]}
    items, _ = validate_manifest_rows([row('ARENA-1', 'TURF-1')], [manifest()], ARENAS, TURFS, origin)
    assert items[0]['arena_id'] == AID and items[0]['turf_id'] == TID
    origin['groups'][0]['turf_ids'] = {}
    items, _ = validate_manifest_rows([row('ARENA-1', 'TURF-1')], [manifest()], ARENAS, TURFS, origin)
    assert items[0]['status'] == 'invalid' and 'older import' in items[0]['message']


def test_corrections_preserve_origin_and_do_not_export_formulas():
    source = row(path='=HYPERLINK("bad")')
    content = media_template(items=[{'source': source, 'status': 'invalid', 'message': 'Correct filename'}], origin_id=AID)
    rows, origin = read_images(content, with_origin=True)
    assert origin == AID and rows[0]['values'] == source['values']
    wb = load_workbook(BytesIO(content))
    assert wb['Images']['C2'].data_type == 's'
    assert wb['Images']['C2'].fill.fgColor.rgb.endswith('FFC7CE')


def photo_bytes(fmt='JPEG'):
    image = Image.new('RGB', (1600, 800), '#127acb')
    output = BytesIO(); image.save(output, fmt)
    return output.getvalue()


@pytest.mark.parametrize('fmt', ['JPEG', 'PNG', 'WEBP'])
def test_server_checks_actual_content_and_generates_variants(fmt):
    outputs, width, height = processed_images(photo_bytes(fmt))
    assert (width, height) == (1600, 800)
    assert set(outputs) == {'original', 'display', 'thumbnail'}
    assert Image.open(BytesIO(outputs['thumbnail'])).size == (480, 240)
    assert Image.open(BytesIO(outputs['display'])).size == (1280, 640)


def test_corrupt_oversized_and_nonphoto_content_rejected():
    for value in [b'', b'invalid', b'x' * (8 * 1024 * 1024 + 1), photo_bytes('GIF')]:
        with pytest.raises(ValueError): processed_images(value)
    image = MagicMock(); image.__enter__.return_value = SimpleNamespace(format='PNG', width=40001, height=1000)
    with patch('app.admin.media_imports.Image.open', return_value=image):
        with pytest.raises(ValueError, match='40 megapixels'): processed_images(b'x')


def test_authorization_cannot_outlive_preview_deadline():
    future = {'expires_at': (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}
    fresh(future)
    with pytest.raises(HTTPException): fresh(future, signing=True)
    with pytest.raises(HTTPException): fresh({'expires_at': (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()})


@pytest.mark.parametrize('role,status', [('owner', 'active'), ('player', 'active'), ('admin', 'disabled')])
def test_all_photo_endpoints_deny_nonadmin(role, status):
    app.dependency_overrides[get_current_auth_context] = lambda: context(role, status)
    client = TestClient(app)
    bid, iid = uuid4(), uuid4()
    try:
        with patch('app.admin.media_imports.db') as database:
            for path in ['', '/template', f'/{bid}', f'/{bid}/report']:
                assert client.get('/admin/media-imports' + path).status_code == 403
            for action in ['authorize', 'finalize', 'skip', 'failure']:
                assert client.post(f'/admin/media-imports/{bid}/items/{iid}/{action}').status_code == 403
            assert client.post('/admin/media-imports/preview', data={'manifest': '[]'}).status_code == 403
            database.assert_not_called()
    finally:
        app.dependency_overrides.clear()


def test_anonymous_and_cron_denied():
    client = TestClient(app)
    assert client.get('/admin/media-imports/template').status_code == 401
    assert client.get('/cron/media-imports/cleanup').status_code == 401


def test_finalization_retries_return_receipt_without_uploading_again():
    item = {'id': str(uuid4()), 'status': 'complete', 'public_url': 'saved.webp'}
    with patch('app.admin.media_imports.item_for', return_value=({}, item)), patch('app.admin.media_imports.db') as database:
        assert finalize(uuid4(), uuid4(), context()) == item
        assert authorize(uuid4(), uuid4(), context())['complete']
        database.assert_not_called()


def test_fingerprint_mismatch_does_not_attach_photo():
    item = {'id': str(uuid4()), 'status': 'ready', 'fingerprint': 'a' * 64, 'byte_size': 3}
    batch = {'expires_at': (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()}
    database = MagicMock(); database.storage.return_value = database.storage
    database.storage.from_.return_value.download.return_value = b'bad'
    with patch('app.admin.media_imports.item_for', return_value=(batch, item)), patch('app.admin.media_imports.ensure_destination', return_value=item), patch('app.admin.media_imports.db', return_value=database):
        finalize(uuid4(), uuid4(), context())
        database.rpc.assert_not_called()
        assert database.table.return_value.update.call_args.args[0]['status'] == 'failed'


def test_successful_finalize_uses_immutable_paths_and_receipt_rpc():
    content = photo_bytes()
    bid, iid = str(uuid4()), str(uuid4())
    item = {'id': iid, 'status': 'ready', 'fingerprint': sha256(content).hexdigest(), 'byte_size': len(content)}
    batch = {'expires_at': (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()}
    database = MagicMock()
    bucket = database.storage.from_.return_value
    bucket.download.return_value = content
    bucket.get_public_url.side_effect = lambda path: 'https://storage.test/' + path
    database.rpc.return_value.execute.return_value.data = item | {'status': 'complete'}
    with patch('app.admin.media_imports.item_for', return_value=(batch, item)), patch('app.admin.media_imports.ensure_destination', return_value=item), patch('app.admin.media_imports.db', return_value=database):
        result = finalize(bid, iid, context())
    assert result['status'] == 'complete'
    assert bucket.upload.call_count == 3
    assert all(c.args[0].startswith(f'bulk-imports/{bid}/{iid}/') for c in bucket.upload.call_args_list)
    assert database.rpc.call_args.args[0] == 'finalize_media_import'


def test_photo_batch_is_scoped_to_creator():
    from app.admin.media_imports import batch_for
    database = MagicMock()
    database.table.return_value.select.return_value.eq.return_value.eq.return_value.maybe_single.return_value.execute.return_value = SimpleNamespace(data=None)
    with patch('app.admin.media_imports.db', return_value=database):
        with pytest.raises(HTTPException) as exc:
            batch_for(uuid4(), context())
    assert exc.value.status_code == 404
    database.table.return_value.select.return_value.eq.return_value.eq.assert_called_with('admin_user_id', ADMIN)


def test_cleanup_keeps_completed_public_images():
    from app.admin.media_imports import cleanup_staging
    database = MagicMock()
    database.table.return_value.select.return_value.lt.return_value.is_.return_value.limit.return_value.execute.return_value.data = [{'id': 'batch'}]
    items = [{'id': 'done', 'status': 'complete'}, {'id': 'unfinished', 'status': 'failed'}]
    buckets = {STAGING: MagicMock(), 'public-media': MagicMock()}
    database.storage.from_.side_effect = buckets.__getitem__
    with patch('app.admin.media_imports.db', return_value=database), patch('app.admin.media_imports.items_for', return_value=items), patch('app.admin.media_imports.settings') as config:
        config.ARENA_MEDIA_BUCKET = 'public-media'
        assert cleanup_staging() == {'cleaned_batches': 1}
    assert buckets[STAGING].remove.call_args.args[0] == ['batch/done/source', 'batch/unfinished/source']
    assert all('/unfinished/' in path for path in buckets['public-media'].remove.call_args.args[0])
    assert len(buckets['public-media'].remove.call_args.args[0]) == 3


def test_cleanup_failure_leaves_batch_eligible_for_retry():
    from app.admin.media_imports import cleanup_staging
    database = MagicMock()
    database.table.return_value.select.return_value.lt.return_value.is_.return_value.limit.return_value.execute.return_value.data = [{'id': 'batch'}]
    database.storage.from_.return_value.remove.side_effect = RuntimeError('storage unavailable')
    with patch('app.admin.media_imports.db', return_value=database), patch('app.admin.media_imports.items_for', return_value=[{'id': 'item', 'status': 'failed'}]):
        with pytest.raises(RuntimeError): cleanup_staging()
    database.table.return_value.update.assert_not_called()


def test_source_correction_report_contains_matching_reference_sheets():
    from app.admin.media_imports import report
    source = row('ARENA-1', 'TURF-1')
    origin = {'groups': [{'reference': 'ARENA-1', 'arena_id': AID, 'turf_ids': {'TURF-1': TID},
                         'arena_rows': [{'values': {'Arena Name': 'Arena A'}}],
                         'turf_rows': [{'values': {'Turf Reference': 'TURF-1', 'Turf Name': 'Court A'}}]}]}
    with patch('app.admin.media_imports.batch_for', return_value={'arena_import_id': AID}), patch('app.admin.media_imports.items_for', return_value=[{'source': source, 'status': 'invalid', 'message': 'Fix filename'}]), patch('app.admin.media_imports.get_arena_batch', return_value=origin), patch('app.admin.media_imports.all_rows', return_value=[]):
        response = report(uuid4(), corrections=True, context=context())
    wb = load_workbook(BytesIO(response.body))
    assert wb['Arenas Reference']['A2'].value == 'ARENA-1'
    assert wb['Turfs Reference']['C2'].value == 'TURF-1'
    assert read_images(response.body, with_origin=True)[1] == AID
