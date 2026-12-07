"""Versioned, human-readable arena workbook. Parsing never writes to the database."""
from collections import Counter
from datetime import time
from io import BytesIO
import math
from zipfile import ZipFile, BadZipFile
from xml.etree.ElementTree import ParseError
from defusedxml.common import DefusedXmlException

from fastapi import HTTPException
from openpyxl import Workbook, load_workbook
from openpyxl.comments import Comment
from openpyxl.styles import Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation
from pydantic import ValidationError

from app.arena.schemas import ArenaCreate, TurfCreate
from app.admin.media_workbook import add_images_sheet, image_rows
from app.arena.service import _move_arena_details_to_metadata, _move_turf_details_to_metadata, _full_day_slot_windows

VERSION = 'PLAYNEXIS-ARENA-IMPORT-1'
MAX_BYTES = 5 * 1024 * 1024
ARENA_HEADERS = ['Arena Reference', 'Owner Email', 'Management Mode', 'Arena Name', 'Description', 'Address', 'City', 'State', 'Country', 'Latitude', 'Longitude', 'Amenities', 'Contact Country Code', 'Contact Number', 'Contact Email', 'Website', 'Instagram', 'Facebook', 'Cancellation Policy', 'Booking Advance Percent']
TURF_HEADERS = ['Arena Reference', 'Turf Reference', 'Turf Name', 'Sports', 'Shape', 'Area', 'Area Unit', 'Dimension Length', 'Dimension Width', 'Flooring', 'Price Per Slot', 'Slot Duration Minutes', 'Opening Time', 'Closing Time', 'Capacity', 'Peak Surcharge', 'Peak Days', 'Discount Amount', 'Discount Days']
HEADERS = {'Arenas': ARENA_HEADERS, 'Turfs': TURF_HEADERS}
DEFAULTS = {'Country': 'India', 'Contact Country Code': '+91', 'Area Unit': 'Sq Feet', 'Slot Duration Minutes': 60, 'Capacity': 1, 'Peak Surcharge': 0, 'Discount Amount': 0}
OPTIONAL = set(DEFAULTS) | {'State', 'Website', 'Instagram', 'Facebook', 'Dimension Length', 'Dimension Width', 'Peak Days', 'Discount Days'}
CHOICES = {'Management Mode': ['admin', 'owner'], 'Shape': ['Oval', 'Circle', 'Rectangle', 'Square'], 'Area Unit': ['Sq Feet', 'Sq Yard', 'Sq Meter'], 'Flooring': ['Grass', 'Wooden', 'Cemented', 'Synthetic Acrylic', 'Mat', 'Clay', 'PP', 'PU']}
SPORTS = ['Football', 'Cricket', 'Badminton', 'Tennis', 'Basketball', 'Squash', 'Pickleball']
DAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']
FIELD_HELP = {
    'Arena Reference': ('Choose a unique reference; repeat it on linked turf rows. Maximum 100 characters.', 'ARENA-001'),
    'Owner Email': ('Copy the email of an existing owner from Owners Reference.', 'owner@example.com'),
    'Management Mode': ('Choose who manages this arena: admin or owner.', 'admin'),
    'Arena Name': ('Enter a name of 1–100 characters.', 'Sunrise Sports Arena'),
    'Description': ('Describe the venue in 1–3000 characters.', 'Football and badminton facility'),
    'Address': ('Enter the street address in 1–300 characters.', '12 Lake Road'),
    'City': ('Enter the city in 1–50 characters.', 'Bhopal'),
    'State': ('Enter the state.', 'Madhya Pradesh'),
    'Country': ('Enter the country.', 'India'),
    'Latitude': ('Enter a number between -90 and 90 from the venue map location.', '23.2599'),
    'Longitude': ('Enter a number between -180 and 180 from the venue map location.', '77.4126'),
    'Amenities': ('List amenities separated by semicolons.', 'Parking; Changing Rooms'),
    'Contact Country Code': ('Enter + followed by 1–4 digits. Keep the phone number in the next column.', '+91'),
    'Contact Number': ('Enter exactly 10 digits, without spaces or a country code.', '9876543210'),
    'Contact Email': ('Enter a valid venue contact email address.', 'contact@example.com'),
    'Website': ('Enter a complete website address beginning with https:// or http://.', 'https://example.com'),
    'Instagram': ('Enter a profile URL or handle (at most 255 characters).', '@sunrisearena'),
    'Facebook': ('Enter a page URL or name (at most 255 characters).', 'Sunrise Arena'),
    'Cancellation Policy': ('Describe cancellation terms in 1–3000 characters.', 'Cancel at least 24 hours before booking.'),
    'Booking Advance Percent': ('Enter a number greater than 0 and at most 100; do not add a % sign.', '25'),
    'Turf Reference': ('Choose a reference unique within the arena. Maximum 100 characters.', 'TURF-001'),
    'Turf Name': ('Enter a distinct court/turf name in 1–100 characters.', 'Football Turf A'),
    'Sports': ('Choose supported sports from Instructions; separate multiple sports with semicolons.', 'Football; Cricket'),
    'Shape': ('Choose from the dropdown.', 'Rectangle'),
    'Area': ('Enter a positive area, using the unit in Area Unit.', '5000'),
    'Area Unit': ('Choose from the dropdown.', 'Sq Feet'),
    'Dimension Length': ('Optional positive length in feet/yards/meters corresponding to Area Unit.', '100'),
    'Dimension Width': ('Optional positive width in feet/yards/meters corresponding to Area Unit.', '50'),
    'Flooring': ('Choose from the dropdown.', 'Grass'),
    'Price Per Slot': ('Enter a nonnegative INR amount without currency symbols.', '800'),
    'Slot Duration Minutes': ('Choose 30, 60, 90 or 120 minutes.', '60'),
    'Opening Time': ('Enter HH:MM, before closing on the same day, aligned to slot duration from midnight.', '06:00'),
    'Closing Time': ('Enter HH:MM, after opening on the same day, aligned to slot duration from midnight.', '22:00'),
    'Capacity': ('Enter a positive whole number of simultaneous bookings, not the number of players.', '1'),
    'Peak Surcharge': ('Enter a nonnegative extra INR amount per slot on Peak Days.', '100'),
    'Peak Days': ('Use Mon; Tue; Wed; Thu; Fri; Sat; Sun. Required when Peak Surcharge is above zero.', 'Sat; Sun'),
    'Discount Amount': ('Enter a nonnegative INR reduction per slot on Discount Days.', '50'),
    'Discount Days': ('Use weekday abbreviations separated by semicolons. Required when Discount Amount is above zero.', 'Mon; Tue'),
}


