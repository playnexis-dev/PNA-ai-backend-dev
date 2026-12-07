# Admin arena import

The admin Arenas page's animated **Add Arena (+)** menu provides **Create arena**,
**Download Excel template**, **Import arenas from Excel**, and **Bulk upload photos**.
Download from the application to get the current owner reference list. The blank
`PLAYNEXIS_Arena_Import_Template.xlsx` in this folder is also distributable; its owner
sheet is empty until supplied by the application. Generate it with
`poetry run python -m scripts.generate_arena_import_template`.

Fill Arenas and Turfs; examples are not imported. Arena references join the sheets.
Every arena must have an existing owner email and at least one valid turf. Upload
to preview, then explicitly import the valid groups. An invalid turf blocks its
arena group, not other arenas. Download corrections, fix highlighted cells, and
upload again. All created arenas remain inactive until reviewed and activated.
The optional Images sheet links a ZIP of photos to arena/turf references. If present,
the uploader previews the ZIP and explicitly chooses whether to fix photo errors or
continue with valid items before creating arenas. See [bulk-photo-import.md](bulk-photo-import.md).
Payment QR uses the existing upload screens.

## Deploy

1. Install dependencies from Poetry or requirements.txt (openpyxl and defusedxml).
2. Apply `supabase/migrations/202610290001_admin_arena_imports.sql` and then
   `supabase/migrations/202610290002_bulk_media_imports.sql` after existing migrations.
   It is rerunnable. The migration creates private preview storage and a service-role-only
   function that commits an arena, all its turfs/slots, and its audit entry atomically.
3. Deploy backend before frontend. Existing arena endpoints remain unchanged.
4. Verify the service-role backend key is configured. Do not expose it to the browser.
5. Smoke-test template download, a mixed-validity workbook, retry, correction upload,
   activation, and non-admin denial in Preview before promoting.

## API

All routes start with `/admin/arena-imports` and require an active admin.

- `GET /template`: XLSX with current owners.
- `POST /preview`: multipart `file`; stores immutable validated input and returns an import ID and group summaries.
- `GET /`: the current admin's 10 most recent imports.
- `GET /{id}`: that admin's preview/results.
- `POST /{id}/groups/{index}/commit`: commits a ready/failed group; repeat calls return the completed result.
- `GET /{id}/corrections`: remaining input rows and cell-specific guidance.
- `GET /{id}/results`: summary workbook of all groups.

Limits: XLSX only, 5 MB compressed / 25 MB expanded, 50 arenas and 250 turfs.
Formula cells are rejected. Exports serialize user values as text. Preview input expires
after 24 hours; completed results and correction downloads remain accessible to its
creator. Admins cannot read each other's imports through these endpoints. Preview rows
are retained for recovery; a data-retention policy can be applied separately.

Per-group transactions and a row lock make double-clicks and lost-response retries
safe. Concurrent imports of the same normalized owner/name/address/city are serialized
and duplicates are rejected. An import never updates existing arenas. Failed transaction
results contain a safe user message and a SQL error code in private preview storage for
support; successful imports produce `arena.bulk_imported` audit events.

Slot windows use existing 30/60/90/120-minute choices, aligned from midnight. Opening
must precede closing on the same day. Outside-hours windows are persisted as recurring
blocks and carried forward by the existing cron. Initial slots use the database's current
date, consistent with the rolling-slot SQL function. Surcharges/discounts use weekday
lists; blank days are allowed when the corresponding adjustment is zero.
