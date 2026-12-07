from datetime import datetime, timedelta, timezone
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app.admin.import_workbook import (
    ARENA_HEADERS, TURF_HEADERS, MAX_BYTES, read_rows, validate_rows, workbook_bytes,
)
from app.core.auth_context import AuthContext, get_current_auth_context
from app.main import app

OWNER = {'id': str(uuid4()), 'email': 'owner@example.com', 'full_name': 'Owner Name', 'company_name': 'Example'}


def filled_workbook(count=1):
    wb = load_workbook(BytesIO(workbook_bytes([OWNER])))
    arena = [cell.value for cell in wb['Examples'][3]][:len(ARENA_HEADERS)]
    turf = [cell.value for cell in wb['Examples'][6]][:len(TURF_HEADERS)]
    for n in range(count):
        a = list(arena)
        a[0], a[1], a[3] = f'ARENA-{n}', OWNER['email'], f'Arena {n}'
        for i, value in enumerate(a, 1):
            wb['Arenas'].cell(n + 2, i, value)
        for k in range(2):
            t = list(turf)
            t[0], t[1], t[2] = a[0], f'TURF-{k}', f'Court {k}'
            for i, value in enumerate(t, 1):
                wb['Turfs'].cell(2 + n * 2 + k, i, value)
    return wb


def save(wb):
    output = BytesIO()
    wb.save(output)
    return output.getvalue()


def groups(wb):
    return validate_rows(read_rows(save(wb)), [OWNER], [])


def set_value(wb, sheet, row, header, value):
    headers = ARENA_HEADERS if sheet == 'Arenas' else TURF_HEADERS
    wb[sheet].cell(row, headers.index(header) + 1).value = value


def test_thirty_arenas_map_owners_turfs_metadata_and_inactive_status():
    result = groups(filled_workbook(30))
    assert len(result) == 30
    assert all(g['status'] == 'ready' for g in result), result[0]['errors']
    a = result[0]['payload']['arena']
    assert a['owner_id'] == OWNER['id']
    assert a['management_mode'] == 'admin'
    assert a['status'] == 'inactive' and a['is_active'] is False
    assert a['base_price'] == 800
    assert a['metadata']['contact_number'] == '9876543210'
    assert len(result[0]['payload']['turfs']) == 2
    meta = result[0]['payload']['turfs'][0]['metadata']
    assert '00:00-01:00' in meta['disabled_slot_times']
    assert '22:00-23:00' in meta['disabled_slot_times']
    assert '06:00-07:00' not in meta['disabled_slot_times']


@pytest.mark.parametrize('header,value', [('Price Per Slot', '₹800'), ('Sports', 'Unknown'), ('Capacity', '1.5'), ('Opening Time', '23:00'), ('Area', 'nan'), ('Slot Duration Minutes', '0'), ('Peak Surcharge', 100)])
def test_invalid_turf_rejects_only_its_arena_group(header, value):
    wb = filled_workbook(2)
    set_value(wb, 'Turfs', 2, header, value)
    result = groups(wb)
    assert result[0]['status'] == 'invalid'
    assert result[0]['errors']
    assert result[1]['status'] == 'ready'


@pytest.mark.parametrize('header,value', [('Owner Email', 'missing@example.com'), ('Latitude', None), ('Contact Number', '123'), ('Management Mode', 'player'), ('Booking Advance Percent', 101)])
def test_invalid_arena_has_actionable_cell_errors(header, value):
    wb = filled_workbook()
    set_value(wb, 'Arenas', 2, header, value)
    result = groups(wb)[0]
    assert result['status'] == 'invalid'
    assert any(e['field'] == header and e['row'] == 2 and e['message'] for e in result['errors'])


def test_missing_arena_reference_and_duplicate_references():
    wb = filled_workbook(2)
    set_value(wb, 'Turfs', 2, 'Arena Reference', 'MISSING')
    result = groups(wb)
    assert result[-1]['status'] == 'invalid'
    assert 'No arena row' in result[-1]['errors'][0]['message']
    set_value(wb, 'Arenas', 3, 'Arena Reference', 'ARENA-0')
    result = groups(wb)
    assert result[0]['status'] == result[1]['status'] == 'invalid'


def test_existing_and_within_file_duplicate_venues_are_rejected():
    wb = filled_workbook(2)
    set_value(wb, 'Arenas', 3, 'Arena Name', ' Arena 0 ')
    assert all(g['status'] == 'invalid' for g in groups(wb))
    rows = read_rows(save(filled_workbook()))
    existing = [{'owner_id': OWNER['id'], 'name': 'ARENA 0', 'address': '12 Lake Road', 'city': 'Bhopal'}]
    assert validate_rows(rows, [OWNER], existing)[0]['status'] == 'invalid'


def test_owner_match_is_case_insensitive_and_ambiguous_match_is_invalid():
    wb = filled_workbook()
    set_value(wb, 'Arenas', 2, 'Owner Email', ' OWNER@EXAMPLE.COM ')
    rows = read_rows(save(wb))
    assert validate_rows(rows, [OWNER], [])[0]['status'] == 'ready'
    assert validate_rows(rows, [OWNER, OWNER], [])[0]['status'] == 'invalid'


