"""Photo manifest worksheets; no binary images are embedded in workbooks."""
from io import BytesIO
from pathlib import PurePosixPath
from zipfile import ZipFile
from fastapi import HTTPException
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill

IMAGE_HEADERS = ['Arena Reference', 'Turf Reference', 'Image Filename', 'Display Order']
MEDIA_VERSION = 'PLAYNEXIS-MEDIA-IMPORT-1'


def safe_path(value):
    return bool(value) and len(value) <= 500 and '\\' not in value and ':' not in value and not value.startswith('/') and all(p not in ('', '.', '..') for p in value.split('/')) and not any(ord(c) < 32 for c in value)


def add_images_sheet(wb, rows=()):
    ws = wb.create_sheet('Images')
    ws.append(IMAGE_HEADERS)
    for cell in ws[1]:
        cell.font = Font(bold=True)
        cell.fill = PatternFill('solid', fgColor='D9EAF7' if cell.value == 'Turf Reference' else 'FFF2CC')
        ws.column_dimensions[cell.column_letter].width = 38
    ws.freeze_panes = 'A2'
    for row in rows:
        ws.append([str(row.get('values', row).get(h, '')) for h in IMAGE_HEADERS])
    return ws


def image_rows(wb):
    if 'Images' not in wb:
        return []
    ws = wb['Images']
    if ws.max_row > 501 or ws.max_column != 4 or [str(c.value or '').strip() for c in ws[1]] != IMAGE_HEADERS:
        raise HTTPException(422, 'Images: keep the four template headers and include at most 500 photos.')
    result = []
    for number, row in enumerate(ws.iter_rows(min_row=2), 2):
        if not any(c.value is not None for c in row):
            continue
        result.append({'row': number, 'values': {h: str(c.value or '').strip() for h, c in zip(IMAGE_HEADERS, row)},
                       'formula': any(c.data_type == 'f' for c in row)})
    return result


def read_images(content, with_origin=False):
    try:
        if len(content) > 5 * 1024 * 1024:
            raise ValueError()
        with ZipFile(BytesIO(content)) as z:
            if sum(i.file_size for i in z.infolist()) > 25 * 1024 * 1024:
                raise ValueError()
        wb = load_workbook(BytesIO(content), read_only=True, data_only=False, keep_links=False)
        try:
            if 'Instructions' not in wb or wb['Instructions']['B1'].value not in [MEDIA_VERSION, 'PLAYNEXIS-ARENA-IMPORT-1']:
                raise ValueError()
            rows = image_rows(wb)
            origin = str(wb['Instructions']['B2'].value or '') if wb['Instructions']['A2'].value == 'Arena Import ID' else None
            return (rows, origin) if with_origin else rows
        finally:
            wb.close()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(422, 'Upload an unprotected photo or arena .xlsx template smaller than 5 MB.') from exc


def media_template(arenas=(), turfs=(), owners=(), items=None, results=False, origin_id=None):
    wb = Workbook()
    ws = wb.active
    ws.title = 'Instructions'
    ws.append(['Template Version', MEDIA_VERSION])
    if origin_id:
        ws.append(['Arena Import ID', str(origin_id)])
    for message in [
        'Copy exact references from the reference sheets. A blank Turf Reference adds a photo to the arena gallery.',
        'Image Filename is the exact path in your ZIP, e.g. sunrise/entrance.jpg. Paths and references are case-sensitive.',
        'Display Order is a positive whole number unique within that gallery. Existing photos and covers are preserved.',
        'ZIP: at most 200 MB compressed, 500 MB expanded, 500 photos. Each photo: JPG/JPEG/PNG/WebP, at most 8 MB and 40 megapixels.',
        'No payment QR, video, nested archive or encrypted archive. Turfs retain their existing five-photo gallery limit.',
        'Select workbook and ZIP, preview, then choose whether to fix errors first or continue with valid items.',
        'Keep the same ZIP to resume. Corrections contain only unfinished images; examples are not imported.',
    ]:
        ws.append([message])
    photo_sheet = add_images_sheet(wb, [i['source'] for i in (items or [])])
    ar = wb.create_sheet('Arenas Reference')
    ar.append(['Arena Reference', 'Arena Name', 'Owner Email'])
    owner_map = {o['id']: o.get('email', '') for o in owners}
    arena_names = {a['id']: a['name'] for a in arenas}
    for a in arenas:
        ar.append([a.get('reference', a['id']), a['name'], owner_map.get(a.get('owner_id'), '')])
    tr = wb.create_sheet('Turfs Reference')
    tr.append(['Arena Reference', 'Arena Name', 'Turf Reference', 'Turf Name'])
    for t in turfs:
        tr.append([t.get('arena_reference', t['arena_id']), arena_names.get(t['arena_id'], ''), t.get('reference', t['id']), t['name']])
    owner_sheet = wb.create_sheet('Owners Reference')
    owner_sheet.append(['Owner ID', 'Owner Name', 'Owner Email'])
    for owner in owners:
        owner_sheet.append([owner['id'], owner.get('full_name', ''), owner.get('email', '')])
    examples = wb.create_sheet('Examples')
    examples.append(['Examples only. Copy actual references from the reference sheets.'])
    examples.append(IMAGE_HEADERS)
    examples.append(['<arena reference>', '', 'sunrise/entrance.jpg', 1])
    examples.append(['<arena reference>', '<turf reference>', 'sunrise/court.jpg', 1])
    if items is not None:
        report = wb.create_sheet('Results' if results else 'Errors')
        report.append(['Row', 'Image Filename', 'Status', 'How to correct / result'])
        for row, item in enumerate(items, 2):
            report.append([row, item['source']['values']['Image Filename'], item['status'], item.get('message', '')])
            if item['status'] != 'complete':
                for cell in photo_sheet[row]:
                    cell.fill = PatternFill('solid', fgColor='FFC7CE')
    for sheet in wb:
        for row in sheet:
            for cell in row:
                if isinstance(cell.value, str):
                    cell.data_type = 's'
    output = BytesIO()
    wb.save(output)
    return output.getvalue()