def plain(value):
    if value is None:
        return ''
    if isinstance(value, time):
        return value.strftime('%H:%M')
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def norm(value):
    return ' '.join(plain(value).casefold().split())


def duplicate_key(arena, owner_id):
    return '|'.join([owner_id, norm(arena['name']), norm(arena['address']), norm(arena['city'])])


def workbook_bytes(owners=(), groups=None, image_sources=()):
    wb = Workbook()
    instructions = wb.active
    instructions.title = 'Instructions'
    instructions.append(['Template Version', VERSION])
    for line in [
        'Fill Arenas and Turfs only. Examples are not imported. Keep the sheet names and headers.',
        'Use one unique Arena Reference per arena, and repeat it on all its turf rows. Each arena needs at least one turf.',
        'Copy an existing owner email from Owners Reference. Management Mode is admin or owner.',
        'Yellow headers are required. Blue headers are optional. Separate multiple values with semicolons.',
        'Times: HH:MM, same-day opening before closing. Prices: INR numbers without currency symbols.',
        'Latitude: -90 to 90; longitude: -180 to 180. Contact Number: 10 digits. Advance: greater than 0, at most 100.',
        'Sports: ' + '; '.join(SPORTS) + '. Days: ' + '; '.join(DAYS),
        'Slot duration: 30, 60, 90 or 120 minutes. Opening and closing times must align to that duration, measured from midnight.',
        'Area is positive. Dimensions use feet/yards/meters corresponding to Area Unit. Capacity means simultaneous bookings.',
        'Peak Days / Discount Days are required only when the corresponding amount is greater than zero.',
        'Maximum: 50 arenas, 250 turfs, 5 MB. All imported arenas start inactive. Photos may be linked in Images; add payment QR separately.',
        'Correction workbook: fix highlighted cells, then upload again. Only unsuccessful groups are included.',
    ]:
        instructions.append([line])
    instructions.append(['Field Name', 'Required?', 'Description', 'Accepted Values / Format', 'Default', 'Example'])
    for header in dict.fromkeys(ARENA_HEADERS + TURF_HEADERS):
        description, example = FIELD_HELP[header]
        instructions.append([header, 'Conditional' if header in ['Peak Days', 'Discount Days'] else 'No' if header in OPTIONAL else 'Yes', description, '; '.join(CHOICES.get(header, [])), str(DEFAULTS.get(header, '')), example])
    instructions.column_dimensions['A'].width = 45
    instructions.column_dimensions['B'].width = 30
    instructions.column_dimensions['C'].width = 100
    instructions.column_dimensions['D'].width = 50
    instructions.column_dimensions['E'].width = 18
    instructions.column_dimensions['F'].width = 40
    for sheet_name, headers in HEADERS.items():
        ws = wb.create_sheet(sheet_name)
        ws.append(headers)
        for i, header in enumerate(headers, 1):
            cell = ws.cell(1, i)
            cell.fill = PatternFill('solid', fgColor='FFF2CC' if header not in OPTIONAL else 'D9EAF7')
            cell.font = Font(bold=True)
            cell.comment = Comment(('Required. ' if header not in OPTIONAL else f'Optional. Default: {DEFAULTS.get(header, "blank")}. ') + FIELD_HELP[header][0], 'PLAYNEXIS')
            ws.column_dimensions[cell.column_letter].width = 25
            if header in CHOICES:
                dv = DataValidation(type='list', formula1='"' + ','.join(CHOICES[header]) + '"', allow_blank=header in OPTIONAL)
                dv.errorTitle = 'Choose a listed value'
                dv.error = 'Select a value from the dropdown.'
                dv.showErrorMessage = True
                ws.add_data_validation(dv)
                dv.add(f'{cell.column_letter}2:{cell.column_letter}251')
            if header in {'Contact Number', 'Contact Country Code', 'Arena Reference', 'Turf Reference', 'Opening Time', 'Closing Time'}:
                for row in range(2, 252):
                    ws.cell(row, i).number_format = '@'
        ws.freeze_panes = 'A2'
        ws.auto_filter.ref = f'A1:{ws.cell(1, len(headers)).column_letter}251'
    add_images_sheet(wb, image_sources)
    instructions.append(['Optional Images sheet: link photo filenames in a ZIP to arena/turf references. Preview photos before creating arenas. Existing galleries are preserved.'])
    owner_sheet = wb.create_sheet('Owners Reference')
    owner_sheet.append(['Owner Name', 'Owner Email', 'Company Name', 'Owner ID'])
    for owner in owners:
        owner_sheet.append([owner.get('full_name'), owner.get('email'), owner.get('company_name'), owner.get('id')])
    examples = wb.create_sheet('Examples')
    examples.append(['Example arena (copy values, replacing owner email and venue information)'])
    examples.append(ARENA_HEADERS)
    examples.append(['ARENA-001', 'existing-owner@example.com', 'admin', 'Sunrise Sports Arena', 'Football and badminton facility', '12 Lake Road', 'Bhopal', 'Madhya Pradesh', 'India', 23.2599, 77.4126, 'Parking; Changing Rooms', '+91', '9876543210', 'contact@example.com', '', '', '', 'Cancel at least 24 hours before your booking.', 25])
    examples.append([])
    examples.append(TURF_HEADERS)
    examples.append(['ARENA-001', 'TURF-001', 'Football Turf A', 'Football', 'Rectangle', 5000, 'Sq Feet', '', '', 'Grass', 800, 60, '06:00', '22:00', 1, 0, '', 0, ''])
    examples.append(['ARENA-001', 'TURF-002', 'Badminton Court', 'Badminton', 'Rectangle', 880, 'Sq Feet', '', '', 'Wooden', 400, 60, '06:00', '22:00', 1, 100, 'Sat; Sun', 0, ''])
    if groups is not None:
        errors = wb.create_sheet('Errors')
        errors.append(['Arena Reference', 'Sheet', 'Row', 'Field', 'How to correct'])
        next_rows = {'Arenas': 2, 'Turfs': 2}
        exported_rows = {}
        for group in groups:
            for sheet_name, source_rows in [('Arenas', group.get('arena_rows', [])), ('Turfs', group.get('turf_rows', []))]:
                ws = wb[sheet_name]
                for source in source_rows:
                    row_key = (sheet_name, source['row'])
                    row_number = exported_rows.get(row_key, next_rows[sheet_name])
                    if row_key not in exported_rows:
                        exported_rows[row_key] = row_number
                        next_rows[sheet_name] += 1
                    for col, header in enumerate(HEADERS[sheet_name], 1):
                        cell = ws.cell(row_number, col, source['values'].get(header, ''))
                        cell.data_type = 's'  # Never export formulas from untrusted input.
                    for error in group.get('errors', []):
                        if error['sheet'] == sheet_name and error['row'] == source['row']:
                            errors.append([group['reference'], sheet_name, row_number, error['field'], error['message']])
                            field = error['field']
                            cols = [HEADERS[sheet_name].index(field) + 1] if field in HEADERS[sheet_name] else range(1, len(HEADERS[sheet_name]) + 1)
                            for col in cols:
                                ws.cell(row_number, col).fill = PatternFill('solid', fgColor='FFC7CE')
                                ws.cell(row_number, col).comment = Comment(error['message'], 'PLAYNEXIS')
            if group.get('status') == 'failed':
                errors.append([group['reference'], 'Arenas', '', '', group.get('message', 'Import failed. Retry this group.')])
    # Explicit strings also protect owner names and error messages from formula injection.
    for ws in wb:
        for row in ws:
            for cell in row:
                if isinstance(cell.value, str):
                    cell.data_type = 's'
    output = BytesIO()
    wb.save(output)
    return output.getvalue()


