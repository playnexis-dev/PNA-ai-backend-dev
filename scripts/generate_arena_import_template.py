"""Generate the distributable blank workbook without accessing a database.

Run from repository root: poetry run python -m scripts.generate_arena_import_template
The admin download endpoint additionally populates the live owner reference sheet.
"""
from pathlib import Path

from app.admin.import_workbook import workbook_bytes
from app.admin.media_workbook import media_template


if __name__ == '__main__':
    output = Path(__file__).resolve().parents[1] / 'docs' / 'PLAYNEXIS_Arena_Import_Template.xlsx'
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(workbook_bytes())
    print(f'Generated {output}')
    photos = output.with_name('PLAYNEXIS_Photo_Import_Template.xlsx')
    photos.write_bytes(media_template())
    print(f'Generated {photos}')