def test_formula_is_rejected_and_correction_export_cannot_execute_it():
    wb = filled_workbook()
    set_value(wb, 'Arenas', 2, 'Arena Name', '=HYPERLINK("https://example.com")')
    result = groups(wb)
    assert any('formula' in e['message'] for e in result[0]['errors'])
    corrected = load_workbook(BytesIO(workbook_bytes([OWNER], result)))
    cell = corrected['Arenas']['D2']
    assert cell.data_type == 's'
    assert cell.fill.fgColor.rgb.endswith('FFC7CE')
    assert corrected['Errors'].max_row > 1


def test_correction_workbook_can_be_fixed_and_uploaded_again():
    wb = filled_workbook(2)
    set_value(wb, 'Turfs', 2, 'Price Per Slot', 'bad')
    result = groups(wb)
    corrected = load_workbook(BytesIO(workbook_bytes([OWNER], [result[0]])))
    set_value(corrected, 'Turfs', 2, 'Price Per Slot', 800)
    new_groups = groups(corrected)
    assert len(new_groups) == 1 and new_groups[0]['status'] == 'ready'


def test_duplicate_groups_do_not_duplicate_turfs_in_correction_export():
    wb = filled_workbook(2)
    set_value(wb, 'Arenas', 3, 'Arena Reference', 'ARENA-0')
    corrected = read_rows(workbook_bytes([OWNER], groups(wb)))
    assert len(corrected['Turfs']) == 4


def test_malformed_version_headers_size_and_row_limits():
    for content in [b'not a workbook', b'x' * (MAX_BYTES + 1)]:
        with pytest.raises(HTTPException):
            read_rows(content)
    wb = filled_workbook()
    wb['Instructions']['B1'] = 'old version'
    with pytest.raises(HTTPException):
        read_rows(save(wb))
    wb = filled_workbook()
    wb['Arenas']['A1'] = 'Changed header'
    with pytest.raises(HTTPException):
        read_rows(save(wb))
    with pytest.raises(HTTPException):
        read_rows(save(filled_workbook(51)))


def test_optional_defaults_and_supported_slot_windows():
    wb = filled_workbook()
    set_value(wb, 'Turfs', 2, 'Slot Duration Minutes', 120)
    for header in ['Country', 'Contact Country Code']:
        set_value(wb, 'Arenas', 2, header, None)
    result = groups(wb)[0]
    assert result['status'] == 'ready'
    assert result['payload']['arena']['country'] == 'India'


@pytest.fixture
def client():
    yield TestClient(app)
    app.dependency_overrides.clear()


def context(role='admin', status='active'):
    return AuthContext('token', SimpleNamespace(id=str(uuid4())), role, {'id': str(uuid4()), 'status': status})


@pytest.mark.parametrize('role,status', [('player', 'active'), ('owner', 'active'), ('admin', 'disabled')])
def test_every_import_endpoint_requires_active_admin(client, role, status):
    app.dependency_overrides[get_current_auth_context] = lambda: context(role, status)
    import_id = str(uuid4())
    for path in ['', '/template', f'/{import_id}', f'/{import_id}/corrections', f'/{import_id}/results']:
        assert client.get('/admin/arena-imports' + path).status_code == 403
    assert client.post(f'/admin/arena-imports/{import_id}/groups/0/commit').status_code == 403
    assert client.post('/admin/arena-imports/preview', files={'file': ('x.xlsx', b'x')}).status_code == 403


def test_anonymous_import_denied(client):
    assert client.get('/admin/arena-imports/template').status_code == 401


def test_template_endpoint_download_headers_and_no_cache(client):
    app.dependency_overrides[get_current_auth_context] = lambda: context()
    with patch('app.admin.import_routes.list_owners_for_admin', return_value=[OWNER]):
        response = client.get('/admin/arena-imports/template')
    assert response.status_code == 200
    assert '.xlsx' in response.headers['content-disposition']
    assert response.headers['cache-control'] == 'no-store'
    assert load_workbook(BytesIO(response.content))['Owners Reference']['B2'].value == OWNER['email']


def test_commit_completed_group_is_idempotent_and_expired_preview_rejected(client):
    app.dependency_overrides[get_current_auth_context] = lambda: context()
    group = groups(filled_workbook())[0]
    group.update(status='created', arena_id=str(uuid4()))
    batch = {'groups': [group], 'expires_at': (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()}
    route = f'/admin/arena-imports/{uuid4()}/groups/0/commit'
    with patch('app.admin.import_routes.get_batch', return_value=batch), patch('app.admin.import_routes.get_supabase_admin_client') as db:
        response = client.post(route)
        assert response.status_code == 200 and response.json()['arena_id'] == group['arena_id']
        db.assert_not_called()
        group['status'] = 'ready'
        assert client.post(route).status_code == 409
        db.assert_not_called()


def test_import_read_is_scoped_to_current_admin():
    from app.admin.import_routes import get_batch
    db = MagicMock()
    db.table.return_value.select.return_value.eq.return_value.eq.return_value.maybe_single.return_value.execute.return_value = SimpleNamespace(data=None)
    admin = context()
    with patch('app.admin.import_routes.get_supabase_admin_client', return_value=db):
        with pytest.raises(HTTPException) as exc:
            get_batch(uuid4(), admin)
    assert exc.value.status_code == 404
    db.table.return_value.select.return_value.eq.return_value.eq.assert_called_with('admin_user_id', admin.user.id)