def read_rows(content):
    if len(content) > MAX_BYTES:
        raise HTTPException(422, 'Choose an Excel file smaller than 5 MB.')
    try:
        with ZipFile(BytesIO(content)) as archive:
            if sum(info.file_size for info in archive.infolist()) > 25 * 1024 * 1024 or len(archive.infolist()) > 1000:
                raise ValueError('Workbook is too large when opened.')
        wb = load_workbook(BytesIO(content), read_only=True, data_only=False, keep_links=False)
        try:
            if 'Instructions' not in wb or wb['Instructions']['B1'].value != VERSION:
                raise ValueError('Download the latest template and copy your data into it.')
            result = {}
            for name, headers in HEADERS.items():
                if name not in wb:
                    raise ValueError(f'The {name} sheet is missing. Download a new template.')
                ws = wb[name]
                if ws.max_row > 1000 or ws.max_column > len(headers):
                    raise ValueError(f'{name}: remove extra rows or columns. Use the original template.')
                iterator = ws.iter_rows()
                if [plain(c.value) for c in next(iterator)] != headers:
                    raise ValueError(f'{name}: keep the original column headers and their order.')
                rows = []
                for row_number, cells in enumerate(iterator, 2):
                    if not any(c.value is not None for c in cells):
                        continue
                    rows.append({'row': row_number, 'values': {h: plain(c.value) for h, c in zip(headers, cells)}, 'formulas': [h for h, c in zip(headers, cells) if c.data_type == 'f']})
                result[name] = rows
            if not 1 <= len(result['Arenas']) <= 50 or len(result['Turfs']) > 250:
                raise ValueError('Include 1–50 arenas and at most 250 turfs.')
            result['Images'] = image_rows(wb)
            return result
        finally:
            wb.close()
    except (BadZipFile, ValueError, KeyError, StopIteration, OSError, ParseError, DefusedXmlException) as exc:
        raise HTTPException(422, str(exc) if isinstance(exc, ValueError) else 'This file cannot be opened. Upload an unprotected .xlsx template.') from exc


def validate_rows(rows, owners, existing):
    owner_map = {}
    for owner in owners:
        owner_map.setdefault(norm(owner.get('email')), []).append(owner)
    existing_keys = {duplicate_key(a, a['owner_id']) for a in existing}
    counts = Counter(norm(r['values']['Arena Reference']) for r in rows['Arenas'])
    groups = []
    consumed = set()
    for source in rows['Arenas']:
        values = source['values']
        ref = values['Arena Reference']
        turfs = [t for t in rows['Turfs'] if norm(t['values']['Arena Reference']) == norm(ref)]
        consumed.update(t['row'] for t in turfs)
        group = {'reference': ref, 'arena_rows': [source], 'turf_rows': turfs, 'errors': [], 'status': 'ready', 'payload': None}
        groups.append(group)

        def error(sheet, row, field, message):
            group['errors'].append({'sheet': sheet, 'row': row, 'field': field, 'message': message})

        def convert(source_row, sheet, mapping, numeric=(), lists=()):
            raw = source_row['values']
            output = {}
            for header, key in mapping.items():
                value = raw.get(header, '') or DEFAULTS.get(header, '')
                if header in source_row.get('formulas', []):
                    error(sheet, source_row['row'], header, 'Replace the formula with its actual value (Paste Special → Values).')
                    continue
                if value == '' and header not in OPTIONAL:
                    error(sheet, source_row['row'], header, f'Enter {header.lower()} for this row.')
                if header in CHOICES and value not in CHOICES[header]:
                    error(sheet, source_row['row'], header, 'Choose: ' + ', '.join(CHOICES[header]) + '.')
                if value == '':
                    continue
                if header in numeric:
                    try:
                        value = float(value)
                        if not math.isfinite(value):
                            raise ValueError()
                    except ValueError:
                        error(sheet, source_row['row'], header, 'Enter a number, such as 800, without currency symbols or words.')
                        continue
                if header in lists:
                    value = [part.strip() for part in str(value).split(';') if part.strip()]
                output[key] = value
            return output

        def model(schema, data, mapping, sheet, row):
            try:
                return schema.model_validate(data).model_dump(mode='json')
            except ValidationError as exc:
                inverse = {v: k for k, v in mapping.items()}
                for e in exc.errors(include_url=False):
                    field = inverse.get(str(e['loc'][0]), str(e['loc'][0])) if e['loc'] else 'Row'
                    error(sheet, row, field, FIELD_HELP.get(field, ('Check this value using the accepted format in Instructions.', ''))[0])
                return None

        arena_map = {'Arena Name': 'name', 'Description': 'description', 'Address': 'address', 'City': 'city', 'State': 'state', 'Country': 'country', 'Latitude': 'latitude', 'Longitude': 'longitude', 'Amenities': 'amenities', 'Contact Country Code': 'contact_country_code', 'Contact Number': 'contact_number', 'Contact Email': 'contact_email', 'Website': 'website', 'Instagram': 'instagram', 'Facebook': 'facebook', 'Cancellation Policy': 'cancellation_policy', 'Booking Advance Percent': 'booking_advance_percent'}
        adata = convert(source, 'Arenas', arena_map, ['Latitude', 'Longitude', 'Booking Advance Percent'], ['Amenities'])
        for header in ['Arena Reference', 'Owner Email', 'Management Mode']:
            if header in source.get('formulas', []):
                error('Arenas', source['row'], header, 'Replace the formula with its actual value.')
        if not ref or len(ref) > 100 or counts[norm(ref)] > 1:
            error('Arenas', source['row'], 'Arena Reference', 'Enter a unique reference of at most 100 characters, such as ARENA-001. Use the same reference on its turf rows.')
        matches = owner_map.get(norm(values['Owner Email']), [])
        owner = matches[0] if len(matches) == 1 else None
        if not owner:
            error('Arenas', source['row'], 'Owner Email', 'Use an email that matches exactly one existing owner. Copy it from Owners Reference; add missing owners separately.')
        group['owner_name'] = owner.get('full_name') if owner else None
        if values['Management Mode'] not in ['admin', 'owner']:
            error('Arenas', source['row'], 'Management Mode', 'Choose admin or owner from the dropdown.')
        if not turfs:
            error('Arenas', source['row'], 'Arena Reference', 'Add at least one row in Turfs using this arena reference.')
        arena = model(ArenaCreate, adata, arena_map, 'Arenas', source['row'])
        turf_payloads = []
        turf_counts = Counter(norm(t['values']['Turf Reference']) for t in turfs)
        turf_names = Counter(norm(t['values']['Turf Name']) for t in turfs)
        for turf in turfs:
            tv = turf['values']
            tm = {'Turf Name': 'name', 'Sports': 'sports', 'Shape': 'shape', 'Area': 'area', 'Area Unit': 'size_unit', 'Dimension Length': 'dimension_length', 'Dimension Width': 'dimension_width', 'Flooring': 'flooring', 'Price Per Slot': 'price_per_slot', 'Slot Duration Minutes': 'slot_window_minutes', 'Opening Time': 'open_time', 'Closing Time': 'close_time', 'Capacity': 'capacity', 'Peak Surcharge': 'peak_surcharge', 'Peak Days': 'peak_days', 'Discount Amount': 'discount_amount', 'Discount Days': 'discount_days'}
            data = convert(turf, 'Turfs', tm, ['Area', 'Dimension Length', 'Dimension Width', 'Price Per Slot', 'Slot Duration Minutes', 'Capacity', 'Peak Surcharge', 'Discount Amount'], ['Sports', 'Peak Days', 'Discount Days'])
            for field in ['Arena Reference', 'Turf Reference']:
                if field in turf.get('formulas', []):
                    error('Turfs', turf['row'], field, 'Replace the formula with its actual value.')
            if not tv['Turf Reference'] or len(tv['Turf Reference']) > 100 or turf_counts[norm(tv['Turf Reference'])] > 1:
                error('Turfs', turf['row'], 'Turf Reference', 'Enter a reference of at most 100 characters that is unique within this arena.')
            if turf_names[norm(tv['Turf Name'])] > 1:
                error('Turfs', turf['row'], 'Turf Name', 'Give each turf in this arena a different name.')
            sports = data.get('sports', [])
            if any(s not in SPORTS for s in sports):
                error('Turfs', turf['row'], 'Sports', 'Use supported sports from Instructions, separated by semicolons.')
            data['sport'] = sports[0] if sports else ''
            data['used_for_more_sports'] = len(sports) > 1
            data['size'] = f'{data.get("area", "")} {data.get("size_unit", "")}'
            # Existing form schemas require at least one day even for zero adjustments.
            for prefix in ['peak', 'discount']:
                days = data.get(prefix + '_days', [])
                amount = data.get('peak_surcharge' if prefix == 'peak' else 'discount_amount', 0)
                if (amount > 0 and not days) or any(d not in DAYS for d in days):
                    error('Turfs', turf['row'], prefix.title() + ' Days', 'For a nonzero adjustment, enter days such as Sat; Sun. Use Mon, Tue, Wed, Thu, Fri, Sat, Sun.')
                data[prefix + '_days'] = days or DAYS
            if data.get('slot_window_minutes') not in [30, 60, 90, 120]:
                error('Turfs', turf['row'], 'Slot Duration Minutes', 'Choose 30, 60, 90 or 120 minutes.')
            parsed = model(TurfCreate, data, tm, 'Turfs', turf['row'])
            if parsed:
                start, end = time.fromisoformat(parsed['open_time']), time.fromisoformat(parsed['close_time'])
                duration = parsed['slot_window_minutes']
                if start >= end or start.second or end.second or (start.hour * 60 + start.minute) % duration or (end.hour * 60 + end.minute) % duration:
                    error('Turfs', turf['row'], 'Opening Time', 'Use same-day opening before closing, with both times on slot boundaries (for example 06:00–22:00 for 60-minute slots).')
                td = _move_turf_details_to_metadata(parsed)
                td['metadata']['disabled_slot_times'] = [key for a, b, key in _full_day_slot_windows(duration) if time.fromisoformat(a) < start or time.fromisoformat(b) > end]
                td['is_active'] = True
                turf_payloads.append(td)
        if arena and owner:
            arena = _move_arena_details_to_metadata(arena)
            arena.update(owner_id=owner['id'], management_mode=values['Management Mode'], status='inactive', is_active=False, booking_enabled=True, base_price=min((t['price_per_slot'] for t in turf_payloads), default=0))
            key = duplicate_key(arena, owner['id'])
            group['duplicate_key'] = key
            if key in existing_keys:
                error('Arenas', source['row'], 'Arena Name', 'An arena with this owner, name, address and city already exists. Remove this group or correct the details; imports do not update existing arenas.')
            group['payload'] = {'arena': arena, 'turfs': turf_payloads}
        group['status'] = 'invalid' if group['errors'] else 'ready'
    keys = Counter(g.get('duplicate_key') for g in groups if g.get('duplicate_key'))
    for group in groups:
        if keys.get(group.get('duplicate_key'), 0) > 1:
            group['errors'].append({'sheet': 'Arenas', 'row': group['arena_rows'][0]['row'], 'field': 'Arena Name', 'message': 'This arena appears more than once in this file. Keep one arena row and link all its turfs to that row.'})
            group['status'] = 'invalid'
    for turf in rows['Turfs']:
        if turf['row'] not in consumed:
            groups.append({'reference': turf['values']['Arena Reference'], 'arena_rows': [], 'turf_rows': [turf], 'status': 'invalid', 'payload': None, 'errors': [{'sheet': 'Turfs', 'row': turf['row'], 'field': 'Arena Reference', 'message': 'No arena row has this reference. Copy the matching reference from Arenas, or add the missing arena row.'}]})
    return groups
